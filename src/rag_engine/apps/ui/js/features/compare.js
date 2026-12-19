// Compare what chosen papers say about one question. Reuses the research view with the papers picker on top.
import { h } from "../dom.js";
import { researchView } from "./research.js";
import { paperList, loadPapers } from "./scope.js";
import { state } from "../store.js";

export function compareView() {
  const count = h("span", { class: "muted small", "aria-live": "polite" });
  const sync = () => { const n = state.chosen.size; count.textContent = n < 2 ? "Choose two to six papers" : n > 6 ? `${n} chosen: at most six` : `${n} papers chosen`; };
  const picker = paperList(sync);
  const top = h("div", { class: "section" }, h("div", { class: "row between" }, h("h2", {}, "Papers to compare"), count), h("div", { class: "pick-box" }, picker.el));
  const view = researchView({
    kind: "compare", persistent: true, endpoint: "/v1/compare", extraTop: top, scope: false,
    greeting: "Compare papers", hint: "Each paper is searched on its own, so one that says a lot cannot crowd out one that says little.",
    placeholder: "What do these papers say about…",
    requires: () => (state.chosen.size < 2 || state.chosen.size > 6 ? "Choose between two and six papers to compare." : null),
  });
  return { ...view, async show() { await loadPapers(); picker.redraw(); sync(); } };
}
