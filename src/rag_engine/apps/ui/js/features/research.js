// The primary experience: ask, read, inspect the evidence. Keeps its own page alive while other
// workspaces are open, so an answer that is still being written is not lost.
import { h } from "../dom.js";
import { stream } from "../api.js";
import { prefs, state, history, newId } from "../store.js";
import { createComposer } from "./composer.js";
import { turnView } from "./turn.js";
import { before, after, setStreaming } from "../scroll.js";
import { collectionName } from "./scope.js";

const RENDER_LIMIT = 25; // a long conversation never puts more than this many answers in the page at once

export function researchView({ kind = "research", endpoint = "/v1/answers", greeting, hint, placeholder, extraTop, scope = true, requires, persistent = false } = {}) {
  const slot = h("div", {});
  const note = h("div", {});
  const welcome = h("div", { class: "welcome" }, h("h1", {}, greeting), hint && h("p", {}, hint), note, extraTop, slot);
  const thread = h("div", { class: "thread", "aria-live": "off" });
  const dock = h("div", { class: "dock" });
  const root = h("div", { class: "research" }, welcome, thread, dock);
  let conv = null, controller = null;

  const composer = createComposer({ placeholder, label: "Your question", scope, submitLabel: kind === "compare" ? "Compare" : "Ask", onSubmit: ask, onStop: () => controller?.abort() });
  const layout = () => {
    const empty = !conv || !conv.turns.length;
    welcome.hidden = !empty && !persistent; thread.hidden = empty;
    welcome.classList.toggle("compact", !empty);
    (empty ? slot : dock).append(composer.el);
  };
  layout();

  async function ask(question) {
    const problem = requires?.();
    if (problem) { notice(problem); return; }
    conv ||= { id: newId(), kind, title: question.slice(0, 80), turns: [], updated: Date.now() };
    layout();
    const turn = { q: question, mode: prefs.mode, record: null };
    const tv = turnView(question, { onRetry: () => ask(question), onStudy: (id) => { state.chosen = new Set([id]); ask(question); } });
    conv.turns.push(turn); layout();
    thread.append(tv.el); tv.el.scrollIntoView({ block: "start", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    composer.clear(); composer.busy(true);
    controller = new AbortController();
    const body = { question, collection: collectionName(), stream: true, rerank: prefs.mode === "off" ? false : prefs.mode };
    if (state.chosen.size) body.documents = [...state.chosen];
    let finished = false;
    try {
      setStreaming(true);
      const follow = (fn) => (d) => { before(); fn(d); after(); };
      await stream(endpoint, body, controller.signal, {
        status: follow((d) => tv.stage(d.stage)),
        sources: (d) => tv.sources(d.citations),
        claim: follow((d) => tv.claim(d)),
        done: follow((d) => { finished = true; turn.record = d; tv.finish(d); conv.updated = Date.now(); history.save({ ...conv, turns: conv.turns.filter((t) => t.record) }); document.dispatchEvent(new CustomEvent("history-changed")); }),
        error: follow((d) => { finished = true; tv.fail(`${d.detail || "The answer could not be written."} It is not complete.`); }),
      });
      if (!finished) tv.fail("The connection ended before the answer was finished, so it is not complete.");
    } catch (error) {
      if (error.name === "AbortError") tv.stopped();
      else if (error.name !== "Unauthorised") tv.fail(error.message);
    } finally { controller = null; setStreaming(false); composer.busy(false); composer.focus({ preventScroll: true }); }
  }

  function notice(message) { const tv = turnView("", {}); tv.fail(message); thread.append(tv.el); }

  return {
    el: root,
    open(id) {
      thread.replaceChildren();
      conv = id ? history.find(id) : null;
      if (id && !conv) conv = null;
      const turns = (conv?.turns || []).filter((x) => x.record);
      const draw = (list) => { for (const t of list) { const tv = turnView(t.q, { onRetry: () => ask(t.q), onStudy: (id) => { state.chosen = new Set([id]); ask(t.q); } }); tv.restore(t.record); thread.append(tv.el); } };
      let from = Math.max(0, turns.length - RENDER_LIMIT);
      if (from > 0) {
        const earlier = h("button", { class: "btn small", type: "button", onclick: () => { const next = Math.max(0, from - RENDER_LIMIT); const block = turns.slice(next, from); from = next; const mark = earlier.nextSibling; const tmp = document.createDocumentFragment(); for (const t of block) { const tv = turnView(t.q, { onRetry: () => ask(t.q) }); tv.restore(t.record); tmp.append(tv.el); } thread.insertBefore(tmp, mark); if (from === 0) earlier.remove(); } }, "Show earlier questions");
        thread.append(earlier);
      }
      draw(turns.slice(from));
      layout(); composer.sync(); if (!conv) composer.focus();
    },
    reset() { this.open(null); },
    focus: () => composer.focus({ preventScroll: true }),
    prefill(text) { composer.set(text); composer.focus(); },
    sync: () => composer.sync(),
    note: (node) => note.replaceChildren(...(node ? [node] : [])),
  };
}
