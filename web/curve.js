export const fahrenheit = (c, round = Math.round) => round((c * 9) / 5 + 32);
export const rateF = (c) => Math.round((c * 9) / 5);
const hundredths = (n) => Math.round(n * 100) / 100;
export const celsius = (f) => hundredths(((f - 32) * 5) / 9);
export const rateC = (f) => hundredths((f * 5) / 9);
export const delta = (wanted, current) => hundredths(celsius(wanted) - current);
export const degrees = (c, round) =>
  (c == null ? "—" : fahrenheit(c, round).toLocaleString("en-US") + "°F");
export const rate = (s) => (s.rate_c_per_h == null ? "Full speed" : rateF(s.rate_c_per_h) + "°F/h");
export function duration(seconds) {
  if (seconds == null) return "—";
  if (seconds < 60) return Math.round(seconds) + " s";
  const m = Math.round(seconds / 60);
  return m < 60 ? m + " min" : Math.floor(m / 60) + "h " + String(m % 60).padStart(2, "0") + "m";
}

export function schedule(plan, start = 20, first = 1) {
  let t = 0,
    c = start;
  const points = [[0, c]];
  for (const step of plan.slice(first - 1)) {
    t += (Math.abs(step.target_c - c) * 3600) / (step.rate_c_per_h ?? 200);
    c = step.target_c;
    points.push([t, c]);
    if (step.hold_s) {
      t += step.hold_s;
      points.push([t, c]);
    }
  }
  return { points, total: t, peak: Math.max(...points.map((p) => p[1])) };
}

export function lines(samples) {
  const result = [];
  let line;
  for (const point of samples) {
    if (point[1] == null) {
      line = null;
      continue;
    }
    if (!line || point[0] - line.at(-1)[0] > 30) {
      line = [];
      result.push(line);
    }
    line.push(point);
  }
  return result;
}

// Reduce dense traces only after splitting gaps. Keep each pixel's extremes.
function path(line, x, y) {
  let d = "",
    i = 0;
  while (i < line.length) {
    let lo = i,
      hi = i;
    const pixel = Math.floor(x(line[i][0]));
    while (++i < line.length && Math.floor(x(line[i][0])) === pixel) {
      if (line[i][1] < line[lo][1]) lo = i;
      if (line[i][1] > line[hi][1]) hi = i;
    }
    for (const index of lo === hi ? [lo] : [Math.min(lo, hi), Math.max(lo, hi)]) {
      const [t, c] = line[index];
      d += (d ? "L" : "M") + x(t).toFixed(2) + " " + y(c).toFixed(2);
    }
  }
  return d;
}

function draw(svg, plan, samples, current) {
  const w = svg.clientWidth,
    h = svg.clientHeight;
  if (!w || !h) return;
  svg.replaceChildren();
  function add(tag, attrs, text = "") {
    const el = document.createElementNS(svg.namespaceURI, tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
    el.textContent = text;
    svg.append(el);
  }
  const total = Math.max(plan.total, samples?.at(-1)?.[0] ?? 0, current?.[0] ?? 0, 1);
  let peak = plan.peak;
  for (const [, c] of samples ?? []) if (c != null) peak = Math.max(peak, c);
  const max = fahrenheit(Math.max(peak, current?.[1] ?? peak));
  const step = [25, 50, 100, 200, 250, 500, 1000].find((n) => n * 5 >= max) ?? 2000;
  const high = Math.ceil(max / step) * step;
  const x = (t) => 42 + (t / total) * (w - 58);
  const axis = (f) => h - 24 - ((h - 38) * f) / high;
  const y = (c) => axis((c * 9) / 5 + 32);
  for (let f = 0; f <= high; f += step * (h < 130 ? 2 : 1)) {
    add("path", { d: `M42 ${axis(f)}H${w - 16}`, class: "grid" });
    add("text", { x: 34, y: axis(f) + 4, "text-anchor": "end" }, f.toLocaleString("en-US"));
  }
  const tick =
    [1, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 14400, 21600, 43200, 86400].find(
      (n) => total / n <= (w < 420 ? 4 : 7),
    ) ?? Math.ceil(total / 4);
  for (let t = 0; t <= total; t += tick)
    add(
      "text",
      { x: x(t), y: h - 4, "text-anchor": "middle" },
      tick >= 3600 ? t / 3600 + "h" : tick >= 60 ? t / 60 + "m" : t + "s",
    );
  add("path", { d: path(plan.points, x, y), class: samples ? "planned" : "preview-line" });
  if (!samples) {
    for (const [t, c] of plan.points.slice(1))
      add("circle", { cx: x(t), cy: y(c), r: 3.5, fill: "var(--teal)" });
    return;
  }
  for (const line of lines(samples)) {
    const d = path(line, x, y);
    if (line.length === 1)
      add("circle", { cx: x(line[0][0]), cy: y(line[0][1]), r: 2, fill: "var(--heat)" });
    else {
      add("path", { d: d + `V${axis(0)}H${x(line[0][0])}Z`, fill: "#ed92651c" });
      add("path", { d, class: "measured" });
    }
  }
  if (current) {
    const [t, c] = current;
    add("path", { d: `M${x(t)} ${y(c)}V${axis(0)}`, class: "marker" });
    add("circle", {
      cx: x(t),
      cy: y(c),
      r: 5.5,
      fill: "var(--heat)",
      stroke: "white",
      "stroke-width": 2,
    });
  }
}

export function curve(plan, samples, current) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "plot");
  svg.setAttribute("role", "img");
  svg.setAttribute(
    "aria-label",
    (samples ? "Measured and planned" : "Planned") + " °F over elapsed time",
  );
  new ResizeObserver(() => draw(svg, plan, samples, current)).observe(svg);
  return svg;
}
