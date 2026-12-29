"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { createHash, createPublicKey } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { runInNewContext } = require("node:vm");
const { inflateSync } = require("node:zlib");

const extension = join(__dirname, "../extension");
const selectors = require("../extension/content/selectors.js");
const { toMarkdown } = require("../extension/content/md_converter.js");
const extractor = require("../extension/content/extractor.js");
const worker = require("../extension/background/service_worker.js");
const { createGenerationGuard } = require("../extension/content/ui_overlay.js");

const gemini = "https://gemini.google.com";
const chatUrl = (id) => `${gemini}/app/${id}`;
const sender = { id: "extension-id", frameId: 0, url: chatUrl("abc") };

class MockEvent {
  constructor(type, options = {}) {
    this.type = type;
    this.isTrusted = true;
    Object.assign(this, options);
  }
}

class MockNode {
  constructor(nodeType, nodes = []) {
    this.nodeType = nodeType;
    this.childNodes = [];
    this.listeners = new Map();
    this.append(...nodes);
  }

  append(...nodes) {
    for (let child of nodes) {
      if (typeof child === "string") child = new MockText(child);
      this.appendChild(child);
    }
  }

  appendChild(child) {
    if (child.nodeType === 11 && !child.host) {
      this.append(...child.childNodes);
    } else {
      this.childNodes.push(child);
      child.parentNode = this;
    }
    return child;
  }

  get parentElement() {
    return this.parentNode?.nodeType === 1 ? this.parentNode : null;
  }

  getRootNode() {
    return this.parentNode?.getRootNode() || this;
  }

  get textContent() {
    return this.childNodes.map((child) => child.textContent).join("");
  }

  set textContent(text) {
    this.childNodes = [];
    this.append(text);
  }

  get innerText() {
    return this.childNodes.map((child) => child.localName === "br" ? "\n" : child.innerText).join("");
  }

  querySelectorAll(selector) {
    const result = [];
    for (const child of this.childNodes) {
      if (child.matches?.(selector)) result.push(child);
      result.push(...child.querySelectorAll(selector));
    }
    return result;
  }

  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }

  dispatchEvent(event) {
    for (const handler of this.listeners.get(event.type) || []) handler(event);
  }

  compareDocumentPosition(other) {
    const nodes = this.getRootNode().querySelectorAll("*");
    return nodes.indexOf(this) < nodes.indexOf(other) ? 4 : 2;
  }
}

class MockText extends MockNode {
  constructor(value) {
    super(3);
    this.nodeValue = value;
  }

  get textContent() { return this.nodeValue; }
  get innerText() { return this.nodeValue; }
}

class MockElement extends MockNode {
  constructor(name, attributes, ...nodes) {
    super(1, nodes);
    this.localName = name;
    this.attributes = { ...attributes };
    this.dataset = {};
    this.value = "";
    this.shadowRoot = null;
  }

  getAttribute(key) { return this.attributes[key] ?? null; }
  setAttribute(key, value) { this.attributes[key] = value; }
  get className() { return this.attributes.class || ""; }
  set className(value) { this.attributes.class = value; }

  focus() { this.focused = true; }
  setSelectionRange(start, end) { this.selection = [start, end]; }

  attachShadow({ mode }) {
    const root = new MockNode(11);
    root.host = this;
    if (mode === "open") this.shadowRoot = root;
    return root;
  }

  matches(selector) {
    const parts = selector.split(/\s+(?![^\[]*\])/).reverse();
    let current = this;
    for (const [index, part] of parts.entries()) {
      if (index === 0 && !matchesSimple(current, part)) return false;
      if (index === 0) continue;
      do {
        current = current?.parentElement;
      } while (current && !matchesSimple(current, part));
      if (!current) return false;
    }
    return true;
  }
}

function matchesSimple(node, part) {
  const name = /^[\w*-]+/.exec(part)?.[0];
  if (name && name !== "*" && node.localName !== name) return false;
  for (const [, cls] of part.replace(/\[[^\]]*\]/g, "").matchAll(/\.([\w-]+)/g)) {
    if (!node.className.split(/\s+/).includes(cls)) return false;
  }
  for (const [, key, operator, value] of part.matchAll(/\[([\w-]+)(?:(\*?=)"([^"]*)")?\]/g)) {
    const actual = node.getAttribute(key);
    if (actual === null || (operator === "=" && actual !== value) ||
        (operator === "*=" && !actual.includes(value))) return false;
  }
  return true;
}

const el = (name, attributes, ...nodes) => new MockElement(name, attributes, ...nodes);

class MockDocument extends MockNode {
  constructor(...nodes) {
    const root = el("html", {}, ...nodes);
    super(9, [root]);
    this.documentElement = root;
    this.defaultView = { InputEvent: MockEvent };
    this.visibilityState = "visible";
    this.title = "Untitled — Google Gemini";
  }

  createDocumentFragment() { return new MockNode(11); }
  createTextNode(value) { return new MockText(value); }
  createElement(name) { return el(name, {}); }
}

