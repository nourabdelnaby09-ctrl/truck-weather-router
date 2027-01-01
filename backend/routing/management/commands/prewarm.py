"""Fill the forecast cache for the trips the walkthrough and README demo.

The forecast cache lives on disk, so a warmed entry survives a worker restart
and is shared by every worker. Running this after a deploy means the first real
comparison costs the weather service nothing.
"""

import json
from datetime import datetime, timezone

from django.core.management.base import BaseCommand, CommandError
from django.test import RequestFactory

from routing.views import plan_route

# The same two trips the walkthrough records: the short one, then the long one
# that shows the ice rings.
DEMO_TRIPS = [
    {"origin": "Kansas", "destination": "Wisconsin", "loadWeight": 35000, "intervalMiles": 25},
    {"origin": "Alaska", "destination": "Washington", "loadWeight": 45000, "intervalMiles": 50},
]


class Command(BaseCommand):
    help = "Warm the forecast cache for the demo trips."

    def handle(self, *args, **options):
        factory = RequestFactory()
        failures = 0
        for trip in DEMO_TRIPS:
            departure = (
                datetime.now(timezone.utc)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
            request = factory.post(
                "/api/plan-route/",
                data=json.dumps({**trip, "departure": departure}),
                content_type="application/json",
            )
            response = plan_route(request)
            label = f"{trip['origin']} -> {trip['destination']}"
            if response.status_code == 200:
                routes = len(json.loads(response.content).get("routes", []))
                self.stdout.write(f"prewarm {label}: {routes} routes, forecast cached")
            else:
                failures += 1
                self.stderr.write(
                    f"prewarm {label}: HTTP {response.status_code} {response.content[:200]!r}"
                )
        if failures:
            raise CommandError(f"prewarm: {failures} of {len(DEMO_TRIPS)} trips failed")
