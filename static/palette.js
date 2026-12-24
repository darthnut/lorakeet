"use strict";
/* Colour palette, loaded in every page's <head> so the first paint already has it: "lorakeet" (the default: the logo's
   navy, blues, greens and oranges, with a navy top bar and the network graph drawn like the logo) or "classic" (the
   neutral greys and blues from before). Per browser: localStorage `meshdash.palette`; `?palette=classic|lorakeet`
   applies for one visit, not saved. The switch is on the Settings page. Only colours change, never data. */
(() => {
  const NAMES = ["lorakeet", "classic"];
  let saved = null;
  try { saved = localStorage.getItem("meshdash.palette"); } catch { /* storage blocked */ }
  const asked = new URLSearchParams(location.search).get("palette");
  const pick = NAMES.includes(asked) ? asked : NAMES.includes(saved) ? saved : "lorakeet";
  document.documentElement.dataset.palette = pick;
  window.LkPalette = {
    NAMES,
    get: () => document.documentElement.dataset.palette,
    set(name) {
      if (!NAMES.includes(name)) return;
      document.documentElement.dataset.palette = name;
      try { localStorage.setItem("meshdash.palette", name); } catch { /* storage blocked */ }
      dispatchEvent(new CustomEvent("lk-palette", { detail: name }));
    },
  };
})();