test("manifest pins a 2048-bit RSA public key and scopes Chrome permissions to Gemini", () => {
  const manifest = JSON.parse(readFileSync(join(extension, "manifest.json"), "utf8"));
  assert.equal(manifest.manifest_version, 3);
  assert.equal(manifest.name, "Antigravity Gemini Bridge");
  assert.equal(manifest.version, "0.2.1");
  assert.equal(manifest.description, "Minimal-permission local bridge syncing Gemini web conversations with Google Antigravity.");
  assert.deepEqual(manifest.action, { default_title: manifest.name });
  assert.deepEqual(manifest.background, { service_worker: "background/service_worker.js" });
  assert.deepEqual(manifest.permissions, ["nativeMessaging"]);
  assert.deepEqual(manifest.host_permissions, [`${gemini}/*`]);
  assert.deepEqual(manifest.content_scripts, [{
    matches: [`${gemini}/*`],
    js: ["selectors", "md_converter", "extractor", "ui_overlay"].map((name) => `content/${name}.js`),
    run_at: "document_idle",
  }]);
  for (const key of ["optional_permissions", "optional_host_permissions", "externally_connectable"]) {
    assert.equal(Object.hasOwn(manifest, key), false);
  }

  const der = Buffer.from(manifest.key, "base64");
  assert.equal(der.toString("base64"), manifest.key);
  const publicKey = createPublicKey({ key: der, format: "der", type: "spki" });
  assert.equal(publicKey.asymmetricKeyType, "rsa");
  assert.equal(publicKey.asymmetricKeyDetails.modulusLength, 2048);
  const extensionId = createHash("sha256").update(der).digest("hex").slice(0, 32)
    .replace(/[0-9a-f]/g, (digit) => String.fromCharCode(97 + Number.parseInt(digit, 16)));
  assert.match(extensionId, /^[a-p]{32}$/);

  assert.deepEqual(manifest.icons, {
    16: "icons/icon-16.png", 48: "icons/icon-48.png", 128: "icons/icon-128.png",
  });
  for (const [dimension, path] of Object.entries(manifest.icons)) {
    const size = Number(dimension);
    const png = readFileSync(join(extension, path));
    assert.equal(png.subarray(0, 8).toString("hex"), "89504e470d0a1a0a");
    assert.equal(png.subarray(12, 16).toString("ascii"), "IHDR");
    assert.equal(png.readUInt32BE(16), size);
    assert.equal(png.readUInt32BE(20), size);
    assert.equal(png[24], 8);
    assert.equal(png[25], 6);
    const chunks = [];
    for (let i = 8; i < png.length;) {
      const length = png.readUInt32BE(i);
      const name = png.subarray(i + 4, i + 8).toString("ascii");
      if (name === "IDAT") chunks.push(png.subarray(i + 8, i + 8 + length));
      i += length + 12;
      if (name === "IEND") assert.equal(i, png.length);
    }
    assert.equal(inflateSync(Buffer.concat(chunks)).length, size * (1 + size * 4));
  }
});

test("Gemini routes accept chat paths and reject unsafe or ambiguous IDs and origins", () => {
  const valid = ["/app/abc", "/u/2/app/a_1-2", "/gem/my-gem/chat123", "/u/2/gem/my-gem/chat456", "/app/xyz/"];
  for (const path of valid) {
    assert.deepEqual(selectors.parseGeminiRoute(`${gemini}${path}?mode=x#turn`), {
      path, chatId: path.split("/").filter(Boolean).at(-1), isChatRoute: true,
    });
  }
  for (const path of ["/app", "/u/2/app", "/gem/my-gem", "/app/CON", "/app/lPt9",
    "/app/%2e%2e%2fescape", "/app/a%0A", "/app/-abc", "/app/X.2", "/app/a/b", "/u/no/app/id",
    `/app/${"a".repeat(129)}`]) {
    const { chatId, isChatRoute } = selectors.parseGeminiRoute(gemini + path);
    assert.equal(chatId, null, path);
    assert.equal(isChatRoute, false, path);
  }
  for (const url of ["https://google.com/app/abc", "http://gemini.google.com/app/abc", "/app/abc",
    "https://gemini.google.com.evil.test/app/abc", "blob:https://gemini.google.com/app/abc", "not a URL"]) {
    assert.deepEqual(selectors.parseGeminiRoute(url), { path: "", chatId: null, isChatRoute: false });
  }
  assert.equal(selectors.isValidId("a".repeat(128)), true);
  assert.equal(selectors.isValidId("abc\n"), false);
  assert.equal(worker.parseChatIdFromUrl(`${gemini}/u/2/app/abc`), "abc");
});

test("service worker validates sender, actions, IDs and outbox confirmation", () => {
  assert.equal(worker.validateSender(sender, sender.id), true);
  for (const changes of [
    { id: "different" }, { frameId: 1 }, { frameId: undefined },
    { url: "https://evil.test/app/abc" }, { url: "bad url" },
    { url: `${gemini}:8443/app/abc` },
  ]) assert.equal(worker.validateSender({ ...sender, ...changes }, sender.id), false);
  assert.equal(worker.validateSender(null, sender.id), false);

  const errorCode = (message) => worker.validateBridgeRequest(message, sender.url).error.code;
  assert.equal(errorCode({ action: "publish_to_gemini" }), "invalid_action");
  assert.equal(errorCode({ action: "constructor" }), "invalid_action");
  assert.equal(errorCode({ action: "get_outbox", chat_id: "../abc" }), "invalid_chat_id");
  assert.equal(errorCode({ action: "get_outbox", chat_id: "NUL" }), "invalid_chat_id");
  assert.equal(errorCode({ action: "upsert_chat", chat: { chat_id: "different" } }), "chat_id_mismatch");
  assert.equal(errorCode({ action: "ack_outbox", chat_id: "abc", brief_id: "COM9", userConfirmed: true }), "invalid_brief_id");
  for (const userConfirmed of [undefined, false, 1, "true"]) {
    assert.equal(errorCode({ action: "ack_outbox", chat_id: "abc", brief_id: "brief-1", userConfirmed }),
      "confirmation_required");
  }
  const ack = { action: "ack_outbox", chat_id: "abc", brief_id: "brief-1", userConfirmed: true };
  assert.deepEqual(worker.validateBridgeRequest(ack, sender.url).payload,
    { protocol_version: 1, action: "ack_outbox", chat_id: "abc", brief_id: "brief-1" });

  const chat = { chat_id: "abc", url: sender.url, title: "Chat", turns: [{ role: "user", content: "Hi" }] };
  const serializedPayload = (force_replace) => JSON.parse(JSON.stringify(
    worker.validateBridgeRequest({ action: "upsert_chat", chat, force_replace }, sender.url).payload));
  assert.deepEqual(serializedPayload(true), { protocol_version: 1, action: "upsert_chat", force_replace: true, chat });
  assert.equal(Object.hasOwn(serializedPayload("true"), "force_replace"), false);

  const missing = worker.mapNativeError("Specified native messaging host not found.");
  for (const part of ["install.sh", "install.ps1", "--ext-id"]) assert.ok(missing.error.message.includes(part));
  assert.equal(worker.mapNativeError("Native host has exited.").error.code, "native_host_disconnected");
  assert.equal(worker.mapNativeError(new Error("Unexpected error")).error.message, "Unexpected error");
});

