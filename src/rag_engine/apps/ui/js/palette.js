// Global search and commands (Cmd or Ctrl + K): go anywhere, change theme or passage check, reopen a
// conversation, open a paper, or search the passages themselves.
import { h, clear, fill } from "./dom.js";
import { history, state, prefs, setPref } from "./store.js";
import { THEMES, chooseTheme } from "./theme.js";
import { WORKSPACES } from "./sidebar.js";
import { json, post } from "./api.js";
import { openInspector } from "./inspector.js";

let wrap = null, opener = null;
export function closePalette() {
  wrap?.remove(); wrap = null; document.removeEventListener("keydown", trap, true);
  if (opener?.isConnected) opener.focus();
}
function trap(e) { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closePalette(); } }

export function openPalette({ go, newResearch, toggleSidebar, signOut, refreshTheme }) {
  if (wrap) return;
  opener = document.activeElement;
  const input = h("input", { type: "text", role: "combobox", "aria-expanded": "true", "aria-controls": "palette-list", "aria-label": "Search and commands", placeholder: "Search papers, conversations and commands", autocomplete: "off", spellcheck: false });
  const list = h("ul", { id: "palette-list", role: "listbox", "aria-label": "Results" });
  wrap = h("div", { class: "palette-wrap", onpointerdown: (e) => { if (e.target === wrap) closePalette(); } }, h("div", { class: "palette", role: "dialog", "aria-modal": "true", "aria-label": "Search and commands" }, input, list));
  document.body.append(wrap); document.addEventListener("keydown", trap, true);
  input.focus();

  const act = (fn) => () => { closePalette(); fn(); };
  const commands = [
    { g: "Go to", t: "Research", run: act(() => go("research")) },
    ...WORKSPACES.map((w) => ({ g: "Go to", t: w.name, run: act(() => go(w.id)) })),
    { g: "Do", t: "New research", run: act(newResearch) }, { g: "Do", t: "Toggle sidebar", run: act(toggleSidebar) },
    ...["fast", "precise", "off"].map((m) => ({ g: "Passage check", t: { fast: "Quick", precise: "Careful", off: "Off" }[m], hint: prefs.mode === m ? "current" : "", run: act(() => setPref("mode", m)) })),
    { g: "Theme", t: "Match system", run: act(() => { chooseTheme("system"); refreshTheme?.(); }) },
    ...THEMES.map((t) => ({ g: "Theme", t: t.name, hint: prefs.theme === t.id ? "current" : t.mode, run: act(() => { chooseTheme(t.id); refreshTheme?.(); }) })),
    { g: "Account", t: "Sign out", run: act(signOut) },
  ];
  const conversations = history.list().slice(0, 30).map((c) => ({ g: "Conversations", t: c.title, hint: c.kind === "compare" ? "comparison" : "", run: act(() => go(`${c.kind === "compare" ? "compare" : "research"}/${c.id}`)) }));
  let papers = state.docs.map((d) => ({ g: "Papers", t: d.title || d.external_id, hint: d.external_id, run: act(() => go("library")) }));
  let found = null, active = 0, items = [];

  async function searchPassages(q) {
    fill(list, h("li", { class: "group" }, "Searching…"));
    try {
      const r = await post("/v1/search", { question: q, top_k: 8, collection: state.collections.find((c) => c.id === state.collectionId)?.name || null, rerank: false });
      found = r.results.map((p) => ({ g: "Passages", t: p.title || p.external_id, hint: p.section || "", run: act(() => openInspector({ ...p, chunk_id: p.chunk_id }, { trigger: opener })) }));
      if (!found.length) found = [{ g: "Passages", t: "No passages matched.", run: () => {} }];
    } catch (e) { found = [{ g: "Passages", t: e.name === "Unauthorised" ? "Sign in again" : e.message, run: () => {} }]; }
    draw();
  }
  function build() {
    const q = input.value.trim().toLowerCase();
    if (found) return found;
    const match = (i) => !q || i.t.toLowerCase().includes(q) || (i.g.toLowerCase().includes(q));
    const rows = [...conversations, ...papers, ...commands].filter(match).slice(0, 40);
    if (q.length >= 3) rows.push({ g: "Search", t: `Search passages for “${input.value.trim()}”`, hint: "Enter", run: () => searchPassages(input.value.trim()), keep: true });
    return rows;
  }
  function draw() {
    items = build(); active = Math.min(active, Math.max(0, items.length - 1));
    clear(list);
    let group = "";
    items.forEach((it, i) => {
      if (it.g !== group) { group = it.g; list.append(h("li", { class: "group", role: "presentation" }, group)); }
      list.append(h("li", { role: "option", id: `po-${i}`, "aria-selected": String(i === active), onclick: () => it.run(), onpointermove: () => { if (active !== i) { active = i; mark(); } } }, h("span", {}, it.t), it.hint && h("span", { class: "hint" }, it.hint)));
    });
    if (!items.length) list.append(h("li", { class: "group" }, "Nothing found"));
    input.setAttribute("aria-activedescendant", items.length ? `po-${active}` : "");
  }
  function mark() { list.querySelectorAll("[role=option]").forEach((o, i) => o.setAttribute("aria-selected", String(i === active))); input.setAttribute("aria-activedescendant", `po-${active}`); list.querySelector(`#po-${active}`)?.scrollIntoView({ block: "nearest" }); }
  input.addEventListener("input", () => { found = null; active = 0; draw(); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); active = Math.min(active + 1, items.length - 1); mark(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); active = Math.max(active - 1, 0); mark(); }
    else if (e.key === "Enter") { e.preventDefault(); items[active]?.run(); }
  });
  draw();
  if (!papers.length && state.collectionId) json(`/v1/collections/${state.collectionId}/documents?limit=200`).then((b) => { papers = b.documents.filter((d) => d.state === "searchable").map((d) => ({ g: "Papers", t: d.title || d.external_id, hint: d.external_id, run: act(() => go("library")) })); if (wrap && !found) draw(); }).catch(() => {});
}
