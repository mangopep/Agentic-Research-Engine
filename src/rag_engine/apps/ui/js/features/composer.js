// The composer: one quiet box. Enter sends, Shift+Enter adds a line, the choices stay out of the way.
import { h, icon } from "../dom.js";
import { prefs, setPref } from "../store.js";
import { scopeControl } from "./scope.js";

const MODES = [
  { id: "fast", label: "Quick", tip: "A small model re-reads the best passages. About a second." },
  { id: "precise", label: "Careful", tip: "A language model judges each passage. Slower, about a minute, most accurate." },
  { id: "off", label: "Off", tip: "No extra check. Fastest, least accurate." },
];

export function modeControl() {
  const buttons = MODES.map((m) => h("button", { type: "button", role: "radio", "data-tip": m.tip, "aria-checked": String(prefs.mode === m.id), onclick: () => choose(m.id) }, m.label));
  const el = h("div", { class: "segmented", role: "radiogroup", "aria-label": "Passage check" }, buttons);
  function choose(id) { setPref("mode", id); buttons.forEach((b, i) => b.setAttribute("aria-checked", String(MODES[i].id === id))); }
  el.addEventListener("keydown", (e) => {
    const i = MODES.findIndex((m) => m.id === prefs.mode);
    const next = e.key === "ArrowRight" ? i + 1 : e.key === "ArrowLeft" ? i - 1 : null;
    if (next != null && MODES[next]) { e.preventDefault(); choose(MODES[next].id); buttons[next].focus(); }
  });
  return { el, sync() { choose(prefs.mode); } };
}

export function createComposer({ placeholder, label, onSubmit, onStop, scope = true, mode = true, submitLabel = "Ask" }) {
  const area = h("textarea", { rows: 1, maxLength: 2000, placeholder, "aria-label": label, id: "question" });
  const send = h("button", { class: "send", type: "submit", "aria-label": submitLabel, "data-tip": `${submitLabel} (Enter)` }, icon("up"));
  const stop = h("button", { class: "send stop", type: "button", "aria-label": "Stop", "data-tip": "Stop", hidden: true, onclick: () => onStop?.() }, icon("stop"));
  const picker = scope ? scopeControl() : null;
  const modes = mode ? modeControl() : null;
  const bar = h("div", { class: "composer-bar" }, picker?.el, modes?.el, h("span", { class: "spacer" }), send, stop);
  const form = h("form", { class: "composer", onsubmit: (e) => { e.preventDefault(); submit(); } }, area, bar);

  const grow = () => { area.style.height = "auto"; area.style.height = `${area.scrollHeight}px`; };
  function submit() { const q = area.value.trim(); if (!q || send.disabled) return; onSubmit(q); }
  area.addEventListener("input", grow);
  area.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
  return {
    el: form,
    focus: () => area.focus(),
    clear: () => { area.value = ""; grow(); },
    set: (v) => { area.value = v; grow(); },
    busy(on) { send.hidden = on; stop.hidden = !on; area.readOnly = on; if (on) stop.focus(); },
    sync() { picker?.sync(); modes?.sync(); },
  };
}