test("worker scopes status, pull and confirmed acknowledgments to the sender chat", () => {
  const validate = (message) => worker.validateBridgeRequest(message, sender.url);
  const ack = { action: "ack_agy_sync", chat_id: "abc", to_step: -1, userConfirmed: true };
  for (const action of ["get_sync_status", "pull_agy_delta", "ack_agy_sync"]) {
    const message = { ...ack, action };
    assert.deepEqual(validate(message).payload, {
      protocol_version: 1, action, chat_id: "abc", ...(action === ack.action && { to_step: -1 }),
    });
    assert.equal(validate({ ...message, chat_id: "other" }).error.code, "chat_id_mismatch");
    assert.equal(validate({ ...message, chat_id: "../abc" }).error.code, "invalid_chat_id");
    assert.equal(worker.validateBridgeRequest(message, gemini + "/app").error.code, "chat_id_mismatch");
  }
  for (const to_step of [-2, 1.5, "3", undefined, Number.MAX_SAFE_INTEGER + 1]) {
    assert.equal(validate({ ...ack, to_step }).error.code, "invalid_to_step");
  }
  assert.equal(validate({ ...ack, agy_conv_id: "../bad" }).error.code, "invalid_agy_conv_id");
  assert.equal(validate({ ...ack, agy_conv_id: "conv-1" }).payload.agy_conv_id, "conv-1");
  for (const userConfirmed of [undefined, false, "true"]) {
    assert.equal(validate({ ...ack, userConfirmed }).error.code, "confirmation_required");
  }
  assert.equal(validate({ ...ack, brief_id: "NUL" }).error.code, "invalid_brief_id");
  assert.deepEqual(validate({ ...ack, brief_id: null }).payload, validate(ack).payload);
  assert.equal(validate({ ...ack, brief_id: "brief-1" }).payload.brief_id, "brief-1");
  const upsert = { action: "upsert_chat", chat: { chat_id: "abc" } };
  assert.equal(validate({ ...upsert, auto_watch: true }).payload.auto_watch, true);
  assert.equal(validate({ ...upsert, auto_watch: "true" }).payload.auto_watch, undefined);
});

test("classic service worker registers synchronously and forwards async replies and errors", () => {
  const runtime = {
    id: sender.id,
    onMessage: { addListener(listener) { runtime.listener = listener; } },
    sendNativeMessage(host, payload, callback) {
      assert.equal(host, "com.local.antigravity_gemini_bridge");
      assert.equal(payload.action, "ping");
      assert.equal(payload.protocol_version, 1);
      runtime.complete = callback;
    },
  };
  const context = {
    URL,
    chrome: { runtime },
    importScripts(path) {
      assert.equal(path, "../content/selectors.js");
      runInNewContext(readFileSync(join(extension, "content/selectors.js"), "utf8"), context);
    },
  };
  runInNewContext(readFileSync(join(extension, "background/service_worker.js"), "utf8"), context);
  assert.equal(typeof runtime.listener, "function");

  let response;
  const respond = (value) => { response = value; };
  assert.equal(runtime.listener({ action: "ping" }, { ...sender, frameId: 1 }, respond), false);
  assert.equal(response.error.code, "invalid_sender");
  assert.equal(runtime.complete, undefined);
  assert.equal(runtime.listener({ action: "ping" }, sender, respond), true);
  runtime.complete({ ok: true, version: "0.1.0" });
  assert.deepEqual(response, { ok: true, version: "0.1.0" });

  runtime.listener({ action: "ping" }, sender, respond);
  runtime.lastError = { message: "Disconnected from native messaging host." };
  runtime.complete();
  assert.equal(response.error.code, "native_host_disconnected");
  delete runtime.lastError;
  runtime.listener({ action: "ping" }, sender, respond);
  runtime.complete();
  assert.equal(response.error.code, "invalid_native_response");
});

test("Markdown preserves headings, paragraph formatting, nested lists and quotations", () => {
  const dom = el("div", {},
    el("h2", {}, "Overview"),
    el("p", {}, "Use ", el("strong", {}, "bold"), ", ", el("em", {}, "italic"), ", ",
      el("del", {}, "old"), " and ", el("code", {}, "a`b"), "."),
    el("ol", { start: "3" }, el("li", {}, "First",
      el("ul", {}, el("li", {}, "Nested"), el("li", {}, "Also nested"))),
    el("li", {}, "Second")),
    el("blockquote", {}, el("p", {}, "Quoted")),
    el("hr", {}),
    el("h6", {}, "End"));
  assert.equal(toMarkdown(dom), [
    "## Overview", "", "Use **bold**, *italic*, ~~old~~ and ``a`b``.", "",
    "3. First", "", "   - Nested", "   - Also nested", "4. Second", "",
    "> Quoted", "", "---", "", "###### End",
  ].join("\n"));
});

test("Markdown fences preserve whitespace and backticks, and get a language from code or header", () => {
  const body = "const x = \"```\";  \n\n\n  x();\n";
  const pre = el("pre", {}, el("code", { class: "language-js" }, body));
  assert.equal(toMarkdown(pre), "````js\n" + body + "````");
  const snippet = el("code-block", {},
    el("header", {}, el("span", { "data-test-id": "code-language" }, "Python"),
      el("button", {}, "Copy code")),
    el("pre", {}, el("code", {}, "print(1)")));
  assert.equal(toMarkdown(snippet), "```python\nprint(1)\n```");
  assert.equal(toMarkdown(el("blockquote", {}, el("pre", {}, el("code", {}, "a  \n\n\nb")))),
    "> ```\n> a  \n> \n> \n> b\n> ```");
});

test("Markdown tables escape pipes and links and strip executable links and UI chrome", () => {
  const table = el("table", {},
    el("thead", {}, el("tr", {}, el("th", {}, "A|B"), el("th", {}, "C"))),
    el("tbody", {}, el("tr", {}, el("td", {}, el("code", {}, "x|y")), el("td", {}, "Cell"))));
  assert.equal(toMarkdown(table), "| A\\|B | C |\n| --- | --- |\n| `x\\|y` | Cell |");

  const links = el("p", {},
    el("a", { href: "https://example.com/a(b)" }, "Read [guide]"), " ",
    el("a", { href: " JaVaScRiPt:alert(1) " }, "unsafe"), " ",
    el("a", { href: "java\tscript:alert(1)" }, "also unsafe"),
    el("button", {}, "Copy"), el("span", { "aria-hidden": "true" }, "icon"),
    el("div", { role: "button" }, "Run"), el("mat-icon", {}, "star"));
  assert.equal(toMarkdown(links), "[Read \\[guide\\]](https://example.com/a%28b%29) unsafe also unsafe");
});

