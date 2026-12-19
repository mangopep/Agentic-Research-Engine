// The interface shows what the API returns and nothing else. Text from papers and models is only ever
// put on the page as text (textContent), never as markup.
const $ = (id) => document.getElementById(id);
const state = { token: sessionStorage.getItem("token") || "", controller: null, trace: null, docs: [], collections: [], next: null };

function toast(message) {
  const el = $("toast");
  el.textContent = message; el.hidden = false;
  clearTimeout(toast.t); toast.t = setTimeout(() => { el.hidden = true; }, 4000);
}

async function api(path, options = {}) {
  const headers = { Authorization: `Bearer ${state.token}`, ...(options.headers || {}) };
  const response = await fetch(path, { ...options, headers });
  if (response.status === 401) { showSignin("That token was not accepted."); throw new Error("unauthorised"); }
  return response;
}

async function problem(response) {
  try { const body = await response.json(); return body.detail || body.title || `Error ${response.status}`; }
  catch { return `Error ${response.status}`; }
}

function showSignin(message) {
  sessionStorage.removeItem("token"); state.token = "";
  $("signin").hidden = false; document.querySelectorAll(".view").forEach((v) => { v.hidden = true; });
  $("signout").hidden = true;
  const err = $("signin-error"); err.hidden = !message; err.textContent = message || "";
}

function show(view) {
  $("signin").hidden = true; $("signout").hidden = false;
  document.querySelectorAll(".view").forEach((v) => { v.hidden = v.id !== `view-${view}`; });
  document.querySelectorAll(".tab").forEach((t) => t.setAttribute("aria-current", t.dataset.view === view ? "page" : "false"));
  if (view === "library") loadLibrary();
  if (view === "status") loadStatus();
}

// ---- sign in
$("signin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  state.token = $("token").value.trim(); $("token").value = "";
  const response = await fetch("/v1/collections", { headers: { Authorization: `Bearer ${state.token}` } });
  if (!response.ok) { showSignin("That token was not accepted."); return; }
  sessionStorage.setItem("token", state.token);
  await start();
});
$("signout").addEventListener("click", () => showSignin(""));
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => show(t.dataset.view)));

// ---- collections and papers
async function loadCollections() {
  const response = await api("/v1/collections");
  state.collections = (await response.json()).collections;
  for (const id of ["collection", "library-collection"]) {
    const select = $(id); select.replaceChildren();
    for (const c of state.collections) {
      const option = document.createElement("option");
      option.value = c.id; option.textContent = `${c.name} (${c.searchable} searchable)`;
      select.append(option);
    }
  }
  await loadChoosable();
}

async function loadChoosable() {
  const list = $("docs-list"); list.replaceChildren();
  const id = $("collection").value; if (!id) return;
  const response = await api(`/v1/collections/${id}/documents?limit=200`);
  state.docs = (await response.json()).documents.filter((d) => d.state === "searchable");
  for (const d of state.docs) {
    const label = document.createElement("label");
    const box = document.createElement("input"); box.type = "checkbox"; box.value = d.id;
    box.addEventListener("change", updateCompare);
    label.append(box, document.createTextNode(` ${d.title}`));
    list.append(label);
  }
  updateCompare();
}
function chosen() { return [...$("docs-list").querySelectorAll("input:checked")].map((b) => b.value); }
function updateCompare() { $("compare-button").disabled = chosen().length < 2 || chosen().length > 6; }
$("collection").addEventListener("change", loadChoosable);

// ---- asking
const STAGE_NAMES = { waiting: "Waiting for the model", retrieving: "Finding passages", generating: "Writing", verifying: "Checking citations and numbers", correcting: "Correcting" };

function resetAnswer() {
  $("answer-card").hidden = false; $("answer-text").replaceChildren(); $("sources").replaceChildren();
  $("sources-box").hidden = true; $("withheld").hidden = true; $("caution").hidden = true; $("feedback").hidden = true;
  $("feedback-done").hidden = true; $("stages").replaceChildren(); $("answer-meta").textContent = "";
  setBadge("Working…", "");
}
function setBadge(text, kind) { const b = $("answer-status"); b.textContent = text; b.className = `badge ${kind}`; }
function stage(name) {
  const list = $("stages");
  list.querySelectorAll("li.active").forEach((li) => { li.className = "done"; });
  const li = document.createElement("li"); li.className = "active"; li.textContent = STAGE_NAMES[name] || name; list.append(li);
}

function renderClaim(claim, citations) {
  const p = document.createElement("p");
  const text = claim.text.replace(/\s*\[(\d+(?:\s*[,;]\s*\d+)*)\]/g, "");
  p.append(document.createTextNode(text));
  for (const n of claim.citations) {
    const cite = citations.find((c) => c.number === n); if (!cite) continue;
    const b = document.createElement("button"); b.type = "button"; b.className = `cite${cite.numbers_unverified ? " unverified" : ""}`;
    b.textContent = String(n); b.title = `${cite.title || cite.external_id}${cite.section ? ", " + cite.section : ""}`;
    b.addEventListener("click", () => openPassage(cite));
    p.append(" ", b);
  }
  $("answer-text").append(p);
}

