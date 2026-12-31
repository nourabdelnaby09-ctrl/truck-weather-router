// Pure timing constants for the progressive (staggered) UI reveal.
// All animations are CSS-driven; these values set --reveal-delay via inline style.

export const REVEAL = Object.freeze({
  header: 0,
  formBase: 120,
  formStep: 80,
  formToggle: 600,
  cardBase: 120,
  cardStep: 150,
  polylineStep: 140,
  checkpointBase: 500,
  checkpointStep: 45,
  checkpointCap: 900,
  labelExtra: 120,
  corridor: 950,
  forecast: 1150,
  toolbar: 1300,
});

export function staggerDelay(index, step, base = 0, cap = Infinity) {
  return base + Math.min(Math.max(0, index) * step, cap);
}
