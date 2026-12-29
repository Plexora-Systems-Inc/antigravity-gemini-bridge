(() => {
  "use strict";

  const GEMINI_ORIGIN = "https://gemini.google.com";
  const EMPTY_ROUTE = Object.freeze({ chatId: null, path: "", isChatRoute: false });

  function isValidId(id) {
    return typeof id === "string" && id === id.trim() &&
      /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(id) &&
      !/^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$/i.test(id);
  }

  function parseGeminiRoute(urlStr) {
    if (typeof urlStr !== "string") return EMPTY_ROUTE;
    let url;
    try {
      url = new URL(urlStr);
    } catch {
      return EMPTY_ROUTE;
    }
    if (url.protocol !== "https:" || url.origin !== GEMINI_ORIGIN) return EMPTY_ROUTE;

    const path = url.pathname;
    const match = /^\/(?:app|u\/[0-9]+\/app|gem\/[^/]+)\/([^/]+)\/?$/.exec(path);
    const chatId = isValidId(match?.[1]) ? match[1] : null;
    return { chatId, path, isChatRoute: chatId !== null };
  }

  const AGB_SELECTORS = Object.freeze({
    GEMINI_ORIGIN,
    isValidId,
    parseGeminiRoute,
    userTurns: Object.freeze([
      "user-query", '[data-message-author-role="user"]', ".query-content",
      '[data-test-id="user-query"]', ".user-query",
    ]),
    modelTurns: Object.freeze([
      "model-response", '[data-message-author-role="model"]', ".response-content",
      "message-content", '[data-test-id="model-response"]',
    ]),
    turnContainers: Object.freeze([
      "conversation-container", ".conversation-container", '[data-test-id="conversation-turn"]',
    ]),
    codeBlocks: Object.freeze(["pre > code", "code-block pre code"]),
    codeLanguage: Object.freeze([
      '[class*="language-"]', '[data-test-id="code-language"]', "header span",
      ".code-block-decoration span", ".code-block-header span",
    ]),
    chatTitle: Object.freeze([
      '[data-test-id="conversation-title"]', ".conversation-title", 'a[aria-current="page"]',
      '[role="link"][aria-current="page"]', ".conversation.selected", ".conversation.active",
    ]),
    composer: Object.freeze([
      'rich-textarea div[contenteditable="true"]', 'div[contenteditable="true"][role="textbox"]',
      'div[contenteditable="true"]', "textarea",
    ]),
    fileInputs: Object.freeze(['input[type="file"]']),
    dropZones: Object.freeze(["rich-textarea", ".input-area-container", ".text-input-field", "form"]),
    attachmentChips: Object.freeze([
      '[data-test-id="file-preview"]', ".file-preview", "uploader-file-preview", '[class*="file-chip"]',
      '[class*="attachment"]', '[aria-label*=".txt"]', '[aria-label*=".md"]',
    ]),
    streamingIndicators: Object.freeze([
      'button[aria-label*="Stop"]', '[data-is-streaming="true"]', ".streaming", "mat-progress-bar",
    ]),
  });

  globalThis.AGB_SELECTORS = AGB_SELECTORS;
  if (typeof module !== "undefined" && module.exports) module.exports = AGB_SELECTORS;
})();
