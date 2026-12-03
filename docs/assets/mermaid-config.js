// Mermaid 12 changed its default look and theme, whose pale fills are unreadable under
// the site's dark colour scheme. Keep the classic ones, which the site theme styles.
(() => {
  const initialize = mermaid.initialize.bind(mermaid);
  mermaid.initialize = (config) => initialize({ ...config, look: "classic", theme: "default" });
})();
