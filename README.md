# Weather-Aware Truck Routing

[![Tests](https://github.com/nourabdelnaby09-ctrl/truck-weather-router/actions/workflows/tests.yml/badge.svg)](https://github.com/nourabdelnaby09-ctrl/truck-weather-router/actions/workflows/tests.yml)

A React + Django decision tool that compares up to three genuinely different driving routes and recommends the one with the lowest weather risk for a given load and departure time.

## Links

- **Live app:** https://truck-weather-frontend-production.up.railway.app
- **Live API:** https://truck-weather-api-production.up.railway.app (`GET /` → `{"status":"ok"}`)
- **Source:** https://github.com/nourabdelnaby09-ctrl/truck-weather-router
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
| Corridor grid within ~25 mi, smooth canvas heatmap | `/api/corridor/` + `corridor_cells()` (adaptive step, never truncates northern cells); `CorridorHeatLayer` draws zoom-scaled blended gradients |
| Loading/error states | `loading`, `error`, `radarLoading/Error` (the corridor arrives with the comparison, so it has no loading state) |

Tests: `npm test` (vitest, `src/lib/*.test.js`) and `python backend/manage.py test routing` (Django).

---

## Assumptions

- **Severe miles include No Travel miles.** The spec says both count as Severe; `noTravelMiles` is still returned for context but is not a separate ranking key.
- **Average risk is weighted by segment miles** (risk level number × segment length ÷ total measured miles), not a mean of checkpoints.
- A checkpoint's risk applies to the segment **from that checkpoint to the next one**; the final checkpoint covers the remaining distance to the destination.
- ETA is derived from the router's **total duration** and linear `progress` along the scaled polyline, then floored to the start of that forecast hour. Travel times are from OSRM's car profile.
- Open-Meteo is called with `timezone=UTC`. The browser converts the `datetime-local` value from local time to UTC before sending it; a naive timestamp sent straight to the API is treated as UTC.
- Geocoding is **US-only** (`countrycodes=us`), which is why the picker offers the 50 states + DC. Origin and destination must be different places.
- **Missing weather is "Unknown"**, never "Low" (ranked above Moderate). It contributes its risk weight to the average but not to Severe or High miles.
- Full 7-day hourly forecasts are cached **1 hour per rounded coordinate** (LocMemCache, `MAX_ENTRIES=20000`), so all 48 slider hours come from that cache after one batched fetch. Cache is lost on restart.
- The corridor grid uses a step chosen from 0.5°–1.5° so each route stays within 80 cells without cutting off any part of the route; cells are within 25 mi of the simplified route. The cap keeps a whole comparison inside one Open-Meteo rate-limit window (600 locations per minute), so long trips do not stall on retries.
- The optional radar tile layer is off by default and enabled from the "Radar" button in the weather toolbar.

---

## API

### `POST /api/routes/` (alias: `/api/plan-route/`)
Request:
```json
{"origin":"Chicago, IL","destination":"Detroit, MI","departure":"2026-11-26T08:00:00Z","loadWeight":35000,"intervalMiles":25}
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

Error codes: `400` bad input (including no route found and same origin/destination) · `422` trip outside 7-day forecast · `503` weather/routing provider unavailable.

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

Configuration via env: `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, `ROUTING_API_URL`, `VITE_API_URL`.

---

## Deployment

**Live:** both services run on **Railway** — the React SPA at `truck-weather-frontend-production.up.railway.app` (root `frontend/`, `VITE_API_URL` pointing at the API) and the Django API at `truck-weather-api-production.up.railway.app` (root `Dockerfile`, Gunicorn). Both are built from `master`.

A fully documented alternative is **Cloudflare Pages** for the React SPA and **Render** for the Django API; see [DEPLOY_CLOUDFLARE.md](DEPLOY_CLOUDFLARE.md).

| Part | Host | Branch / Root | Build | Env |
|---|---|---|---|---|
| API (Django + Gunicorn) | Render (`render-api.yaml`) | `master` / `/` | `python backend/start.py` | `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS` |
| Frontend (React SPA) | Cloudflare Pages | `master` / `frontend` | `npm ci && npm run build` → `dist` | `VITE_API_URL` |

Free containers go to sleep after inactivity, so the first request after idle can take ~50 seconds to wake. The frontend calls `GET /` on page load to start waking the API and shows a "Starting the server, please wait" message if the first compare fails with a network error. `render.yaml` (both services on Render) and the root/`frontend` Dockerfiles are also included as alternatives.

Rate limits: the OSRM demo server, Nominatim and Open-Meteo are for evaluation traffic and may rate-limit. Set `ROUTING_API_URL` to a production OSRM-compatible service before serving real traffic.
