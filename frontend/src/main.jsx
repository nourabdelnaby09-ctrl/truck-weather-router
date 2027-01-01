import React, { memo, useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import L from "leaflet";
import { MapContainer, TileLayer, Polyline, CircleMarker, Popup, Tooltip, useMap } from "react-leaflet";
import "leaflet/dist/leaflet.css";
import { RISK_LEVELS, measureRoute, rankRoutes } from "./lib/risk.js";
import { toLeafletPositions } from "./lib/geometry.js";
import { REVEAL, staggerDelay } from "./lib/reveal.js";
import "./styles.css";

const configuredApiUrl = (import.meta.env.VITE_API_URL || "http://127.0.0.1:8000").trim();
const API_URL = /^https?:\/\//.test(configuredApiUrl) ? configuredApiUrl : `https://${configuredApiUrl}`;

const RISK_COLORS = {
  Low: "#22a06b",
  Moderate: "#f5bd32",
  Unknown: "#8a96a8",
  High: "#ed8936",
  Severe: "#dc3545",
  "No Travel": "#7a1f25",
};

const US_STATES = [
  "Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut",
  "Delaware", "District of Columbia", "Florida", "Georgia", "Hawaii", "Idaho", "Illinois",
  "Indiana", "Iowa", "Kansas", "Kentucky", "Louisiana", "Maine", "Maryland", "Massachusetts",
  "Michigan", "Minnesota", "Mississippi", "Missouri", "Montana", "Nebraska", "Nevada",
  "New Hampshire", "New Jersey", "New Mexico", "New York", "North Carolina", "North Dakota",
  "Ohio", "Oklahoma", "Oregon", "Pennsylvania", "Rhode Island", "South Carolina",
  "South Dakota", "Tennessee", "Texas", "Utah", "Vermont", "Virginia", "Washington",
  "West Virginia", "Wisconsin", "Wyoming",
];

let radarFrameCache = null;
let radarFrameRequest = null;
const RADAR_HOST_FALLBACK = "https://tilecache.rainviewer.com";
// The six map layers are exclusive: picking one shows that layer alone.
const EXCLUSIVE_LAYERS = ["weather", "temp", "wind", "rain", "snow", "elevation"];
// A rate-limited weather service can outlast any sensible wait; stop spinning.
const PLAN_TIMEOUT_MS = 90000;

function fetchRadarFrame() {
  if (radarFrameCache) return Promise.resolve(radarFrameCache);
  if (!radarFrameRequest) {
    radarFrameRequest = fetch("https://api.rainviewer.com/public/weather-maps.json")
      .then((response) => {
        if (!response.ok) throw new Error("Radar unavailable");
        return response.json();
      })
      .then((data) => {
        const past = data?.radar?.past;
        if (!Array.isArray(past) || !past.length) throw new Error("Radar unavailable");
        const newest = past.reduce((latest, frame) => (
          Number(frame.time) > Number(latest.time) ? frame : latest
        ));
        // RainViewer serves tiles from a hashed frame path, not from the timestamp:
        // /v2/radar/{time} answers 410 Gone with an HTML body the browser blocks.
        if (typeof newest?.path !== "string" || !newest.path) throw new Error("Radar unavailable");
        radarFrameCache = {
          host: typeof data.host === "string" && data.host ? data.host : RADAR_HOST_FALLBACK,
          path: newest.path,
        };
        return radarFrameCache;
      })
      .catch((error) => {
        radarFrameRequest = null; // let the next click retry instead of replaying the failure
        throw error;
      });
  }
  return radarFrameRequest;
}

function formatCheckpointLabels(point, mapLayers) {
  const labels = [];
  if (mapLayers.temp && Number.isFinite(point.temperature)) {
    labels.push(`${Math.round(point.temperature * 9 / 5 + 32)}°F`);
  }
  if (mapLayers.wind && Number.isFinite(point.wind)) {
    labels.push(`${Math.round(point.wind)} mph`);
  }
  if (mapLayers.rain && Number.isFinite(point.rain)) {
    labels.push(`${Number(point.rain).toFixed(2)} in/hr rain`);
  }
  if (mapLayers.snow && Number.isFinite(point.snow)) {
    labels.push(`${Number(point.snow).toFixed(2)} in/hr snow`);
  }
  if (mapLayers.elevation && Number.isFinite(point.elevation)) {
    labels.push(`${Math.round(point.elevation * 3.28084)} ft`);
  }
  return labels;
}

function formatDuration(seconds) {
  const totalMinutes = Math.round(seconds / 60);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return `${hours ? `${hours}h ` : ""}${minutes}m`;
}

function formatLocalDateTime(date) {
  const localDate = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
  return localDate.toISOString().slice(0, 16);
}

function formatArrival(value, multiDay) {
  return new Date(value).toLocaleString([], multiDay
    ? { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }
    : { hour: "2-digit", minute: "2-digit" });
}

function FitRoutes({ routes, origin, destination }) {
  const map = useMap();
  const points = useMemo(() => [
    ...(origin ? [[origin.lat, origin.lon]] : []),
    ...(destination ? [[destination.lat, destination.lon]] : []),
    ...routes.flatMap((route) => toLeafletPositions(route.geometry)),
  ], [routes, origin, destination]);

  useEffect(() => {
    if (points.length) map.fitBounds(points, { padding: [35, 35] });
  }, [map, points]);
  return null;
}

// Whole-world bounds (Web Mercator usable latitude range).
const WORLD_BOUNDS = [[-85, -180], [85, 180]];

// Lets users zoom out until the entire world fits the panel, then stops;
// toggles an ocean-colored background so letterbox bands blend with the map.
function WorldZoomLimit() {
  const map = useMap();
  useEffect(() => {
    const apply = () => {
      const fitZoom = Math.max(0, Math.floor(map.getBoundsZoom(WORLD_BOUNDS)));
      if (map.getMinZoom() !== fitZoom) map.setMinZoom(fitZoom);
      const atWorld = map.getZoom() <= fitZoom + 0.01;
      map.getContainer().classList.toggle("world-zoom", atWorld);
    };
    apply();
    map.on("zoomend resize", apply);
    return () => map.off("zoomend resize", apply);
  }, [map]);
  return null;
}

// Smooth corridor surface: overlapping radial gradients sized from the real
// grid spacing at the current zoom, redrawn on pan/zoom/resize.
function CorridorHeatLayer({ cells, hour }) {
  const map = useMap();
  const firstDraw = useRef(true);

  useEffect(() => {
    if (!cells?.length) return undefined;
    const paneName = "corridorHeat";
    if (!map.getPane(paneName)) {
      map.createPane(paneName);
      map.getPane(paneName).style.zIndex = 350;
    }
    // Fade in only once per revealed search; slider changes stay instant.
    const reveal = firstDraw.current;
    const canvas = L.DomUtil.create(
      "canvas",
      reveal ? "corridor-heat-layer reveal-fade" : "corridor-heat-layer",
    );
    if (reveal) {
      canvas.style.setProperty("--reveal-delay", `${REVEAL.corridor}ms`);
      firstDraw.current = false;
    }
    map.getPane(paneName).appendChild(canvas);

    let frame = 0;
    const draw = () => {
      frame = 0;
      const size = map.getSize();
      canvas.width = size.x;
      canvas.height = size.y;
      const context = canvas.getContext("2d");
      context.clearRect(0, 0, canvas.width, canvas.height);
      L.DomUtil.setPosition(canvas, map.containerPointToLayerPoint([0, 0]));

      // Derive the cell size in screen pixels from the first two cells so the
      // blended circles join into a continuous surface at every zoom level.
      let spacing = 26;
      if (cells.length > 1) {
        const a = map.latLngToContainerPoint([cells[0].lat, cells[0].lon]);
        const b = map.latLngToContainerPoint([cells[1].lat, cells[1].lon]);
        spacing = Math.max(10, Math.hypot(b.x - a.x, b.y - a.y));
      }
      const radius = Math.max(12, Math.min(70, spacing * 1.15));

      cells.forEach((cell) => {
        const level = RISK_LEVELS[cell.risks[hour]];
        if (!level || level === "Low") return;
        const point = map.latLngToContainerPoint([cell.lat, cell.lon]);
        const [r, g, b] = RISK_COLORS[level].slice(1).match(/../g).map((v) => parseInt(v, 16));
        const gradient = context.createRadialGradient(point.x, point.y, 0, point.x, point.y, radius);
        gradient.addColorStop(0, `rgba(${r},${g},${b},0.52)`);
        gradient.addColorStop(0.6, `rgba(${r},${g},${b},0.32)`);
        gradient.addColorStop(1, `rgba(${r},${g},${b},0)`);
        context.fillStyle = gradient;
        context.beginPath();
        context.arc(point.x, point.y, radius, 0, 2 * Math.PI);
        context.fill();
      });
    };
    const schedule = () => {
      if (!frame) frame = window.requestAnimationFrame(draw);
    };
    map.on("moveend zoomend resize", schedule);
    schedule();

    return () => {
      map.off("moveend zoomend resize", schedule);
      if (frame) window.cancelAnimationFrame(frame);
      canvas.remove();
    };
  }, [cells, hour, map]);

  return null;
}

const LAYER_ICONS = {
  weather: ["M7 16h10a4 4 0 0 0 .3-8 5.5 5.5 0 0 0-10.6 1.2A3.4 3.4 0 0 0 7 16Z", "M8 19v2", "M12 19v2", "M16 19v2"],
  temp: ["M14 14V5a2 2 0 0 0-4 0v9a4 4 0 1 0 4 0Z", "M12 9v6"],
  wind: ["M3 8h11a3 3 0 1 0-3-3", "M3 12h15a3 3 0 1 1-3 3", "M3 16h7"],
  rain: ["M7 15h10a4 4 0 0 0-.4-8 5.5 5.5 0 0 0-10.2 1.4A3.4 3.4 0 0 0 7 15Z", "M8 18l-1 3", "M12 18l-1 3", "M16 18l-1 3"],
  snow: ["M7 15h10a4 4 0 0 0-.4-8 5.5 5.5 0 0 0-10.2 1.4A3.4 3.4 0 0 0 7 15Z", "M12 18v4", "M10 20l4-4", "M14 20l-4-4"],
  elevation: ["M3 19l6-10 4 6 2-3 6 7H3Z", "M7 11l2-2 3 4"],
  alerts: ["M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9", "M10 21h4", "M12 3v2"],
  legend: ["M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Z", "M12 11v5", "M12 8h.01"],
};

function LayerIcon({ name }) {
  return (
    <svg className="weather-chip-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      {(LAYER_ICONS[name] || LAYER_ICONS.weather).map((path) => (
        <path key={path} d={path} />
      ))}
    </svg>
  );
}

