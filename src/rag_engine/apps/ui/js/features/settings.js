// Appearance, the default passage check, stored history, and sign-out. Everything is local to this browser.
import { h, clear, fill } from "../dom.js";
import { THEMES, chooseTheme } from "../theme.js";
import { prefs, history } from "../store.js";
import { modeControl } from "./composer.js";
import { toast } from "../toast.js";

export function settingsView({ signOut }) {
  const grid = h("div", { class: "themes", role: "radiogroup", "aria-label": "Theme" });
  const options = [{ id: "system", name: "Match system", note: "Aurora in dark, Pearl in light", swatch: ["#0a0f1f", "#faf8f5", "#9a8bff", "#3943c4"] }, ...THEMES];
  function draw() {
    fill(grid, ...options.map((t) => {
      const b = h("button", { class: "theme-opt", type: "button", role: "radio", "aria-checked": String(prefs.theme === t.id), onclick: () => { chooseTheme(t.id); draw(); b.focus?.(); } },
        h("span", { class: "swatch" }, t.swatch.map((c) => { const s = h("span", {}); s.style.background = c; return s; })), h("span", {}, h("strong", {}, t.name), h("div", { class: "small muted" }, t.note)));
      return b;
    }));
  }
  draw();
  const modes = modeControl();
  const count = () => history.list().length;
  const hist = h("p", { class: "muted small" }, `${count()} saved conversations`);
  return {
    el: h("div", {}, h("div", { class: "page-head" }, h("h1", {}, "Settings")),
      h("div", { class: "section" }, h("h2", {}, "Appearance"), grid),
      h("div", { class: "section" }, h("h2", {}, "Passage check"), h("p", { class: "muted small" }, "The default for new questions. You can change it under any question."), h("div", {}, modes.el)),
      h("div", { class: "section" }, h("h2", {}, "History"), h("p", { class: "muted small" }, "Questions and answers are kept in this browser only, never on the server. Clearing removes them here."), hist,
        h("div", {}, h("button", { class: "btn small", type: "button", onclick: () => { history.clear(); document.dispatchEvent(new CustomEvent("history-changed")); hist.textContent = "0 saved conversations"; toast("History cleared."); } }, "Clear history"))),
      h("div", { class: "section" }, h("h2", {}, "Account"), h("div", {}, h("button", { class: "btn small", type: "button", onclick: signOut }, "Sign out")))),
    show() { draw(); modes.sync(); hist.textContent = `${count()} saved conversations`; },
  };
}
