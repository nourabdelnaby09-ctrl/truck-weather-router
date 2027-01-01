"""API views for route planning and weather-risk forecast grids."""

import json
from datetime import timedelta

import requests
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import services
from .services import (
    FORECAST_HOURS,
    MAX_CORRIDOR_POINTS,
    MAX_CORRIDOR_SPAN,
    MAX_LOCATIONS_PER_REQUEST,
    RISK_LEVELS,
    ForecastOutOfRange,
    WEATHER_UNAVAILABLE_MESSAGE,
    WeatherProviderUnavailable,
    checkpoint_weather,
    corridor_cells_for,
    corridor_grids_from_cells,
    corridor_risk_grid,
    geocode,
    get_forecasts,
    interpolate_geometry,
    parse_datetime,
    round_coord,
    select_distinct_routes,
    simplify_geometry,
    summarize_roads,
    validate_coordinate,
)

# Re-exported for existing callers/tests.
haversine_miles = services.haversine_miles
classify_condition = services.classify_condition
weather_at = services.weather_at
corridor_cells = services.corridor_cells
weather_cache_key = services.weather_cache_key
hourly_index = services.hourly_index
weather_from_hourly = services.weather_from_hourly


def _fetch_routes(route_requests):
    """Collect distinct routes from OSRM, stopping once three good ones exist."""
    candidates = []
    chosen = []
    for route_coordinates in route_requests:
        route_url = settings.ROUTING_API_URL + "/" + ";".join(
            f"{lon},{lat}" for lon, lat in route_coordinates
        )
        response = requests.get(
            route_url,
            params={"alternatives": "true", "steps": "true", "geometries": "geojson", "overview": "full"},
            headers={"User-Agent": "TruckWeatherRouter/1.0"},
            timeout=20,
        )
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            # OSRM answers 400 when it cannot connect the points (an island, or a
            # detour waypoint that fell in water): keep the candidates that worked
            # instead of failing the whole comparison. Provider outages still raise.
            status = exc.response.status_code if exc.response is not None else None
            if status != 400:
                raise
            continue
        candidates.extend(response.json().get("routes", []))
        chosen = select_distinct_routes(candidates)
        if len(chosen) == 3:
            break
    if not chosen:
        raise ValueError("No drivable route found between these places.")
    return chosen


def _detour_points(origin, destination):
    """Two perpendicular waypoints whose offset grows with trip length."""
    distance_miles = services.haversine_miles(origin[:2], destination[:2])
    offset = min(1.5, max(0.2, distance_miles * 0.04))
    midpoint_lat = (origin[0] + destination[0]) / 2
    midpoint_lon = (origin[1] + destination[1]) / 2
    dlat = destination[0] - origin[0]
    dlon = destination[1] - origin[1]
    norm = (dlat * dlat + dlon * dlon) ** 0.5 or 1
    # Perpendicular unit vector in (lat, lon) space.
    plat, plon = -dlon / norm, dlat / norm
    return [
        [(origin[1], origin[0]), (midpoint_lon + plat * offset, midpoint_lat + plon * offset), (destination[1], destination[0])],
        [(origin[1], origin[0]), (midpoint_lon - plat * offset, midpoint_lat - plon * offset), (destination[1], destination[0])],
    ]