function WeatherToolbar({
  mapLayers,
  toggleLayer,
  radarLoading,
  radarError,
  alertCheckpoints,
}) {
  const chips = [
    ["weather", "Radar"],
    ["temp", "Temp"],
    ["wind", "Wind"],
    ["rain", "Rain"],
    ["snow", "Snow"],
    ["elevation", "Elevation"],
    ["alerts", "Alerts"],
    ["legend", "Legend"],
  ];

  return (
    <div className="weather-toolbar-wrap">
      <div className="weather-toolbar" role="toolbar" aria-label="Map weather layers">
        <span className="weather-toolbar-title">
          <LayerIcon name="weather" />
          <span>Weather</span>
        </span>
        {chips.map(([key, label]) => (
          <button
            type="button"
            key={key}
            className={`weather-chip${mapLayers[key] ? " active" : ""}${key === "legend" ? " mobile-only-layer" : ""}`}
            aria-pressed={mapLayers[key]}
            onClick={() => toggleLayer(key)}
          >
            <LayerIcon name={key} />
            <span>{label}</span>
            {key === "alerts" && <span className="alert-count">{alertCheckpoints.length}</span>}
          </button>
        ))}
      </div>
      {radarLoading && <p className="radar-note">Loading radar…</p>}
      {radarError && <p className="radar-note error">{radarError}</p>}
      {(mapLayers.alerts || mapLayers.legend) && (
        <div className="toolbar-popovers">
          {mapLayers.alerts && (
            <section className="toolbar-popover alerts-popover" aria-label="Route weather alerts">
              <strong>Severe weather alerts ({alertCheckpoints.length})</strong>
              {alertCheckpoints.length ? (
                <ul>
                  {alertCheckpoints.map((point, index) => (
                    <li key={`${point.distance}-${point.arrival}-${index}`}>
                      <b>{point.risk}</b> · mi {Number(point.distance).toFixed(1)} · {formatArrival(point.arrival, true)}
                    </li>
                  ))}
                </ul>
              ) : <p>No severe or no-travel checkpoints for this route.</p>}
            </section>
          )}
          {mapLayers.legend && (
            <section className="toolbar-popover legend-popover" aria-label="Weather risk legend">
              <strong>Weather risk</strong>
              <div className="toolbar-risk-legend">
                {Object.entries(RISK_COLORS).map(([label, color]) => (
                  <span key={label}><i style={{ backgroundColor: color }} />{label}</span>
                ))}
              </div>
              <p>Lighter = lower risk, darker = severe / no travel; orange ring = possible ice.</p>
            </section>
          )}
        </div>
      )}
    </div>
  );
}

