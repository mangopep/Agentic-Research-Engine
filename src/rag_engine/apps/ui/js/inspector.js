// The source inspector: the stored passage behind a citation, its place in the paper, and what the answer
// relies on, marked. Text comes from the server and is shown as text.
import { h, icon, clear, fill } from "./dom.js";
import { call, problem } from "./api.js";

let element = null;
let opener = null;
let scrim = null;

const NUMBER = /\d[\d,]*(?:\.\d+)?%?/g;

/** The passage text as nodes, with the numbers that the answer also states marked. */
function marked(text, needles) {
  const wanted = new Set(needles);
  const frag = document.createDocumentFragment();
  let last = 0;
  for (const m of text.matchAll(NUMBER)) {
    const plain = m[0].replace(/,/g, "").replace(/%$/, "");
    if (!wanted.has(plain)) continue;
    frag.append(text.slice(last, m.index), h("mark", {}, m[0])); last = m.index + m[0].length;
  }
  frag.append(text.slice(last));
  return frag;
}
export const numbersIn = (text) => [...text.matchAll(NUMBER)].map((m) => m[0].replace(/,/g, "").replace(/%$/, ""));

export function closeInspector() {
  element?.remove(); scrim?.remove(); element = scrim = null;
  document.removeEventListener("keydown", onKey);
  if (opener?.isConnected) opener.focus();
  opener = null;
}
function onKey(e) { if (e.key === "Escape") { e.stopPropagation(); closeInspector(); } }

export async function openInspector(cite, { claim = "", trigger = null } = {}) {
  closeInspector();
  opener = trigger || document.activeElement;
  const body = h("div", { class: "inspector-body" }, h("div", { class: "skeleton" }), h("div", { class: "skeleton" }), h("div", { class: "skeleton" }));
  const close = h("button", { class: "icon-btn", type: "button", "aria-label": "Close source", onclick: closeInspector }, icon("x"));
  element = h("aside", { class: "inspector", role: "dialog", "aria-modal": "false", "aria-labelledby": "inspector-title" },
    h("div", { class: "inspector-head" }, h("h2", { id: "inspector-title", class: "inspector-label" }, "Source"), close), body);
  scrim = h("div", { class: "scrim", onclick: closeInspector });
  document.body.append(scrim, element);
  document.addEventListener("keydown", onKey);
  close.focus();

  const where = [cite.section, cite.page_start && (cite.page_end && cite.page_end !== cite.page_start ? `pages ${cite.page_start}–${cite.page_end}` : `page ${cite.page_start}`)].filter(Boolean).join(" · ");
  const head = [h("h3", {}, cite.title || cite.external_id), where && h("p", { class: "muted small" }, where)];
  try {
    const response = await call(`/v1/passages/${encodeURIComponent(cite.chunk_id)}`);
    if (!response.ok) { fill(body, ...head, h("div", { class: "notice err" }, await problem(response))); return; }
    const p = await response.json();
    const facts = [["Source", `${p.source} ${p.external_id}`], p.version_id && ["Version", p.version_id.slice(0, 8)], p.licence && ["Licence", p.licence], p.attribution && ["Credit", p.attribution]].filter(Boolean);
    fill(body,
      ...head,
      p.numbers_unverified && h("div", { class: "notice warn" }, "This passage was read from a scan. Its digits may be wrong, so no number from it is used in answers."),
      p.text != null
        ? h("blockquote", { class: "passage" }, marked(p.text, numbersIn(claim)))
        : h("div", { class: "notice" }, "The text of this passage is not shown because its licence does not allow quoting it. The place it comes from is given above."),
      claim && h("p", { class: "small muted" }, "Numbers the answer states are marked in the passage."),
      h("dl", { class: "kv" }, facts.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
    );
  } catch (error) {
    if (error.name !== "Unauthorised") fill(body, ...head, h("div", { class: "notice err" }, error.message));
  }
}
