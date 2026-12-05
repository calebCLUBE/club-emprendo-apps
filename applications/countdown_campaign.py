"""The six complete 2027 countdown emails in the supplied campaign PDF."""

from datetime import date, datetime, time
from html import escape
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from .models import CountdownCampaign, CountdownDelivery, FormGroup, GroupParticipantList
from .participant_statuses import normalize_participant_status


CAMPAIGN_KEY = "welcome-2027"
BOGOTA = ZoneInfo("America/Bogota")

# November 30 is intentionally omitted. The PDF mentions January 17 in its
# introduction but supplies no subject or message for it.
MESSAGES = (
    {
        "key": "2026-12-07", "date": date(2026, 12, 7), "weeks": 6,
        "subject": "¡Se acerca una experiencia que puede transformar tu camino! ✨",
        "body": """¡Hola!

En Club Emprendo creemos en el poder de crecer juntas. Muy pronto formarás parte de una comunidad de mujeres que comparten, aprenden y se impulsan para llegar más lejos.

Como mentora, podrás compartir tu experiencia y generar impacto. Como emprendedora, tendrás la oportunidad de aprender y fortalecer tu negocio.

💚 ¡Ya faltan solo 6 semanas!

¡Qué alegría que seas parte de esta comunidad!

Equipo Club Emprendo""",
    },
    {
        "key": "2026-12-14", "date": date(2026, 12, 14), "weeks": 5,
        "subject": "¡Tu próxima etapa está cada vez más cerca! 🌱",
        "body": """¡Hola!

Queremos dejarte un pequeño recordatorio: no tienes que esperar al inicio del programa para empezar a crecer.

Piensa en algo que te gustaría aprender, mejorar o lograr durante esta experiencia. ¡Esa será una gran forma de prepararte!

Estamos emocionados de acompañarte en este camino.

⏳ ¡Faltan solo 5 semanas para comenzar!

¿Lista para todo lo que viene?

Equipo Club Emprendo 💚""",
    },
    {
        "key": "2026-12-21", "date": date(2026, 12, 21), "weeks": 4,
        "subject": "¡Gracias por ser parte de algo tan especial! 💚",
        "body": """¡Hola!

En esta época queremos agradecerte por formar parte de Club Emprendo.

Cada mentora que comparte sus conocimientos y cada emprendedora que se atreve a dar un nuevo paso hacen crecer esta comunidad. ¡Tú también eres parte de ese impacto!

Esperamos que disfrutes estas fiestas y que te llenes de energía para todo lo que viene.

🎉 ¡Solo faltan 4 semanas para comenzar!

¡Estamos contando los días para darte la bienvenida!

Con cariño,
Equipo Club Emprendo""",
    },
    {
        "key": "2026-12-28", "date": date(2026, 12, 28), "weeks": 3,
        "subject": "¡2027 viene con nuevas oportunidades… y una comienza contigo! 🎉",
        "body": """¡Hola!

¡Estamos a punto de comenzar un nuevo año y una nueva experiencia juntas!

Que este 2027 sea una oportunidad para aprender, compartir, crecer y atreverte a alcanzar nuevas metas.

Nosotros estamos preparando cada detalle para recibirte. ¡Esperamos que tú también estés preparando toda tu emoción!

✨ ¡Faltan solo 3 semanas para iniciar!

¡Nos vemos muy pronto!

Equipo Club Emprendo 💚""",
    },
    {
        "key": "2027-01-04", "date": date(2027, 1, 4), "weeks": 2,
        "subject": "¡ALERTA DE CUENTA REGRESIVA: faltan solo 14 días! 🚀",
        "body": """¡Hola!

¡Ya estamos a solo dos semanas de comenzar nuestro programa!

Estamos preparando una experiencia llena de aprendizaje, conexiones y crecimiento. Queremos que reserves este espacio en tu agenda y llegues con muchas ganas de participar.

📅 Fecha de inicio: 18 de enero de 2027.

Mantente pendiente de tu correo: pronto recibirás más información para comenzar.

¡Estamos muy felices de tenerte aquí!

Equipo Club Emprendo 💚""",
    },
    {
        "key": "2027-01-11", "date": date(2027, 1, 11), "weeks": 1,
        "subject": "¡ES OFICIAL: comenzamos en 7 días! 🎊",
        "body": """¡Hola!

¡La espera casi termina! En solo una semana estaremos dando inicio a esta nueva experiencia de Club Emprendo.

Gracias por ser parte de este grupo. Estamos muy emocionados de compartir contigo esta etapa y todo lo que hemos preparado.

📌 Mantente pendiente de tu correo para recibir las indicaciones de inicio.

¡Nos vemos el lunes 18 de enero!

¿Lista? ¡Nosotros sí!

Equipo Club Emprendo 💚""",
    },
)


