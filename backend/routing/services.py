"""Weather, risk, geometry and route-diversity helpers for Truck Weather Router.

Weather is fetched in batches (one Open-Meteo request for up to 300 distinct
coordinates) and cached as full 7-day hourly forecasts, so checkpoint risk for
all 48 slider hours is derived locally without per-checkpoint HTTP calls.
"""

import math
import time
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import requests
from django.core.cache import cache

RISK_LEVELS = ["Low", "Moderate", "Unknown", "High", "Severe", "No Travel"]
RISK_CODES = {level: index for index, level in enumerate(RISK_LEVELS)}
RISK_ORDER = {level: index + 1 for index, level in enumerate(RISK_LEVELS)}
UNKNOWN_RISK_CODE = RISK_CODES["Unknown"]

WEATHER_UNAVAILABLE_MESSAGE = (
    "Weather forecasts are temporarily unavailable. Check your connection and try again; "
    "no route risk estimate was generated."
)
FORECAST_HOURS = 48
WEATHER_BATCH_SIZE = 300
CACHE_TTL = 60 * 60
# Client-supplied coordinates are validated and capped before any weather call:
# the provider allows 600 locations per minute, so one request must not be able
# to spend a whole window or to enumerate an unbounded corridor grid.
MAX_LOCATIONS_PER_REQUEST = 600
MAX_CORRIDOR_POINTS = 5000
MAX_CORRIDOR_SPAN = (60.0, 150.0)


class WeatherProviderUnavailable(Exception):
    pass


class ForecastOutOfRange(ValueError):
    pass


def haversine_miles(a, b):
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 3958.7613 * 2 * math.asin(math.sqrt(h))


def geocode(value):
    response = requests.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": value, "format": "json", "limit": 1, "countrycodes": "us"},
        headers={"User-Agent": "TruckWeatherRouter/1.0"},
        timeout=12,
    )
    response.raise_for_status()
    data = response.json()
    if not data:
        raise ValueError(f"No location found for: {value}")
    return [float(data[0]["lat"]), float(data[0]["lon"]), data[0]["display_name"]]


def classify_condition(wind, rain, snow, load_lbs):
    """Risk level from the assessment's thresholds; unknown weather is never 'Low'."""
    if wind is None or rain is None or snow is None:
        return "Unknown"
    levels = []
    if wind >= 55:
        levels.append("No Travel")
    elif wind >= 45:
        levels.append("No Travel" if load_lbs > 30000 else "Severe")
    elif wind >= 35:
        levels.append("Severe" if load_lbs > 40000 else "High")
    elif wind >= 25:
        levels.append("Moderate")
    else:
        levels.append("Low")
    if rain > 1:
        levels.append("No Travel")
    elif rain >= 0.50:
        levels.append("Severe")
    elif rain >= 0.25:
        levels.append("High")
    elif rain >= 0.10:
        levels.append("Moderate")
    else:
        levels.append("Low")
    if snow > 3:
        levels.append("No Travel")
    elif snow >= 2:
        levels.append("Severe")
    elif snow >= 1:
        levels.append("High")
    elif snow >= 0.5:
        levels.append("Moderate")
    else:
        levels.append("Low")
    return max(levels, key=lambda level: RISK_ORDER[level])


def risk_code(level):
    return RISK_CODES.get(level, UNKNOWN_RISK_CODE)


def _rate_limit_delay(response, attempt):
    """Seconds to wait before retrying a rate-limited Open-Meteo request.

    The free tier allows 600 locations per minute and reports the end of the
    current window in `X-RateLimit-Reset` (epoch seconds), so waiting for that
    window beats guessing a backoff.
    """
    headers = getattr(response, "headers", None) or {}
    reset = headers.get("X-RateLimit-Reset")
    if reset:
        try:
            return min(65.0, max(1.0, float(reset) - time.time() + 1.0))
        except (TypeError, ValueError):
            pass
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return min(65.0, max(1.0, float(retry_after)))
        except (TypeError, ValueError):
            pass
    return (2.0, 15.0)[min(attempt, 1)]


