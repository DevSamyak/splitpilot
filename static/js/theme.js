(() => {
  const STORAGE_KEY = "splitpilot-theme";
  const LIGHT = "splitpilot-light";
  const DARK = "splitpilot-dark";

  function preferredTheme() {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved === LIGHT || saved === DARK) return saved;
    } catch {
      // Ignore storage access errors in restricted contexts.
    }
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
      ? DARK
      : LIGHT;
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    for (const btn of document.querySelectorAll("[data-theme-toggle]")) {
      const isDark = theme === DARK;
      btn.setAttribute("aria-pressed", String(isDark));
      const label = btn.querySelector("[data-theme-label]");
      if (label) {
        label.textContent = isDark ? "Light mode" : "Dark mode";
      }
    }
  }

  applyTheme(preferredTheme());

  document.addEventListener("DOMContentLoaded", () => {
    applyTheme(document.documentElement.getAttribute("data-theme") || preferredTheme());
    document.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-theme-toggle]");
      if (!btn) return;
      const current = document.documentElement.getAttribute("data-theme");
      const next = current === DARK ? LIGHT : DARK;
      try {
        localStorage.setItem(STORAGE_KEY, next);
      } catch {
        // Ignore storage errors.
      }
      applyTheme(next);
    });
  });
})();
