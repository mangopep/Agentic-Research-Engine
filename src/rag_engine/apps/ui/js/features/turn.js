// One question and its answer, built from what the server sent: streamed claims while it writes, the checked
// record when it is done. Nothing here is invented; a stage is shown only when the server reports it.
import { h, icon } from "../dom.js";
import { post } from "../api.js";
import { openInspector } from "../inspector.js";
import { toast } from "../toast.js";

const STAGES = { waiting: "Waiting for the model", retrieving: "Finding passages", generating: "Writing", verifying: "Checking citations and numbers", correcting: "Correcting a sentence" };
const STATUS = {
  verified: ["ok", "Checked against the sources"], repaired: ["ok", "Checked after one correction"], partial: ["warn", "Partly shown"],
  insufficient_evidence: ["warn", "Not enough evidence in these papers"], unverified: ["err", "Withheld: it did not pass the checks"],
  needs_clarification: ["warn", "Which study do you mean?"],
};
const place = (c) => [c.section, c.page_start && (c.page_end && c.page_end !== c.page_start ? `pp. ${c.page_start}–${c.page_end}` : `p. ${c.page_start}`)].filter(Boolean).join(", ");
const CITE = /\s*\[(\d+(?:\s*[,;]\s*\d+)*)\]/g;

const passed = (a) => a.status === "verified" || a.status === "repaired" || a.status === "partial";
// Never "verified" for words that merely appear in a passage: say what was checked.
function statusWords(a, words) {
  if (!passed(a)) return words;
  return a.support === "meaning_checked"
    ? `${words}: numbers, citations and meaning`
    : "Numbers and citations match the sources; meaning was not checked";
}

export function turnView(question, { onRetry, onStudy } = {}) {
  const dot = h("span", { class: "dot live" });
  const label = h("span", {}, "Starting");
  const status = h("div", { class: "status-line", role: "status" }, dot, label);
  const text = h("div", { class: "answer" });
  const notes = h("div", { class: "grid-gap" });
  const rest = h("div", { class: "grid-gap" });
  const el = h("section", { class: "turn", "aria-label": question }, h("h2", { class: "question" }, question), status, notes, text, rest);
  let citations = [];

  const setStatus = (kind, words) => { dot.className = `dot ${kind}`; label.textContent = words; };

  function addClaim(claim) {
    const p = h("p", {}, claim.text.replace(CITE, ""));
    for (const n of claim.citations) {
      const c = citations.find((x) => x.number === n); if (!c) continue;
      const tip = `${c.title || c.external_id}${place(c) ? ", " + place(c) : ""}${c.numbers_unverified ? ", numbers not verified (scan)" : ""}`;
      const b = h("button", { class: `cite${c.numbers_unverified ? " warn" : ""}`, type: "button", "data-tip": tip, "aria-label": `Source ${n}: ${tip}`, "aria-expanded": "false",
        onclick: () => { document.querySelectorAll(".cite[aria-expanded=true]").forEach((x) => x.setAttribute("aria-expanded", "false")); b.setAttribute("aria-expanded", "true"); openInspector(c, { claim: claim.text, trigger: b }); } }, String(n));
      p.append(b);
    }
    text.append(p);
  }

  function sources() {
    if (!citations.length) return null;
    return h("div", {}, h("div", { class: "group-label" }, "Sources"),
      h("div", { class: "sources" }, citations.map((c) => h("button", { class: "source", type: "button", onclick: (e) => openInspector(c, { trigger: e.currentTarget }) },
        h("span", { class: "n" }, String(c.number)),
        h("span", {}, h("div", { class: "t" }, c.title || c.external_id), h("div", { class: "w" }, [place(c), c.numbers_unverified && "numbers not verified (scan)"].filter(Boolean).join(", ") || c.external_id))))));
  }

  function feedback(trace) {
    const done = h("span", { class: "muted small" }, "Thank you, noted.");
    const send = async (rating, b) => {
      try { await post(`/v1/answers/${encodeURIComponent(trace)}/feedback`, { rating }); b.parentElement.replaceChildren(done); }
      catch (e) { toast(e.message, { error: true }); }
    };
    return h("div", { class: "actions" }, h("span", { class: "muted small" }, "Was this useful?"),
      [["helpful", "Yes"], ["wrong", "Not right"], ["unsupported", "Not in the source"]].map(([r, t]) => h("button", { class: "btn quiet small", type: "button", onclick: (e) => send(r, e.currentTarget) }, t)));
  }

  function details(a) {
    const rows = [["Model", a.model], ["Prompt", a.prompt], ["Attempts", a.attempts], ["Passages read", a.retrieved], ["Time", a.seconds?.total != null ? `${a.seconds.total} s` : null], ["Trace", a.trace_id]].filter(([, v]) => v != null && v !== "");
    return h("details", { class: "more" }, h("summary", {}, icon("chevron"), "Details"), h("dl", { class: "kv" }, rows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, String(v))])));
  }

  const api = {
    el,
    stage(name) { setStatus("live", STAGES[name] || name); },
    sources(list) { citations = list; },
    claim: addClaim,
    finish(a) {
      citations = a.citations || citations;
      const [kind, words] = STATUS[a.status] || ["", a.status];
      setStatus(passed(a) && a.support !== "meaning_checked" ? "warn" : kind, statusWords(a, words));
      if (a.degraded) notes.append(h("div", { class: "notice warn" }, `The passages were not checked as asked (${a.degraded}). The answer is still checked against its sources.`));
      if (a.numbers_caution) notes.append(h("div", { class: "notice warn" }, "Some sources were read from a scan. Numbers from those passages are not stated, because they could not be verified."));
      if (a.status === "insufficient_evidence") text.replaceChildren(h("p", {}, a.text || "The papers searched do not answer this."));
      if (a.status === "needs_clarification") {
        // The server's own words and the papers' own titles, as text; one button per study asks again about that study alone.
        const lines = String(a.text || "").split("\n").filter(Boolean);
        text.replaceChildren(...lines.map((line) => h("p", {}, line)));
        if (onStudy) {
          notes.append(h("div", { class: "grid-gap" }, (a.citations || []).map((c) => h("button", { class: "btn small", type: "button", onclick: () => onStudy(c.document_id) }, `Ask about: ${c.title || c.external_id}`))));
        }
      }
      if (a.status === "unverified" || a.status === "partial") {
        notes.append(h("div", { class: `notice ${a.status === "unverified" ? "err" : "warn"}` },
          h("div", {}, a.status === "unverified" ? "The answer was withheld because it failed these checks:" : "Some sentences were removed because they failed these checks:"),
          h("ul", {}, (a.violations || []).map((v) => h("li", {}, v.detail)))));
      }
      rest.replaceChildren(...[sources(), a.trace_id && feedback(a.trace_id), details(a)].filter(Boolean));
    },
    fail(message) {
      setStatus("err", "Could not finish");
      notes.append(h("div", { class: "notice err" }, message, onRetry && h("div", {}, h("button", { class: "btn small", type: "button", onclick: onRetry }, "Try again"))));
    },
    stopped() {
      setStatus("warn", "Stopped");
      if (onRetry) notes.append(h("div", {}, h("button", { class: "btn small", type: "button", onclick: onRetry }, "Ask again")));
    },
    restore(record) {
      citations = record.citations || [];
      if (record.status !== "insufficient_evidence" && record.status !== "needs_clarification") for (const c of record.claims || []) addClaim(c);
      api.finish(record);
    },
  };
  return api;
}
