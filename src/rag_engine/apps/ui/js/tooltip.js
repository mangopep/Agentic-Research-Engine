// Accessible tooltips: shown on hover and on keyboard focus, hidden by Escape, linked with aria-describedby.
import { h } from "./dom.js";

let tip = null;
let owner = null;

function show(target) {
  const text = target.getAttribute("data-tip");
  if (!text) return;
  hide();
  tip = h("div", { class: "tooltip", role: "tooltip", id: "tooltip" }, text);
  document.body.append(tip);
  owner = target; target.setAttribute("aria-describedby", "tooltip");
  const r = target.getBoundingClientRect(), t = tip.getBoundingClientRect();
  const left = Math.min(Math.max(8, r.left + r.width / 2 - t.width / 2), window.innerWidth - t.width - 8);
  const below = r.top - t.height - 8 < 8;
  tip.style.left = `${left}px`; tip.style.top = `${below ? r.bottom + 8 : r.top - t.height - 8}px`;
}
function hide() {
  tip?.remove(); tip = null;
  owner?.removeAttribute("aria-describedby"); owner = null;
}

export function initTooltips() {
  const find = (e) => e.target.closest?.("[data-tip]");
  let timer;
  document.addEventListener("pointerover", (e) => { const t = find(e); if (t && e.pointerType !== "touch") { clearTimeout(timer); timer = setTimeout(() => show(t), 350); } });
  document.addEventListener("pointerout", (e) => { if (find(e)) { clearTimeout(timer); hide(); } });
  document.addEventListener("focusin", (e) => { const t = find(e); if (t && t.matches(":focus-visible")) show(t); });
  document.addEventListener("focusout", hide);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") hide(); });
  document.addEventListener("scroll", hide, true);
}
