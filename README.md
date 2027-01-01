# Weather-Aware Truck Routing

[![Tests](https://github.com/nourabdelnaby09-ctrl/truck-weather-router/actions/workflows/tests.yml/badge.svg)](https://github.com/nourabdelnaby09-ctrl/truck-weather-router/actions/workflows/tests.yml)

A React + Django decision tool that compares up to three genuinely different driving routes and recommends the safest one — fewest severe miles, then fewest high miles, then lowest average risk, then shortest drive — for a given load and departure time.

## Links

- **Live app:** https://truck-weather-frontend-production.up.railway.app
- **Live API:** https://truck-weather-api-production.up.railway.app (`GET /` → `{"status":"ok"}`)
- **Source:** https://github.com/nourabdelnaby09-ctrl/truck-weather-router
- **Walkthrough (Loom, 8.5 min):** https://www.loom.com/share/05127aea55b7402bbaee7d88b0fcc8b9
- **Alternative deployment guide:** [DEPLOY_CLOUDFLARE.md](DEPLOY_CLOUDFLARE.md)

---

## Architecture

```
Browser (React + Vite)
  │
  ├─ form: origin, destination, departure, load, interval (10/25/50)
  │
  ├─ POST /api/plan-route/  ─────────┐
  └─ POST /api/geocode/    ──────────┤
                                     ▼
                          Django (plain views + routing/services.py)
                                     │
         ┌───────────────────────────┼───────────────────────────┐
         ▼                           ▼                           ▼
    Nominatim                  OSRM directions          Open-Meteo hourly
    (geocoding)                (distinct routes)       (batched, 7-day forecasts)
                                                                   │
                                             risk rules + 0-48h risk grids
                                                                   │
                                       smooth canvas heatmap + checkpoint markers
```

**Backend:** Django, `django-cors-headers`, `requests`, SQLite (Django internals only — no trip data is stored). Gunicorn in production.
**Frontend:** React 19, Vite, Leaflet / react-leaflet, plain CSS. No new UI dependencies.
**External APIs:** all free, no keys in the frontend. Nominatim (geocoding), OSRM demo server (routing), Open-Meteo (weather), RainViewer (radar tiles, on demand).

---

## How each spec rule maps to code

| Spec requirement | Where it lives |
|---|---|
| Four on-screen inputs + 10/25/50 interval selector | `frontend/src/main.jsx` form state and fieldset; default 25 |
| Guided origin/destination picker | state strip (50 states + DC) with a search box in `frontend/src/main.jsx`; search resolves any US place through `POST /api/geocode/` |
| Up to 3 genuinely different route options | `backend/routing/views.py` → `_fetch_routes()` + `select_distinct_routes()` (geometry overlap ≤ 70%, duration ≤ 1.6× fastest); reports `routeCountNote` if fewer exist |
| Checkpoints every 10/25/50 mi, origin + destination always included | `interpolate_geometry()` in `backend/routing/services.py` |
| ETA per checkpoint from router duration | `arrival = departure + duration × progress` in `plan_route()` |
| Hourly weather at checkpoint ETA, batched | `get_forecasts()` fetches many coordinates per Open-Meteo call and caches full 7-day hourly forecasts |
| Wind / rain / snow thresholds | `RISK_THRESHOLDS` in `frontend/src/lib/risk.js` and `classify_condition()` in `backend/routing/services.py`; both tested with the same threshold examples |
| Load rules (escalation only) | `windLevel()` in `risk.js`; wind branch of `classify_condition()` in `services.py` |
| Worst-of-three classification | `worstLevel()` in `risk.js`; `max(..., key=RISK_ORDER)` in `services.py` |
| Ranking: Severe → High → weighted avg risk → time | `rankRoutes()` in `risk.js`; `results.sort(...)` in `views.py` |
| 0–48h slider, instant switching | `plan_route()` returns `hourlyRisk[49]` per checkpoint **and** `corridor.cells[]` with all 49 hourly risk grids for every route, in the same response; the slider switches from local data with no Apply button and no second request |
| Corridor grid within ~25 mi, smooth canvas heatmap | `corridor_cells()` in `services.py` (adaptive step, never truncates northern cells), returned inside `plan_route()`; `CorridorHeatLayer` draws zoom-scaled blended gradients. `/api/corridor/` stays for ad-hoc queries |
| Loading/error states | `loading`, `error`, `radarLoading/Error` (the corridor arrives with the comparison, so it has no loading state) |

Tests: `npm test` (vitest, `src/lib/*.test.js`) and `python backend/manage.py test routing` (Django).

---

## Assumptions

- **Severe miles include No Travel miles.** The spec says both count as Severe; `noTravelMiles` is still returned for context but is not a separate ranking key.
- **Average risk is weighted by segment miles** (risk level number × segment length ÷ total measured miles), not a mean of checkpoints.
- A checkpoint's risk applies to the segment **from that checkpoint to the next one**; the last checkpoint is the destination itself, so the closing segment belongs to the checkpoint before it.
- ETA is derived from the router's **total duration** and linear `progress` along the scaled polyline, then floored to the start of that forecast hour. Travel times are from OSRM's car profile.
- Open-Meteo is called with `timezone=UTC`. The browser converts the `datetime-local` value from local time to UTC before sending it; a naive timestamp sent straight to the API is treated as UTC.
- Geocoding is **US-only** (`countrycodes=us`), which is why the picker offers the 50 states + DC. Origin and destination must be different places.
- **Missing weather is "Unknown"**, never "Low" (ranked above Moderate). It contributes its risk weight to the average but not to Severe or High miles.
- Full 7-day hourly forecasts are cached **1 hour per rounded coordinate** on disk (`FileBasedCache` in `/tmp/weather-forecast-cache`, `MAX_ENTRIES=20000`, moved with `WEATHER_CACHE_DIR`), so all 48 slider hours come from that cache after one batched fetch. The cache is shared by every worker and survives a worker restart; a fresh container starts cold, and `manage.py prewarm` refills the demo trips after a deploy.
- The corridor grid starts at 0.5° and coarsens to 1.5° until a route fits 80 cells, so cells stay within 25 mi of the simplified route without cutting off the north; a very long or winding route can still exceed 80 cells. A comparison fetches every checkpoint plus every cell, so a long trip at 10-mile intervals can need more than one Open-Meteo window (600 locations per minute): the request then waits once for the provider's reset and answers with the remaining wait if it is still limited.
- The optional radar tile layer is off by default and enabled from the "Radar" button in the weather toolbar.

---

## API

### `POST /api/routes/` (alias: `/api/plan-route/`)
Request (`departure` must fall inside the 7-day forecast window, so use a current date when you try it):
```json
{"origin":"Chicago, IL","destination":"Detroit, MI","departure":"2027-01-05T08:00:00Z","loadWeight":35000,"intervalMiles":25}
```
Response: `origin`/`destination`, `riskLevels`, `forecastHours: 48`, optional `routeCountNote`, and `routes[]` with `id`, `name`, `roadSummary`, `distanceMiles`, `durationSeconds`, `eta`, `geometry` (GeoJSON coordinate array), `checkpoints[]` (each with `hourlyRisk[49]` codes), `corridor` (`{hours, cells: [{lat, lon, risks: [49 codes]}]}` for the 0–48h heat map), `severeMiles`, `highMiles`, `noTravelMiles`, `averageRisk`, `recommended`.

Checkpoint coordinates and every corridor cell are fetched in one batched weather pass, so the heat map and the slider are ready when the comparison appears.

### `POST /api/geocode/`
Request `{"query": "Chicago"}`; returns `{lat, lon, name}` from Nominatim (US only), or `400` when nothing matches. Used by the state/city picker.

### `POST /api/heatmap/`
Shifts each checkpoint's arrival by `forecastHour` (0–48) and returns recomputed risk (batched weather).

### `POST /api/corridor/`
Request adds `geometry` and `departure`; returns `{hours: 48, riskLevels, cells: [{lat, lon, risks: [49 codes]}]}` for one route. The frontend no longer calls it — `plan_route()` already returns the same grids — but the endpoint stays for ad-hoc queries.

### `GET /`
Health check (also used to wake a sleeping free-tier container when the page opens).

Error codes: `400` bad input (including no route found, same origin/destination, and coordinates outside the valid range) · `422` trip outside 7-day forecast · `503` weather or routing provider unavailable on `plan-route` and `geocode` (`heatmap` and `corridor` answer `400` for raw request errors).

---

## Run locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python backend/manage.py migrate
python backend/manage.py test routing
python backend/manage.py runserver        # http://127.0.0.1:8000
```

```bash
cd frontend
npm install
npm test
npm run dev                               # http://localhost:5173
```

Configuration via env: `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, `ROUTING_API_URL`, `VITE_API_URL`, plus the optional `WEATHER_CACHE_DIR` (forecast cache directory), `PREWARM` (`0` skips the post-deploy warm-up) and `PORT`.

---

## Deployment

**Live:** both services run on **Railway** — the React SPA at `truck-weather-frontend-production.up.railway.app` (root `frontend/`, `VITE_API_URL` pointing at the API) and the Django API at `truck-weather-api-production.up.railway.app` (root `Dockerfile`, Gunicorn). Both are built from `master`.

A fully documented alternative is **Cloudflare Pages** for the React SPA and **Render** for the Django API; see [DEPLOY_CLOUDFLARE.md](DEPLOY_CLOUDFLARE.md).

| Part | Host | Branch / Root | Build | Env |
|---|---|---|---|---|
| API (Django + Gunicorn) | Render (`render-api.yaml`) | `master` / `/` | `python backend/start.py` | `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS` |
| Frontend (React SPA) | Cloudflare Pages | `master` / `frontend` | `npm install && npm run build` → `dist` | `VITE_API_URL` |

On hosts that sleep when idle (Render's free plan), the first request after idle can take ~50 seconds to wake. The frontend calls `GET /` on page load to start waking the API, shows "Could not reach the routing service…" if the first compare fails with a network error, and gives up on a comparison after 90 seconds with a rate-limit message instead of spinning. `render.yaml` (both services on Render) and the root/`frontend` Dockerfiles are also included as alternatives.

Rate limits: the OSRM demo server, Nominatim and Open-Meteo are for evaluation traffic and may rate-limit. Set `ROUTING_API_URL` to a production OSRM-compatible service before serving real traffic.