test("Markdown keeps the original TeX and emits a KaTeX expression once", () => {
  const katex = () => el("span", { class: "katex" },
    el("span", { "aria-hidden": "true" }, "rendered formula"),
    el("math", {}, el("semantics", {},
      el("annotation", { encoding: "application/x-tex" }, "\\frac{1}{2}"))));
  assert.equal(toMarkdown(el("p", {}, "Value ", katex(), " and ", el("span", { "data-math": "x^2" }))),
    "Value $\\frac{1}{2}$ and $x^2$");
  assert.equal(toMarkdown(el("div", { class: "katex-display" }, katex())), "$$\n\\frac{1}{2}\n$$");
});

test("extractor sorts mixed selectors in DOM order, deduplicates wrappers and skips empty noise", () => {
  const doc = new MockDocument(
    el("div", { class: "conversation-title" }, "  Project   updates  "),
    el("conversation-container", {},
      el("div", { "data-message-author-role": "user" }, el("div", { class: "query-content" }, "First")),
      el("model-response", {}, el("div", { class: "response-content" }, el("p", {}, "One")))),
    el("div", { class: "conversation-container" },
      el("user-query", {}, el("button", {}, "Edit"), "Second"),
      el("div", { "data-message-author-role": "model" }, el("strong", {}, "Two"))),
    el("model-response", {}, el("button", {}, "Copy")));
  assert.deepEqual(extractor.extractChat(doc, sender.url), {
    ok: true,
    chat: {
      chat_id: "abc", title: "Project updates", url: sender.url,
      turns: [
        { role: "user", content: "First" }, { role: "model", content: "One" },
        { role: "user", content: "Second" }, { role: "model", content: "**Two**" },
      ],
    },
  });
  assert.equal(extractor.extractChat(new MockDocument(el("user-query", {}, "Hi")), sender.url).chat.title,
    "Untitled");
});

test("extractor prefers exact chatId link and header over Notebook aria-current sidebar link", () => {
  const url = `${gemini}/u/2/app/chat_real`;
  const doc = new MockDocument(
    el("nav", {}, el("a", { href: "/u/2/app", "aria-current": "page" }, "Engineering")),
    el("a", { href: "/u/2/app/chat_real" }, el("span", { class: "conversation-title" }, "Bridge Debugging")),
    el("user-query", {}, "Hello"));
  doc.title = "Engineering - Google Gemini";
  assert.equal(extractor.extractChat(doc, url).chat.title, "Bridge Debugging");

  const doc2 = new MockDocument(
    el("nav", {}, el("a", { href: "/u/2/app/other_id" }, el("span", { class: "conversation-title" }, "Notebook"))),
    el("div", { "data-test-id": "conversation-title" }, "Header Title"),
    el("user-query", {}, "Hello"));
  assert.equal(extractor.extractChat(doc2, url).chat.title, "Header Title");

  const doc3 = new MockDocument(
    el("a", { href: "/u/2/app", "aria-current": "page" }, "Engineering"),
    el("user-query", {}, "Hello"));
  doc3.title = "Real Tab Title - Google Gemini";
  assert.equal(extractor.extractChat(doc3, url).chat.title, "Real Tab Title");
});

test("service worker accepts SPA pushState route_url and chat.url when sender.url lags", () => {
  const staleSender = `${gemini}/u/2/app/old_chat`;
  const newUrl = `${gemini}/u/2/app/new_chat`;
  assert.equal(worker.validateBridgeRequest(
    { action: "upsert_chat", chat: { chat_id: "new_chat", url: newUrl, title: "T", turns: [] } },
    staleSender).ok, true);
  assert.equal(worker.validateBridgeRequest(
    { action: "upsert_chat", chat: { chat_id: "new_chat", url: staleSender, title: "T", turns: [] } },
    staleSender).error.code, "chat_id_mismatch");
  assert.equal(worker.validateBridgeRequest(
    { action: "get_sync_status", chat_id: "new_chat", route_url: newUrl },
    `${gemini}/u/2/app`).ok, true);
  assert.equal(worker.validateBridgeRequest(
    { action: "get_sync_status", chat_id: "new_chat", route_url: "https://evil.test/u/2/app/new_chat" },
    staleSender).error.code, "chat_id_mismatch");
});

test("extractor rejects empty captures and waits for visible streaming indicators", () => {
  const empty = new MockDocument(el("model-response", {}, el("button", {}, "Copy")));
  assert.deepEqual(extractor.extractChat(empty, sender.url), { ok: false, error: "no_turns_found" });
  assert.deepEqual(extractor.extractChat(empty, `${gemini}/app`), { ok: false, error: "not_chat_route" });
  const hiddenIndicator = el("div", { "aria-hidden": "true" }, el("mat-progress-bar", {}));
  assert.equal(extractor.isStreaming(new MockDocument(hiddenIndicator)), false);
  const streaming = new MockDocument(el("user-query", {}, "Hello"), el("button", { "aria-label": "Stop generating" }));
  assert.equal(extractor.isStreaming(streaming), true);
  assert.deepEqual(extractor.extractChat(streaming, sender.url),
    { ok: false, error: "chat_streaming", isStreaming: true });
});

test("composer search crosses open shadow roots and appends literal text without replacing draft nodes", () => {
  const host = el("gemini-shell", {});
  const innerHost = el("gemini-input", {});
  const draft = el("strong", {}, "Existing draft");
  const editor = el("div", { contenteditable: "true", role: "textbox" }, draft);
  host.attachShadow({ mode: "open" }).appendChild(innerHost);
  innerHost.attachShadow({ mode: "open" }).appendChild(editor);
  const decoy = el("textarea", {});
  decoy.readOnly = true;
  const doc = new MockDocument(decoy, host);
  const events = [];
  editor.addEventListener("input", (event) => events.push(event));
  editor.addEventListener("keydown", () => assert.fail("Composer should never submit"));
  const brief = "Body\n\n<b>literal text</b>";
  assert.equal(extractor.findComposer(doc), editor);
  assert.deepEqual(extractor.injectIntoComposer(doc, brief), { ok: true, method: "dom", preservedDraft: true });
  assert.equal(editor.childNodes[0], draft);
  assert.equal(editor.innerText, "Existing draft\n\n---\n\n" + brief);
  assert.equal(editor.focused, true);
  assert.deepEqual(events, [new MockEvent("input", {
    bubbles: true, composed: true, inputType: "insertText", data: "\n\n---\n\n" + brief,
  })]);
});

