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

  const GENERIC_TITLES = /^(?:google\s+)?gemini$|^new\s+chat$/i;

  function isGenericTitle(title) {
    return !title || GENERIC_TITLES.test(title);
  }

  function cleanText(node) {
    return (node?.innerText ?? node?.textContent ?? "").replace(/\s+/g, " ").trim();
  }

  function nodeRouteChatId(node) {
    const href = node?.getAttribute?.("href");
    if (!href) return null;
    try {
      return selectors.parseGeminiRoute(new URL(href, selectors.GEMINI_ORIGIN).href).chatId;
    } catch {
      return null;
    }
  }

  function ancestorLinkChatId(node) {
    for (let current = node; current; current = current.parentElement) {
      if ((current.localName || current.tagName || "").toLowerCase() === "a") {
        return { found: true, chatId: nodeRouteChatId(current) };
      }
    }
    return { found: false, chatId: null };
  }

  function cleanTitle(doc, chatId, turns = []) {
    // 1. Exact chatId link in DOM (avoids Notebook/Folder sidebar entries).
    if (chatId) {
      for (const link of doc.querySelectorAll("a[href]")) {
        if (hidden(link) || nodeRouteChatId(link) !== chatId) continue;
        const inner = link.querySelector?.('[data-test-id="conversation-title"], .conversation-title');
        const candidate = cleanText(inner) || cleanText(link);
        if (!isGenericTitle(candidate)) return candidate;
      }
    }
    // 2. Dedicated conversation title header (skip links pointing to a different route or notebook).
    for (const selector of ['[data-test-id="conversation-title"]', ".conversation-title", "conversation-title"]) {
      for (const node of doc.querySelectorAll(selector)) {
        if (hidden(node)) continue;
        const ancestor = ancestorLinkChatId(node);
        if (ancestor.found && ancestor.chatId !== chatId) continue;
        const candidate = cleanText(node);
        if (!isGenericTitle(candidate)) return candidate;
      }
    }
    // 3. document.title stripped of the Gemini suffix.
    const docTitle = (doc.title || "").replace(/\s+/g, " ").trim()
      .replace(/\s+[-–—|]\s+(?:Google )?Gemini$/i, "").trim();
    if (!isGenericTitle(docTitle)) return docTitle;
    // 4. Active conversation item (ignore links pointing elsewhere).
    for (const selector of [".conversation.selected", ".conversation.active"]) {
      for (const node of doc.querySelectorAll(selector)) {
        if (hidden(node)) continue;
        const ancestor = ancestorLinkChatId(node);
        if (ancestor.found && ancestor.chatId !== chatId) continue;
        const candidate = cleanText(node);
        if (!isGenericTitle(candidate)) return candidate;
      }
    }
    // 5. Fallback to first user turn snippet.
    const firstUser = turns.find((turn) => turn.role === "user" && turn.content.trim());
    if (firstUser) {
      const line = firstUser.content.split(/\r?\n/).find((part) => part.trim()) || "";
      const snippet = line.replace(/\s+/g, " ").trim();
      if (snippet) return snippet.length > 60 ? snippet.slice(0, 59).trimEnd() + "…" : snippet;
    }
    return "Gemini Chat";
  }

  function extractChat(doc, urlStr, turnOwners) {
    const route = selectors.parseGeminiRoute(urlStr);
    if (!route.isChatRoute) return { ok: false, error: "not_chat_route" };
    if (isStreaming(doc)) return { ok: false, error: "chat_streaming", isStreaming: true };

    const candidates = new Map();
    for (const [role, queries] of [["user", selectors.userTurns], ["model", selectors.modelTurns]]) {
      for (const query of queries) {
        for (const node of doc.querySelectorAll(query)) {
          if (candidates.has(node) || hidden(node)) continue;
          const owner = turnOwners?.get(node);
          if (owner && owner !== route.chatId) return { ok: false, error: "chat_loading" };
          turnOwners?.set(node, route.chatId);
          candidates.set(node, role);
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
      chat: { chat_id: route.chatId, url: new URL(urlStr).href, title: cleanTitle(doc, route.chatId, turns), turns },
    };
  }

  const isTextarea = (node) => (node.localName || node.tagName || "").toLowerCase() === "textarea";

  function* matchingNodes(doc, queries) {
    // Search by selector priority across the document and reachable open shadow roots.
    const roots = [doc];
    for (const root of roots) {
      for (const node of root.querySelectorAll("*")) {
        if (node.shadowRoot) roots.push(node.shadowRoot);
      }
    }
    for (const query of queries) {
      for (const root of roots) yield* root.querySelectorAll(query);
    }
  }

  function findComposer(doc) {
    for (const node of matchingNodes(doc, selectors.composer)) {
      if (!hidden(node) && !node.disabled && !node.readOnly &&
          node.getAttribute?.("aria-disabled") !== "true" &&
          node.getAttribute?.("aria-readonly") !== "true") return node;
    }
    return null;
  }

  function sanitizeFilename(name) {
    const base = typeof name === "string" ? name.split(/[\\/]/).pop().trim() : "";
    const extension = base.match(/\.(txt|md)$/i)?.[0].toLowerCase() || ".txt";
    const stem = base.replace(/\.(txt|md)$/i, "").replace(/[^\p{L}\p{N}_. -]/gu, "")
      .replace(/\.{2,}/g, ".").replace(/^[. ]+|[. ]+$/g, "");
    if (!stem) return "antigravity-sync.txt";
    return stem.slice(0, 80 - extension.length) + extension;
  }

  function findFileInput(doc) {
    for (const input of matchingNodes(doc, selectors.fileInputs)) {
      if (input.disabled || input.getAttribute("aria-disabled") === "true") continue;
      const accept = (input.accept || input.getAttribute("accept") || "").toLowerCase().trim();
      if (!accept || accept.split(/\s*,\s*/).some((type) =>
        ["text/plain", "text/markdown", "text/*", ".txt", ".md", "*/*"].includes(type))) return input;
    }
    return null;
  }

  function attachmentChips(doc, safeName) {
    const chips = new Set(matchingNodes(doc, selectors.attachmentChips));
    const named = new Set();
    for (const chip of chips) {
      if ([chip.textContent, chip.getAttribute("aria-label"), chip.getAttribute("title")]
        .some((value) => value?.includes(safeName))) named.add(chip);
    }
    return { count: chips.size, named };
  }

  function hasAttachmentEvidence(doc, safeName, before) {
    const after = attachmentChips(doc, safeName);
    return after.count > before.count || Array.from(after.named).some((chip) => !before.named.has(chip));
  }

  async function attachTextAsFile(doc, text, filename, options = {}) {
    const safeName = sanitizeFilename(filename);
    const view = doc.defaultView || globalThis;
    const FileCtor = view.File ?? globalThis.File;
    const DataTransferCtor = view.DataTransfer ?? globalThis.DataTransfer;
    const EventCtor = view.Event ?? globalThis.Event;
    if (typeof FileCtor !== "function" || typeof DataTransferCtor !== "function") {
      return { ok: false, reason: "file_api_unavailable", filename: safeName };
    }

    const file = new FileCtor([text], safeName, { type: "text/plain" });
    const before = attachmentChips(doc, safeName);
    const waitMs = options.verifyWaitMs ?? 120;
    const delay = view.setTimeout?.bind(view) ?? globalThis.setTimeout;
    const eventOptions = { bubbles: true, composed: true };

    function transferEvent(type, dt) {
      const paste = type === "paste";
      const Ctor = paste ? view.ClipboardEvent : view.DragEvent;
      const key = paste ? "clipboardData" : "dataTransfer";
      const init = { ...eventOptions, cancelable: true, [key]: dt };
      if (typeof Ctor === "function") return new Ctor(type, init);
      return Object.defineProperty(new EventCtor(type, init), key, { value: dt });
    }

    for (const method of ["file_input", "paste_file", "drop_file"]) {
      if (options.isCurrent && !options.isCurrent()) break;
      const input = method === "file_input" ? findFileInput(doc) : null;
      const target = method === "file_input" ? input : findComposer(doc) ||
        (method === "drop_file" && matchingNodes(doc, selectors.dropZones).next().value);
      if (!target) continue;
      try {
        const dt = new DataTransferCtor();
        dt.items.add(file);
        if (input) {
          input.files = dt.files;
          input.dispatchEvent(new EventCtor("input", eventOptions));
          input.dispatchEvent(new EventCtor("change", eventOptions));
        } else if (method === "paste_file") {
          target.focus();
          target.dispatchEvent(transferEvent("paste", dt));
        } else {
          for (const type of ["dragenter", "dragover", "drop"]) target.dispatchEvent(transferEvent(type, dt));
        }
        if (waitMs > 0 && delay) await new Promise((resolve) => delay(resolve, waitMs));
        if (hasAttachmentEvidence(doc, safeName, before)) {
          return { ok: true, method, filename: safeName };
        }
      } catch {
        // A browser or custom editor may reject one path but support the next.
      }
    }
    return { ok: false, reason: "file_attach_not_verified", filename: safeName };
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

  const extractor = Object.freeze({
    isStreaming, extractChat, findComposer, injectIntoComposer, attachTextAsFile, findFileInput, sanitizeFilename,
  });
  globalThis.AGB_EXTRACTOR = extractor;
  if (commonJS) module.exports = extractor;
})();
