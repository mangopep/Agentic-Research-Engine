// The one place that talks to the server. Every value the interface shows comes through here.
import { session } from "./store.js";

export class Unauthorised extends Error {
  name = "Unauthorised"; // the interface tells this failure from others by name
}
const listeners = new Set();
export const onSignedOut = (fn) => listeners.add(fn);

export async function call(path, options = {}) {
  const headers = { Authorization: `Bearer ${session.token}`, ...(options.headers || {}) };
  let response;
  try { response = await fetch(path, { ...options, headers }); }
  catch (error) { if (error.name === "AbortError") throw error; throw new Error("The server could not be reached."); }
  if (response.status === 401) { session.token = ""; listeners.forEach((fn) => fn()); throw new Unauthorised(); }
  return response;
}

export async function problem(response) {
  try { const body = await response.json(); return body.detail || body.title || `Error ${response.status}`; }
  catch { return `Error ${response.status}`; }
}

export async function json(path, options) {
  const response = await call(path, options);
  if (!response.ok) throw new Error(await problem(response));
  return response.json();
}

export const post = (path, body) => json(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

/** Server-sent events: `handlers[event](data)` for each, in order. Resolves when the stream ends. */
export async function stream(path, body, signal, handlers) {
  const response = await call(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal });
  if (!response.ok) throw new Error(await problem(response));
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, cut); buffer = buffer.slice(cut + 2);
      const event = /^event: (.*)$/m.exec(block)?.[1]; const data = /^data: (.*)$/m.exec(block)?.[1];
      if (event && data) handlers[event]?.(JSON.parse(data));
    }
  }
}

export async function ready() {
  return fetch("/health/ready").then((r) => r.json()).catch(() => ({ status: "unreachable", checks: {} }));
}
