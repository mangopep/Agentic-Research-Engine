// Evaluation and feedback. Feedback is what people rated; evaluation runs are shown only if the server has
// stored any. Neither is invented: an empty list says it is empty.
import { h, clear, when, fill } from "../dom.js";
import { json } from "../api.js";

const RATING = { helpful: ["ok", "Useful"], wrong: ["err", "Not right"], unsupported: ["warn", "Not in the source"] };

export function reviewView() {
  const feedback = h("div", {});
  async function load() {
    fill(feedback, h("div", { class: "skeleton" }));
    try {
      const body = await json("/v1/feedback?limit=100");
      const rows = body.feedback || [];
      const counts = Object.fromEntries(Object.keys(RATING).map((k) => [k, rows.filter((r) => r.rating === k).length]));
      fill(feedback,
        h("div", { class: "stat-row" }, Object.entries(RATING).map(([k, [, label]]) => h("div", { class: "stat" }, h("div", { class: "v" }, String(counts[k])), h("div", { class: "l" }, label)))),
        rows.length ? h("div", { class: "list section" }, rows.map((r) => h("div", { class: "list-row" }, h("div", {}, h("div", { class: "t" }, r.note || "No note"), h("div", { class: "s" }, `${when(r.created_at)} ; trace ${r.trace_id}`)), h("span", { class: `badge ${RATING[r.rating]?.[0] || ""}` }, RATING[r.rating]?.[1] || r.rating))))
          : h("div", { class: "empty" }, h("h3", {}, "No feedback yet"), h("p", {}, "Ratings given under an answer appear here.")));
    } catch (e) { if (e.name !== "Unauthorised") fill(feedback, h("div", { class: "notice err" }, e.message, h("div", {}, h("button", { class: "btn small", type: "button", onclick: load }, "Try again")))); }
  }
  return {
    el: h("div", {}, h("div", { class: "page-head" }, h("h1", {}, "Review"), h("p", {}, "How answers were rated, and how the system is measured.")),
      h("h2", {}, "Feedback"), feedback,
      h("div", { class: "section" }, h("h2", {}, "Evaluation runs"), h("div", { class: "empty" }, h("h3", {}, "No runs are stored by this installation"), h("p", {}, "Retrieval and answer measurements are made with scripts/eval_retrieval.py and scripts/eval_answers.py; their reports are in test-logs. Showing them here needs the reports to be stored, which has not been built.")))),
    show: load,
  };
}
