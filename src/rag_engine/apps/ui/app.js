// Entry point: sign-in, the shell, and the routes. The interface shows what the API returns and nothing
// else; text from papers and models is only ever put on the page as text, never as markup.
import { h, icon, mark, clear, fill } from "./js/dom.js";
import { onSignedOut } from "./js/api.js";
import { session, prefs, setPref, state, history as saved } from "./js/store.js";
import { applyTheme } from "./js/theme.js";
import { initTooltips } from "./js/tooltip.js";
import { createSidebar, WORKSPACES } from "./js/sidebar.js";
import { openPalette } from "./js/palette.js";
import { jumpButton, remember, restore } from "./js/scroll.js";
import { refreshCollections } from "./js/data.js";
import { loadPapers } from "./js/features/scope.js";
import { researchView } from "./js/features/research.js";
import { compareView } from "./js/features/compare.js";
import { libraryView } from "./js/features/library.js";
import { ingestionView } from "./js/features/ingestion.js";
import { reviewView } from "./js/features/review.js";
import { healthView } from "./js/features/health.js";
import { settingsView } from "./js/features/settings.js";

const root = document.getElementById("root");
const narrow = () => matchMedia("(max-width: 960px)").matches;
applyTheme(); initTooltips();

function signIn(message) {
  document.title = "Sign in · Agentic Research Engine";
  const input = h("input", { id: "token", type: "password", autocomplete: "off", required: true, minLength: 8 });
  const error = h("p", { class: "notice err", role: "alert", hidden: !message }, message || "");
  const form = h("form", { class: "signin", onsubmit: async (e) => {
    e.preventDefault(); session.token = input.value.trim(); input.value = "";
    // Not through call(): a refused token here is a wrong token, not a session that ended.
    const ok = await fetch("/v1/collections", { headers: { Authorization: `Bearer ${session.token}` } }).then((r) => r.ok).catch(() => false);
    if (ok) start(); else { session.token = ""; error.hidden = false; error.textContent = "That token was not accepted."; }
  } }, h("div", {}, h("div", { class: "wordmark" }, mark(), "Agentic Research Engine"), h("h1", {}, "Sign in"), h("p", { class: "muted" }, "Enter the access token of this installation. It is kept in this browser tab only.")),
    h("label", { for: "token" }, "Access token", input), error, h("button", { class: "btn primary", type: "submit" }, "Continue"));
  fill(root, h("div", {}, form)); input.focus();
}

async function start() {
  try { await refreshCollections(); await loadPapers(); } catch (e) { if (e.name === "Unauthorised") return; }
  build();
}

function build() {
  const shell = h("div", { class: "app", "data-sidebar": narrow() || prefs.sidebar === "closed" ? "closed" : "open" });
  const setSidebar = (open) => { shell.dataset.sidebar = open ? "open" : "closed"; if (!narrow()) setPref("sidebar", open ? "open" : "closed"); toggle.setAttribute("aria-expanded", String(open)); };
  const toggleSidebar = () => setSidebar(shell.dataset.sidebar !== "open");
  const go = (path) => { location.hash = `#/${path}`; };
  const signOut = () => { session.token = ""; signIn(""); };
  const palette = () => openPalette({ go, newResearch: () => { go("research"); research.reset(); }, toggleSidebar, signOut });

  const research = researchView({ greeting: "What would you like to know?", hint: "Ask about the papers in your library. Answers cite their sources, and every number is checked against them.", placeholder: "Ask a question about your papers" });
  const views = {
    research: { title: "Research", view: research }, compare: { title: "Compare", view: compareView() }, library: { title: "Library", view: libraryView() },
    ingestion: { title: "Ingestion", view: ingestionView() }, review: { title: "Review", view: reviewView() }, health: { title: "Health", view: healthView() },
    settings: { title: "Settings", view: settingsView({ signOut }) },
  };
  const sidebar = createSidebar({ go, newResearch: () => { go("research"); research.reset(); if (narrow()) setSidebar(false); }, toggle: toggleSidebar, openPalette: palette });
  const toggle = h("button", { class: "icon-btn", type: "button", "aria-label": "Toggle sidebar", "aria-controls": "sidebar", "aria-expanded": String(shell.dataset.sidebar === "open"), "data-tip": "Toggle sidebar", onclick: toggleSidebar }, icon("sidebar"));
  const title = h("div", { class: "title" });
  const paletteButton = h("button", { class: "btn quiet small", type: "button", "aria-label": "Search and commands", onclick: palette }, icon("search"), h("span", { class: "kbd" }, /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘K" : "Ctrl K"));
  const stage = h("main", { class: "stage", id: "main", tabIndex: -1 });
  for (const [id, v] of Object.entries(views)) { v.box = h("div", { class: "view", "data-view": id, hidden: true }, v.view.el); stage.append(v.box); }
  fill(root, h("a", { class: "skip", href: "#main" }, "Skip to content"), shell);
  shell.append(jumpButton(), sidebar.el, h("div", { class: "scrim for-sidebar", onclick: () => setSidebar(false) }), h("div", { class: "main" }, h("header", { class: "topbar" }, toggle, title, paletteButton), stage));

  let shown = "", shownKey = "";
  async function route() {
    if (shownKey) remember(shownKey);
    const [, id = "research", extra] = /^#\/([a-z]+)(?:\/(.+))?$/.exec(location.hash)?.slice(0) || [];
    const name = views[id] ? id : "research";
    if (shown && shown !== name) await views[shown].view.hide?.();
    for (const [k, v] of Object.entries(views)) v.box.hidden = k !== name;
    stage.classList.toggle("wide", false);
    shown = name;
    sidebar.mark(name, name === "research" || name === "compare" ? extra : "");
    if (name === "research") { if (extra) research.open(extra); else research.sync(); await updateNote(); }  // no id: keep the conversation on screen
    else if (name === "compare") { if (extra) views.compare.view.open(extra); await views.compare.view.show(); }
    else await views[name].view.show?.();
    const conv = extra ? saved.find(extra) : null;
    title.textContent = conv ? conv.title : views[name].title;
    document.title = `${conv ? conv.title : views[name].title} · Agentic Research Engine`;
    if (narrow()) setSidebar(false);
    shownKey = `${name}/${extra || ""}`; restore(shownKey);
    if (name === "research") research.focus(); else stage.focus({ preventScroll: true });
  }
  async function updateNote() {
    const has = state.collections.some((c) => c.searchable > 0);
    research.note(has ? null : h("p", { class: "notice warn" }, "Your library has no searchable papers yet. ", h("a", { href: "#/library" }, "Add a paper"), " to start."));
  }
  window.addEventListener("hashchange", route);
  const vv = window.visualViewport;
  if (vv) { const keyboard = () => document.documentElement.style.setProperty("--kb", `${Math.max(0, window.innerHeight - vv.height - vv.offsetTop)}px`); vv.addEventListener("resize", keyboard); vv.addEventListener("scroll", keyboard); }
  document.addEventListener("keydown", (e) => {
    const mod = e.metaKey || e.ctrlKey;
    if (mod && e.key.toLowerCase() === "k") { e.preventDefault(); palette(); }
    else if (mod && e.key.toLowerCase() === "b") { e.preventDefault(); toggleSidebar(); }
  });
  route();
}

onSignedOut(() => signIn("Your session ended. Please sign in again."));
if (session.token) start().catch(() => signIn("")); else signIn("");
