// Dependency state read from the running system. Stopping a dependency changes this page.
import { h, clear, when, fill } from "../dom.js";
import { json, ready } from "../api.js";

export function healthView() {
  const list = h("div", { class: "check-list" });
  const stamp = h("span", { class: "muted small" });
  let timer = null, visible = false;
  const row = (kind, name, detail) => h("div", { class: "check-row" }, h("span", { class: `dot ${kind}` }), h("span", {}, name), h("span", { class: "d" }, detail));

  async function load() {
    clearTimeout(timer);
    const r = await ready();
    let system = null, failure = "";
    try { system = await json("/v1/system/status"); } catch (e) { if (e.name === "Unauthorised") return; failure = e.message; }
    const rows = [
      row(r.status === "ok" ? "ok" : "err", "Service and database", r.status === "ok" ? "Ready" : `Not ready${r.checks ? ": " + Object.entries(r.checks).map(([k, v]) => `${k} ${v}`).join(", ") : ""}`),
      system ? row(system.answering === "ready" ? "ok" : "err", "Answering (search index and models)", system.answering === "ready" ? "Ready" : `Unavailable: ${(system.missing || []).join("; ") || JSON.stringify(system.checks)}`) : row("err", "Answering", failure || "Unknown"),
      system && row("", "Embedding model", system.embedding_model || "—"), system && row("", "Answer model", system.chat_model || "—"),
    ].filter(Boolean);
    fill(list, ...rows); stamp.textContent = `Checked ${when(new Date().toISOString())}`;
    if (visible) timer = setTimeout(load, 15000);
  }
  return {
    el: h("div", {}, h("div", { class: "page-head" }, h("h1", {}, "Health"), h("p", {}, "What the application depends on, checked now and every few seconds while this page is open.")), list,
      h("div", { class: "section row" }, h("button", { class: "btn small", type: "button", onclick: load }, "Check now"), stamp)),
    show() { visible = true; return load(); }, hide() { visible = false; clearTimeout(timer); },
  };
}
