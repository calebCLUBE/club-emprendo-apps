"""Render cron entrypoint. The web service owns DB and mail credentials."""

import os
from urllib.request import Request, urlopen


site_url = os.environ["COUNTDOWN_SITE_URL"].rstrip("/")
token = os.environ["COUNTDOWN_CRON_TOKEN"]
request = Request(
    f"{site_url}/internal/countdown-2027/run/",
    data=b"",
    headers={"X-Countdown-Token": token},
    method="POST",
)
with urlopen(request, timeout=600) as response:
    print(response.read().decode("utf-8"))