const RouteLine = memo(function RouteLine({ route, isSelected, onSelect, order }) {
  const positions = useMemo(() => toLeafletPositions(route.geometry), [route.geometry]);
  const pathRef = useRef(null);
  const delay = staggerDelay(order, REVEAL.polylineStep);

  useEffect(() => {
    let frame = 0;
    const configure = () => {
      const path = pathRef.current?._path;
      if (!path) return;
      // pathLength=1 normalizes any route length so one dash covers it fully.
      path.setAttribute("pathLength", "1");
      path.style.setProperty("--reveal-delay", `${delay}ms`);
    };
    frame = window.requestAnimationFrame(configure);
    return () => window.cancelAnimationFrame(frame);
  }, [positions, delay]);

  return (
    <Polyline
      ref={pathRef}
      positions={positions}
      pathOptions={{
        className: "route-polyline-draw",
        color: isSelected ? "#235dbe" : "#8a96a8",
        weight: isSelected ? 7 : 4,
        opacity: isSelected ? 0.95 : 0.55,
      }}
      eventHandlers={{ click: () => onSelect(route.id) }}
    >
      <Popup>
        <strong>{route.name}</strong><br />
        {route.distanceMiles} mi · {formatDuration(route.durationSeconds)}<br />
        Severe: {route.severeMiles} mi · No Travel: {route.noTravelMiles} mi
      </Popup>
    </Polyline>
  );
});

