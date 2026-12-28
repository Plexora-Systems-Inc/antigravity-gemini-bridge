(() => {
  "use strict";

  const commonJS = typeof module !== "undefined" && module.exports;
  const selectors = commonJS ? require("./selectors.js") : globalThis.AGB_SELECTORS;
  const markdown = commonJS ? require("./md_converter.js") : globalThis.AGB_MD;

  function hidden(node) {
    for (let current = node; current; current = current.parentElement || current.getRootNode?.()?.host) {
      if (current.nodeType === 9) break;
      if (current.hidden || current.getAttribute?.("aria-hidden") === "true" ||
          current.style?.display === "none" || current.style?.visibility === "hidden") return true;
    }
    return false;
  }

  function isStreaming(doc) {
    return selectors.streamingIndicators.some((selector) =>
      Array.from(doc.querySelectorAll(selector)).some((node) => !hidden(node)));
  }

  function cleanTitle(doc) {
    const activeItem = selectors.chatTitle.filter((selector) => /current|active|selected/.test(selector));
    const choices = [...activeItem, ...selectors.chatTitle.filter((selector) => !activeItem.includes(selector))];
    for (const selector of choices) {
      for (const node of doc.querySelectorAll(selector)) {
        const title = (node.innerText ?? node.textContent ?? "").replace(/\s+/g, " ").trim();
        if (title && !hidden(node)) return title;
      }
    }
    return (doc.title || "").replace(/\s+/g, " ").trim()
      .replace(/\s+[-–—|]\s+(?:Google )?Gemini$/i, "") || "Gemini Chat";
  }

  function extractChat(doc, urlStr) {
    const route = selectors.parseGeminiRoute(urlStr);
    if (!route.isChatRoute) return { ok: false, error: "not_chat_route" };
    if (isStreaming(doc)) return { ok: false, error: "chat_streaming", isStreaming: true };

    const candidates = new Map();
    for (const [role, queries] of [["user", selectors.userTurns], ["model", selectors.modelTurns]]) {
      for (const query of queries) {
        for (const node of doc.querySelectorAll(query)) {
          if (!candidates.has(node) && !hidden(node)) candidates.set(node, role);
        }
      }
    }
    // Fallback selectors often find content inside an already matched turn.
    const ordered = Array.from(candidates.keys()).filter((node) => {
      for (let parent = node.parentElement; parent; parent = parent.parentElement) {
        if (candidates.has(parent)) return false;
      }
      return true;
    }).sort((left, right) => {
      const position = left.compareDocumentPosition(right);
      if (position & 4) return -1; // DOCUMENT_POSITION_FOLLOWING
      if (position & 2) return 1; // DOCUMENT_POSITION_PRECEDING
      return 0;
    });

    const turns = [];
    for (const node of ordered) {
      const content = markdown.toMarkdown(node);
      if (content.trim()) turns.push({ role: candidates.get(node), content });
    }

    if (!turns.length) return { ok: false, error: "no_turns_found" };
    return {
      ok: true,
      chat: { chat_id: route.chatId, url: new URL(urlStr).href, title: cleanTitle(doc), turns },
    };
  }

  const isTextarea = (node) => (node.localName || node.tagName || "").toLowerCase() === "textarea";

  function findComposer(doc) {
    // Search by selector priority across the document and reachable open shadow roots.
    const roots = [doc];
    for (const root of roots) {
      for (const node of root.querySelectorAll("*")) {
        if (node.shadowRoot) roots.push(node.shadowRoot);
      }
    }
    for (const query of selectors.composer) {
      for (const root of roots) {
        for (const node of root.querySelectorAll(query)) {
          if (!hidden(node) && !node.disabled && !node.readOnly &&
              node.getAttribute?.("aria-disabled") !== "true" &&
              node.getAttribute?.("aria-readonly") !== "true") return node;
        }
      }
    }
    return null;
  }

  function editorText(editor) {
    const value = isTextarea(editor) ? editor.value : editor.innerText ?? editor.textContent;
    return (value || "").replace(/\r\n?/g, "\n");
  }

  function moveToEnd(doc, editor) {
    if (isTextarea(editor)) {
      if (typeof editor.setSelectionRange !== "function") return false;
      editor.setSelectionRange(editor.value.length, editor.value.length);
      return true;
    }
    const selection = editor.getRootNode?.()?.getSelection?.() || doc.getSelection?.();
    if (!selection || !doc.createRange) return false;
    const range = doc.createRange();
    range.selectNodeContents(editor);
    range.collapse(false);
    selection.removeAllRanges();
    selection.addRange(range);
    return true;
  }

  function appendText(doc, editor, payload) {
    if (isTextarea(editor)) {
      editor.value += payload;
      moveToEnd(doc, editor);
    } else {
      // Preserve existing child nodes and insert the brief as text, including line breaks.
      const fragment = doc.createDocumentFragment();
      const lines = payload.split("\n");
      for (const [index, line] of lines.entries()) {
        if (index) fragment.appendChild(doc.createElement("br"));
        if (line) fragment.appendChild(doc.createTextNode(line));
      }
      editor.appendChild(fragment);
    }

    const view = doc.defaultView || globalThis;
    const event = typeof view.InputEvent === "function"
      ? new view.InputEvent("input", { bubbles: true, composed: true, inputType: "insertText", data: payload })
      : new view.Event("input", { bubbles: true, composed: true });
    editor.dispatchEvent(event);
  }

  function injectIntoComposer(doc, text, options = {}) {
    const editor = findComposer(doc);
    if (!editor) return { ok: false, reason: "composer_not_found" };
    if (typeof text !== "string" || !text.trim()) return { ok: false, reason: "empty_text" };

    const original = editorText(editor);
    const preservedDraft = original.length > 0;
    const snippet = text.replace(/\r\n?/g, "\n");
    const payload = preservedDraft ? "\n\n---\n\n" + snippet : snippet;
    const expected = original + payload;
    const retained = () => {
      if (editor.isConnected === false) return false;
      const current = editorText(editor);
      // A contenteditable can expose a final browser-generated line break through innerText.
      return current === expected || (!isTextarea(editor) && current === expected + "\n");
    };

    try {
      editor.focus();
      const ready = moveToEnd(doc, editor);
      if (options.allowExecCommand !== false && ready && typeof doc.execCommand === "function") {
        try {
          doc.execCommand("insertText", false, payload);
        } catch {
          // Some editors disable execCommand but accept text nodes and an input event.
        }
        if (retained()) return { ok: true, method: "execCommand", preservedDraft };
        if (editorText(editor) !== original || editor.isConnected === false) {
          return { ok: false, reason: "injection_not_retained" };
        }
      }
      appendText(doc, editor, payload);
      if (retained()) return { ok: true, method: "dom", preservedDraft };
    } catch {
      return { ok: false, reason: "injection_not_retained" };
    }
    return { ok: false, reason: "injection_not_retained" };
  }

  const extractor = Object.freeze({ isStreaming, extractChat, findComposer, injectIntoComposer });
  globalThis.AGB_EXTRACTOR = extractor;
  if (commonJS) module.exports = extractor;
})();
