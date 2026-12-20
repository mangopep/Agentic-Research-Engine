// Scrolling is the browser's. This only (1) follows a streaming answer while the reader is already at the
// bottom, (2) offers a way back to the latest text when they have scrolled up, and (3) remembers where each
// page was. It never takes the scroll position away from someone who is reading earlier text.
import { h, icon } from "./dom.js";

const NEAR = 160;
const distance = () => document.documentElement.scrollHeight - (window.scrollY + window.innerHeight);
let atBottom = true, button = null, streaming = false;
const reduce = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

function sync() { if (button) button.hidden = !(streaming && !atBottom); }
window.addEventListener("scroll", () => { atBottom = distance() < NEAR; sync(); }, { passive: true });

export function jumpButton() {
  button = h("button", { class: "btn small jump", type: "button", hidden: true, onclick: () => { toBottom(); } }, icon("up"), "Latest");
  button.querySelector("svg").style.transform = "rotate(180deg)";
  return button;
}
export function toBottom() { window.scrollTo({ top: document.documentElement.scrollHeight, behavior: reduce() ? "auto" : "smooth" }); atBottom = true; sync(); }
/** Call before changing the page: remembers whether the reader was at the bottom. */
export function before() { atBottom = distance() < NEAR; }
/** Call after the page grew: follows only if the reader was at the bottom. */
export function after() { if (atBottom) window.scrollTo({ top: document.documentElement.scrollHeight, behavior: "auto" }); sync(); }
export function setStreaming(on) { streaming = on; if (on) atBottom = true; sync(); }

const saved = new Map();
export const remember = (key) => saved.set(key, window.scrollY);
export const restore = (key) => window.scrollTo({ top: saved.get(key) || 0, behavior: "auto" });
