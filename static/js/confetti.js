(() => {
  const COLORS = ["#0F766E", "#14B8A6", "#6D28D9", "#15803D", "#D97706"];

  function prefersReducedMotion() {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  function markSeen(key) {
    try {
      const storageKey = `sp-confetti:${key}`;
      if (window.localStorage.getItem(storageKey) === "1") return false;
      window.localStorage.setItem(storageKey, "1");
      return true;
    } catch {
      return false;
    }
  }

  function spawnBurst(anchor) {
    const rect = anchor.getBoundingClientRect();
    const originX = rect.left + rect.width / 2;
    const originY = Math.max(40, Math.min(window.innerHeight - 60, rect.top + 24));

    const host = document.createElement("div");
    host.setAttribute("aria-hidden", "true");
    host.className = "pointer-events-none fixed inset-0 z-50 overflow-hidden";

    for (let i = 0; i < 20; i += 1) {
      const piece = document.createElement("span");
      piece.className = "sp-confetti-piece";
      const angle = (Math.PI * 2 * i) / 20 + (Math.random() - 0.5) * 0.35;
      const dist = 48 + Math.random() * 88;
      piece.style.left = `${originX}px`;
      piece.style.top = `${originY}px`;
      piece.style.backgroundColor = COLORS[i % COLORS.length];
      piece.style.setProperty("--dx", `${Math.cos(angle) * dist}px`);
      piece.style.setProperty("--dy", `${Math.sin(angle) * dist - 24}px`);
      piece.style.setProperty("--rot", `${Math.round(Math.random() * 360)}deg`);
      host.appendChild(piece);
    }

    document.body.appendChild(host);
    window.setTimeout(() => host.remove(), 1250);
  }

  function triggerConfetti() {
    if (prefersReducedMotion()) return;
    for (const el of document.querySelectorAll("[data-confetti-key]")) {
      const key = el.dataset.confettiKey;
      if (!key || !markSeen(key)) continue;
      spawnBurst(el);
    }
  }

  document.addEventListener("DOMContentLoaded", triggerConfetti);
  document.addEventListener("htmx:afterSwap", triggerConfetti);
})();
