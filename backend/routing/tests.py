import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import Client, SimpleTestCase
from django.test.utils import override_settings

from .services import (
    ForecastOutOfRange,
    WEATHER_UNAVAILABLE_MESSAGE,
    WeatherProviderUnavailable,
    classify_condition,
    corridor_cells,
    geometry_overlap,
    haversine_miles,
    hourly_risk_codes,
    interpolate_geometry,
    select_distinct_routes,
    summarize_roads,
    weather_at,
)
from .views import _fetch_routes

HOURLY = {
    "time": [(datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(hours=h)).isoformat()
             for h in range(168)],
    "temperature_2m": [4] * 168,
    "rain": [0] * 168,
    "snowfall": [0] * 168,
    "wind_speed_10m": [50 if h == 12 else 20 for h in range(168)],
}


def weather_response(hourly=None, count=1):
    payload = {"hourly": hourly or HOURLY, "elevation": 180}
    return [payload for _ in range(count)]


def route_response(routes):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"routes": routes}

    return Response()


def sample_route(distance_meters, duration=3600, offset_lat=0.0):
    return {
        "distance": distance_meters,
        "duration": duration,
        "geometry": {"coordinates": [[0, 0], [1, offset_lat]]},
        "legs": [{"steps": [{"name": "I-90"}, {"name": "I-94"}]}],
    }


class RoutingUnitTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @patch("routing.views.requests.get")
    def test_unroutable_candidate_is_skipped_instead_of_failing(self, get_route):
        unroutable = requests.Response()
        unroutable.status_code = 400
        unroutable.url = "https://router.project-osrm.org/route/v1/driving/0,0;1,1"
        get_route.side_effect = [unroutable, route_response([sample_route(160934)])]
        routes = _fetch_routes([[(0, 0), (1, 1)], [(0, 0), (0.5, 0.5), (1, 1)]])
        self.assertEqual(len(routes), 1)
        self.assertEqual(get_route.call_count, 2)

    @patch("routing.views.requests.get")
    def test_every_candidate_unroutable_reports_no_routes(self, get_route):
        unroutable = requests.Response()
        unroutable.status_code = 400
        unroutable.url = "https://router.project-osrm.org/route/v1/driving/0,0;1,1"
        get_route.side_effect = [unroutable, unroutable, unroutable]
        with self.assertRaises(ValueError):
            _fetch_routes([
                [(0, 0), (1, 1)],
                [(0, 0), (0.5, 0.5), (1, 1)],
                [(0, 0), (0.6, 0.6), (1, 1)],
            ])
        self.assertEqual(get_route.call_count, 3)

    def tearDown(self):
        cache.clear()

    def test_interpolation_partitions_route_distance_without_overshooting(self):
        coordinates = [[0, 0], [1, 0]]
        total_meters = haversine_miles([0, 0], [0, 1]) * 1609.344
        checkpoints = interpolate_geometry(coordinates, total_meters, 25)
        segment_miles = [
            checkpoints[index + 1]["distance"] - point["distance"]
            for index, point in enumerate(checkpoints[:-1])
        ]
        segment_miles.append(total_meters / 1609.344 - checkpoints[-1]["distance"])
        self.assertEqual(checkpoints[0]["distance"], 0)
        self.assertEqual(checkpoints[-1]["progress"], 1)
        self.assertAlmostEqual(sum(segment_miles), total_meters / 1609.344)

    def test_risk_rules_and_unknown_weather(self):
        # Same threshold examples as frontend/src/lib/risk.test.js.
        for wind, expected in [
            (24.9, "Low"), (25, "Moderate"), (34.9, "Moderate"), (35, "High"),
            (44.9, "High"), (45, "Severe"), (54.9, "Severe"), (55, "No Travel"),
        ]:
            self.assertEqual(classify_condition(wind, 0, 0, 20000), expected, f"wind {wind}")
        for rain, expected in [
            (0.09, "Low"), (0.1, "Moderate"), (0.249, "Moderate"), (0.25, "High"),
            (0.499, "High"), (0.5, "Severe"), (1.0, "Severe"), (1.01, "No Travel"),
        ]:
            self.assertEqual(classify_condition(0, rain, 0, 20000), expected, f"rain {rain}")
        for snow, expected in [
            (0.49, "Low"), (0.5, "Moderate"), (0.99, "Moderate"), (1.0, "High"),
            (1.99, "High"), (2.0, "Severe"), (3.0, "Severe"), (3.01, "No Travel"),
        ]:
            self.assertEqual(classify_condition(0, 0, snow, 20000), expected, f"snow {snow}")
        self.assertEqual(classify_condition(46, 0, 0, 30000), "Severe")
        self.assertEqual(classify_condition(46, 0, 0, 30001), "No Travel")
        self.assertEqual(classify_condition(36, 0, 0, 40000), "High")
        self.assertEqual(classify_condition(36, 0, 0, 40001), "Severe")
        self.assertEqual(classify_condition(None, 0, 0, 35000), "Unknown")
        self.assertEqual(classify_condition(10, None, 0, 35000), "Unknown")
        self.assertEqual(classify_condition(10, 0, None, 35000), "Unknown")

    def test_road_summary_skips_empty_and_consecutive_duplicate_names(self):
        summary = summarize_roads({
            "legs": [{
                "steps": [
                    {"name": "I-90"}, {"name": "I-90"}, {"name": ""},
                    {"name": "I-94"}, {"name": "US-12"}, {"name": "M-14"}, {"name": "I-96"},
                ]
            }]
        })
        self.assertEqual(summary, "I-90 → I-94 → US-12 → M-14 → …")

    @patch("routing.services.fetch_weather_forecast")
    @patch("routing.views.requests.get")
    @patch("routing.views.geocode")
    def test_plan_route_batches_checkpoint_weather_and_returns_48h_risk(
        self, geocode, get_route, get_weather
    ):
        geocode.side_effect = [
            [0, 0, "Origin"],
            [0, 1, "Destination"],
            [0.5, 0.5, "Via 1"],
            [0.5, 0.5, "Via 2"],
        ]
        distance_meters = haversine_miles([0, 0], [0, 1]) * 1609.344
        get_route.return_value = route_response([
            sample_route(distance_meters, 3600),
            sample_route(distance_meters + 1000, 3700, offset_lat=0.5),
        ])
        get_weather.side_effect = lambda params, **kwargs: weather_response(
            count=len(params["latitude"].split(","))
        )

        client = Client()
        response = client.post(
            "/api/plan-route/",
            data={
                "origin": "Origin",
                "destination": "Destination",
                "departure": "2026-01-01T10:00:00-05:00",
                "loadWeight": 35000,
                "intervalMiles": 10,
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["routes"]), 2)
        self.assertIn("routeCountNote", payload)
        self.assertEqual(payload["forecastHours"], 48)
        checkpoint = payload["routes"][0]["checkpoints"][0]
        self.assertEqual(len(checkpoint["hourlyRisk"]), 49)
        self.assertEqual(checkpoint["arrival"], "2026-01-01T10:00:00-05:00")
        # ~70 checkpoints per route, but only a couple of batched weather calls.
        self.assertLessEqual(get_weather.call_count, 3)

    @patch("routing.services.fetch_weather_forecast")
    def test_weather_is_cached_and_forecast_is_matched_in_utc(self, get_weather):
        get_weather.return_value = weather_response()
        local_time = datetime(2026, 1, 1, 13, tzinfo=timezone(timedelta(hours=3)))
        first = weather_at(41.8, -87.6, local_time)
        second = weather_at(41.8, -87.6, local_time)
        self.assertEqual(first["wind"], 20)
        self.assertEqual(second, first)
        get_weather.assert_called_once()

    @patch("routing.services.fetch_weather_forecast")
    def test_weather_rejects_trip_times_after_the_available_forecast(self, get_weather):
        short_hourly = {
            "time": ["2026-01-01T10:00", "2026-01-01T11:00"],
            "temperature_2m": [4, 5],
            "rain": [0, 0],
            "snowfall": [0, 0],
            "wind_speed_10m": [20, 20],
        }
        get_weather.return_value = weather_response(short_hourly)
        with self.assertRaises(ForecastOutOfRange):
            weather_at(41.8, -87.6, datetime(2026, 1, 1, 12, tzinfo=timezone.utc))

    @patch("routing.services.fetch_weather_forecast")
    def test_hourly_risk_marks_out_of_forecast_hours_as_unknown(self, get_weather):
        from routing.services import get_forecasts, risk_code

        short_hourly = {
            "time": ["2026-01-01T10:00", "2026-01-01T11:00"],
            "temperature_2m": [4, 5],
            "rain": [0, 0],
            "snowfall": [0, 0],
            "wind_speed_10m": [20, 20],
        }
        get_weather.return_value = weather_response(short_hourly)
        hourly = get_forecasts([(41.8, -87.6)])[(41.8, -87.6)]
        codes = hourly_risk_codes(hourly, datetime(2026, 1, 1, 11, tzinfo=timezone.utc), 35000)
        self.assertEqual(len(codes), 49)
        self.assertEqual(codes[0], risk_code("Low"))
        self.assertEqual(codes[1], risk_code("Unknown"))

    @override_settings(ROUTING_API_URL="https://routing.example/route/v1/driving/")
    @patch("routing.services.fetch_weather_forecast")
    @patch("routing.views.requests.get")
    @patch("routing.views.geocode")
    def test_route_uses_configured_routing_endpoint(self, geocode, get_route, get_weather):
        geocode.side_effect = [[0, 0, "Origin"], [0, 1, "Destination"]]
        distance_meters = haversine_miles([0, 0], [0, 1]) * 1609.344
        get_route.return_value = route_response([sample_route(distance_meters)])
        get_weather.side_effect = lambda params, **kwargs: weather_response(
            count=len(params["latitude"].split(","))
        )
        response = Client().post(
            "/api/plan-route/",
            data={
                "origin": "Origin",
                "destination": "Destination",
                "departure": "2026-01-01T10:00:00Z",
                "loadWeight": 35000,
                "intervalMiles": 50,
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            get_route.call_args.args[0].startswith("https://routing.example/route/v1/driving/")
        )

    @patch("routing.services.time.sleep")
    @patch("routing.services.requests.get")
    def test_weather_retries_a_transient_connection_timeout(self, get, sleep):
        from routing.services import get_forecasts

        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return weather_response()[0]

        get.side_effect = [requests.ConnectTimeout("temporary timeout"), Response()]
        result = get_forecasts([(41.8, -87.6)])
        self.assertEqual(result[(41.8, -87.6)]["wind_speed_10m"][0], 20)
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(0.25)

    @patch("routing.services.time.sleep")
    @patch("routing.services.requests.get")
    def test_weather_rate_limit_waits_once_then_reports_the_window(self, get, sleep):
        from routing.services import get_forecasts

        class Limited:
            headers = {
                "X-RateLimit-Reset": str(int(datetime.now(timezone.utc).timestamp()) + 30)
            }
            status_code = 429

            def raise_for_status(self):
                raise requests.HTTPError("429", response=self)

        get.side_effect = [Limited(), Limited()]
        with self.assertRaises(WeatherProviderUnavailable) as caught:
            get_forecasts([(41.8, -87.6)])
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once()
        self.assertIn("rate limit", str(caught.exception))
        self.assertIn("seconds", str(caught.exception))

    def test_weather_cache_falls_back_to_memory_when_the_directory_is_unusable(self):
        from config import settings as settings_module

        with patch.dict("os.environ", {"WEATHER_CACHE_DIR": "/dev/null/weather-cache"}):
            self.assertIsNone(settings_module._weather_cache_location())

    def test_forecast_cache_survives_more_than_the_backend_default_entries(self):
        # The backends cull at 300 entries unless MAX_ENTRIES is set in OPTIONS;
        # a shared forecast cache that culls mid-trip re-fetches the whole trip.
        for index in range(400):
            cache.set(f"probe:{index}", {"value": index}, 60)
        kept = sum(1 for index in range(400) if cache.get(f"probe:{index}") is not None)
        self.assertEqual(kept, 400)

    @patch("routing.services.time.sleep")
    @patch("routing.services.requests.get")
    def test_only_the_first_batch_waits_for_a_rate_limit_window(self, get, sleep):
        from routing.services import get_forecasts

        class Limited:
            headers = {"X-RateLimit-Reset": str(int(datetime.now(timezone.utc).timestamp()) + 5)}
            status_code = 429

            def raise_for_status(self):
                raise requests.HTTPError("429", response=self)

        class Ok:
            def raise_for_status(self):
                pass

            def json(self):
                return weather_response(count=300)

        # 301 distinct coordinates span two batches; the second must not sleep.
        coords = [(30 + index * 0.1, -90) for index in range(301)]
        get.side_effect = [Limited(), Ok(), Limited()]
        with self.assertRaises(WeatherProviderUnavailable):
            get_forecasts(coords)
        self.assertEqual(get.call_count, 3)
        sleep.assert_called_once()

    def test_heatmap_rejects_coordinates_outside_the_valid_range(self):
        for point in (
            {"lat": 95, "lon": 0},
            {"lat": 0, "lon": 200},
            {"lat": 1e300, "lon": 1e300},
            {"lat": "north", "lon": 0},
            {"lat": float("nan"), "lon": 0},
        ):
            response = Client().post(
                "/api/heatmap/",
                data={
                    "forecastHour": 0,
                    "loadWeight": 35000,
                    "routes": [{"id": 1, "checkpoints": [
                        {**point, "arrival": "2026-01-01T10:00:00+00:00"},
                    ]}],
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400, point)

    def test_heatmap_caps_distinct_locations_per_request(self):
        def checkpoints(lon):
            return [
                {"lat": 30 + index * 0.1, "lon": lon, "arrival": "2026-01-01T10:00:00+00:00"}
                for index in range(400)
            ]

        response = Client().post(
            "/api/heatmap/",
            data={
                "forecastHour": 0,
                "loadWeight": 35000,
                "routes": [
                    {"id": 1, "checkpoints": checkpoints(-90)},
                    {"id": 2, "checkpoints": checkpoints(-80)},
                ],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("600", response.json()["error"])

    def test_corridor_rejects_coordinates_outside_the_valid_range(self):
        for geometry in ([[0, 95], [1, 96]], [[200, 0], [201, 1]], [[0, 1e300], [0, 1e300]]):
            response = Client().post(
                "/api/corridor/",
                data={
                    "loadWeight": 35000,
                    "departure": "2026-01-01T10:00:00Z",
                    "geometry": geometry,
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400, geometry)

    def test_corridor_rejects_a_bounding_box_that_spans_the_globe(self):
        response = Client().post(
            "/api/corridor/",
            data={
                "loadWeight": 35000,
                "departure": "2026-01-01T10:00:00Z",
                "geometry": [[-180, -85], [180, 85]],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("too large", response.json()["error"])

    @patch("routing.services.fetch_weather_forecast")
    @patch("routing.views.requests.get")
    @patch("routing.views.geocode")
    def test_plan_route_reports_weather_provider_outage_as_service_unavailable(
        self, geocode, get_route, get_weather
    ):
        geocode.side_effect = [[0, 0, "Origin"], [0, 1, "Destination"]]
        distance_meters = haversine_miles([0, 0], [0, 1]) * 1609.344
        get_route.return_value = route_response([sample_route(distance_meters)])
        get_weather.side_effect = WeatherProviderUnavailable(WEATHER_UNAVAILABLE_MESSAGE)
        response = Client().post(
            "/api/plan-route/",
            data={
                "origin": "Origin",
                "destination": "Destination",
                "departure": "2026-01-01T10:00:00Z",
                "loadWeight": 35000,
                "intervalMiles": 50,
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], WEATHER_UNAVAILABLE_MESSAGE)

    def test_input_validation_messages(self):
        response = Client().post(
            "/api/plan-route/",
            data=json.dumps({"destination": "Detroit, MI"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Origin is required.")
        response = Client().post(
            "/api/plan-route/",
            data=json.dumps({
                "origin": "Chicago, IL",
                "destination": "Detroit, MI",
                "departure": "2026-01-01T10:00:00Z",
                "loadWeight": 35000,
                "intervalMiles": 7,
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("10, 25 or 50", response.json()["error"])

    @patch("routing.services.fetch_weather_forecast")
    def test_heatmap_shifts_checkpoint_time_and_classifies_load(self, get_weather):
        get_weather.return_value = weather_response()
        response = Client().post(
            "/api/heatmap/",
            data={
                "forecastHour": 2,
                "loadWeight": 35000,
                "routes": [{
                    "id": 1,
                    "checkpoints": [{
                        "lat": 41.8,
                        "lon": -87.6,
                        "arrival": "2026-01-01T10:00:00+00:00",
                        "distance": 0,
                        "progress": 0,
                    }],
                }],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        point = response.json()["routes"][0]["checkpoints"][0]
        self.assertEqual(point["arrival"], "2026-01-01T12:00:00+00:00")
        self.assertEqual(point["wind"], 50)
        self.assertEqual(point["risk"], "No Travel")

    @patch("routing.services.fetch_weather_forecast")
    def test_corridor_returns_all_49_hours_without_truncating_cells(self, get_weather):
        def fake_fetch(params, **kwargs):
            lats = [float(v) for v in params["latitude"].split(",")]
            hourly = {
                "time": [(datetime(2026, 1, 1, 0, tzinfo=timezone.utc) + timedelta(hours=h)).isoformat()
                         for h in range(168)],
                "temperature_2m": [4] * 168,
                "rain": [0] * 168,
                "snowfall": [0] * 168,
                "wind_speed_10m": [20] * 168,
            }
            return [{"hourly": hourly, "elevation": 180} for _ in lats]

        get_weather.side_effect = fake_fetch
        # A long east-west corridor (~560 grid cells at 0.25 deg).
        geometry = [[-120.0 + i * 0.2, 35.0 + 0.05 * i] for i in range(100)]
        response = Client().post(
            "/api/corridor/",
            data={
                "forecastHour": 0,
                "loadWeight": 35000,
                "departure": "2026-01-01T10:00:00Z",
                "geometry": geometry,
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["hours"], 48)
        self.assertTrue(payload["cells"])
        self.assertLessEqual(len(payload["cells"]), 500)
        self.assertTrue(all(len(cell["risks"]) == 49 for cell in payload["cells"]))
        # The northern part of the corridor must still be present.
        self.assertGreater(max(cell["lat"] for cell in payload["cells"]), 39.0)

    def test_geometry_overlap_and_route_diversity(self):
        a = {"geometry": {"coordinates": [[0, 0], [1, 0]]}, "duration": 3600}
        near_duplicate = {"geometry": {"coordinates": [[0, 0.01], [1, 0.01]]}, "duration": 3700}
        different = {"geometry": {"coordinates": [[0, 2], [1, 2]]}, "duration": 4200}
        much_slower = {"geometry": {"coordinates": [[0, 3], [1, 3]]}, "duration": 9000}
        self.assertGreater(geometry_overlap(a["geometry"]["coordinates"], near_duplicate["geometry"]["coordinates"]), 0.7)
        chosen = select_distinct_routes([a, near_duplicate, different, much_slower])
        self.assertEqual(len(chosen), 2)
        self.assertEqual(chosen[1]["duration"], 4200)
