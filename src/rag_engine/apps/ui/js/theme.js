// The eight themes. Values live in css/tokens.css; this module only chooses one and remembers the choice.
import { prefs, setPref } from "./store.js";

export const THEMES = [
  { id: "aurora", name: "Aurora", mode: "dark", note: "Navy, violet and teal", swatch: ["#0a0f1f", "#111832", "#9a8bff", "#4fd1c5"] },
  { id: "pearl", name: "Pearl", mode: "light", note: "Warm white", swatch: ["#faf8f5", "#ffffff", "#3943c4", "#1d7f78"] },
  { id: "obsidian", name: "Obsidian", mode: "dark", note: "Near-black monochrome", swatch: ["#0a0a0b", "#131315", "#f2f2f3", "#a6a6ab"] },
  { id: "midnight", name: "Midnight", mode: "dark", note: "Deep blue, cool accents", swatch: ["#08111f", "#0f1c33", "#6aa9ff", "#8fd3ff"] },
  { id: "rosequartz", name: "Rose Quartz", mode: "light", note: "Blush and rose", swatch: ["#fbf5f5", "#fffdfd", "#a83a62", "#7d4b8a"] },
  { id: "emerald", name: "Emerald", mode: "dark", note: "Deep green and mint", swatch: ["#07130e", "#0d1f17", "#5fe0a6", "#9df0cc"] },
  { id: "paper", name: "Paper", mode: "light", note: "Warm, for reading", swatch: ["#f3eee3", "#fbf8f0", "#8a3a10", "#4a6a3a"] },
  { id: "cosmic", name: "Cosmic", mode: "dark", note: "Rich purple", swatch: ["#0f0a1e", "#1a1230", "#bb92ff", "#ff9fd0"] },
];

const query = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

export function resolve(pref) {
  if (THEMES.some((t) => t.id === pref)) return pref;
  return pref === "system" && query && !query.matches ? "pearl" : "aurora";
}

export function applyTheme(pref = prefs.theme) {
  const theme = THEMES.find((t) => t.id === resolve(pref));
  document.documentElement.dataset.theme = theme.id;
  document.documentElement.dataset.mode = theme.mode;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = getComputedStyle(document.documentElement).getPropertyValue("--bg").trim();
}

export function chooseTheme(pref) { setPref("theme", pref); applyTheme(pref); }
if (query) query.addEventListener("change", () => { if (prefs.theme === "system") applyTheme(); });