test("composer uses exact textarea selection and verifies content rather than trusting execCommand", () => {
  const editor = el("textarea", {});
  editor.value = "Keep this";
  const doc = new MockDocument(editor);
  doc.execCommand = (command, ui, payload) => {
    assert.equal(command, "insertText");
    assert.equal(ui, false);
    assert.deepEqual(editor.selection, [9, 9]);
    editor.value += payload;
    return false;
  };
  assert.deepEqual(extractor.injectIntoComposer(doc, "New"), { ok: true, method: "execCommand", preservedDraft: true });
  assert.equal(editor.value, "Keep this\n\n---\n\nNew");

  doc.execCommand = () => true;
  editor.addEventListener("input", () => { editor.value = "Keep this\n\n---\n\nNew"; });
  assert.deepEqual(extractor.injectIntoComposer(doc, "New"), { ok: false, reason: "injection_not_retained" });
  assert.deepEqual(extractor.injectIntoComposer(new MockDocument(), "New"), { ok: false, reason: "composer_not_found" });
});

test("composer refuses partial retention even when the distinctive tail matches", () => {
  const editor = el("textarea", {});
  editor.value = "Draft";
  const doc = new MockDocument(editor);
  doc.execCommand = () => {
    editor.value += "\n\n---\n\nfinal marker";
    return true;
  };
  assert.deepEqual(extractor.injectIntoComposer(doc, "first line\nfinal marker"),
    { ok: false, reason: "injection_not_retained" });
});

function uploadDocument(...nodes) {
  const doc = new MockDocument(...nodes);
  Object.assign(doc.defaultView, {
    Event: MockEvent, ClipboardEvent: MockEvent, DragEvent: MockEvent,
    File: class extends Blob {
      constructor(parts, name, options) { super(parts, options); this.name = name; }
    },
    DataTransfer: class {
      files = [];
      items = { add: (file) => this.files.push(file) };
    },
    setTimeout: (fn) => queueMicrotask(fn),
  });
  return doc;
}

test("file names stay safe and bounded with a text or Markdown extension", () => {
  assert.equal(extractor.sanitizeFilename(""), "antigravity-sync.txt");
  assert.equal(extractor.sanitizeFilename("notes.md"), "notes.md");
  const name = extractor.sanitizeFilename("../bad\\path:<x>?" + "a".repeat(100) + ".html");
  assert.doesNotMatch(name, /[\\/:<>?]/);
  assert.match(name, /\.txt$/);
  assert.ok(name.length <= 80);
});

test("file input prefers an enabled text upload in nested open roots and dispatches both events", async () => {
  const host = el("gemini-shell", {});
  const root = host.attachShadow({ mode: "open" }).appendChild(el("gemini-input", {})).attachShadow({ mode: "open" });
  const input = root.appendChild(el("input", { type: "file", accept: "image/png, .txt" }));
  const disabled = el("input", { type: "file" });
  disabled.disabled = true;
  const doc = uploadDocument(disabled, el("input", { type: "file", accept: "image/*" }), host);
  const events = [];
  for (const type of ["input", "change"]) {
    input.addEventListener(type, (event) => {
      events.push([type, event.bubbles, event.composed]);
      if (type === "change") root.appendChild(el("div", { class: "file-preview" }, "sync.txt"));
    });
  }
  assert.equal(extractor.findFileInput(doc), input);
  assert.deepEqual(await extractor.attachTextAsFile(doc, "Δ notes", "sync.txt", { verifyWaitMs: 0 }),
    { ok: true, method: "file_input", filename: "sync.txt" });
  assert.deepEqual(events, [["input", true, true], ["change", true, true]]);
  assert.equal(input.files[0].name, "sync.txt");
  assert.equal(await input.files[0].text(), "Δ notes");
});

test("file paste verifies a named preview in an open shadow root", async () => {
  const editor = el("textarea", {});
  const host = el("gemini-shell", {});
  const chip = host.attachShadow({ mode: "open" }).appendChild(el("div", { class: "file-preview" }));
  const doc = uploadDocument(editor, host);
  editor.addEventListener("paste", (event) => chip.setAttribute("title", event.clipboardData.files[0].name));
  assert.deepEqual(await extractor.attachTextAsFile(doc, "notes", "sync.md"),
    { ok: true, method: "paste_file", filename: "sync.md" });
  assert.equal(editor.focused, true);
});

test("file drop uses the drop zone and requires new preview evidence", async () => {
  const form = el("form", {});
  const doc = uploadDocument(form);
  const events = [];
  for (const type of ["dragenter", "dragover", "drop"]) {
    form.addEventListener(type, (event) => {
      events.push([type, event.dataTransfer.files[0].name]);
      if (type === "drop") form.append(el("uploader-file-preview", {}));
    });
  }
  assert.equal((await extractor.attachTextAsFile(doc, "notes", "sync.txt")).method, "drop_file");
  assert.deepEqual(events, [["dragenter", "sync.txt"], ["dragover", "sync.txt"], ["drop", "sync.txt"]]);
});

test("file attachment reports ignored events and unavailable browser APIs", async () => {
  const input = el("input", { type: "file" });
  input.addEventListener("change", () => { input.files = []; });
  const doc = uploadDocument(input, el("textarea", {}), el("div", { class: "file-preview" }, "old.txt"));
  assert.deepEqual(await extractor.attachTextAsFile(doc, "notes", "sync.txt"),
    { ok: false, reason: "file_attach_not_verified", filename: "sync.txt" });
  doc.defaultView.DataTransfer = false;
  assert.deepEqual(await extractor.attachTextAsFile(doc, "notes", "sync.txt"),
    { ok: false, reason: "file_api_unavailable", filename: "sync.txt" });
});

