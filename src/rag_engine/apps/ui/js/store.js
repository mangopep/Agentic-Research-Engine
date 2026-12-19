// What the browser remembers: preferences and the history of questions. Storage can be blocked or full, so
// every access is guarded and the interface works without it. The token lives in this tab only.
const get = (k, f) => { try { const v = localStorage.getItem(k); return v === null ? f : v; } catch { return f; } };
const put = (k, v) => { try { localStorage.setItem(k, v); return true; } catch { return false; } };

export const prefs = {
  theme: get("ere.theme", "aurora"),
  mode: get("ere.mode", "fast"), // fast = Quick, precise = Careful, off
  sidebar: get("ere.sidebar", ""),
};
export function setPref(key, value) { prefs[key] = value; put(`ere.${key}`, value); }

export const session = {
  get token() { try { return sessionStorage.getItem("ere.token") || ""; } catch { return ""; } },
  set token(v) { try { v ? sessionStorage.setItem("ere.token", v) : sessionStorage.removeItem("ere.token"); } catch { /* ignore */ } },
};

export const state = { collections: [], collectionId: "", chosen: new Set(), docs: [], conversation: null };

const KEY = "ere.history";
const MAX = 80;
export const history = {
  list() { try { return JSON.parse(get(KEY, "[]")); } catch { return []; } },
  save(conversation) {
    const all = this.list().filter((c) => c.id !== conversation.id);
    all.unshift(conversation);
    let text = JSON.stringify(all.slice(0, MAX));
    while (text.length > 2_000_000 && all.length > 1) { all.pop(); text = JSON.stringify(all.slice(0, MAX)); }
    put(KEY, text);
  },
  find(id) { return this.list().find((c) => c.id === id) || null; },
  remove(id) { put(KEY, JSON.stringify(this.list().filter((c) => c.id !== id))); },
  clear() { put(KEY, "[]"); },
};
export const newId = () => (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
