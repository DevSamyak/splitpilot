(() => {
  document.addEventListener("DOMContentLoaded", () => {
    const baseTitle = document.title.replace(/^\(\d+\)\s*/, "");
    const summaryUrl = document.body.dataset.summaryUrl;
    const reconnectBanner = document.getElementById("reconnect-banner");

    // 1. Sidebar search & filter chips
    const searchInput = document.getElementById("sidebar-search");
    const chipButtons = Array.from(document.querySelectorAll("[data-sidebar-filter]"));
    const rows = Array.from(document.querySelectorAll("[data-conv-row]"));
    const emptyFilter = document.getElementById("sidebar-filter-empty");
    let activeFilter = "all";

    function applySidebarFilters() {
      if (!rows.length) return;
      const query = (searchInput ? searchInput.value : "").trim().toLowerCase();
      let visibleCount = 0;

      for (const row of rows) {
        const name = (row.dataset.name || "").toLowerCase();
        const kind = row.dataset.kind || "";
        const unread = Number(row.dataset.unread || "0") > 0;
        const due = row.dataset.due === "1";

        let matchesChip = true;
        if (activeFilter === "unread") matchesChip = unread;
        else if (activeFilter === "groups") matchesChip = kind === "group";
        else if (activeFilter === "people") matchesChip = kind === "direct";
        else if (activeFilter === "due") matchesChip = due;

        const matchesQuery = !query || name.includes(query);
        const show = matchesChip && matchesQuery;
        row.hidden = !show;
        if (show) visibleCount += 1;
      }
      if (emptyFilter) {
        emptyFilter.hidden = visibleCount > 0;
      }
    }

    if (searchInput) {
      searchInput.addEventListener("input", applySidebarFilters);
    }

    for (const chip of chipButtons) {
      chip.addEventListener("click", () => {
        activeFilter = chip.dataset.sidebarFilter || "all";
        for (const other of chipButtons) {
          const isCurrent = other === chip;
          other.setAttribute("aria-pressed", String(isCurrent));
          other.classList.toggle("sp-btn-primary", isCurrent);
          other.classList.toggle("font-semibold", isCurrent);
          other.classList.toggle("bg-surface-2", !isCurrent);
          other.classList.toggle("text-ink-muted", !isCurrent);
        }
        applySidebarFilters();
      });
    }

    // 1b. Pilot timeline filter chips
    const pilotFilterBtns = Array.from(document.querySelectorAll("[data-pilot-filter]"));
    const pilotEmptyFilter = document.getElementById("pilot-filter-empty");
    if (pilotFilterBtns.length) {
      for (const btn of pilotFilterBtns) {
        btn.addEventListener("click", () => {
          const wanted = btn.dataset.pilotFilter || "all";
          for (const other of pilotFilterBtns) {
            const isCurrent = other === btn;
            other.setAttribute("aria-pressed", String(isCurrent));
            other.classList.toggle("sp-btn-primary", isCurrent);
            other.classList.toggle("font-semibold", isCurrent);
            other.classList.toggle("bg-surface-2", !isCurrent);
            other.classList.toggle("text-ink-muted", !isCurrent);
          }
          const items = document.querySelectorAll("#chat-history [data-pilot-category]");
          let shown = 0;
          for (const item of items) {
            const match = wanted === "all" || item.dataset.pilotCategory === wanted;
            item.hidden = !match;
            if (match) shown += 1;
          }
          if (pilotEmptyFilter) {
            pilotEmptyFilter.hidden = shown > 0;
          }
        });
      }
    }

    // 2. Copy link / copy UPI ID buttons
    function resolveEl(selectorOrId) {
      if (!selectorOrId) return null;
      return selectorOrId.startsWith("#")
        ? document.querySelector(selectorOrId)
        : document.getElementById(selectorOrId);
    }

    document.addEventListener("click", async (event) => {
      const btn = event.target.closest("[data-copy-target], [data-copy-text]");
      if (!btn) return;

      let valueToCopy = btn.dataset.copyText || "";
      let input = null;
      if (btn.dataset.copyTarget) {
        input = resolveEl(btn.dataset.copyTarget);
        if (!input) return;
        valueToCopy = input.value;
      }
      if (!valueToCopy) return;

      const original = btn.dataset.copyDefault || btn.dataset.originalLabel || btn.textContent.trim();
      btn.dataset.originalLabel = original;
      try {
        await navigator.clipboard.writeText(valueToCopy);
        btn.textContent = "Copied!";
      } catch {
        if (input) input.select();
        btn.textContent = input ? "Selected" : "Copied";
      }
      const statusEl = resolveEl(btn.dataset.copyStatus);
      if (statusEl) statusEl.textContent = "Copied to clipboard.";
      setTimeout(() => {
        btn.textContent = original;
      }, 2000);
    });

    // 2b. Image lightbox for QR codes & proof attachments
    const lightboxDialog = document.getElementById("image-lightbox");
    const lightboxImg = document.getElementById("lightbox-img");
    const lightboxCaption = document.getElementById("lightbox-caption");

    document.addEventListener("click", (event) => {
      const trigger = event.target.closest("[data-lightbox-src]");
      if (!trigger || !lightboxDialog || !lightboxImg) return;
      lightboxImg.src = trigger.dataset.lightboxSrc || "";
      const altText = trigger.dataset.lightboxAlt || "Image preview";
      lightboxImg.alt = altText;
      if (lightboxCaption) lightboxCaption.textContent = altText;
      if (typeof lightboxDialog.showModal === "function") {
        lightboxDialog.showModal();
      }
    });

    if (lightboxDialog) {
      lightboxDialog.addEventListener("click", (event) => {
        if (event.target === lightboxDialog && typeof lightboxDialog.close === "function") {
          lightboxDialog.close();
        }
      });
    }

    // 2c. Proof screenshot upload modal & quick rejection chips
    const proofDialog = document.getElementById("proof-upload-dialog");
    const proofForm = document.getElementById("proof-upload-form");
    const proofMeta = document.getElementById("proof-upload-meta");
    const proofInput = document.getElementById("proof-upload-input");
    const proofPreviewWrap = document.getElementById("proof-preview-wrap");
    const proofPreviewImg = document.getElementById("proof-preview-img");
    const proofPreviewName = document.getElementById("proof-preview-name");
    let proofObjectUrl = null;

    function resetProofPreview() {
      if (proofObjectUrl) {
        URL.revokeObjectURL(proofObjectUrl);
        proofObjectUrl = null;
      }
      if (proofPreviewWrap) proofPreviewWrap.hidden = true;
      if (proofPreviewImg) proofPreviewImg.src = "";
      if (proofPreviewName) proofPreviewName.textContent = "";
    }

    document.addEventListener("click", (event) => {
      const uploadTrigger = event.target.closest("[data-proof-upload-url]");
      if (uploadTrigger && proofDialog && proofForm) {
        proofForm.action = uploadTrigger.dataset.proofUploadUrl || "";
        proofForm.reset();
        resetProofPreview();
        const title = uploadTrigger.dataset.proofTitle || "this expense";
        const amount = uploadTrigger.dataset.proofAmount || "";
        const payer = uploadTrigger.dataset.proofPayer || "the payer";
        const attempts = uploadTrigger.dataset.proofAttempts || "";
        if (proofMeta) {
          const attemptsNote = attempts ? ` · Attempts used: ${attempts}` : "";
          proofMeta.textContent = `For ${title} (${amount}) to ${payer}${attemptsNote}`;
        }
        if (typeof proofDialog.showModal === "function") {
          proofDialog.showModal();
        }
        return;
      }

      if (event.target.closest("[data-close-proof-dialog]") && proofDialog) {
        if (typeof proofDialog.close === "function") proofDialog.close();
        return;
      }

      const reasonChip = event.target.closest("[data-reject-reason]");
      if (reasonChip) {
        const form = reasonChip.closest("form");
        const input = form && form.querySelector('input[name="reason"]');
        if (input) {
          input.value = reasonChip.dataset.rejectReason || "";
          input.focus();
        }
      }
    });

    if (proofDialog) {
      proofDialog.addEventListener("click", (event) => {
        if (event.target === proofDialog && typeof proofDialog.close === "function") {
          proofDialog.close();
        }
      });
      proofDialog.addEventListener("close", resetProofPreview);
    }

    if (proofInput) {
      proofInput.addEventListener("change", () => {
        resetProofPreview();
        const file = proofInput.files && proofInput.files[0];
        if (!file || !proofPreviewWrap || !proofPreviewImg) return;
        proofObjectUrl = URL.createObjectURL(file);
        proofPreviewImg.src = proofObjectUrl;
        if (proofPreviewName) {
          const sizeKb = Math.max(1, Math.round(file.size / 1024));
          proofPreviewName.textContent = `${file.name} (${sizeKb} KB)`;
        }
        proofPreviewWrap.hidden = false;
      });
    }

    // 3. Favicon dot + unread title badge
    function updateFavicon(unreadCount) {
      const canvas = document.createElement("canvas");
      canvas.width = 32;
      canvas.height = 32;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;

      ctx.fillStyle = "#0F766E";
      ctx.beginPath();
      ctx.roundRect(0, 0, 32, 32, 8);
      ctx.fill();

      ctx.fillStyle = "#FFFFFF";
      ctx.font = "bold 20px system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("S", 16, 17);

      if (unreadCount > 0) {
        ctx.fillStyle = "#6D28D9";
        ctx.beginPath();
        ctx.arc(25, 7, 6, 0, Math.PI * 2);
        ctx.fill();
      }

      let link = document.querySelector("link[rel='icon']");
      if (!link) {
        link = document.createElement("link");
        link.rel = "icon";
        document.head.appendChild(link);
      }
      link.href = canvas.toDataURL("image/png");
    }

    let lastKnownUnread = Number(document.body.dataset.unreadTotal || "0");
    const updateToast = document.getElementById("update-toast");
    const updateToastText = document.getElementById("update-toast-text");
    const updateToastClose = document.getElementById("update-toast-close");
    let updateToastTimer = null;

    if (updateToastClose && updateToast) {
      updateToastClose.addEventListener("click", () => {
        clearTimeout(updateToastTimer);
        updateToast.hidden = true;
      });
    }

    function applyUnreadSummary(data) {
      if (!data || typeof data.total_unread !== "number") return;
      if (data.total_unread > lastKnownUnread && updateToast && updateToastText) {
        clearTimeout(updateToastTimer);
        updateToastText.textContent = data.pilot_unread > 0
          ? "New payment or Pilot update received."
          : "New message received.";
        updateToast.hidden = false;
        updateToastTimer = window.setTimeout(() => {
          updateToast.hidden = true;
        }, 5000);
      }
      lastKnownUnread = data.total_unread;

      document.title = data.total_unread > 0 ? `(${data.total_unread}) ${baseTitle}` : baseTitle;
      updateFavicon(data.total_unread);

      for (const badge of document.querySelectorAll("[data-pilot-badge]")) {
        const count = data.pilot_unread || 0;
        badge.textContent = String(count);
        badge.hidden = count <= 0;
      }
      for (const badge of document.querySelectorAll("[data-chat-badge]")) {
        const count = data.chat_unread || 0;
        badge.textContent = String(count);
        badge.hidden = count <= 0;
      }
    }

    const initialUnread = Number(document.body.dataset.unreadTotal || "0");
    if (initialUnread > 0) {
      document.title = `(${initialUnread}) ${baseTitle}`;
    }
    updateFavicon(initialUnread);

    async function refreshSummary() {
      if (!summaryUrl || document.hidden) return;
      try {
        const resp = await fetch(summaryUrl, {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
        });
        if (!resp.ok) throw new Error("Summary fetch failed");
        const data = await resp.json();
        applyUnreadSummary(data);
        if (reconnectBanner) reconnectBanner.hidden = true;
      } catch {
        if (reconnectBanner) reconnectBanner.hidden = false;
      }
    }

    let summaryTimer = null;
    if (summaryUrl) {
      summaryTimer = window.setInterval(refreshSummary, 4000);
    }

    // 4. Pause HTMX polls while tab is hidden, and trigger one refresh upon returning
    document.addEventListener("htmx:beforeRequest", (event) => {
      const elt = event.detail && event.detail.elt;
      if (document.hidden && elt && elt.id === "message-poll") {
        event.preventDefault();
      }
    });

    document.addEventListener("htmx:afterRequest", (event) => {
      if (reconnectBanner && event.detail && event.detail.successful) {
        reconnectBanner.hidden = true;
      }
    });

    document.addEventListener("htmx:responseError", () => {
      if (reconnectBanner) reconnectBanner.hidden = false;
    });
    document.addEventListener("htmx:sendError", () => {
      if (reconnectBanner) reconnectBanner.hidden = false;
    });

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        refreshSummary();
        const poll = document.getElementById("message-poll");
        if (poll && window.htmx) {
          window.htmx.trigger(poll, "message-sent");
        }
      }
    });

    // Clean up interval if navigating away
    window.addEventListener("beforeunload", () => {
      if (summaryTimer) clearInterval(summaryTimer);
    });
  });
})();
