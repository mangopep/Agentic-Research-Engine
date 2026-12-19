// Runs before the first paint (a classic script in the head) so the chosen theme never flashes.
(function () {
  var light = { pearl: 1, rosequartz: 1, paper: 1 }, ids = { aurora: 1, pearl: 1, obsidian: 1, midnight: 1, rosequartz: 1, emerald: 1, paper: 1, cosmic: 1 };
  var pref = "aurora";
  try { pref = localStorage.getItem("ere.theme") || "aurora"; } catch (e) { /* storage may be blocked */ }
  var id = pref;
  if (pref === "system" || !ids[pref]) {
    var dark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    id = pref === "system" && !dark ? "pearl" : "aurora";
  }
  var root = document.documentElement;
  root.setAttribute("data-theme", id);
  root.setAttribute("data-mode", light[id] ? "light" : "dark");
})();
