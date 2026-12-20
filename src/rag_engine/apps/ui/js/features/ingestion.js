// What is being read right now, and what failed and why. Counts come from the library listing.
import { h, clear, when, fill } from "../dom.js";
import { json } from "../api.js";
import { state } from "../store.js";
import { refreshCollections } from "../data.js";
import { documentRow } from "./library.js";

export function ingestionView() {
  const stats = h("div", { class: "stat-row" });
  const body = h("div", {});
  const stamp = h("span", { class: "muted small", "aria-live": "off" });
  let timer = null, visible = false;

  async function load() {
    clearTimeout(timer);
    try {
      await refreshCollections();
      const per = await Promise.all(state.collections.map((c) => json(`/v1/collections/${c.id}/documents?limit=200`).then((b) => b.documents.map((d) => ({ ...d, collection: c.name })))));
      const docs = per.flat();
      const count = (s) => docs.filter((d) => d.state === s).length;
      const active = docs.filter((d) => d.state === "processing"), failed = docs.filter((d) => d.state === "failed");
      fill(stats, ...[["Papers", docs.length], ["Searchable", count("searchable")], ["Processing", active.length], ["Failed", failed.length]].map(([l, v]) => h("div", { class: "stat" }, h("div", { class: "v" }, String(v)), h("div", { class: "l" }, l))));
      const sections = [
        [`Processing (${active.length})`, active, "Nothing is being processed."], [`Failed (${failed.length})`, failed, "Nothing has failed."],
      ].map(([title, items, none]) => h("div", { class: "section" }, h("h2", {}, title), items.length ? h("div", { class: "list" }, items.map(documentRow)) : h("p", { class: "muted small" }, none)));
      fill(body, ...sections, h("p", { class: "muted small section" }, "The interface cannot retry a failed paper yet; add the file again to try once more."));
      stamp.textContent = `Updated ${when(new Date().toISOString())}`;
      if (visible && active.length) timer = setTimeout(load, 4000);
    } catch (e) { if (e.name !== "Unauthorised") fill(body, h("div", { class: "notice err" }, e.message, h("div", {}, h("button", { class: "btn small", type: "button", onclick: load }, "Try again")))); }
  }
  return {
    el: h("div", {}, h("div", { class: "page-head" }, h("h1", {}, "Ingestion"), h("p", {}, "Where each paper is in the pipeline. This page refreshes while anything is processing.")), stats, body, h("div", { class: "section" }, stamp)),
    show() { visible = true; return load(); }, hide() { visible = false; clearTimeout(timer); },
  };
}
