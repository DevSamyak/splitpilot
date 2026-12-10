(() => {
  document.addEventListener("DOMContentLoaded", () => {
    const historyPanel = document.getElementById("chat-history");
    const composer = document.getElementById("composer");
    const jumpLatestBtn = document.getElementById("jump-latest");
    const optimisticHost = document.getElementById("optimistic-messages");

    if (historyPanel) {
      for (const item of historyPanel.querySelectorAll("[data-message-id]")) {
        item.dataset.initial = "1";
      }
      historyPanel.scrollTop = historyPanel.scrollHeight;
    }

    let followMessages = true;
    let unseenWhileScrolledUp = 0;

    function isNearBottom() {
      if (!historyPanel) return true;
      return historyPanel.scrollHeight - historyPanel.scrollTop - historyPanel.clientHeight < 64;
    }

    function scrollToBottom() {
      if (!historyPanel) return;
      historyPanel.scrollTop = historyPanel.scrollHeight;
      unseenWhileScrolledUp = 0;
      if (jumpLatestBtn) jumpLatestBtn.hidden = true;
    }

    if (historyPanel) {
      historyPanel.addEventListener("scroll", () => {
        if (isNearBottom()) {
          unseenWhileScrolledUp = 0;
          if (jumpLatestBtn) jumpLatestBtn.hidden = true;
        }
      });

      historyPanel.addEventListener("htmx:beforeSwap", () => {
        followMessages = isNearBottom();
      });

      historyPanel.addEventListener("htmx:afterSwap", (event) => {
        // Clear pending optimistic bubbles once server poll delivers real messages.
        if (optimisticHost) {
          for (const pending of optimisticHost.querySelectorAll("[data-optimistic-ok]")) {
            pending.remove();
          }
        }
        // Remove consecutive duplicate sticky day pills injected by polled appends.
        let prevDay = "";
        for (const pill of historyPanel.querySelectorAll("[data-day-pill]")) {
          const text = pill.textContent.trim();
          if (text && text === prevDay) {
            pill.remove();
          } else {
            prevDay = text;
          }
        }
        if (followMessages) {
          scrollToBottom();
        } else if (jumpLatestBtn) {
          const added = (event.detail && event.detail.target && event.detail.target.querySelectorAll)
            ? 1
            : 1;
          unseenWhileScrolledUp += added;
          const label = jumpLatestBtn.querySelector("[data-jump-count]");
          if (label) label.textContent = String(unseenWhileScrolledUp);
          jumpLatestBtn.hidden = false;
        }
      });
    }

    if (jumpLatestBtn) {
      jumpLatestBtn.addEventListener("click", scrollToBottom);
    }

    if (composer) {
      const draft = composer.elements.text;
      const sendBtn = document.getElementById("send-btn");
      const charCount = document.getElementById("char-count");
      const isDesktop = window.matchMedia("(pointer: fine)");

      function syncComposer() {
        if (!draft) return;
        draft.style.height = "auto";
        draft.style.height = `${Math.min(draft.scrollHeight, 128)}px`;

        const trimmedLen = draft.value.trim().length;
        if (sendBtn) {
          sendBtn.classList.toggle("sp-btn-primary", trimmedLen > 0);
          sendBtn.classList.toggle("bg-surface-2", trimmedLen === 0);
          sendBtn.classList.toggle("text-ink-muted", trimmedLen === 0);
        }

        if (charCount) {
          const length = draft.value.length;
          if (length >= 400) {
            charCount.hidden = false;
            charCount.textContent = `${length}/500`;
            charCount.classList.toggle("text-danger", length >= 480);
            charCount.classList.toggle("text-ink-muted", length < 480);
          } else {
            charCount.hidden = true;
          }
        }
      }

      if (draft) {
        syncComposer();
        draft.addEventListener("input", syncComposer);
        draft.addEventListener("keydown", (event) => {
          if (event.key === "Enter" && !event.shiftKey && !event.isComposing && isDesktop.matches) {
            event.preventDefault();
            if (draft.value.trim()) composer.requestSubmit();
          }
        });
      }

      function createOptimisticBubble(text) {
        if (!optimisticHost) return null;
        const article = document.createElement("article");
        article.className = "chat chat-end sp-msg-optimistic";
        const bubble = document.createElement("div");
        bubble.className = "chat-bubble sp-bubble-mine min-w-0 max-w-[82%] whitespace-pre-wrap wrap-anywhere leading-relaxed";
        const body = document.createElement("p");
        body.textContent = text;
        const meta = document.createElement("p");
        meta.className = "mt-1 text-right text-[11px] opacity-80";
        meta.textContent = "Sending…";
        bubble.append(body, meta);
        article.append(bubble);
        optimisticHost.append(article);
        scrollToBottom();
        return { article, meta };
      }

      let pendingSubmit = null;
      composer.addEventListener("htmx:beforeRequest", () => {
        if (!draft) return;
        const raw = draft.value;
        const trimmed = raw.trim();
        if (!trimmed) return;
        const node = createOptimisticBubble(trimmed);
        pendingSubmit = { raw, trimmed, node };
        // Clear input immediately for snappy instant feel (restored cleanly if rejected before request).
      });

      composer.addEventListener("htmx:afterRequest", (event) => {
        if (!pendingSubmit) return;
        const current = pendingSubmit;
        pendingSubmit = null;

        if (event.detail && event.detail.successful) {
          if (draft && draft.value === current.raw) {
            composer.reset();
            syncComposer();
          }
          if (current.node) {
            current.node.article.dataset.optimisticOk = "1";
            current.node.meta.textContent = "Sent";
          }
        } else if (current.node) {
          current.node.article.classList.remove("sp-msg-optimistic");
          current.node.meta.textContent = "";
          current.node.meta.className = "mt-1 text-right text-[11px] text-danger font-semibold";
          const retryBtn = document.createElement("button");
          retryBtn.type = "button";
          retryBtn.className = "underline hover:opacity-80";
          retryBtn.textContent = "Not sent · Retry";
          retryBtn.addEventListener("click", () => {
            if (!draft) return;
            current.node.article.remove();
            draft.value = current.trimmed;
            syncComposer();
            composer.requestSubmit();
          });
          current.node.meta.append(retryBtn);
        }
      });
    }

    // Group info drawer / dialog
    const membersDialog = document.getElementById("members-dialog");
    const groupDrawer = document.getElementById("group-info-drawer");
    for (const trigger of document.querySelectorAll("#open-members, [data-drawer-toggle]")) {
      trigger.addEventListener("click", () => {
        if (groupDrawer && window.matchMedia("(min-width: 1024px)").matches) {
          groupDrawer.classList.toggle("lg:flex");
          const expanded = groupDrawer.classList.contains("lg:flex");
          trigger.setAttribute("aria-expanded", String(expanded));
          return;
        }
        if (membersDialog && membersDialog.showModal) {
          membersDialog.showModal();
        }
      });
    }
    if (membersDialog && membersDialog.dataset.openOnLoad === "1" && membersDialog.showModal) {
      membersDialog.showModal();
    }
  });
})();