@csrf_exempt
@require_POST
def plan_route(request):
    try:
        body = json.loads(request.body or "{}")
        for field in ("origin", "destination", "departure", "loadWeight"):
            if body.get(field) in (None, ""):
                raise ValueError(f"{field.replace('Weight', ' weight').capitalize()} is required.")
        interval = body.get("intervalMiles", 25)
        if interval not in (10, 25, 50):
            raise ValueError("Checkpoint interval must be 10, 25 or 50 miles.")

        origin = geocode(str(body["origin"]))
        destination = geocode(str(body["destination"]))
        if abs(origin[0] - destination[0]) < 0.01 and abs(origin[1] - destination[1]) < 0.01:
            raise ValueError("Origin and destination are the same place.")
        load_lbs = float(body["loadWeight"])
        departure = parse_datetime(body["departure"])

        direct = [(origin[1], origin[0]), (destination[1], destination[0])]
        routes = _fetch_routes([direct, *_detour_points(origin, destination)])

        # Build arrivals for all routes, then fetch weather in a single batch
        # (shared coordinates are requested once) with 0-48h risk for each point.
        arrivals_by_route = []
        for route in routes:
            duration_seconds = route["duration"]
            points = interpolate_geometry(route["geometry"]["coordinates"], route["distance"], interval)
            arrivals_by_route.append([
                {
                    **point,
                    "arrival": (departure + timedelta(seconds=duration_seconds * point["progress"])).isoformat(),
                }
                for point in points
            ])
        # Corridor cells join the same batched fetch, so every route's 0-48h corridor
        # grid travels with the comparison and the slider needs no second request.
        cells_by_route = corridor_cells_for([route["geometry"]["coordinates"] for route in routes])
        get_forecasts(
            [(float(point["lat"]), float(point["lon"])) for arrivals in arrivals_by_route for point in arrivals]
            + [cell for cells in cells_by_route for cell in cells]
        )
        flat_checkpoints = checkpoint_weather(
            [point for arrivals in arrivals_by_route for point in arrivals],
            load_lbs,
            include_hourly_risk=True,
        )
        corridor_grids = corridor_grids_from_cells(cells_by_route, departure, load_lbs)

        results = []
        offset = 0
        for route_index, route in enumerate(routes, start=1):
            duration_seconds = route["duration"]
            distance_miles = route["distance"] / 1609.344
            coordinates = route["geometry"]["coordinates"]
            checkpoints = flat_checkpoints[offset:offset + len(arrivals_by_route[route_index - 1])]
            offset += len(checkpoints)
            severe_miles = 0
            high_miles = 0
            no_travel_miles = 0
            weighted_risk = 0
            measured_miles = 0

            for checkpoint_index, point in enumerate(checkpoints):
                risk = point["risk"]
                next_distance = (
                    checkpoints[checkpoint_index + 1]["distance"]
                    if checkpoint_index + 1 < len(checkpoints)
                    else distance_miles
                )
                segment_miles = max(0, next_distance - point["distance"])
                # Spec: Severe and No Travel miles both count as Severe miles.
                if risk in ("Severe", "No Travel"):
                    severe_miles += segment_miles
                if risk == "No Travel":
                    no_travel_miles += segment_miles
                if risk == "High":
                    high_miles += segment_miles
                weighted_risk += services.RISK_ORDER[risk] * segment_miles
                measured_miles += segment_miles

            average_risk = weighted_risk / measured_miles if measured_miles else 1
            results.append({
                "id": route_index,
                "name": f"Route {route_index}",
                "roadSummary": summarize_roads(route),
                "distanceMiles": round(distance_miles, 1),
                "durationSeconds": round(duration_seconds),
                "eta": (departure + timedelta(seconds=duration_seconds)).isoformat(),
                "geometry": coordinates,
                "checkpoints": checkpoints,
                "severeMiles": round(severe_miles, 1),
                "highMiles": round(high_miles, 1),
                "noTravelMiles": round(no_travel_miles, 1),
                "averageRisk": round(average_risk, 2),
                "corridor": {"hours": FORECAST_HOURS, "cells": corridor_grids[route_index - 1]},
            })

        results.sort(key=lambda r: (
            r["severeMiles"],
            r["highMiles"],
            r["averageRisk"],
            r["durationSeconds"],
        ))
        for index, route in enumerate(results, start=1):
            route["recommended"] = index == 1

        response = {
            "origin": {"lat": origin[0], "lon": origin[1], "name": origin[2]},
            "destination": {"lat": destination[0], "lon": destination[1], "name": destination[2]},
            "riskLevels": RISK_LEVELS,
            "forecastHours": FORECAST_HOURS,
            "routes": results,
        }
        if len(results) < 3:
            response["routeCountNote"] = (
                f"Only {len(results)} sufficiently different, reasonable "
                f"route{'' if len(results) == 1 else 's'} "
                f"{'exists' if len(results) == 1 else 'exist'} for this trip."
            )
        return JsonResponse(response)
    except ForecastOutOfRange as exc:
        return JsonResponse({"error": str(exc)}, status=422)
    except WeatherProviderUnavailable as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    except (KeyError, TypeError, ValueError, requests.RequestException) as exc:
        status = 503 if isinstance(exc, requests.RequestException) else 400
        return JsonResponse({"error": str(exc)}, status=status)


