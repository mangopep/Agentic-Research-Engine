// The sidebar: new research, searchable history, and the quieter workspaces.
import { h, icon, mark, clear } from "./dom.js";
import { history } from "./store.js";

export const WORKSPACES = [
  { id: "compare", name: "Compare", icon: "columns" }, { id: "library", name: "Library", icon: "book" }, { id: "ingestion", name: "Ingestion", icon: "pulse" },
  { id: "review", name: "Review", icon: "bars" }, { id: "health", name: "Health", icon: "shield" }, { id: "settings", name: "Settings", icon: "sliders" },
];

export function createSidebar({ go, newResearch, toggle, openPalette }) {
  const list = h("nav", { class: "history", "aria-label": "Conversations" });
  const search = h("input", { type: "search", placeholder: "Search history", "aria-label": "Search history", oninput: drawHistory });
  const links = new Map();
  const workspaces = h("nav", { class: "sidebar-foot", "aria-label": "Workspaces" }, WORKSPACES.map((w) => {
    const a = h("a", { class: "nav-item", href: `#/${w.id}` }, icon(w.icon), h("span", { class: "label" }, w.name)); links.set(w.id, a); return a;
  }));
  const research = h("a", { class: "nav-item", href: "#/research", onclick: (e) => { e.preventDefault(); newResearch(); } }, icon("plus"), h("span", { class: "label" }, "New research"));
  links.set("research", research);
  const el = h("aside", { class: "sidebar", id: "sidebar", "aria-label": "Sidebar" },
    h("div", { class: "sidebar-head" }, h("a", { class: "wordmark", href: "#/research", "aria-label": "Agentic Research Engine, home" }, mark(), "Research Engine"), h("button", { class: "icon-btn", type: "button", "aria-label": "Close sidebar", "data-tip": "Close sidebar", onclick: toggle }, icon("sidebar"))),
    h("div", {}, research, h("button", { class: "nav-item", type: "button", onclick: openPalette }, icon("search"), h("span", { class: "label" }, "Search and commands"), h("span", { class: "kbd" }, /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘K" : "Ctrl K"))),
    h("div", { class: "sidebar-scroll" }, h("label", { class: "field" }, icon("search"), search), h("div", {}, h("div", { class: "group-label" }, "History"), list)),
    workspaces);

  let current = "";
  function drawHistory() {
    const needle = search.value.trim().toLowerCase();
    const all = history.list().filter((c) => !needle || c.title.toLowerCase().includes(needle) || c.turns.some((t) => t.q.toLowerCase().includes(needle)));
    clear(list);
    if (!all.length) { list.append(h("p", { class: "muted small" }, needle ? "No matching conversations." : "Your questions will appear here.")); return; }
    for (const c of all) {
      const a = h("a", { class: "nav-item", href: `#/${c.kind === "compare" ? "compare" : "research"}/${c.id}`, "aria-current": current === c.id ? "page" : null }, h("span", { class: "label" }, c.title));
      list.append(a);
    }
  }
  document.addEventListener("history-changed", drawHistory);
  drawHistory();
  return {
    el, drawHistory,
    mark(route, convId) {
      current = convId || "";
      for (const [id, a] of links) a.setAttribute("aria-current", id === route && !convId ? "page" : "false");
      drawHistory();
    },
  };
}
