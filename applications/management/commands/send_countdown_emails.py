from django.core.management.base import BaseCommand

from applications.countdown_campaign import send_due_messages


class Command(BaseCommand):
    help = "Send due 2027 countdown emails to the activated recipient snapshot."

    def handle(self, *args, **options):
        sent = send_due_messages()
        self.stdout.write(f"Sent {sent} countdown email(s).")
