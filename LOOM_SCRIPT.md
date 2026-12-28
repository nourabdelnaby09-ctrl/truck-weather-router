# Loom Walkthrough Script (5–10 minutes)

Record with both servers running locally (or against the deployed API):
```bash
python backend/manage.py runserver
cd frontend && npm run dev
```
Open http://localhost:5173. Keep `backend/routing/services.py`, `src/lib/risk.js`, `src/lib/risk.test.js`, GitHub repo and README in other tabs. Free Loom caps screen recordings at 5 minutes — target ~4:45 and cut the repo tour if needed.

## 0:00–0:35 — Problem & one-line answer
> "This app answers two questions for a truck driver: *should I roll, and when?* It compares genuinely different routes, checks weather at checkpoints along each one, applies wind/rain/snow and load rules, and recommends the lowest-risk route."

Show the form: origin, destination, departure, load weight, 10/25/50 mi interval.

## 0:35–1:15 — Architecture
Draw or say:
- React SPA → `POST /api/plan-route/` and `POST /api/corridor/` → Django
- Django → Nominatim (places), OSRM (distinct routes), Open-Meteo (batched 7-day hourly weather)
- `routing/services.py` fetches weather in batches and caches full hourly forecasts; `src/lib/risk.js` holds the UI's threshold table and ranking (both tested with the same examples).
- No keys in the frontend; SQLite only holds Django internals.

## 1:15–3:15 — Live demo (most important)
1. Click **Compare routes** (default Chicago → Detroit). Note the app says when fewer than three genuinely different routes exist rather than inventing a detour.
2. Show the distinct polylines, the recommended one emphasized.
3. Point at a route card: distance, drive time, arrival, Severe* miles, High miles, average risk, and ranking reason (only the recommended route claims "Fewest severe miles" / "Shortest travel time"; others show how they compare).
4. Explain the `*` — Severe includes No Travel miles, per spec.
5. Click a checkpoint marker: ETA, wind/rain/snow, risk badge. Missing weather shows **Unknown**, never Low.
6. Drag the **0–48h slider**: checkpoint colors, card metrics and the smooth corridor heatmap all update instantly from the 49 hourly risk grids loaded once — no Apply button and no 3–6 second wait.
7. Toggle a couple of toolbar chips (Radar, Temp, Wind, Alerts, Legend) — keep it quick.

## 3:15–4:15 — Risk rules in code
Open `src/lib/risk.js`:
- `RISK_THRESHOLDS` table mirrors the spec rows exactly.
- `worstLevel()` — worst of wind/rain/snow wins; missing data → Unknown.
- `windLevel()` — load rules only escalate; 45–54 mph + >30,000 lb → No Travel.
- `rankRoutes()` — Severe → High → weighted average risk → time, no composite score.

## 4:15–4:40 — Tests
Run:
```bash
cd frontend && npm test
python ../backend/manage.py test routing
```
Say: "38 frontend tests cover every threshold boundary, both load edges and comparison reasons; 14 Django tests cover interpolation, batched weather caching, UTC matching, Unknown weather, corridor grids without truncation, distinct-route filtering and error codes."

## 4:40–5:00 — Repo & close
Show GitHub repo, `render.yaml` / SnapDeploy Dockerfiles, and README. Close with:
- GitHub: https://github.com/nourabdelnaby09-ctrl/truck-weather-router
- API: https://truck-weather-router-c9820.containers.snapdeploy.app
- Frontend: https://truck-weather-frontend-c9820.containers.snapdeploy.app

## If you have more time (up to 10 min)
- Show `interpolate_geometry()` and explain `progress` → ETA.
- Show `get_forecasts()` and `corridor_risk_grid()` — batched weather, 49 hourly risk grids in one payload.
- Show `select_distinct_routes()` — geometry-overlap and slowdown checks.
- Show `CorridorHeatLayer` — zoom-scaled radial gradients on a canvas, rAF redraw, no marker flood.
- Explain 400 (bad input), 422 (outside forecast) and 503 (provider down or rate limit).
