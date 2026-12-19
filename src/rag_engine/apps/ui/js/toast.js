import { h } from "./dom.js";

let region;
export function toast(message, { error = false, ms = 5000 } = {}) {
  region ||= document.body.appendChild(h("div", { class: "toasts", role: "status", "aria-live": "polite" }));
  const el = h("div", { class: `toast${error ? " err" : ""}` }, message);
  region.append(el);
  setTimeout(() => el.remove(), ms);
}
