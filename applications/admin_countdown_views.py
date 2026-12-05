from hmac import compare_digest

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Count
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt

from .countdown_campaign import CAMPAIGN_KEY, MESSAGES, message_due_at, recipient_snapshot, send_due_messages, send_message
from .models import CountdownCampaign, CountdownDelivery, FormGroup


@staff_member_required
@require_http_methods(["GET", "POST"])
def countdown_campaign(request):
    campaign, _ = CountdownCampaign.objects.get_or_create(key=CAMPAIGN_KEY)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "test":
            address = (request.POST.get("test_email") or "").strip().lower()
            try:
                validate_email(address)
            except ValidationError:
                messages.error(request, "Enter one valid test email address.")
                return redirect("admin_countdown_campaign")
            sent = 0
            try:
                for message in MESSAGES:
                    sent += send_message(message, address, test=True)
            except Exception as exc:
                messages.error(request, f"Test stopped after {sent} of {len(MESSAGES)} separate emails: {exc}")
            else:
                messages.success(request, f"Sent {sent} separate test emails to {address} immediately.")
            return redirect("admin_countdown_campaign")
        if action == "pause":
            campaign.is_active = False
            campaign.save(update_fields=["is_active", "updated_at"])
            messages.success(request, "Scheduled countdown paused.")
            return redirect("admin_countdown_campaign")
        if action == "activate":
            try:
                group_numbers = sorted({int(value) for value in request.POST.getlist("groups")})
                hour = int(request.POST.get("send_hour") or "9")
            except ValueError:
                return HttpResponseBadRequest("Invalid group or hour.")
            if not group_numbers or hour not in {9, 12, 15}:
                messages.error(request, "Select at least one group and a valid Colombia send hour.")
                return redirect("admin_countdown_campaign")
            selected_groups = list(FormGroup.objects.filter(number__in=group_numbers))
            mismatched = [
                group.number for group in selected_groups
                if (group.start_day, group.start_month.strip().lower(), group.year)
                not in {(18, "enero", 2027), (18, "january", 2027)}
            ]
            if mismatched:
                messages.error(request, (
                    "The email copy says the program starts January 18, 2027, but "
                    f"Groups {', '.join(map(str, mismatched))} have different start dates. "
                    "Update the campaign dates before activating it."
                ))
                return redirect("admin_countdown_campaign")
            try:
                recipients = recipient_snapshot(group_numbers)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect("admin_countdown_campaign")
            if not recipients:
                messages.error(request, "No valid selected participant emails were found in those groups' saved sheets.")
                return redirect("admin_countdown_campaign")
            campaign.group_numbers = group_numbers
            campaign.recipient_emails = recipients
            campaign.send_hour_bogota = hour
            campaign.is_active = True
            campaign.save()
            messages.success(request, f"Scheduled six emails for {len(recipients)} unique addresses in Groups {', '.join(map(str, group_numbers))}.")
            return redirect("admin_countdown_campaign")
        return HttpResponseBadRequest("Unknown action.")

    delivered = dict(
        CountdownDelivery.objects.filter(campaign=campaign)
        .values("message_key").annotate(count=Count("id"))
        .values_list("message_key", "count")
    )
    rows = [
        {**message, "due_at": message_due_at(message, campaign.send_hour_bogota), "sent_count": delivered.get(message["key"], 0)}
        for message in MESSAGES
    ]
    groups = list(FormGroup.objects.order_by("-year", "-number"))
    for group in groups:
        group.countdown_selected = group.number in campaign.group_numbers
    return render(request, "admin_dash/countdown_campaign.html", {
        "campaign": campaign,
        "groups": groups,
        "rows": rows,
        "recipient_count": len(campaign.recipient_emails),
    })


@csrf_exempt
@require_http_methods(["POST"])
def run_countdown_campaign(request):
    """Narrow scheduler hook: only sends today's due campaign message."""
    expected = getattr(settings, "COUNTDOWN_CRON_TOKEN", "")
    supplied = request.headers.get("X-Countdown-Token", "")
    if not expected or not compare_digest(supplied, expected):
        return HttpResponseForbidden()
    return HttpResponse(f"Sent {send_due_messages(max_batches=5)} countdown email(s).")