def message_due_at(message, hour):
    return datetime.combine(message["date"], time(hour=hour), tzinfo=BOGOTA)


def recipient_snapshot(group_numbers):
    """Use selected people on the groups' saved participant sheets, both roles."""
    groups = list(FormGroup.objects.filter(number__in=group_numbers))
    if len(groups) != len(set(group_numbers)):
        raise ValueError("One or more selected groups no longer exist.")
    emails = set()
    for group in groups:
        participant_list = GroupParticipantList.objects.filter(group=group).first()
        if not participant_list:
            continue
        from .admin_profiles_views import _participant_linked_track_rows
        for track, field in (("mentoras", "mentoras_sheet_rows"), ("emprendedoras", "emprendedoras_sheet_rows")):
            rows = _participant_linked_track_rows(participant_list, track)
            if rows is None:
                rows = getattr(participant_list, field) or []
            for row in rows:
                if not isinstance(row, (list, tuple)) or len(row) <= 5:
                    continue
                if normalize_participant_status(row[1]) in {"SG", "CG"}:
                    continue
                address = str(row[5] or "").strip().lower()
                try:
                    validate_email(address)
                except ValidationError:
                    continue
                emails.add(address)
    return sorted(emails)


def send_message(message, address, *, test=False):
    subject = ("[PRUEBA] " if test else "") + message["subject"]
    body = message["body"] + "\n\nTu camino comienza aquí · 18 de enero de 2027"
    paragraphs = "".join(f"<p style='margin:0 0 16px'>{escape(part).replace(chr(10), '<br>')}</p>" for part in message["body"].split("\n\n"))
    html = (
        "<div style='font-family:Arial,sans-serif;max-width:620px;margin:auto;color:#24312c'>"
        "<div style='background:#889480;padding:22px;color:white;text-align:center'>"
        f"<strong style='font-size:29px'>{message['weeks']} semanas para comenzar</strong></div>"
        f"<div style='padding:26px;background:#fffaf9;border:1px solid #F6DAD9'>{paragraphs}"
        "<p style='color:#617067;font-size:13px'>Tu camino comienza aquí · 18 de enero de 2027</p>"
        "</div></div>"
    )
    addresses = [address] if isinstance(address, str) else list(address)
    email = EmailMultiAlternatives(
        subject, body, settings.DEFAULT_FROM_EMAIL,
        addresses if test else [],
        bcc=None if test else addresses,
    )
    email.attach_alternative(html, "text/html")
    return email.send(fail_silently=False)


def send_due_messages(now=None, *, max_batches=None):
    """Run from a scheduler. Each address/message pair is recorded once."""
    now = now or timezone.now()
    campaign = CountdownCampaign.objects.filter(key=CAMPAIGN_KEY, is_active=True).first()
    if not campaign:
        return 0
    sent = 0
    processed_batches = 0
    for message in MESSAGES:
        if now.astimezone(BOGOTA).date() != message["date"] or now < message_due_at(message, campaign.send_hour_bogota):
            continue
        for start in range(0, len(campaign.recipient_emails), 40):
            with transaction.atomic():
                locked = CountdownCampaign.objects.select_for_update().get(pk=campaign.pk)
                if not locked.is_active:
                    return sent
                batch = campaign.recipient_emails[start:start + 40]
                delivered = set(CountdownDelivery.objects.filter(
                    campaign=locked, message_key=message["key"], recipient_email__in=batch,
                ).values_list("recipient_email", flat=True))
                unsent = [address for address in batch if address not in delivered]
                if not unsent:
                    continue
                if max_batches is not None and processed_batches >= max_batches:
                    return sent
                # The SMTP call stays inside the lock to prevent overlapping
                # runners from sending this batch twice.
                if send_message(message, unsent):
                    CountdownDelivery.objects.bulk_create([
                        CountdownDelivery(campaign=locked, message_key=message["key"], recipient_email=address)
                        for address in unsent
                    ])
                    sent += len(unsent)
                    processed_batches += 1
    return sent
