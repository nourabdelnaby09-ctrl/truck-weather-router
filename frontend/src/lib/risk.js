// Pure risk and ranking logic. No React imports. Mirrors backend/routing/services.py.

export const RISK_LEVELS = Object.freeze([
  "Low", "Moderate", "Unknown", "High", "Severe", "No Travel",
]);

export const RISK_CODES = Object.freeze(
  Object.fromEntries(RISK_LEVELS.map((level, index) => [level, index])),
);

export const RISK_ORDER = Object.freeze(
  Object.fromEntries(RISK_LEVELS.map((level, index) => [level, index + 1])),
);

// Named constant table mirroring the assessment spec exactly.
// Ranges are [min, max) except the final band, which is unbounded.
export const RISK_THRESHOLDS = Object.freeze({
  windMph: Object.freeze([
    Object.freeze({ min: 55, level: "No Travel" }),
    Object.freeze({ min: 45, level: "Severe" }),
    Object.freeze({ min: 35, level: "High" }),
    Object.freeze({ min: 25, level: "Moderate" }),
    Object.freeze({ min: 0, level: "Low" }),
  ]),
  rainInHr: Object.freeze([
    Object.freeze({ min: 1.0, exclusive: true, level: "No Travel" }),
    Object.freeze({ min: 0.5, level: "Severe" }),
    Object.freeze({ min: 0.25, level: "High" }),
    Object.freeze({ min: 0.1, level: "Moderate" }),
    Object.freeze({ min: 0, level: "Low" }),
  ]),
  snowInHr: Object.freeze([
    Object.freeze({ min: 3.0, exclusive: true, level: "No Travel" }),
    Object.freeze({ min: 2.0, level: "Severe" }),
    Object.freeze({ min: 1.0, level: "High" }),
    Object.freeze({ min: 0.5, level: "Moderate" }),
    Object.freeze({ min: 0, level: "Low" }),
  ]),
});

export function worstLevel(levels) {
  return levels.reduce((worst, level) => (
    RISK_ORDER[level] > RISK_ORDER[worst] ? level : worst
  ), "Low");
}

function baseLevel(value, table) {
  for (const band of table) {
    const above = band.exclusive ? value > band.min : value >= band.min;
    if (above) return band.level;
  }
  return "Low";
}

// Load rules can only escalate a wind classification, never downgrade it.
export function windLevel(windMph, loadLbs) {
  const base = baseLevel(windMph, RISK_THRESHOLDS.windMph);
  let level = base;
  if (windMph >= 55) level = "No Travel";
  if (windMph >= 45 && windMph < 55 && loadLbs > 30000) level = "No Travel";
  if (windMph >= 35 && windMph < 45 && loadLbs > 40000) level = "Severe";
  return worstLevel([base, level]);
}

export function classifyCondition(windMph, rainInHr, snowInHr, loadLbs) {
  if ([windMph, rainInHr, snowInHr].some((v) => v === null || v === undefined || !Number.isFinite(Number(v)))) {
    return "Unknown";
  }
  return worstLevel([
    windLevel(windMph, loadLbs),
    baseLevel(rainInHr, RISK_THRESHOLDS.rainInHr),
    baseLevel(snowInHr, RISK_THRESHOLDS.snowInHr),
  ]);
}

// Recompute risk from raw weather values so the UI never trusts a second source.
export function withRisk(checkpoints, loadLbs) {
  return checkpoints.map((point) => ({
    ...point,
    risk: classifyCondition(point.wind, point.rain, point.snow, loadLbs),
  }));
}

// Metrics for a route whose checkpoints already carry the risk to display:
// the departure-time classification, or a forecast hour picked on the slider.
export function measureRoute(route) {
  const checkpoints = route.checkpoints || [];
  const totalMiles = Number(route.distanceMiles) || 0;
  let severeMiles = 0;
  let highMiles = 0;
  let noTravelMiles = 0;
  let weightedRisk = 0;
  let measuredMiles = 0;

  checkpoints.forEach((point, index) => {
    const next = checkpoints[index + 1];
    const segment = Math.max(
      0,
      next ? Number(next.distance) - Number(point.distance) : totalMiles - Number(point.distance),
    );
    if (point.risk === "Severe") severeMiles += segment;
    if (point.risk === "High") highMiles += segment;
    if (point.risk === "No Travel") noTravelMiles += segment;
    weightedRisk += RISK_ORDER[point.risk] * segment;
    measuredMiles += segment;
  });

  // Spec: Severe + No Travel miles both count as Severe miles.
  const combinedSevereMiles = severeMiles + noTravelMiles;
  const averageRisk = measuredMiles > 0 ? weightedRisk / measuredMiles : 1;

  return {
    ...route,
    checkpoints,
    severeMiles: Number(combinedSevereMiles.toFixed(1)),
    highMiles: Number(highMiles.toFixed(1)),
    noTravelMiles: Number(noTravelMiles.toFixed(1)),
    averageRisk: Number(averageRisk.toFixed(2)),
  };
}

// Reclassify from the raw ETA-hour weather first, then measure.
export function scoreRoute(route, loadLbs) {
  return measureRoute({ ...route, checkpoints: withRisk(route.checkpoints || [], loadLbs) });
}

// Lexicographic ranking in the exact spec order. No composite score.
export function rankRoutes(routes, loadLbs) {
  const scored = routes.map((route) => scoreRoute(route, loadLbs));
  const sorted = scored.sort((a, b) => (
    a.severeMiles - b.severeMiles
    || a.highMiles - b.highMiles
    || a.averageRisk - b.averageRisk
    || a.durationSeconds - b.durationSeconds
  ));
  const best = sorted[0];
  return sorted.map((route, index) => ({
    ...route,
    recommended: index === 0,
    rank: index + 1,
    reason: index === 0 ? rankingReason(route) : compareWithBest(route, best),
  }));
}

function rankingReason(route) {
  if (route.severeMiles > 0) return `Fewest severe miles (${route.severeMiles} mi)`;
  if (route.highMiles > 0) return `Fewest high-risk miles (${route.highMiles} mi)`;
  if (route.averageRisk > 1) return `Lowest average risk (${route.averageRisk})`;
  return `Shortest travel time (${Math.round(route.durationSeconds / 60)} min)`;
}

function compareWithBest(route, best) {
  if (!best) return "";
  const severeDiff = Number((route.severeMiles - best.severeMiles).toFixed(1));
  if (severeDiff > 0) return `+${severeDiff} severe mi vs recommended`;
  const highDiff = Number((route.highMiles - best.highMiles).toFixed(1));
  if (highDiff > 0) return `+${highDiff} high-risk mi vs recommended`;
  const minutes = Math.round((route.durationSeconds - best.durationSeconds) / 60);
  if (minutes > 0) return `${minutes} min slower than recommended`;
  return "Not recommended";
}
