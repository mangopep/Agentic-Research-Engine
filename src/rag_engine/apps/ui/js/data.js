import { json } from "./api.js";
import { state } from "./store.js";

export async function refreshCollections() {
  state.collections = (await json("/v1/collections")).collections;
  if (!state.collections.some((c) => c.id === state.collectionId)) { state.collectionId = state.collections[0]?.id || ""; state.chosen.clear(); }
}
