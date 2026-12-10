(() => {
  const MIN_SEC = 60;
  const HOUR_SEC = 3600;
  const DAY_SEC = 86400;

  function formatDuration(absSeconds) {
    const s = Math.max(0, Math.floor(absSeconds));
    if (s < MIN_SEC) {
      return `${s} s`;
    }
    if (s < HOUR_SEC) {
      const m = Math.floor(s / MIN_SEC);
      const remS = s % MIN_SEC;
      return `${m} min ${remS} s`;
    }
    if (s < DAY_SEC) {
      const h = Math.floor(s / HOUR_SEC);
      const m = Math.floor((s % HOUR_SEC) / MIN_SEC);
      return `${h} h ${m} min`;
    }
    const d = Math.floor(s / DAY_SEC);
    const h = Math.floor((s % DAY_SEC) / HOUR_SEC);
    return `${d} d ${h} h`;
  }

  function initCountdownElement(el) {
    if (el.dataset.countdownInit === "1") return;
    el.dataset.countdownInit = "1";
    const dueMs = Date.parse(el.dataset.countdownDue || "");
    const serverNowMs = Date.parse(el.dataset.countdownNow || "");
    if (Number.isNaN(dueMs)) return;
    const mountClientMs = Date.now();
    const clockOffsetMs = Number.isNaN(serverNowMs) ? 0 : serverNowMs - mountClientMs;
    el._spDueMs = dueMs;
    el._spOffsetMs = clockOffsetMs;
  }

  function updateCountdowns() {
    if (document.hidden) return false;
    const nodes = document.querySelectorAll("[data-countdown-due]");
    let hasActive = false;

    for (const el of nodes) {
      if (el.dataset.countdownStopped === "1") continue;
      initCountdownElement(el);
      if (typeof el._spDueMs !== "number") continue;

      hasActive = true;
      const groupNowMs = Date.now() + (el._spOffsetMs || 0);
      const diffSec = Math.floor((el._spDueMs - groupNowMs) / 1000);

      if (diffSec <= 0) {
        el.textContent = `Overdue by ${formatDuration(-diffSec)}`;
        el.classList.remove("bg-warn/15", "text-warn", "bg-brand/15", "text-brand");
        el.classList.add("bg-danger/15", "text-danger");
      } else {
        el.textContent = `Due in ${formatDuration(diffSec)}`;
        el.classList.remove("bg-danger/15", "text-danger");
        el.classList.add("bg-warn/15", "text-warn");
      }
    }
    return hasActive;
  }

  let timer = null;
  function ensureRunning() {
    const active = updateCountdowns();
    if (active && timer === null) {
      timer = window.setInterval(() => {
        if (!updateCountdowns() && timer !== null) {
          clearInterval(timer);
          timer = null;
        }
      }, 1000);
    }
  }

  document.addEventListener("DOMContentLoaded", ensureRunning);
  document.addEventListener("htmx:afterSwap", ensureRunning);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) ensureRunning();
  });
})();