@csrf_exempt
@require_POST
def heatmap(request):
    """Recompute checkpoint risk at a forecast hour (batched weather)."""
    try:
        body = json.loads(request.body or "{}")
        forecast_hour = int(body.get("forecastHour", 0))
        if not 0 <= forecast_hour <= FORECAST_HOURS:
            raise ValueError(f"forecastHour must be between 0 and {FORECAST_HOURS}.")
        load_lbs = float(body["loadWeight"])
        routes = body["routes"]
        if not isinstance(routes, list) or len(routes) > 3:
            raise ValueError("routes must be a list of at most three routes.")

        # Validate and cap client-supplied coordinates before any weather call: one
        # anonymous request must not be able to spend the whole 600-per-minute
        # window or to fill the shared forecast cache.
        seen = set()
        for route in routes:
            points = route["checkpoints"]
            if not isinstance(points, list) or len(points) > 500:
                raise ValueError("Each route must contain a list of at most 500 checkpoints.")
            for point in points:
                if not isinstance(point, dict):
                    raise ValueError("Each checkpoint must be an object with lat and lon.")
                lat, lon = validate_coordinate(point.get("lat"), point.get("lon"), "Checkpoint")
                seen.add(round_coord(lat, lon))
        if len(seen) > MAX_LOCATIONS_PER_REQUEST:
            raise ValueError(
                f"A request may cover at most {MAX_LOCATIONS_PER_REQUEST} distinct locations."
            )

        forecast_routes = []
        for route in routes:
            points = route["checkpoints"]
            forecast_routes.append({
                "id": route["id"],
                "checkpoints": checkpoint_weather(points, load_lbs, forecast_hour),
            })
        return JsonResponse({"forecastHour": forecast_hour, "routes": forecast_routes})
    except ForecastOutOfRange as exc:
        return JsonResponse({"error": str(exc)}, status=422)
    except WeatherProviderUnavailable as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    except (KeyError, TypeError, ValueError, requests.RequestException) as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@csrf_exempt
@require_POST
def corridor(request):
    """All 49 hourly risk grids within 25 mi of a route, from one weather fetch per cell."""
    try:
        body = json.loads(request.body or "{}")
        load_lbs = float(body["loadWeight"])
        geometry = body["geometry"]
        if not isinstance(geometry, list) or len(geometry) < 2:
            raise ValueError("geometry must be a GeoJSON coordinate array.")
        if len(geometry) > MAX_CORRIDOR_POINTS:
            raise ValueError(f"geometry must contain at most {MAX_CORRIDOR_POINTS} points.")
        # The grid is enumerated over the geometry's bounding box, so an unchecked
        # box is unbounded work: validate every point and cap the span.
        lats = []
        lons = []
        for point in geometry:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                raise ValueError("Each geometry point must be a [longitude, latitude] pair.")
            lat, lon = validate_coordinate(point[1], point[0], "Geometry point")
            lats.append(lat)
            lons.append(lon)
        if (max(lats) - min(lats) > MAX_CORRIDOR_SPAN[0]
                or max(lons) - min(lons) > MAX_CORRIDOR_SPAN[1]):
            raise ValueError("geometry covers too large an area for one corridor request.")
        departure = parse_datetime(body["departure"])
        # The browser sends a simplified line; simplify again defensively.
        cells = corridor_risk_grid(
            simplify_geometry(geometry),
            departure,
            load_lbs,
        )
        return JsonResponse({
            "hours": FORECAST_HOURS,
            "riskLevels": RISK_LEVELS,
            "cells": cells,
        })
    except ForecastOutOfRange as exc:
        return JsonResponse({"error": str(exc)}, status=422)
    except WeatherProviderUnavailable as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    except (KeyError, TypeError, ValueError, requests.RequestException) as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@csrf_exempt
@require_POST
def geocode_place(request):
    """Resolve a place name to coordinates, for the state/city picker."""
    try:
        body = json.loads(request.body or "{}")
        query = str(body.get("query", "")).strip()
        if not query:
            raise ValueError("query is required.")
        lat, lon, name = geocode(query)
        return JsonResponse({"lat": lat, "lon": lon, "name": name})
    except (KeyError, TypeError, ValueError, requests.RequestException) as exc:
        status = 503 if isinstance(exc, requests.RequestException) else 400
        return JsonResponse({"error": str(exc)}, status=status)
