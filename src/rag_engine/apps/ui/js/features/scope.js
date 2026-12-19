// Which papers a question is about: everything in a collection, or the ones chosen. Shown only when asked for.
import { h, icon, clear } from "../dom.js";
import { json } from "../api.js";
import { state } from "../store.js";

export async function loadPapers() {
  state.docs = [];
  if (!state.collectionId) return;
  const body = await json(`/v1/collections/${state.collectionId}/documents?limit=200`);
  state.docs = body.documents.filter((d) => d.state === "searchable");
  const ids = new Set(state.docs.map((d) => d.id));
  state.chosen = new Set([...state.chosen].filter((id) => ids.has(id)));
}

export const collectionName = () => state.collections.find((c) => c.id === state.collectionId)?.name || null;

/** A filterable list of searchable papers with check boxes bound to `state.chosen`. */
export function paperList(onChange, { max = 200 } = {}) {
  const list = h("div", { role: "group", "aria-label": "Papers" });
  const filter = h("input", { type: "search", placeholder: "Filter papers", "aria-label": "Filter papers", oninput: draw });
  function draw() {
    const needle = filter.value.trim().toLowerCase();
    clear(list);
    const shown = state.docs.filter((d) => !needle || d.title.toLowerCase().includes(needle) || d.external_id.toLowerCase().includes(needle)).slice(0, max);
    if (!state.docs.length) list.append(h("p", { class: "muted small" }, "No searchable papers in this collection yet."));
    for (const d of shown) {
      const box = h("input", { type: "checkbox", checked: state.chosen.has(d.id), onchange: () => { box.checked ? state.chosen.add(d.id) : state.chosen.delete(d.id); onChange(); } });
      list.append(h("label", { class: "pick" }, box, h("span", {}, d.title || d.external_id)));
    }
  }
  draw();
  return { el: h("div", {}, h("label", { class: "field" }, icon("search"), filter), list), redraw: draw };
}

/** The chip under the composer and the small panel it opens. */
export function scopeControl(onChange) {
  const label = h("span", { class: "chip-label" });
  const button = h("button", { class: "chip", type: "button", "aria-haspopup": "dialog", "aria-expanded": "false", onclick: toggle }, icon("scope"), label);
  const wrap = h("span", { class: "anchor" }, button);
  let panel = null;

  function sync() {
    const n = state.chosen.size;
    label.textContent = n ? `${n} paper${n === 1 ? "" : "s"}` : collectionName() || "No collection";
  }
  function close() { panel?.remove(); panel = null; button.setAttribute("aria-expanded", "false"); document.removeEventListener("pointerdown", outside, true); }
  function outside(e) { if (panel && !wrap.contains(e.target)) close(); }
  async function toggle() {
    if (panel) { close(); return; }
    const select = h("select", { class: "select", "aria-label": "Collection", onchange: async () => { state.collectionId = select.value; state.chosen.clear(); await loadPapers(); list.redraw(); sync(); onChange?.(); } },
      state.collections.map((c) => h("option", { value: c.id, selected: c.id === state.collectionId }, `${c.name} (${c.searchable} searchable)`)));
    const list = paperList(() => { sync(); onChange?.(); });
    panel = h("div", { class: "popover scope-panel", role: "dialog", "aria-label": "Choose what to search" },
      h("p", { class: "muted small" }, "Search all papers in a collection, or tick the ones you want."),
      state.collections.length > 1 && select, list.el,
      h("div", { class: "row between" }, h("button", { class: "link-btn small", type: "button", onclick: () => { state.chosen.clear(); list.redraw(); sync(); onChange?.(); } }, "Clear choice"), h("button", { class: "btn small", type: "button", onclick: close }, "Done")));
    wrap.append(panel); button.setAttribute("aria-expanded", "true");
    document.addEventListener("pointerdown", outside, true);
    panel.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); close(); button.focus(); } });
    panel.querySelector("input")?.focus();
  }
  sync();
  return { el: wrap, sync };
}