test("navigation generations reject stale results even after returning to the original chat", () => {
  const guard = createGenerationGuard(chatUrl("alpha"));
  const alpha = guard.capture();
  assert.equal(guard.update(chatUrl("alpha")), false);
  assert.equal(guard.isCurrent(alpha), true);
  assert.equal(guard.update(chatUrl("beta")), true);
  const beta = guard.capture();
  assert.equal(guard.isCurrent(alpha), false);
  assert.equal(guard.update(chatUrl("alpha")), true);
  assert.equal(guard.isCurrent(beta), false);
  assert.equal(guard.isCurrent(alpha), false);
  const current = guard.capture();
  assert.equal(current.chatId, "alpha");
  assert.ok(current.navigationGeneration > beta.navigationGeneration);
  guard.update(`${gemini}/app`);
  assert.equal(guard.capture().chatId, null);
});

function mountOverlay(doc, { platform = "Linux" } = {}) {
  const requests = [];
  const copied = [];
  const window = new MockNode(0);
  window.location = { href: chatUrl("abc") };
  window.navigation = new MockNode(0);
  const timers = new Map();
  const intervals = new Map();
  let onMutation;
  window.setTimeout = (fn, delay) => {
    const timer = { fn, delay };
    timers.set(timer, delay);
    return timer;
  };
  window.clearTimeout = (timer) => timers.delete(timer);
  window.setInterval = (fn, delay) => intervals.set(delay, fn);
  function flushMutations() {
    onMutation();
    onMutation();
    for (const timer of [...timers.keys()]) {
      if (timer.delay >= 5000) continue;
      timers.delete(timer);
      timer.fn();
    }
  }
  const context = {
    document: doc,
    window,
    MutationObserver: class { constructor(fn) { onMutation = fn; } observe() {} },
    navigator: { platform, clipboard: { async writeText(text) { copied.push(text); } } },
    chrome: { runtime: { sendMessage(message, answer) { requests.push({ message, answer }); } } },
    AGB_SELECTORS: selectors,
    AGB_EXTRACTOR: extractor,
  };
  const code = readFileSync(join(extension, "content/ui_overlay.js"), "utf8");
  let capturedShadow = null;
  const origAttachShadow = MockElement.prototype.attachShadow;
  MockElement.prototype.attachShadow = function (opts) {
    assert.equal(opts.mode, "closed");
    capturedShadow = origAttachShadow.call(this, opts);
    return capturedShadow;
  };
  try {
    runInNewContext(code, context);
    runInNewContext(code, context);
  } finally {
    MockElement.prototype.attachShadow = origAttachShadow;
  }

  const hosts = doc.querySelectorAll("antigravity-gemini-bridge");
  assert.equal(hosts.length, 1);
  assert.equal(hosts[0].shadowRoot, null);
  const shadow = capturedShadow;
  assert.ok(shadow);
  const [sync, force, update] = shadow.querySelectorAll("button");
  const find = (selector) => shadow.querySelectorAll(selector)[0];
  return {
    window, requests, copied, sync, force, update, toast: find('[role="status"]'),
    status: find(".agy-status"), badge: find(".badge"), label: find(".agy-title"), dot: find(".dot"),
    poll: () => intervals.get(5000)(), flushMutations,
  };
}

const settle = () => new Promise(setImmediate);
const pending = (chatId, briefId = "brief-1") => ({
  ok: true, exists: true, chat_id: chatId, brief_id: briefId, markdown: "An update",
});
const click = (button) => button.dispatchEvent(new MockEvent("click"));

test("overlay ignores untrusted synthetic button clicks", async () => {
  const doc = new MockDocument(el("user-query", {}, "A chat"));
  const { requests, sync, force, update } = mountOverlay(doc);
  await legacyBrief(requests);
  assert.equal(update.hidden, false);
  for (const button of [sync, force, update]) {
    button.dispatchEvent(new MockEvent("click", { isTrusted: false }));
  }
  assert.equal(requests.length, 0);
});

test("overlay clears a badge immediately on navigation and ignores late outbox and sync replies", async () => {
  const doc = new MockDocument(el("user-query", {}, "A chat"));
  const { window, requests, sync, force, update, toast } = mountOverlay(doc);
  assert.equal(update.hidden, true);
  await legacyBrief(requests);
  assert.equal(update.hidden, false);

  click(sync);
  const oldSync = requests.shift();
  doc.dispatchEvent(new MockEvent("visibilitychange"));
  const oldOutbox = requests.shift();
  window.navigation.dispatchEvent(new MockEvent("navigate", { destination: { url: chatUrl("beta") } }));
  assert.equal(update.hidden, true);
  assert.equal(window.location.href, chatUrl("abc"));
  oldOutbox.answer(pending("abc", "stale-brief"));
  oldSync.answer({ ok: true, status: "partial_shrink_blocked", previous_turns_count: 9 });
  await settle();
  assert.equal(update.hidden, true);
  assert.equal(force.hidden, true);
  assert.equal(toast.hidden, true);

  window.location.href = chatUrl("beta");
  window.navigation.dispatchEvent(new MockEvent("currententrychange"));
  const current = requests.shift();
  assert.equal(current.message.chat_id, "beta");
  current.answer(pending("beta"));
  await settle();
  assert.equal(update.hidden, false);
});

test("overlay only force replaces a blocked capture after an explicit second click", async () => {
  const doc = new MockDocument(el("user-query", {}, "A chat"));
  const { requests, sync, force, toast } = mountOverlay(doc);
  requests.shift().answer(statusReply({ bound: false }));
  assert.equal(force.hidden, true);

  click(sync);
  const first = requests.shift();
  assert.equal(first.message.force_replace, undefined);
  first.answer({ ok: true, status: "partial_shrink_blocked", previous_turns_count: 3 });
  await settle();
  assert.equal(force.hidden, false);
  assert.match(toast.textContent, /saved chat has 3 turns/);
  assert.equal(requests.length, 0);

  click(force);
  const second = requests.shift();
  assert.equal(second.message.force_replace, true);
  assert.equal(second.message.chat, first.message.chat);
  second.answer({ ok: true, status: "updated", turns_count: 1 });
  await settle();
  assert.equal(force.hidden, true);
  assert.equal(toast.textContent, "Synced 1 turn.");
});

test("overlay copies a failed injection without acknowledging delivery", async () => {
  const { requests, copied, update, toast } = mountOverlay(new MockDocument(), { platform: "macOS" });
  await legacyBrief(requests);
  click(update);
  await settle();
  assert.deepEqual(copied, ["An update"]);
  assert.equal(requests.length, 0);
  assert.equal(update.hidden, false);
  assert.match(toast.textContent, /Press Cmd\+V/);
});