def fetch_weather_forecast(params, allow_wait=True):
    """One Open-Meteo call, retried once on a rate limit and on transient errors.

    A rate limit waits for the provider's own reset window at most once: a second
    429 answers with the remaining wait instead of holding the request open for
    minutes, which the browser would only experience as a hang. `allow_wait=False`
    keeps a later batch in the same request from sleeping a second window.
    """
    for attempt in range(3):
        try:
            response = requests.get(
                "https://api.open-meteo.com/v1/forecast",
                params=params,
                timeout=(5, 20),
            )
            response.raise_for_status()
            return response.json()
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt == 2:
                raise WeatherProviderUnavailable(WEATHER_UNAVAILABLE_MESSAGE) from exc
            time.sleep(0.25)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status == 429:
                delay = _rate_limit_delay(exc.response, attempt)
                if attempt >= 1 or not allow_wait:
                    raise WeatherProviderUnavailable(
                        "Weather service rate limit reached. Please try again in about "
                        f"{int(delay)} seconds."
                    ) from exc
                time.sleep(delay)
                continue
            if status >= 500 and attempt == 0:
                time.sleep(0.25)
                continue
            raise WeatherProviderUnavailable(WEATHER_UNAVAILABLE_MESSAGE) from exc


def round_coord(lat, lon):
    """~7-mile weather grid: one forecast serves nearby checkpoints and cells."""
    return (round(float(lat), 1), round(float(lon), 1))


def validate_coordinate(lat, lon, label="Coordinate"):
    """Finite, in-range coordinate pair; anything else is bad input."""
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a latitude and longitude pair.") from exc
    if not (math.isfinite(lat) and math.isfinite(lon)) or abs(lat) > 90 or abs(lon) > 180:
        raise ValueError(f"{label} is outside the valid latitude/longitude range.")
    return lat, lon


def forecast_cache_key(lat, lon):
    return "forecast:" + sha256(f"{lat:.1f}:{lon:.1f}".encode()).hexdigest()


def weather_target(at_time):
    return at_time.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def parse_datetime(value):
    if not isinstance(value, str):
        raise ValueError("Datetime values must be ISO 8601 strings.")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def hourly_index(hourly, at_time):
    times = hourly.get("time", [])
    if not times:
        raise ValueError("Weather provider returned no hourly forecast.")
    target_naive = weather_target(at_time).replace(tzinfo=None)
    try:
        first = datetime.fromisoformat(times[0]).replace(tzinfo=None)
        last = datetime.fromisoformat(times[-1]).replace(tzinfo=None)
    except ValueError as exc:
        raise ValueError("Weather provider returned invalid hourly timestamps.") from exc
    if not first <= target_naive <= last:
        raise ForecastOutOfRange(
            "The requested trip time is outside the available 7-day forecast. "
            "Choose an earlier departure or a smaller forecast offset."
        )
    # Open-Meteo hourly timestamps are sorted, hourly and UTC-aligned.
    offset = round((target_naive - first).total_seconds() / 3600)
    return min(max(0, offset), len(times) - 1)


def weather_from_hourly(hourly, index, elevation=None):
    def value(name):
        values = hourly.get(name, [])
        return values[index] if index is not None and index < len(values) else None

    return {
        "temperature": value("temperature_2m"),
        "rain": value("rain"),
        "snow": value("snowfall"),
        "wind": value("wind_speed_10m"),
        "elevation": elevation,
    }


def get_forecasts(coords):
    """Return {rounded (lat, lon): hourly forecast dict}, batching cache misses."""
    unique = list(dict.fromkeys(round_coord(lat, lon) for lat, lon in coords))
    if not unique:
        return {}
    result = {}
    missing = []
    for coord in unique:
        cached = cache.get(forecast_cache_key(*coord))
        if cached is not None:
            result[coord] = cached
        else:
            missing.append(coord)

    for start in range(0, len(missing), WEATHER_BATCH_SIZE):
        batch = missing[start:start + WEATHER_BATCH_SIZE]
        forecast = fetch_weather_forecast({
            "latitude": ",".join(f"{lat:.1f}" for lat, _ in batch),
            "longitude": ",".join(f"{lon:.1f}" for _, lon in batch),
            "hourly": "temperature_2m,rain,snowfall,wind_speed_10m",
            "wind_speed_unit": "mph",
            "precipitation_unit": "inch",
            "timezone": "UTC",
            "forecast_days": 7,
        }, allow_wait=(start == 0))
        forecasts = forecast if isinstance(forecast, list) else [forecast]
        if len(forecasts) != len(batch):
            raise WeatherProviderUnavailable(WEATHER_UNAVAILABLE_MESSAGE)
        for coord, single in zip(batch, forecasts):
            hourly = single.get("hourly", {})
            payload = {**hourly, "elevation": single.get("elevation")}
            result[coord] = payload
            cache.set(forecast_cache_key(*coord), payload, CACHE_TTL)
    return result


