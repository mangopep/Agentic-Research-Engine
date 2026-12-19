// Tiny DOM helpers. Text is only ever added as text nodes, never parsed as markup.
export function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === "class") el.className = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key in el && !key.includes("-")) el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...kids.flat(Infinity).filter((k) => k != null && k !== false));
  return el;
}

export const $ = (selector, root = document) => root.querySelector(selector);
export const clear = (el) => { el.replaceChildren(); return el; };
/** Replaces the children, skipping anything that is not a node or text (false, null, ""). */
export function fill(el, ...kids) { el.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false && k !== "")); return el; }

const NS = "http://www.w3.org/2000/svg";
const PATHS = {
  plus: "M12 5v14M5 12h14", search: "M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14zM20 20l-4-4",
  sidebar: "M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM9 4v16",
  book: "M4 5a2 2 0 0 1 2-2h12v16H6a2 2 0 0 0-2 2zM4 19V5M8 7h6", columns: "M4 4h6v16H4zM14 4h6v16h-6z",
  pulse: "M3 12h4l3-8 4 16 3-8h4", bars: "M5 20v-8M12 20V5M19 20v-5", shield: "M12 3l8 3v6c0 4.5-3.200 8-8 9-4.800-1-8-4.500-8-9V6zM9 12l2 2 4-4",
  sliders: "M4 7h9M17 7h3M4 17h3M11 17h9M15 5v4M9 15v4", x: "M6 6l12 12M18 6L6 18", up: "M12 19V5M5 12l7-7 7 7",
  stop: "M8 7h8a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1H8a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1z", chevron: "M9 6l6 6-6 6",
  check: "M5 12l5 5 9-10", upload: "M12 16V4M7 9l5-5 5 5M4 20h16", file: "M6 3h8l4 4v14H6zM14 3v4h4",
  refresh: "M20 11a8 8 0 1 0-2.300 5.700M20 5v6h-6", logout: "M15 4h4v16h-4M10 8l-4 4 4 4M6 12h10", scope: "M4 6h16M7 12h10M10 18h4",
  trash: "M5 7h14M9 7V4h6v3M7 7l1 13h8l1-13",
};
export function icon(name, label) {
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("class", "icon");
  if (label) { svg.setAttribute("role", "img"); svg.setAttribute("aria-label", label); } else svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(NS, "path"); path.setAttribute("d", PATHS[name] || ""); svg.append(path);
  return svg;
}

export function mark() {
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("class", "mark"); svg.setAttribute("aria-hidden", "true");
  const ring = document.createElementNS(NS, "circle");
  for (const [k, v] of Object.entries({ cx: 11, cy: 12, r: 7.500, fill: "none", stroke: "currentColor", "stroke-width": 1.700 })) ring.setAttribute(k, v);
  const dot = document.createElementNS(NS, "circle");
  for (const [k, v] of Object.entries({ cx: 18.500, cy: 5.500, r: 2.600, fill: "var(--accent)" })) dot.setAttribute(k, v);
  svg.append(ring, dot);
  return svg;
}

export const when = (iso) => {
  const d = new Date(iso); if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
};