const STATUS = {
  verified: ["Checked", "ok"], repaired: ["Checked after correction", "ok"], partial: ["Partly shown", "warn"],
  insufficient_evidence: ["Not enough evidence", "warn"], unverified: ["Withheld", "err"],
};

function renderFinal(a) {
  const [label, kind] = STATUS[a.status] || [a.status, ""];
  setBadge(label, kind);
  state.trace = a.trace_id;
  const sources = $("sources"); sources.replaceChildren();
  for (const c of a.citations) {
    const li = document.createElement("li");
    const link = document.createElement("button"); link.type = "button"; link.className = "link"; link.textContent = `[${c.number}] ${c.title || c.external_id}`;
    link.addEventListener("click", () => openPassage(c));
    li.append(link, document.createTextNode(`${c.section ? " — " + c.section : ""}${c.page_start ? ", p. " + c.page_start : ""}`));
    if (c.numbers_unverified) li.append(document.createTextNode(" (numbers in this passage could not be verified)"));
    sources.append(li);
  }
  $("sources-box").hidden = a.citations.length === 0;
  if (a.numbers_caution) {
    const c = $("caution"); c.hidden = false;
    c.textContent = "Some sources were read from a scan. Numbers from those passages are not stated in the answer because they could not be verified.";
  }
  if (a.status === "unverified" || a.status === "partial") {
    const w = $("withheld"); w.hidden = false; w.replaceChildren();
    w.append(document.createTextNode(a.status === "unverified" ? "The answer was withheld because it failed these checks:" : "Some sentences were removed because they failed these checks:"));
    const ul = document.createElement("ul");
    for (const v of a.violations) { const li = document.createElement("li"); li.textContent = v.detail; ul.append(li); }
    w.append(ul);
  }
  if (a.status === "insufficient_evidence") { const p = document.createElement("p"); p.textContent = a.text; $("answer-text").replaceChildren(p); }
  $("feedback").hidden = false;
  $("answer-meta").textContent = `Model ${a.model || "n/a"} · prompt ${a.prompt || "n/a"} · ${a.attempts} attempt(s) · ${a.seconds.total ?? "?"} s · trace ${a.trace_id}`;
}

async function ask(compare) {
  const question = $("question").value.trim(); if (!question) return;
  const body = { question, collection: collectionName(), stream: true, rerank: $("rerank").value === "off" ? false : $("rerank").value };
  const docs = chosen();
  if (compare) body.documents = docs; else if (docs.length) body.documents = docs;
  resetAnswer();
  $("ask-button").disabled = true; $("compare-button").disabled = true; $("stop-button").hidden = false;
  state.controller = new AbortController();
  const citations = [];
  try {
    const response = await api(compare ? "/v1/compare" : "/v1/answers", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal: state.controller.signal,
    });
    if (!response.ok) { setBadge("Failed", "err"); $("withheld").hidden = false; $("withheld").textContent = await problem(response); return; }
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "", finished = false;
    for (;;) {
      const { value, done } = await reader.read(); if (done) break;
      buffer += value;
      let cut;
      while ((cut = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, cut); buffer = buffer.slice(cut + 2);
        const ev = /^event: (.*)$/m.exec(block)?.[1]; const data = /^data: (.*)$/m.exec(block)?.[1];
        if (!ev || !data) continue;
        const d = JSON.parse(data);
        if (ev === "status") stage(d.stage);
        else if (ev === "sources") citations.push(...d.citations.map((c) => ({ ...c })));
        else if (ev === "claim") renderClaim(d, citations);
        else if (ev === "withheld") { /* shown with the final record */ }
        else if (ev === "done") { finished = true; $("stages").querySelectorAll("li.active").forEach((li) => { li.className = "done"; }); renderFinal(d); }
        else if (ev === "error") { setBadge("Failed", "err"); $("withheld").hidden = false; $("withheld").textContent = `${d.detail} The answer is not complete.`; finished = true; }
      }
    }
    if (!finished) { setBadge("Incomplete", "err"); $("withheld").hidden = false; $("withheld").textContent = "The connection ended before the answer was finished, so it is not complete."; }
  } catch (error) {
    if (error.name === "AbortError") { setBadge("Stopped", "warn"); } else if (error.message !== "unauthorised") { setBadge("Failed", "err"); $("withheld").hidden = false; $("withheld").textContent = "The server could not be reached."; }
  } finally {
    $("ask-button").disabled = false; updateCompare(); $("stop-button").hidden = true; state.controller = null;
  }
}
function collectionName() { const c = state.collections.find((x) => x.id === $("collection").value); return c ? c.name : null; }
$("ask-form").addEventListener("submit", (e) => { e.preventDefault(); ask(false); });
$("compare-button").addEventListener("click", () => ask(true));
$("stop-button").addEventListener("click", () => state.controller?.abort());