test("overlay acknowledges a verified composer insertion and retries a failed acknowledgement once clicked", async () => {
  const editor = el("textarea", {});
  editor.value = "My draft";
  const { requests, copied, update } = mountOverlay(new MockDocument(editor));
  await legacyBrief(requests);
  click(update);
  const first = requests.shift();
  assert.equal(editor.value, "My draft\n\n---\n\nAn update");
  assert.equal(first.message.action, "ack_outbox");
  assert.equal(first.message.chat_id, "abc");
  assert.equal(first.message.brief_id, "brief-1");
  assert.equal(first.message.userConfirmed, true);
  first.answer({ ok: false, error: { message: "Temporary host error" } });
  await settle();
  assert.equal(update.textContent, "Retry Acknowledgment");

  click(update);
  assert.equal(editor.value, "My draft\n\n---\n\nAn update");
  requests.shift().answer({ ok: true, status: "acked" });
  await settle();
  assert.equal(update.hidden, true);
  assert.deepEqual(copied, []);
});

function statusReply(overrides = {}) {
  return {
    ok: true, chat_id: "abc", bound: true, agy_conv_id: "conv", agy_title: "Project <Alpha>",
    agy_short_title: "Alpha", agy_badge_count: 3, auto_watch: false, has_outbox: false,
    gemini_stored_turns: 1, ...overrides,
  };
}

function nextRequest(requests, action) {
  const request = requests.shift();
  assert.equal(request?.message.action, action);
  assert.equal(request.message.chat_id ?? request.message.chat.chat_id, "abc");
  return request;
}

async function legacyBrief(requests) {
  nextRequest(requests, "get_sync_status").answer({ ok: false, error: { code: "invalid_action" } });
  await settle();
  nextRequest(requests, "get_outbox").answer(pending("abc"));
  await settle();
}

const delta = {
  ok: true, has_delta: true, chat_id: "abc", agy_conv_id: "conv", brief_id: "brief-2",
  to_step: 12, markdown: "# Review this", filename: "update.txt",
};

async function startPull(ui) {
  click(ui.sync);
  const upsert = nextRequest(ui.requests, "upsert_chat");
  assert.equal(upsert.message.auto_watch, undefined);
  upsert.answer({ ok: true, status: "updated" });
  await settle();
  return nextRequest(ui.requests, "pull_agy_delta");
}

test("bound status shows the short title, full tooltip and capped badge until verified attachment is acknowledged", async () => {
  const input = el("input", { type: "file" });
  const doc = uploadDocument(el("user-query", {}, "Hello"), input);
  input.addEventListener("change", () => doc.append(el("div", { class: "file-preview" }, "update.txt")));
  const ui = mountOverlay(doc);
  nextRequest(ui.requests, "get_sync_status").answer(statusReply({ agy_badge_count: 101 }));
  await settle();
  assert.equal(ui.status.hidden, false);
  assert.equal(ui.label.textContent, "AGY: Alpha");
  assert.equal(ui.label.getAttribute("title"), "Project <Alpha>");
  assert.equal(ui.badge.hidden, false);
  assert.equal(ui.badge.textContent, "99+");
  assert.equal(ui.dot.dataset.state, "waiting");
  assert.equal(ui.update.hidden, true);
  (await startPull(ui)).answer(delta);
  await settle();
  assert.equal(input.files[0].name, "update.txt");
  assert.equal(await input.files[0].text(), delta.markdown);
  const ack = nextRequest(ui.requests, "ack_agy_sync");
  assert.deepEqual({ ...ack.message }, {
    action: "ack_agy_sync", chat_id: "abc", agy_conv_id: "conv",
    to_step: 12, brief_id: "brief-2", userConfirmed: true,
    route_url: "https://gemini.google.com/app/abc",
  });
  assert.equal(ui.badge.hidden, false);
  ui.poll();
  const stale = nextRequest(ui.requests, "get_sync_status");
  ack.answer({ ok: true, status: "acked", chat_id: "abc" });
  await settle();
  stale.answer(statusReply());
  await settle();
  assert.equal(ui.badge.hidden, true);
  assert.equal(ui.dot.dataset.state, "synced");
  assert.equal(ui.toast.textContent, "Synced & attached update.txt. Review and press Enter to send.");
  assert.deepEqual(ui.copied, []);
});

test("bound outbox with no badge retries a transient ack failure without attaching twice", async () => {
  const input = el("input", { type: "file" });
  let attachments = 0;
  const doc = uploadDocument(el("user-query", {}, "Hello"), input);
  input.addEventListener("change", () => {
    attachments++;
    doc.append(el("div", { class: "file-preview" }, "update.txt"));
  });
  const ui = mountOverlay(doc);
  nextRequest(ui.requests, "get_sync_status").answer(statusReply({
    agy_badge_count: 0, has_outbox: true, outbox_brief_id: delta.brief_id,
  }));
  await settle();
  assert.equal(ui.update.hidden, true);
  (await startPull(ui)).answer(delta);
  await settle();
  const first = nextRequest(ui.requests, "ack_agy_sync");
  first.answer({ ok: false, error: { message: "Host disconnected" } });
  await settle();
  assert.match(ui.toast.textContent, /retry/i);
  click(ui.sync);
  nextRequest(ui.requests, "upsert_chat").answer({ ok: true });
  await settle();
  const retry = nextRequest(ui.requests, "ack_agy_sync");
  assert.deepEqual(retry.message, first.message);
  assert.equal(attachments, 1);
  retry.answer({ ok: true, status: "acked" });
  await settle();
  assert.equal(ui.dot.dataset.state, "synced");
});

test("failed file attachment copies the update without acknowledging or clearing the badge", async () => {
  const ui = mountOverlay(uploadDocument(el("user-query", {}, "Hello"), el("textarea", {})));
  nextRequest(ui.requests, "get_sync_status").answer(statusReply());
  await settle();
  (await startPull(ui)).answer(delta);
  await settle();
  assert.deepEqual(ui.copied, [delta.markdown]);
  assert.equal(ui.badge.hidden, false);
  assert.equal(ui.badge.textContent, "3");
  assert.equal(ui.requests.length, 0);
  assert.match(ui.toast.textContent, /Copied update to clipboard/);
});

