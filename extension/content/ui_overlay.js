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
    .agy-status {
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 12px;
      border-radius: 14px;
      background: #26354a;
      font-size: 12px;
    }
    .agy-title { max-width: min(180px, 40vw); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .dot { width: 7px; height: 7px; border-radius: 50%; background: #94a3b8; }
    .dot[data-state="synced"] { background: #4ade80; }
    .dot[data-state="waiting"] { background: #fbbf24; }
    .badge {
      position: absolute;
      top: -6px;
      right: -6px;
      min-width: 18px;
      height: 18px;
      box-sizing: border-box;
      border-radius: 999px;
      background: #ef4444;
      color: #fff;
      font-size: 10px;
      font-weight: 700;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 0 5px;
    }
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
  const statusBox = document.createElement("div");
  statusBox.className = "agy-status";
  statusBox.hidden = true;
  const dot = document.createElement("span");
  dot.className = "dot";
  const agyTitle = document.createElement("span");
  agyTitle.className = "agy-title";
  const badge = document.createElement("span");
  badge.className = "badge";
  badge.hidden = true;
  statusBox.append(dot, agyTitle, badge);
  pill.appendChild(statusBox);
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
  let statusRevision = 0;
  let legacyHost = false;
  let syncState = {};
  let pendingAgyAck = null;
  let watchTimer;
  let watchInFlight = false;
  let lastFingerprint = null;
  let lastAutoWatchTurns = 0;
  const turnOwners = new WeakMap();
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
        else if (!response?.ok) {
          const error = new Error(response?.error?.message || "The bridge did not respond.");
          error.code = response?.error?.code;
          reject(error);
        } else resolve(response);
      });
    });
  }

  function setPendingBrief(brief) {
    pendingBrief = brief;
    updateButton.hidden = !brief;
    updateButton.textContent = brief && brief.brief_id === injectedBriefId
      ? "Retry Acknowledgment" : "Inject Update";
  }

  function hasUpdates() {
    return syncState.bound === true && (syncState.agy_badge_count > 0 || syncState.has_outbox === true);
  }

  function renderStatus() {
    const bound = syncState.bound === true;
    const count = bound ? syncState.agy_badge_count : 0;
    statusBox.hidden = !bound;
    agyTitle.textContent = bound ? `AGY: ${syncState.agy_short_title || syncState.agy_title || "Untitled"}` : "";
    agyTitle.setAttribute("title", bound ? syncState.agy_title || "" : "");
    badge.hidden = !(count > 0);
    badge.textContent = count > 99 ? "99+" : String(count || 0);
    dot.dataset.state = hasUpdates() || syncState.gemini_unsynced_turns > 0 ? "waiting"
      : !bound || syncState.gemini_stored_turns === 0 ? "idle" : "synced";
    dot.setAttribute("title", dot.dataset.state);
  }

  // A new URL can become current while Gemini still displays the old turn nodes.
  // Track node identities only, without extracting unbound conversation text.
  function rememberTurnNodes() {
    const { chatId } = guard.capture();
    if (!chatId || pendingNavigation) return;
    for (const query of [...selectors.userTurns, ...selectors.modelTurns]) {
      for (const node of document.querySelectorAll(query)) {
        if (!turnOwners.has(node)) turnOwners.set(node, chatId);
      }
    }
  }

  function applyRoute(url) {
    if (!guard.update(url)) return false;
    statusRevision++;
    syncState = {};
    pendingAgyAck = null;
    renderStatus();
    window.clearTimeout(watchTimer);
    watchInFlight = false;
    lastFingerprint = null;
    lastAutoWatchTurns = 0;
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
    if (applyRoute(url) || pending) {
      void refreshStatus();
      return true;
    }
  }

  function isCurrent(snapshot) {
    checkNavigation();
    return !pendingNavigation && guard.isCurrent(snapshot);
  }

  function fingerprint(turns) {
    let length = 0;
    let hash = 0;
    for (const { role, content } of turns) {
      length += content.length;
      hash = Math.imul(hash, 31) + role.charCodeAt(0);
      for (let i = 0; i < content.length; i++) hash = Math.imul(hash, 31) + content.charCodeAt(i);
    }
    return `${turns.length}:${length}:${hash}`;
  }

  function canWatch() {
    return syncState.bound === true && syncState.auto_watch === true &&
      document.visibilityState !== "hidden" && !pendingNavigation;
  }

  async function autoWatch() {
    if (checkNavigation() || !canWatch() || watchInFlight || syncButton.disabled || forceChat ||
        extractor.isStreaming(document)) return;
    const snapshot = guard.capture();
    const result = extractor.extractChat(document, window.location.href, turnOwners);
    if (!result.ok || result.chat.turns.length < lastAutoWatchTurns) return;
    const next = fingerprint(result.chat.turns);
    if (next === lastFingerprint) return;
    watchInFlight = true;
    try {
      const response = await send({ action: "upsert_chat", chat: result.chat, auto_watch: true });
      if (!isCurrent(snapshot) || !canWatch() || syncButton.disabled) return;
      if (response.status === "partial_shrink_blocked") {
        lastAutoWatchTurns = Math.max(lastAutoWatchTurns, response.previous_turns_count);
        return;
      }
      lastFingerprint = next;
      lastAutoWatchTurns = Math.max(lastAutoWatchTurns, result.chat.turns.length);
    } catch {
      // Leave the fingerprint unchanged so the next check can retry silently.
    } finally {
      if (isCurrent(snapshot)) watchInFlight = false;
    }
  }

  async function refreshStatus() {
    const snapshot = guard.capture();
    if (pendingNavigation || !snapshot.chatId || injecting || document.visibilityState === "hidden") return;

    const revision = ++statusRevision;
    const current = () => isCurrent(snapshot) && revision === statusRevision;
    try {
      if (!legacyHost) {
        const status = await send({
          action: "get_sync_status", chat_id: snapshot.chatId, route_url: window.location.href,
        }).catch((error) => {
          if (error.code !== "invalid_action") throw error;
          return null;
        });
        if (!current()) return;
        if (status && status.chat_id !== snapshot.chatId) return;
        legacyHost = !status;
        if (!status?.bound || status.agy_conv_id !== syncState.agy_conv_id) pendingAgyAck = null;
        syncState = status || {};
        renderStatus();
        if (syncState.bound === true) {
          setPendingBrief(null);
          lastAutoWatchTurns = Math.max(lastAutoWatchTurns, syncState.gemini_stored_turns || 0);
          if (canWatch()) void autoWatch();
          return;
        }
        if (!legacyHost && !syncState.has_outbox) {
          setPendingBrief(null);
          return;
        }
      }
      const response = await send({ action: "get_outbox", chat_id: snapshot.chatId });
      if (!current()) return;
      const valid = response.exists === true && response.chat_id === snapshot.chatId &&
        selectors.isValidId(response.brief_id) && typeof response.markdown === "string" && response.markdown.trim();
      setPendingBrief(valid ? response : null);
    } catch {
      if (!current()) return;
      syncState = { ...syncState, auto_watch: false };
      setPendingBrief(null);
    }
  }

  async function syncAgy(snapshot) {
    const conversation = syncState.agy_conv_id;
    const current = () => isCurrent(snapshot) && syncState.bound === true && syncState.agy_conv_id === conversation;
    if (!pendingAgyAck) {
      const delta = await send({
        action: "pull_agy_delta", chat_id: snapshot.chatId, route_url: window.location.href,
      });
      if (!current() || delta.chat_id !== snapshot.chatId ||
          (delta.agy_conv_id && conversation && delta.agy_conv_id !== conversation)) return;
      if (!delta.has_delta || typeof delta.markdown !== "string" || !delta.markdown.trim()) {
        showToast("Synced. No Antigravity update to attach.");
        void refreshStatus();
        return;
      }
      const attached = await extractor.attachTextAsFile(document, delta.markdown, delta.filename, {
        isCurrent: current,
      });
      if (!current()) return;
      if (!attached.ok) {
        try {
          await navigator.clipboard.writeText(delta.markdown);
          if (current()) {
            showToast("Could not attach file automatically. Copied update to clipboard — paste or retry Sync.", "warning");
          }
        } catch {
          if (current()) showToast("Could not attach or copy the update. Retry Sync.", "warning");
        }
        return;
      }
      pendingAgyAck = {
        chat_id: snapshot.chatId, agy_conv_id: conversation,
        to_step: delta.to_step, brief_id: delta.brief_id, filename: attached.filename,
      };
    }

    const { chat_id, agy_conv_id, to_step, brief_id, filename } = pendingAgyAck;
    try {
      const ackMsg = {
        action: "ack_agy_sync", chat_id, to_step, brief_id,
        userConfirmed: true, route_url: window.location.href,
      };
      if (agy_conv_id) ackMsg.agy_conv_id = agy_conv_id;
      await send(ackMsg);
    } catch {
      if (current()) showToast("File attached. Click Sync to retry acknowledgment.", "warning");
      return;
    }
    if (!current()) return;
    pendingAgyAck = null;
    statusRevision++;
    syncState = { ...syncState, agy_badge_count: 0, has_outbox: false, outbox_brief_id: null };
    renderStatus();
    showToast(`Synced & attached ${filename}. Review and press Enter to send.`);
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
        : extractor.extractChat(document, window.location.href, turnOwners);
      if (!result.ok) {
        const message = result.reason === "chat_loading"
          ? "Gemini is still loading this conversation. Try again in a moment."
          : result.isStreaming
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
        return;
      }
      lastFingerprint = fingerprint(result.chat.turns);
      lastAutoWatchTurns = result.chat.turns.length;
      if (pendingAgyAck?.chat_id === snapshot.chatId || hasUpdates()) {
        await syncAgy(snapshot);
        return;
      }
      const count = response.turns_count ?? result.chat.turns.length;
      showToast(`Synced ${count} ${count === 1 ? "turn" : "turns"}.`);
      void refreshStatus();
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
    statusRevision++;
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
    rememberTurnNodes();
    const transition = { from: window.location.href };
    pendingNavigation = transition;
    applyRoute(url);
    event.signal?.addEventListener("abort", () => {
      if (pendingNavigation !== transition) return;
      pendingNavigation = null;
      if (applyRoute(window.location.href)) void refreshStatus();
    }, { once: true });
  });
  window.navigation?.addEventListener("currententrychange", checkNavigation);

  function refreshVisible() {
    if (!checkNavigation()) void refreshStatus();
  }

  document.addEventListener("visibilitychange", refreshVisible);
  window.addEventListener("focus", refreshVisible);
  new MutationObserver(() => {
    if (checkNavigation() || !canWatch()) return;
    window.clearTimeout(watchTimer);
    watchTimer = window.setTimeout(autoWatch, 500);
  }).observe(document.documentElement, { childList: true, characterData: true, subtree: true });
  window.setInterval(checkNavigation, 500);
  window.setInterval(refreshVisible, 5000);
  rememberTurnNodes();
  void refreshStatus();
})();