// Checkpoint markers appear in distance order; every checkpoint carries its own
// permanent label with the readings of the weather layers that are switched on.
const CheckpointMarker = memo(function CheckpointMarker({
  point, delay, mapLayers, showRaw, forecastLabel,
}) {
  const markerRef = useRef(null);
  const tooltipRef = useRef(null);
  const labels = formatCheckpointLabels(point, mapLayers);
  // Raw readings only exist for the ETA hour, so the ice ring and the value
  // labels are shown there only; other hours show the classified risk colour.
  const icing = showRaw
    && Number.isFinite(point.temperature)
    && point.temperature <= 2
    && (point.rain > 0 || point.snow > 0);

  useEffect(() => {
    let frame = 0;
    const configure = () => {
      markerRef.current?._path?.style.setProperty("--reveal-delay", `${delay}ms`);
      tooltipRef.current?._container?.style.setProperty(
        "--reveal-delay",
        `${delay + REVEAL.labelExtra}ms`,
      );
    };
    frame = window.requestAnimationFrame(configure);
    return () => window.cancelAnimationFrame(frame);
  }, [delay, labels.length]);

  return (
    <CircleMarker
      ref={markerRef}
      center={[point.lat, point.lon]}
      radius={7}
      pathOptions={{
        className: "checkpoint-marker-reveal",
        color: icing ? "#f28c28" : "#fff",
        fillColor: RISK_COLORS[point.risk] || RISK_COLORS.Unknown,
        fillOpacity: 0.9,
        weight: icing ? 3 : 2,
      }}
    >
      {showRaw && labels.length > 0 && (
        <Tooltip
          ref={tooltipRef}
          permanent
          direction="top"
          offset={[0, -8]}
          className="checkpoint-label reveal-fade"
        >
          {labels.map((label) => (
            <span key={label} className="checkpoint-label-line">{label}</span>
          ))}
        </Tooltip>
      )}
      <Popup>
        <strong>{point.risk}</strong><br />
        {showRaw ? (
          <>
            ETA: {formatArrival(point.arrival, true)}<br />
            Wind: {point.wind == null ? "Unknown" : `${Math.round(point.wind)} mph`} ·
            Rain: {point.rain ?? "Unknown"} in/hr · Snow: {point.snow ?? "Unknown"} in/hr
          </>
        ) : (
          <>
            {forecastLabel}<br />
            Wind, rain and snow are only available at the ETA hour.
          </>
        )}
      </Popup>
    </CircleMarker>
  );
});

