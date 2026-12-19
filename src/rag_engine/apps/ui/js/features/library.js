// Papers: add your own, see what is searchable. States are the server's; nothing is shown as done early.
import { h, icon, clear, when, fill } from "../dom.js";
import { json, call, problem } from "../api.js";
import { state } from "../store.js";
import { toast } from "../toast.js";
import { refreshCollections } from "../data.js";

const BADGE = { searchable: ["ok", "Searchable"], failed: ["err", "Failed"], processing: ["warn", "Processing"] };

export function documentRow(d) {
  const [kind, text] = BADGE[d.state] || ["", d.state];
  const facts = [`${d.source} ${d.external_id}`, `${d.chunks} passages`, d.updated_at && `updated ${when(d.updated_at)}`, d.numbers_unverified_chunks && `${d.numbers_unverified_chunks} scanned passages with unverified numbers`].filter(Boolean).join(" · ");
  return h("div", { class: "list-row" }, h("div", {}, h("div", { class: "t" }, d.title || d.external_id), h("div", { class: "s" }, facts), d.state === "failed" && d.failure && h("div", { class: "s" }, `Reason: ${d.failure}`)), h("span", { class: `badge ${kind}` }, text));
}

export function libraryView() {
  const listEl = h("div", { class: "list" });
  const summary = h("p", { class: "muted small", "aria-live": "polite" });
  const message = h("div", { role: "status", "aria-live": "polite" });
  const more = h("button", { class: "btn small", type: "button", hidden: true, onclick: () => load(true) }, "Show more");
  const filter = h("input", { type: "search", placeholder: "Filter by title", "aria-label": "Filter papers", oninput: draw });
  const select = h("select", { class: "select", "aria-label": "Collection", onchange: () => { state.collectionId = select.value; load(); } });
  const rights = h("input", { type: "checkbox", id: "may-use" });
  const file = h("input", { type: "file", id: "file", class: "sr-only", accept: ".pdf,.xml,.nxml,application/pdf,application/xml,text/xml", onchange: () => file.files[0] && upload(file.files[0]) });
  const drop = h("label", { class: "dropzone", for: "file" }, icon("upload"), h("span", {}, "Drop a PDF or PubMed Central XML file, or choose one"), file);
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); if (e.dataTransfer.files[0]) upload(e.dataTransfer.files[0]); });
  let docs = [], next = null, timer = null;

  function draw() {
    const needle = filter.value.trim().toLowerCase();
    const shown = docs.filter((d) => !needle || (d.title || "").toLowerCase().includes(needle) || d.external_id.toLowerCase().includes(needle));
    fill(listEl, ...(shown.length ? shown.map(documentRow) : [h("div", { class: "empty" }, h("h3", {}, docs.length ? "Nothing matches" : "No papers yet"), h("p", {}, docs.length ? "Try a different filter." : "Add a paper above and it will appear here as soon as it is received."))]));
  }
  async function load(append) {
    clearTimeout(timer);
    if (!state.collectionId) { draw(); return; }
    try {
      const body = await json(`/v1/collections/${state.collectionId}/documents?limit=50${append && next ? `&after=${encodeURIComponent(next)}` : ""}`);
      docs = append ? docs.concat(body.documents) : body.documents; next = body.next; more.hidden = !next; draw();
      const c = state.collections.find((x) => x.id === state.collectionId);
      if (c) summary.textContent = `${c.documents} papers, ${c.searchable} searchable, ${c.chunks} passages`;
      if (docs.some((d) => d.state === "processing")) timer = setTimeout(async () => { await refreshCollections(); load(); }, 5000);
    } catch (e) { if (e.name !== "Unauthorised") fill(listEl, h("div", { class: "notice err" }, e.message)); }
  }
  async function upload(f) {
    if (!rights.checked) { fill(message, h("div", { class: "notice warn" }, "Please confirm that you may use this file for your own research, then choose it again.")); file.value = ""; return; }
    fill(message, h("div", { class: "status-line" }, h("span", { class: "dot live" }), `Uploading ${f.name}`));
    const query = new URLSearchParams({ may_use: "true", filename: f.name });
    try {
      const response = await call(`/v1/collections/${state.collectionId}/documents?${query}`, { method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: f });
      if (!response.ok) { fill(message, h("div", { class: "notice err" }, await problem(response))); return; }
      const body = await response.json();
      fill(message, h("div", { class: "notice ok" }, `“${body.title}” was received. It is read, split and indexed in the background; its state is shown below.`));
      file.value = ""; await refreshCollections(); load();
    } catch (e) { if (e.name !== "Unauthorised") fill(message, h("div", { class: "notice err" }, e.message)); }
  }

  const el = h("div", {},
    h("div", { class: "page-head" }, h("h1", {}, "Library"), h("p", {}, "Papers you can ask about. Files stay on this machine; nothing is sent to an outside service.")),
    h("label", { class: "checkbox" }, rights, h("span", {}, "I may use the files I add for my own research.")),
    h("div", { class: "section" }, drop, message),
    h("div", { class: "section" }, h("div", { class: "row between" }, h("h2", {}, "Papers"), h("label", { class: "field" }, icon("search"), filter)), summary, listEl, more));
  return {
    el, async show() {
      fill(select, ...state.collections.map((c) => h("option", { value: c.id, selected: c.id === state.collectionId }, c.name)));
      el.querySelector(".page-head")?.after(...(state.collections.length > 1 ? [h("div", { class: "section" }, select)] : []));
      await load();
    },
    hide() { clearTimeout(timer); },
  };
}