def weather_at(lat, lon, at_time):
    """Single-coordinate weather lookup (uses the shared forecast cache)."""
    coord = round_coord(lat, lon)
    hourly = get_forecasts([coord])[coord]
    index = hourly_index(hourly, at_time)
    return weather_from_hourly(hourly, index, hourly.get("elevation"))


def weather_cache_key(lat, lon, at_time):
    return "weather:" + sha256(
        f"{lat:.2f}:{lon:.2f}:{weather_target(at_time).isoformat()}".encode()
    ).hexdigest()


def risk_at(hourly, at_time, load_lbs):
    try:
        index = hourly_index(hourly, at_time)
    except ForecastOutOfRange:
        return "Unknown"
    raw = weather_from_hourly(hourly, index, hourly.get("elevation"))
    return classify_condition(raw["wind"], raw["rain"], raw["snow"], load_lbs)


def hourly_risk_codes(hourly, base_time, load_lbs, hours=FORECAST_HOURS):
    """Risk codes for hours 0..hours, derived from one cached 7-day forecast."""
    return [risk_code(risk_at(hourly, base_time + timedelta(hours=h), load_lbs)) for h in range(hours + 1)]


def checkpoint_weather(points, load_lbs, forecast_hour=0, include_hourly_risk=False):
    """Batch-fetch weather for every checkpoint instead of one call per point."""
    coords = [(float(point["lat"]), float(point["lon"])) for point in points]
    forecasts = get_forecasts(coords)
    base_shift = timedelta(hours=forecast_hour)
    checkpoints = []
    for point, (lat, lon) in zip(points, coords):
        arrival = parse_datetime(point["arrival"]) + base_shift
        hourly = forecasts[round_coord(lat, lon)]
        raw = weather_from_hourly(hourly, hourly_index(hourly, arrival), hourly.get("elevation"))
        checkpoint = {
            **point,
            "arrival": arrival.isoformat(),
            "risk": classify_condition(raw["wind"], raw["rain"], raw["snow"], load_lbs),
            "wind": raw["wind"],
            "rain": raw["rain"],
            "snow": raw["snow"],
            "temperature": raw["temperature"],
            "elevation": raw.get("elevation"),
        }
        if include_hourly_risk:
            checkpoint["hourlyRisk"] = hourly_risk_codes(
                hourly, arrival - base_shift, load_lbs
            )
        checkpoints.append(checkpoint)
    return checkpoints


def interpolate_geometry(coordinates, total_meters, interval_miles):
    if not coordinates:
        return []
    total_distance_miles = total_meters / 1609.344
    segment_lengths = [
        haversine_miles([first[1], first[0]], [second[1], second[0]]) * 1609.344
        for first, second in zip(coordinates, coordinates[1:])
    ]
    geometry_distance = sum(segment_lengths)
    distance_scale = total_meters / geometry_distance if geometry_distance else 0
    sampled = [{
        "lat": coordinates[0][1],
        "lon": coordinates[0][0],
        "distance": 0,
        "progress": 0,
    }]
    distance_meters = 0
    next_sample = interval_miles * 1609.344
    for first, second, geometry_segment in zip(coordinates, coordinates[1:], segment_lengths):
        segment = geometry_segment * distance_scale
        segment_start = distance_meters
        while next_sample < segment_start + segment and next_sample < total_meters:
            fraction = 0 if segment == 0 else min(1, max(0, (next_sample - segment_start) / segment))
            lon = first[0] + (second[0] - first[0]) * fraction
            lat = first[1] + (second[1] - first[1]) * fraction
            progress = next_sample / total_meters if total_meters else 1
            sampled.append({"lat": lat, "lon": lon, "distance": next_sample / 1609.344, "progress": progress})
            next_sample += interval_miles * 1609.344
        distance_meters += segment

    if total_distance_miles > sampled[-1]["distance"]:
        sampled.append({
            "lat": coordinates[-1][1],
            "lon": coordinates[-1][0],
            "distance": total_distance_miles,
            "progress": 1,
        })
    return sampled


def simplify_geometry(geometry, max_points=120):
    """Downsample a long GeoJSON line before sending it to the corridor endpoint."""
    if len(geometry) <= max_points:
        return geometry
    step = (len(geometry) - 1) / (max_points - 1)
    indices = sorted({round(i * step) for i in range(max_points)} | {len(geometry) - 1})
    return [geometry[i] for i in indices]


def summarize_roads(route):
    names = []
    for leg in route.get("legs", []):
        for step in leg.get("steps", []):
            name = (step.get("name") or "").strip()
            if name and (not names or names[-1] != name):
                names.append(name)
    if not names:
        return "Road names unavailable"
    summary = " → ".join(names[:4])
    return f"{summary} → …" if len(names) > 4 else summary