function App() {
  const [form, setForm] = useState({
    origin: "",
    destination: "",
    departure: formatLocalDateTime(new Date(Date.now() + 3600000)),
    loadWeight: 35000,
    intervalMiles: 25,
  });
  const [data, setData] = useState(null);
  const [selectedRouteId, setSelectedRouteId] = useState(null);
  const [loading, setLoading] = useState(false);
  const [slow, setSlow] = useState(false);
  const [error, setError] = useState("");
  const [pickerTarget, setPickerTarget] = useState("origin");
  const [stateQuery, setStateQuery] = useState("");
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState("");
  const [submittedLoad, setSubmittedLoad] = useState(0);
  const [forecastHour, setForecastHour] = useState(0);
  const [lockedDeparture, setLockedDeparture] = useState("");
  const [revealKey, setRevealKey] = useState(0);
  const [mobileToolsOpen, setMobileToolsOpen] = useState(false);
  const drawerRef = useRef(null);
  const destinationRef = useRef(null);
  const [mapLayers, setMapLayers] = useState({
    weather: false,
    temp: false,
    wind: false,
    rain: false,
    snow: false,
    elevation: false,
    alerts: false,
    legend: false,
  });
  const [radarFrame, setRadarFrame] = useState(radarFrameCache);
  const [radarLoading, setRadarLoading] = useState(false);
  const [radarError, setRadarError] = useState("");
  const previewTime = new Date(
    new Date(lockedDeparture || form.departure).getTime() + forecastHour * 3600000,
  ).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

  // Wake a sleeping free-tier API container before the user's first click.
  useEffect(() => {
    fetch(`${API_URL}/`).catch(() => {});
  }, []);

  useEffect(() => {
    if (!mobileToolsOpen) return undefined;
    const closeOnEscape = (event) => {
      if (event.key === "Escape") setMobileToolsOpen(false);
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [mobileToolsOpen]);

  function setExclusiveLayer(key, on) {
    setMapLayers((current) => {
      const next = { ...current, [key]: on };
      if (on) {
        EXCLUSIVE_LAYERS.forEach((other) => {
          if (other !== key) next[other] = false;
        });
      }
      return next;
    });
  }

  function toggleLayer(key) {
    // Alerts and Legend are popovers, not layers, so they stay independent.
    if (!EXCLUSIVE_LAYERS.includes(key)) {
      setMapLayers((current) => ({ ...current, [key]: !current[key] }));
      return;
    }
    const turnOn = !mapLayers[key];
    if (key === "weather" && turnOn && !radarFrame) {
      // The chip only lights up once a frame is ready, so it never looks active
      // while nothing is drawn.
      setRadarLoading(true);
      setRadarError("");
      fetchRadarFrame()
        .then((frame) => {
          setRadarFrame(frame);
          setExclusiveLayer("weather", true);
        })
        .catch(() => setRadarError("Radar unavailable"))
        .finally(() => setRadarLoading(false));
      return;
    }
    setExclusiveLayer(key, turnOn);
  }

  async function submit(event) {
    event.preventDefault();
    setLoading(true);
    setSlow(false);
    setError("");
    // Long trips query the weather service for hundreds of points; say so instead of
    // leaving a silent spinner.
    const slowTimer = setTimeout(() => setSlow(true), 12000);
    const controller = new AbortController();
    const abortTimer = setTimeout(() => controller.abort(), PLAN_TIMEOUT_MS);
    try {
      const departureIso = new Date(form.departure).toISOString();
      const response = await fetch(`${API_URL}/api/plan-route/`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...form, departure: departureIso }),
        signal: controller.signal,
      });
      // A worker timeout or a proxy error answers with HTML, so never assume JSON.
      let payload = null;
      try {
        payload = await response.json();
      } catch (parseError) {
        // A deadline that lands while the body is still arriving must not be
        // reported as an unreadable response.
        if (parseError?.name === "AbortError") throw parseError;
        payload = null;
      }
      if (!response.ok) {
        throw new Error(payload?.error || (response.status >= 500
          ? "The routing service failed while planning this trip. Try again, or pick a larger checkpoint interval."
          : `The routing service rejected the request (HTTP ${response.status}).`));
      }
      if (!payload) throw new Error("The routing service returned an unreadable response. Try again.");
      setData(payload);
      setSelectedRouteId(payload.routes.find((route) => route.recommended)?.id ?? payload.routes[0]?.id ?? null);
      setForecastHour(0);
      setLockedDeparture(departureIso);
      setSubmittedLoad(Number(form.loadWeight) || 0);
      setRevealKey((key) => key + 1);
    } catch (err) {
      if (err?.name === "AbortError") {
        setError("This is taking longer than usual — the weather service is rate-limited. Wait a minute, then press Compare routes again.");
      } else if (err instanceof TypeError) {
        setError("Could not reach the routing service. It may be starting up, or this trip took too long — wait a moment and try again.");
      } else {
        setError(err.message);
      }
    } finally {
      clearTimeout(slowTimer);
      clearTimeout(abortTimer);
      setLoading(false);
      setSlow(false);
    }
  }

  function update(field, value) {
    setForm((current) => ({ ...current, [field]: value }));
    setError("");
  }

  // The picker fills the targeted field; once the origin is set it stays on the
  // destination, so the next pick or search continues the trip.
  function pickState(name) {
    update(pickerTarget, name);
    setSearchError("");
    setPickerTarget("destination");
  }

  async function searchPlace() {
    const query = stateQuery.trim();
    if (!query) return;
    setSearching(true);
    setSearchError("");
    try {
      const response = await fetch(`${API_URL}/api/geocode/`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query }),
      });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || "No location found");
      update(pickerTarget, payload.name);
      setStateQuery("");
      setPickerTarget("destination");
      destinationRef.current?.focus();
    } catch (err) {
      setSearchError(err instanceof TypeError
        ? "Starting the server, please wait a moment and try again."
        : err.message);
    } finally {
      setSearching(false);
    }
  }

  const visibleStates = useMemo(() => {
    const query = stateQuery.trim().toLowerCase();
    return query ? US_STATES.filter((name) => name.toLowerCase().includes(query)) : US_STATES;
  }, [stateQuery]);

  const loadWeight = Number(form.loadWeight) || 0;
  const loadChanged = Boolean(data) && Number(form.loadWeight) !== submittedLoad;
  const riskLevels = data?.riskLevels || RISK_LEVELS;

  // Ranking uses the departure-time weather (the spec's recommendation), while
  // displayed checkpoints and metrics follow the slider via hourlyRisk.
  const activeRoutes = useMemo(
    () => rankRoutes(data?.routes || [], loadWeight),
    [data, loadWeight],
  );
  const displayedRoutes = useMemo(() => activeRoutes.map((route) => {
    // Hour 0 keeps the departure-time classification (already recomputed for the
    // current load); every other hour uses the 0-48h codes returned by the API.
    const checkpoints = forecastHour === 0
      ? route.checkpoints
      : route.checkpoints.map((point) => {
        const code = point.hourlyRisk?.[forecastHour];
        return code === undefined
          ? point
          : { ...point, risk: riskLevels[code] || "Unknown" };
      });
    return measureRoute({ ...route, checkpoints });
  }), [activeRoutes, forecastHour, riskLevels]);
  const selectedRoute = useMemo(
    () => displayedRoutes.find((route) => route.id === selectedRouteId)
      || displayedRoutes.find((route) => route.recommended)
      || displayedRoutes[0],
    [displayedRoutes, selectedRouteId],
  );
  const alertCheckpoints = selectedRoute?.checkpoints.filter(
    (point) => point.risk === "Severe" || point.risk === "No Travel",
  ) || [];
  const multiDay = Boolean(data && new Date(data.routes[0]?.eta) - new Date(lockedDeparture) > 86400000);

  // The comparison response carries every route's 49 hourly corridor grids, so the
  // heat layer and the slider are ready as soon as the routes appear.
  const corridorCells = useMemo(
    () => selectedRoute?.corridor?.cells ?? [],
    [selectedRoute?.corridor],
  );

  return (
    <main className={mobileToolsOpen ? "mobile-tools-open" : undefined}>
      <header className="reveal-fade" style={{ "--reveal-delay": `${REVEAL.header}ms` }}>
        <div className="brand-mark"><img src="/truck-logo.png" alt="TruckWeather logo" /></div>
        <div>
          <p className="eyebrow">Dispatch intelligence</p>
          <h1>Weather-Aware Truck Routing</h1>
        </div>
      </header>

      {mobileToolsOpen && (
        <button
          type="button"
          className="mobile-tools-backdrop"
          aria-label="Close tools"
          onClick={() => setMobileToolsOpen(false)}
        />
      )}
      <button
        type="button"
        className="mobile-tools-toggle reveal-fade"
        style={{ "--reveal-delay": `${REVEAL.formToggle}ms` }}
        aria-label={mobileToolsOpen ? "Close tools" : "Open tools"}
        aria-expanded={mobileToolsOpen}
        aria-controls="mobile-tools-drawer"
        onClick={() => setMobileToolsOpen((open) => !open)}
      >
        <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <path d="M4 6h16M4 12h16M4 18h16" />
        </svg>
      </button>

      <section className="workspace">
        <aside id="mobile-tools-drawer" ref={drawerRef}>
          <form onSubmit={submit}>
            <div className="state-bar">
              <p className="state-bar-hint">
                Choose a state for the {pickerTarget === "origin" ? "origin" : "destination"}, or search a city.
              </p>
              <div className="state-bar-target" role="group" aria-label="Field to fill">
                {["origin", "destination"].map((field) => (
                  <button
                    type="button"
                    key={field}
                    className={pickerTarget === field ? "active" : ""}
                    aria-pressed={pickerTarget === field}
                    onClick={() => setPickerTarget(field)}
                  >
                    {field === "origin" ? "Origin" : "Destination"}
                  </button>
                ))}
              </div>
              <div className="state-bar-search">
                <input
                  type="search"
                  value={stateQuery}
                  placeholder="Search a state or city"
                  aria-label="Search a state or city"
                  onChange={(e) => setStateQuery(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      searchPlace();
                    }
                  }}
                />
                <button type="button" onClick={searchPlace} disabled={searching || !stateQuery.trim()}>
                  {searching ? "Searching…" : "Search"}
                </button>
              </div>
              <div className="state-strip" role="listbox" aria-label="US states">
                {visibleStates.map((name) => (
                  <button
                    type="button"
                    key={name}
                    role="option"
                    aria-selected={form.origin === name || form.destination === name}
                    className="state-chip"
                    onClick={() => pickState(name)}
                  >
                    {name}
                  </button>
                ))}
                {visibleStates.length === 0 && (
                  <span className="state-empty">No state matches “{stateQuery}”. Press Search to look it up.</span>
                )}
              </div>
              {searchError && <p className="error">{searchError}</p>}
            </div>
            <label className="reveal-up" style={{ "--reveal-delay": `${staggerDelay(0, REVEAL.formStep, REVEAL.formBase)}ms` }}>Origin
              <input
                value={form.origin}
                placeholder="Choose a state or type a city"
                onFocus={() => setPickerTarget("origin")}
                onChange={(e) => update("origin", e.target.value)}
                required
              />
            </label>
            <label className="reveal-up" style={{ "--reveal-delay": `${staggerDelay(1, REVEAL.formStep, REVEAL.formBase)}ms` }}>Destination
              <input
                ref={destinationRef}
                value={form.destination}
                placeholder="Choose a state or type a city"
                onFocus={() => setPickerTarget("destination")}
                onChange={(e) => update("destination", e.target.value)}
                required
              />
            </label>
            <label className="reveal-up" style={{ "--reveal-delay": `${staggerDelay(2, REVEAL.formStep, REVEAL.formBase)}ms` }}>Departure
              <input type="datetime-local" value={form.departure} onChange={(e) => update("departure", e.target.value)} required />
            </label>
            <label className="reveal-up" style={{ "--reveal-delay": `${staggerDelay(3, REVEAL.formStep, REVEAL.formBase)}ms` }}>Load weight
              <div className="input-unit">
                <input type="number" min="1" value={form.loadWeight} onChange={(e) => update("loadWeight", e.target.value)} required />
                <span>lb</span>
              </div>
            </label>
            <fieldset className="reveal-up" style={{ "--reveal-delay": `${staggerDelay(4, REVEAL.formStep, REVEAL.formBase)}ms` }}>
              <legend>Checkpoint interval</legend>
              {[10, 25, 50].map((interval) => (
                <button type="button" key={interval} className={form.intervalMiles === interval ? "active" : ""} onClick={() => update("intervalMiles", interval)}>
                  {interval} mi
                </button>
              ))}
            </fieldset>
            <button className="primary reveal-up" style={{ "--reveal-delay": `${staggerDelay(5, REVEAL.formStep, REVEAL.formBase)}ms` }} type="submit" disabled={loading}>
              {loading ? "Analyzing routes…" : "Compare routes"}
            </button>
            {error && <p className="error">{error}</p>}
            {slow && !error && (
              <p className="form-hint">
                Long trips take longer — weather is fetched for every checkpoint and corridor cell.
              </p>
            )}
          </form>

          {activeRoutes.length > 0 && (
            <div className="route-list">
              {data?.routeCountNote && <p className="demo-note reveal-fade">{data.routeCountNote}</p>}
              {displayedRoutes.map((route, index) => (
                <button
                  type="button"
                  key={`${revealKey}-${route.id}`}
                  className={`route-card reveal-up${route.id === selectedRoute?.id ? " selected" : ""}`}
                  style={{ "--reveal-delay": `${staggerDelay(index, REVEAL.cardStep, REVEAL.cardBase)}ms` }}
                  aria-pressed={route.id === selectedRoute?.id}
                  onClick={() => setSelectedRouteId(route.id)}
                >
                  <div className="route-heading">
                    <strong>{route.name}</strong>
                    <div className="route-badges">
                      {route.recommended && <span>Recommended</span>}
                      {route.id === selectedRoute?.id && <span className="selected-badge">Selected</span>}
                    </div>
                  </div>
                  <div className="metrics">
                    <span><b>{route.distanceMiles}</b> mi</span>
                    <span><b>{formatDuration(route.durationSeconds)}</b> drive</span>
                    <span>Arrive <b>{formatArrival(route.eta, multiDay)}</b></span>
                  </div>
                  <p className="road-summary">{route.roadSummary}</p>
                  <div className="risk-summary">
                    <span>Severe* <b>{route.severeMiles} mi</b></span>
                    <span>High <b>{route.highMiles} mi</b></span>
                    <span>Avg risk <b>{route.averageRisk}</b></span>
                  </div>
                  <p className="rank-reason">{route.reason}</p>
                </button>
              ))}
              <p className="risk-footnote">Severe* includes No Travel miles.</p>
            </div>
          )}

        </aside>

        <section className="map-panel">
          <MapContainer
            center={[41.8781, -87.6298]}
            zoom={7}
            scrollWheelZoom
            maxBounds={WORLD_BOUNDS}
            maxBoundsViscosity={1}
          >
            <TileLayer
              attribution="&copy; OpenStreetMap"
              url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
              noWrap
            />
            <WorldZoomLimit />
            {mapLayers.weather && radarFrame && (
              <TileLayer
                url={`${radarFrame.host}${radarFrame.path}/256/{z}/{x}/{y}/2/1_1.png`}
                opacity={0.55}
                zIndex={2}
                maxNativeZoom={7}
                attribution="Radar: RainViewer"
              />
            )}
            {data && <FitRoutes routes={activeRoutes} origin={data.origin} destination={data.destination} />}
            {activeRoutes.map((route, index) => (
              <RouteLine
                key={`${revealKey}-${route.id}`}
                route={route}
                order={index}
                isSelected={route.id === selectedRoute?.id}
                onSelect={setSelectedRouteId}
              />
            ))}
            <CorridorHeatLayer key={revealKey} cells={corridorCells} hour={forecastHour} />
            {selectedRoute?.checkpoints.map((point, index) => (
              <CheckpointMarker
                key={`${revealKey}-${selectedRoute.id}-${index}`}
                point={point}
                delay={staggerDelay(index, REVEAL.checkpointStep, REVEAL.checkpointBase, REVEAL.checkpointCap)}
                mapLayers={mapLayers}
                showRaw={forecastHour === 0}
                forecastLabel={`Forecast +${forecastHour} h: ${formatArrival(new Date(new Date(lockedDeparture).getTime() + forecastHour * 3600000), true)}`}
              />
            ))}
          </MapContainer>
          {activeRoutes.length > 0 && (
            <div
              key={`forecast-${revealKey}`}
              className="forecast-control reveal-fade"
              style={{ "--reveal-delay": `${REVEAL.forecast}ms` }}
            >
              <div className="forecast-heading">
                <span>Forecast corridor · +{forecastHour} hr ({previewTime})</span>
                <div className="forecast-status">
                  <b>{corridorCells.length ? `All 48 hours · +${forecastHour} hr` : "Forecast unavailable"}</b>
                </div>
              </div>
              <input
                aria-label="Forecast hour offset"
                aria-valuetext={`${previewTime}, ${forecastHour} hours later`}
                type="range"
                min="0"
                max="48"
                value={forecastHour}
                onChange={(e) => setForecastHour(Number(e.target.value))}
              />
              {loadChanged && (
                <p className="forecast-note">Load changed — press Compare routes to refresh the forecast.</p>
              )}
              <div className="legend">
                {Object.entries(RISK_COLORS).map(([label, color]) => (
                  <span key={label}><i style={{ background: color }} />{label}</span>
                ))}
              </div>
            </div>
          )}
        </section>
      </section>
      <div
        key={`toolbar-${revealKey}`}
        className={activeRoutes.length > 0 ? "weather-toolbar-reveal reveal-fade" : undefined}
        style={activeRoutes.length > 0 ? { "--reveal-delay": `${REVEAL.toolbar}ms` } : undefined}
      >
        <WeatherToolbar
          mapLayers={mapLayers}
          toggleLayer={toggleLayer}
          radarLoading={radarLoading}
          radarError={radarError}
          alertCheckpoints={alertCheckpoints}
        />
      </div>
    </main>
  );
}

createRoot(document.getElementById("root")).render(<App />);