test("unbound chats offer manual outbox injection and never auto-watch, even on mutations and polls", async () => {
  const doc = new MockDocument(el("user-query", {}, "Hi"));
  const ui = mountOverlay(doc);
  nextRequest(ui.requests, "get_sync_status").answer(statusReply({
    bound: false, auto_watch: true, has_outbox: true, outbox_brief_id: "brief-1",
  }));
  await settle();
  nextRequest(ui.requests, "get_outbox").answer(pending("abc"));
  await settle();
  assert.equal(ui.update.hidden, false);
  assert.equal(ui.status.hidden, true);
  assert.equal(ui.badge.hidden, true);
  doc.documentElement.append(el("model-response", {}, "New"));
  ui.flushMutations();
  ui.poll();
  nextRequest(ui.requests, "get_sync_status").answer(statusReply({ bound: false, auto_watch: true }));
  await settle();
  assert.equal(ui.update.hidden, true);
  doc.visibilityState = "hidden";
  ui.poll();
  assert.equal(ui.requests.length, 0);
});

test("auto-watch sends only changed, non-shrinking completed turns and stops when unbound", async () => {
  const first = el("user-query", {}, "Hi");
  const stop = el("button", { "aria-label": "Stop generating" });
  const doc = new MockDocument(first, stop);
  const ui = mountOverlay(doc);
  const watching = statusReply({ auto_watch: true });
  nextRequest(ui.requests, "get_sync_status").answer(watching);
  await settle();
  const reply = el("model-response", {}, "Yes");
  doc.documentElement.append(reply);
  ui.flushMutations();
  assert.equal(ui.requests.length, 0);
  stop.hidden = true;
  ui.flushMutations();
  const capture = nextRequest(ui.requests, "upsert_chat");
  assert.equal(capture.message.auto_watch, true);
  assert.equal(capture.message.chat.turns.length, 2);
  capture.answer({ ok: true, status: "updated" });
  await settle();
  ui.flushMutations();
  assert.equal(ui.requests.length, 0);
  reply.textContent = "New";
  ui.poll();
  nextRequest(ui.requests, "get_sync_status").answer(watching);
  await settle();
  const edited = nextRequest(ui.requests, "upsert_chat");
  assert.equal(edited.message.chat.turns[1].content, "New");
  edited.answer({ ok: true });
  await settle();
  reply.hidden = true;
  ui.flushMutations();
  assert.equal(ui.requests.length, 0);
  ui.window.dispatchEvent(new MockEvent("focus"));
  nextRequest(ui.requests, "get_sync_status").answer(statusReply({ bound: false }));
  await settle();
  reply.hidden = false;
  first.textContent = "Changed";
  ui.flushMutations();
  assert.equal(ui.requests.length, 0);
  assert.equal(ui.toast.hidden, true);
});

test("navigation clears bound UI immediately and discards late status and delta replies", async () => {
  const input = el("input", { type: "file" });
  const ui = mountOverlay(uploadDocument(el("user-query", {}, "Hello"), input));
  nextRequest(ui.requests, "get_sync_status").answer(statusReply());
  await settle();
  const pull = await startPull(ui);
  ui.poll();
  const status = nextRequest(ui.requests, "get_sync_status");
  ui.window.navigation.dispatchEvent(new MockEvent("navigate", { destination: { url: chatUrl("beta") } }));
  assert.equal(ui.status.hidden, true);
  assert.equal(ui.badge.hidden, true);
  assert.equal(ui.label.textContent, "");
  pull.answer(delta);
  status.answer(statusReply());
  await settle();
  assert.equal(ui.status.hidden, true);
  assert.equal(ui.badge.hidden, true);
  assert.equal(input.files, undefined);
  assert.deepEqual(ui.copied, []);
  assert.equal(ui.requests.length, 0);
});

test("an image-only picker and a stale named preview cannot verify an ignored upload", async () => {
  for (const decoy of [
    el("input", { type: "file", accept: "image/*" }),
    el("span", { class: "file-preview" }, "sync.txt"),
  ]) {
    const doc = uploadDocument(el("textarea", {}), decoy);
    const result = await extractor.attachTextAsFile(doc, "new", "sync.txt");
    assert.equal(result.reason, "file_attach_not_verified", decoy.localName);
  }
});

test("changing the Antigravity binding invalidates both late pulls and pending acknowledgments", async () => {
  for (const stage of ["pull", "retry"]) {
    const input = el("input", { type: "file" });
    const doc = uploadDocument(el("user-query", {}, "Hello"), input);
    input.addEventListener("change", () => doc.append(el("div", { class: "file-preview" }, "update.txt")));
    const ui = mountOverlay(doc);
    nextRequest(ui.requests, "get_sync_status").answer(statusReply());
    await settle();
    const pull = await startPull(ui);
    if (stage === "retry") {
      pull.answer(delta);
      await settle();
      nextRequest(ui.requests, "ack_agy_sync").answer({ ok: false, error: { message: "Transient" } });
      await settle();
    }
    ui.poll();
    nextRequest(ui.requests, "get_sync_status").answer(statusReply({ agy_conv_id: "different" }));
    await settle();
    if (stage === "pull") {
      pull.answer(delta);
      await settle();
      assert.equal(input.files, undefined);
      assert.equal(ui.requests.length, 0);
    } else {
      await startPull(ui);
    }
  }
});

test("SPA auto-watch waits for Gemini to replace the previous chat's turns", async () => {
  const doc = new MockDocument(el("user-query", {}, "Private to abc"));
  const ui = mountOverlay(doc);
  nextRequest(ui.requests, "get_sync_status").answer(statusReply({ bound: false }));
  await settle();
  ui.window.location.href = chatUrl("beta");
  ui.window.navigation.dispatchEvent(new MockEvent("currententrychange"));
  const status = ui.requests.shift();
  assert.equal(status.message.chat_id, "beta");
  status.answer(statusReply({ chat_id: "beta", auto_watch: true, gemini_stored_turns: 0 }));
  await settle();
  ui.flushMutations();
  assert.equal(ui.requests.length, 0);
  doc.documentElement.childNodes.shift();
  doc.documentElement.append(el("user-query", {}, "Beta turns"));
  ui.flushMutations();
  const capture = ui.requests.shift().message;
  assert.equal(capture.chat.chat_id, "beta");
  assert.deepEqual(capture.chat.turns, [{ role: "user", content: "Beta turns" }]);
});
