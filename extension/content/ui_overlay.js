(() => {
  "use strict";

  const commonJS = typeof module !== "undefined" && module.exports;
  const selectors = commonJS ? require("./selectors.js") : globalThis.AGB_SELECTORS;

  function createGenerationGuard(initialUrl) {
    let url = initialUrl;
    let chatId = selectors.parseGeminiRoute(url).chatId;
    let navigationGeneration = 0;
    return {
      update(nextUrl) {
        if (url === nextUrl) return false;
        url = nextUrl;
        chatId = selectors.parseGeminiRoute(url).chatId;
        navigationGeneration++;
        return true;
      },
      capture() {
        return { navigationGeneration, chatId };
      },
      isCurrent(snapshot) {
        return snapshot.navigationGeneration === navigationGeneration && snapshot.chatId === chatId;
      },
    };
  }

  if (commonJS) {
    module.exports = { createGenerationGuard };
    return;
  }
  if (globalThis.__AGB_UI_MOUNTED__) return;

  const extractor = globalThis.AGB_EXTRACTOR;
  const guard = createGenerationGuard(window.location.href);
  const host = document.createElement("antigravity-gemini-bridge");
  const shadow = host.attachShadow({ mode: "closed" });
  const style = document.createElement("style");
  style.textContent = `
    :host {
      all: initial;
      position: fixed !important;
      inset: auto 16px 16px auto !important;
      z-index: 2147483647 !important;
      display: block !important;
      color-scheme: dark;
      font: 13px/1.4 system-ui, sans-serif;
      color: #f2f6fb;
    }
    [hidden] { display: none !important; }
    .pill {
      display: flex;
      flex-wrap: wrap;
      justify-content: flex-end;
      gap: 4px;
      padding: 4px;
      border: 1px solid #47556b;
      border-radius: 20px;
      background: #172132;
      box-shadow: 0 3px 12px #0005;
    }
    button {
      border: 0;
      border-radius: 16px;
      padding: 5px 12px;
      min-height: 28px;
      font: inherit;
      font-weight: 650;
      color: inherit;
      background: transparent;
      cursor: pointer;
    }
    button:hover { background: #324560; }
    button:disabled { opacity: .55; cursor: wait; }
    button:focus-visible { outline: 2px solid #fff; outline-offset: -2px; }
    .update { background: #195c5b; }
    .update:hover { background: #237574; }
    .force { background: #6b4422; }
    .force:hover { background: #81562d; }
    .toast {
      position: absolute;
      inset: auto 0 calc(100% + 8px) auto;
      box-sizing: border-box;
      width: max-content;
      max-width: min(290px, calc(100vw - 32px));
      padding: 8px 12px;
      border: 1px solid #527472;
      border-radius: 10px;
      background: #172132;
      box-shadow: 0 3px 12px #0005;
      overflow-wrap: anywhere;
    }
    .toast[data-tone="warning"] { border-color: #e7b65e; }
    .toast[data-tone="error"] { border-color: #f5a4a4; }
  `;

  const pill = document.createElement("div");
  pill.className = "pill";
  pill.setAttribute("role", "group");
  pill.setAttribute("aria-label", "Antigravity Gemini Bridge");

  function button(text, className) {
    const element = document.createElement("button");
    element.type = "button";
    element.textContent = text;
    if (className) element.className = className;
    pill.appendChild(element);
    return element;
  }

  const syncButton = button("Sync");
  const forceButton = button("Force Replace", "force");
  const updateButton = button("Inject Update", "update");
  forceButton.hidden = true;
  updateButton.hidden = true;

  const toast = document.createElement("div");
  toast.className = "toast";
  toast.setAttribute("role", "status");
  toast.setAttribute("aria-atomic", "true");
  toast.hidden = true;
  shadow.append(style, pill, toast);
  document.documentElement.appendChild(host);
  globalThis.__AGB_UI_MOUNTED__ = true;

  let toastTimer;
  let outboxRevision = 0;
  let injecting = false;
  let pendingBrief = null;
  let injectedBriefId = null;
  let forceChat = null;
  let pendingNavigation = null;

  function clearToast() {
    window.clearTimeout(toastTimer);
    toast.hidden = true;
  }

  function showToast(message, tone = "success") {
    clearToast();
    toast.textContent = message;
    toast.dataset.tone = tone;
    toast.hidden = false;
    toastTimer = window.setTimeout(clearToast, 6500);
  }

  function send(message) {
    return new Promise((resolve, reject) => {
      chrome.runtime.sendMessage(message, (response) => {
        const runtimeError = chrome.runtime.lastError;
        if (runtimeError) reject(new Error(runtimeError.message));
        else if (!response?.ok) reject(new Error(response?.error?.message || "The bridge did not respond."));
        else resolve(response);
      });
    });
  }

  function setPendingBrief(brief) {
    pendingBrief = brief;
    updateButton.hidden = !brief;
    updateButton.textContent = brief && brief.brief_id === injectedBriefId
      ? "Retry Acknowledgment" : "Inject Update";
  }

  function applyRoute(url) {
    if (!guard.update(url)) return false;
    outboxRevision++;
    injectedBriefId = null;
    setPendingBrief(null);
    injecting = false;
    updateButton.disabled = false;
    syncButton.disabled = false;
    forceChat = null;
    forceButton.hidden = true;
    clearToast();
    return true;
  }

  function checkNavigation() {
    const url = window.location.href;
    const pending = pendingNavigation;
    if (pending && url === pending.from) return;
    pendingNavigation = null;
    if (applyRoute(url) || pending) void refreshOutbox();
  }

  function isCurrent(snapshot) {
    checkNavigation();
    return !pendingNavigation && guard.isCurrent(snapshot);
  }

  async function refreshOutbox() {
    const snapshot = guard.capture();
    if (pendingNavigation || !snapshot.chatId || injecting || document.visibilityState === "hidden") return;

    const revision = ++outboxRevision;
    try {
      const response = await send({ action: "get_outbox", chat_id: snapshot.chatId });
      if (!isCurrent(snapshot) || revision !== outboxRevision) return;
      const valid = response.exists === true && response.chat_id === snapshot.chatId &&
        selectors.isValidId(response.brief_id) && typeof response.markdown === "string" && response.markdown.trim();
      setPendingBrief(valid ? response : null);
    } catch {
      if (isCurrent(snapshot) && revision === outboxRevision) setPendingBrief(null);
    }
  }

  async function sync(forceReplace = false) {
    checkNavigation();
    const snapshot = guard.capture();
    if (pendingNavigation || syncButton.disabled) return;
    if (!snapshot.chatId) {
      showToast("Open a Gemini conversation to sync it.", "warning");
      return;
    }
    const originalCapture = forceReplace ? forceChat : null;
    if (forceReplace && !originalCapture) return;
    forceChat = null;
    forceButton.hidden = true;

    syncButton.disabled = true;
    try {
      const result = originalCapture
        ? { ok: !extractor.isStreaming(document), isStreaming: true, chat: originalCapture }
        : extractor.extractChat(document, window.location.href);
      if (!result.ok) {
        const message = result.isStreaming
          ? "Gemini is still responding. Sync after the response finishes."
          : "No conversation turns were found to sync.";
        showToast(message, "warning");
        return;
      }
      const message = { action: "upsert_chat", chat: result.chat };
      if (forceReplace) message.force_replace = true;
      const response = await send(message);
      if (!isCurrent(snapshot)) return;

      if (response.status === "partial_shrink_blocked") {
        forceChat = result.chat;
        forceButton.hidden = false;
        showToast(`Captured ${result.chat.turns.length} turns. The saved chat has ${response.previous_turns_count} turns. Force Replace overwrites it with this capture.`, "warning");
      } else {
        const count = response.turns_count ?? result.chat.turns.length;
        showToast(`Synced ${count} ${count === 1 ? "turn" : "turns"}.`);
        void refreshOutbox();
      }
    } catch (error) {
      if (isCurrent(snapshot)) showToast(error.message || "Sync failed.", "error");
    } finally {
      if (isCurrent(snapshot)) syncButton.disabled = false;
    }
  }

  async function injectUpdate() {
    checkNavigation();
    const snapshot = guard.capture();
    const brief = pendingBrief;
    if (pendingNavigation || injecting || !brief || brief.chat_id !== snapshot.chatId) return;

    injecting = true;
    outboxRevision++;
    updateButton.disabled = true;
    try {
      if (injectedBriefId !== brief.brief_id) {
        const result = extractor.injectIntoComposer(document, brief.markdown);
        if (!isCurrent(snapshot)) return;
        if (!result.ok) {
          await navigator.clipboard.writeText(brief.markdown);
          if (isCurrent(snapshot)) {
            const platform = navigator.userAgentData?.platform || navigator.platform || "";
            const shortcut = /mac/i.test(platform) ? "Cmd+V" : "Ctrl+V";
            showToast(`Update copied. Press ${shortcut} to paste it into Gemini.`, "warning");
          }
          return;
        }
        injectedBriefId = brief.brief_id;
      }

      await send({ action: "ack_outbox", chat_id: snapshot.chatId, brief_id: brief.brief_id, userConfirmed: true });
      if (!isCurrent(snapshot)) return;
      setPendingBrief(null);
      showToast("Update inserted into the composer.");
    } catch (error) {
      if (!isCurrent(snapshot)) return;
      if (injectedBriefId === brief.brief_id) {
        setPendingBrief(brief);
        showToast("Update inserted. The bridge could not acknowledge delivery.", "warning");
      } else {
        showToast("The update could not be inserted or copied. Open the Gemini composer and try again.", "error");
      }
    } finally {
      if (isCurrent(snapshot)) {
        injecting = false;
        updateButton.disabled = false;
      }
    }
  }

  syncButton.addEventListener("click", (event) => { if (event?.isTrusted) void sync(); });
  forceButton.addEventListener("click", (event) => { if (event?.isTrusted) void sync(true); });
  updateButton.addEventListener("click", (event) => { if (event?.isTrusted) void injectUpdate(); });
  window.addEventListener("popstate", checkNavigation);
  window.addEventListener("hashchange", checkNavigation);
  window.navigation?.addEventListener("navigate", (event) => {
    const url = event.destination?.url;
    if (!url || url === window.location.href) return;
    const transition = { from: window.location.href };
    pendingNavigation = transition;
    applyRoute(url);
    event.signal?.addEventListener("abort", () => {
      if (pendingNavigation !== transition) return;
      pendingNavigation = null;
      if (applyRoute(window.location.href)) void refreshOutbox();
    }, { once: true });
  });
  window.navigation?.addEventListener("currententrychange", checkNavigation);

  function refreshVisible() {
    checkNavigation();
    if (document.visibilityState !== "hidden") void refreshOutbox();
  }

  document.addEventListener("visibilitychange", refreshVisible);
  window.addEventListener("focus", refreshVisible);
  new MutationObserver(checkNavigation).observe(document.documentElement, { childList: true, subtree: true });
  window.setInterval(checkNavigation, 500);
  window.setInterval(refreshVisible, 15000);
  void refreshOutbox();
})();