def _cells_for_step(route_points, radius_miles, step_deg):
    stride = max(1, len(route_points) // 80)
    samples = route_points[::stride]
    if samples[-1] != route_points[-1]:
        samples.append(route_points[-1])

    padding = radius_miles / 69.0
    lat_min = min(point[0] for point in route_points) - padding
    lat_max = max(point[0] for point in route_points) + padding
    lon_min = min(point[1] for point in route_points) - padding
    lon_max = max(point[1] for point in route_points) + padding

    cells = []
    lat = math.floor(lat_min / step_deg) * step_deg
    while lat <= lat_max:
        lon = math.floor(lon_min / step_deg) * step_deg
        while lon <= lon_max:
            centre = (round(lat, 3), round(lon, 3))
            lat_pad = radius_miles / 69.0
            lon_pad = radius_miles / (69.0 * max(0.2, math.cos(math.radians(lat))))
            if any(
                abs(centre[0] - point[0]) <= lat_pad
                and abs(centre[1] - point[1]) <= lon_pad
                and haversine_miles(centre, point) <= radius_miles
                for point in samples
            ):
                cells.append(centre)
            lon += step_deg
        lat += step_deg
    return cells


def corridor_cells(geometry, radius_miles=25, limit=80):
    """Adaptive grid within `radius_miles` of a route, never truncating the north."""
    route_points = [(float(point[1]), float(point[0])) for point in geometry]
    if not route_points:
        return []
    # Open-Meteo counts every location as a call (600/min on the free tier), so the
    # grid starts at 0.5 deg (~35 mi) and coarsens on long trips until it fits `limit`
    # instead of cutting cells off. Short trips never reach the coarser steps.
    for step_deg in (0.5, 0.75, 1.0, 1.5):
        cells = _cells_for_step(route_points, radius_miles, step_deg)
        if len(cells) <= limit:
            return cells
    return cells


def corridor_cells_for(geometries, radius_miles=25, limit=80):
    """Corridor cells for several routes, in the same order as the geometries."""
    return [corridor_cells(geometry, radius_miles=radius_miles, limit=limit) for geometry in geometries]


def corridor_grids_from_cells(cells_by_route, departure, load_lbs):
    """All 49 hourly risk grids per route, from one batched weather fetch for every cell."""
    forecasts = get_forecasts([cell for cells in cells_by_route for cell in cells])
    return [
        [
            {
                "lat": cell[0],
                "lon": cell[1],
                "risks": hourly_risk_codes(forecasts[round_coord(*cell)], departure, load_lbs),
            }
            for cell in cells
        ]
        for cells in cells_by_route
    ]


def corridor_risk_grids(geometries, departure, load_lbs, radius_miles=25, limit=80):
    return corridor_grids_from_cells(
        corridor_cells_for(geometries, radius_miles=radius_miles, limit=limit),
        departure,
        load_lbs,
    )


def corridor_risk_grid(geometry, departure, load_lbs, radius_miles=25, limit=80):
    """All 49 hourly risk grids for one corridor."""
    return corridor_risk_grids([geometry], departure, load_lbs, radius_miles, limit)[0]


def geometry_overlap(a, b, samples=80, tolerance_miles=8.0):
    """Fraction of sampled points of route `a` that lie near route `b`."""
    def resample(coords):
        if len(coords) <= samples:
            return [(float(p[1]), float(p[0])) for p in coords]
        step = (len(coords) - 1) / (samples - 1)
        indices = sorted({round(i * step) for i in range(samples)} | {len(coords) - 1})
        return [(float(coords[i][1]), float(coords[i][0])) for i in indices]

    points = resample(a)
    other = resample(b)
    matched = 0
    for point in points:
        if any(haversine_miles(point, candidate) <= tolerance_miles for candidate in other):
            matched += 1
    return matched / len(points) if points else 0


def select_distinct_routes(candidates, max_routes=3, max_overlap=0.70, max_slowdown=1.6):
    """Keep genuinely different routes; reject near-duplicates and much slower detours."""
    chosen = []
    fastest = min((c["duration"] for c in candidates), default=None)
    for candidate in candidates:
        if fastest and candidate["duration"] > fastest * max_slowdown:
            continue
        geometry = candidate["geometry"]["coordinates"]
        if any(geometry_overlap(geometry, c["geometry"]["coordinates"]) > max_overlap for c in chosen):
            continue
        chosen.append(candidate)
        if len(chosen) == max_routes:
            break
    return chosen