// ---- the cited passage
async function openPassage(cite) {
  const panel = $("passage-panel"); panel.hidden = false;
  $("passage-where").textContent = `${cite.title || cite.external_id}${cite.section ? " — " + cite.section : ""}${cite.page_start ? ", p. " + cite.page_start : ""}`;
  $("passage-text").textContent = "Loading…"; $("passage-rights").textContent = ""; $("passage-warn").hidden = true;
  const response = await api(`/v1/passages/${encodeURIComponent(cite.chunk_id)}`);
  if (!response.ok) { $("passage-text").textContent = await problem(response); return; }
  const p = await response.json();
  $("passage-text").textContent = p.text ?? "The text of this passage is not shown because its licence does not allow quoting it. The place it comes from is given above.";
  if (p.numbers_unverified) { const w = $("passage-warn"); w.hidden = false; w.textContent = "This passage was read from a scan. Its digits may be wrong, so no number from it is used in answers."; }
  $("passage-rights").textContent = [p.licence && `Licence: ${p.licence}`, p.attribution, `Source: ${p.source} ${p.external_id}`].filter(Boolean).join(" · ");
  $("passage-close").focus();
}
$("passage-close").addEventListener("click", () => { $("passage-panel").hidden = true; });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("passage-panel").hidden = true; });

// ---- feedback
$("feedback").querySelectorAll("button[data-rating]").forEach((b) => b.addEventListener("click", async () => {
  if (!state.trace) return;
  const response = await api(`/v1/answers/${encodeURIComponent(state.trace)}/feedback`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ rating: b.dataset.rating }),
  });
  if (response.ok) $("feedback-done").hidden = false; else toast(await problem(response));
}));

// ---- library and upload
let refreshTimer = null;
async function loadLibrary(more) {
  clearTimeout(refreshTimer);
  const id = $("library-collection").value; if (!id) return;
  const url = `/v1/collections/${id}/documents?limit=50${more && state.next ? `&after=${encodeURIComponent(state.next)}` : ""}`;
  const response = await api(url); if (!response.ok) { toast(await problem(response)); return; }
  const body = await response.json();
  const tbody = $("documents"); if (!more) tbody.replaceChildren();
  let busy = false;
  for (const d of body.documents) {
    const tr = document.createElement("tr");
    const cells = [d.title, `${d.source} ${d.external_id}`, "", String(d.chunks)];
    cells.forEach((text, i) => { const td = document.createElement("td"); if (i === 3) td.className = "num"; td.textContent = text; tr.append(td); });
    const badge = document.createElement("span"); badge.className = `badge ${d.state === "searchable" ? "ok" : d.state === "failed" ? "err" : "warn"}`;
    badge.textContent = d.state === "searchable" ? "Searchable" : d.state === "failed" ? "Failed" : "Processing";
    tr.children[2].append(badge);
    if (d.state === "failed" && d.failure) tr.children[2].append(document.createTextNode(` ${d.failure}`));
    if (d.numbers_unverified_chunks) tr.children[2].append(document.createTextNode(` · ${d.numbers_unverified_chunks} scanned passages with unverified numbers`));
    if (d.state === "processing") busy = true;
    tbody.append(tr);
  }
  state.next = body.next; $("more").hidden = !body.next;
  const c = state.collections.find((x) => x.id === id);
  if (c) $("library-summary").textContent = `${c.documents} papers, ${c.searchable} searchable, ${c.chunks} passages.`;
  if (busy) refreshTimer = setTimeout(async () => { await loadCollections(); loadLibrary(); }, 5000);
}
$("library-collection").addEventListener("change", () => loadLibrary());
$("more").addEventListener("click", () => loadLibrary(true));

$("upload-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = $("file").files[0]; if (!file) return;
  const message = $("upload-message"); message.className = ""; message.textContent = "Uploading…";
  const id = $("library-collection").value;
  const query = new URLSearchParams({ may_use: $("may-use").checked ? "true" : "false", filename: file.name });
  const response = await api(`/v1/collections/${id}/documents?${query}`, { method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file });
  if (!response.ok) { message.className = "error"; message.textContent = await problem(response); return; }
  const body = await response.json();
  message.textContent = `“${body.title}” was received. ${body.next}.`;
  $("upload-form").reset(); await loadCollections(); loadLibrary();
});

// ---- status
async function loadStatus() {
  const dl = $("status-list"); dl.replaceChildren();
  const ready = await fetch("/health/ready").then((r) => r.json()).catch(() => ({ status: "unreachable", checks: {} }));
  const system = await (await api("/v1/system/status")).json();
  const rows = [
    ["API and database", ready.status === "ok" ? "Ready" : `Not ready (${Object.entries(ready.checks || {}).map(([k, v]) => `${k}: ${v}`).join(", ")})`],
    ["Answering", system.answering === "ready" ? "Ready" : `Unavailable: ${(system.missing || []).join("; ") || JSON.stringify(system.checks)}`],
    ["Embedding model", system.embedding_model || "—"], ["Answer model", system.chat_model || "—"],
  ];
  for (const [k, v] of rows) { const dt = document.createElement("dt"); dt.textContent = k; const dd = document.createElement("dd"); dd.textContent = v; dl.append(dt, dd); }
}

async function start() {
  await loadCollections(); show("ask");
}
if (state.token) start().catch(() => showSignin("")); else showSignin("");
