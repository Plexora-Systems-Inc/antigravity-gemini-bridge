"use strict";

const NATIVE_HOST_NAME = "com.local.antigravity_gemini_bridge";
const PROTOCOL_VERSION = 1;
const BRIDGE_ACTIONS = Object.freeze([
  "ping", "upsert_chat", "get_outbox", "ack_outbox", "get_sync_status", "pull_agy_delta", "ack_agy_sync",
]);

if (typeof importScripts === "function") importScripts("../content/selectors.js");
const bridgeSelectors = typeof module !== "undefined" && module.exports
  ? require("../content/selectors.js")
  : globalThis.AGB_SELECTORS;

function bridgeError(code, message) {
  return { ok: false, error: { code, message } };
}

function validateSender(sender, runtimeId) {
  if (typeof runtimeId !== "string" || !runtimeId || sender?.id !== runtimeId ||
      sender.frameId !== 0 || typeof sender.url !== "string") return false;
  return bridgeSelectors.parseGeminiRoute(sender.url).path !== "";
}

function parseChatIdFromUrl(url) {
  return bridgeSelectors.parseGeminiRoute(url).chatId;
}

function validateBridgeRequest(message, senderUrl) {
  if (!BRIDGE_ACTIONS.includes(message?.action)) {
    return bridgeError("invalid_action", "Unsupported bridge action.");
  }

  const { action } = message;
  const payload = { protocol_version: PROTOCOL_VERSION, action };
  if (action === "ping") return { ok: true, payload };

  const chatId = action === "upsert_chat" ? message.chat?.chat_id : message.chat_id;
  if (!bridgeSelectors.isValidId(chatId)) {
    return bridgeError("invalid_chat_id", "Invalid Gemini chat ID.");
  }

  if (action !== "get_outbox" && action !== "ack_outbox") {
    const routeUrl = action === "upsert_chat"
      ? (typeof message.chat?.url === "string" ? message.chat.url : senderUrl)
      : (typeof message.route_url === "string" ? message.route_url : senderUrl);
    const routeChatId = parseChatIdFromUrl(routeUrl);
    if (!routeChatId || routeChatId !== chatId) {
      return bridgeError("chat_id_mismatch", "The chat does not match the current Gemini route.");
    }
  }

  if (action === "upsert_chat") {
    const { url, title, project_tag, captured_at, turns } = message.chat;
    payload.chat = { chat_id: chatId, url, title, project_tag, captured_at, turns };
    if (message.force_replace === true) payload.force_replace = true;
    if (message.auto_watch === true) payload.auto_watch = true;
  } else {
    payload.chat_id = chatId;
    if (action === "ack_agy_sync") {
      if (!Number.isSafeInteger(message.to_step) || message.to_step < -1) {
        return bridgeError("invalid_to_step", "Invalid Antigravity step.");
      }
      payload.to_step = message.to_step;
      if (message.agy_conv_id != null) {
        if (!bridgeSelectors.isValidId(message.agy_conv_id)) {
          return bridgeError("invalid_agy_conv_id", "Invalid Antigravity conversation ID.");
        }
        payload.agy_conv_id = message.agy_conv_id;
      }
    }
    if (action === "ack_outbox" || action === "ack_agy_sync") {
      if ((action === "ack_outbox" || message.brief_id != null) && !bridgeSelectors.isValidId(message.brief_id)) {
        return bridgeError("invalid_brief_id", "Invalid Gemini brief ID.");
      }
      if (message.userConfirmed !== true) {
        return bridgeError("confirmation_required", "A user-confirmed composer injection is required.");
      }
      if (message.brief_id != null) payload.brief_id = message.brief_id;
    }
  }
  return { ok: true, payload };
}

function mapNativeError(error) {
  const message = (typeof error === "string" ? error : error?.message) || "";
  if (/host (?:was )?not found|no such native application|access to the specified native messaging host is forbidden/i.test(message)) {
    return bridgeError("native_host_unavailable",
      "Install or register the native host with install.sh or install.ps1 using --ext-id and this extension's ID.");
  }
  if (/disconnect|port (?:is )?closed|host has exited|broken pipe/i.test(message)) {
    return bridgeError("native_host_disconnected", "The native host disconnected. Try again and check bridge.log if it persists.");
  }
  return bridgeError("native_messaging_error", message || "The native host did not respond.");
}

function createMessageListener(runtime) {
  return (message, sender, sendResponse) => {
    if (!validateSender(sender, runtime.id)) {
      sendResponse(bridgeError("invalid_sender", "Bridge requests require a top-level Gemini page."));
      return false;
    }
    const request = validateBridgeRequest(message, sender.url);
    if (!request.ok) {
      sendResponse(request);
      return false;
    }

    try {
      runtime.sendNativeMessage(NATIVE_HOST_NAME, request.payload, (response) => {
        const error = runtime.lastError;
        if (error) {
          sendResponse(mapNativeError(error));
        } else if (typeof response?.ok === "boolean") {
          sendResponse(response);
        } else {
          sendResponse(bridgeError("invalid_native_response", "The native host returned no valid bridge response."));
        }
      });
    } catch (error) {
      sendResponse(mapNativeError(error));
    }
    return true;
  };
}

if (typeof chrome !== "undefined" && chrome.runtime && chrome.runtime.onMessage) {
  chrome.runtime.onMessage.addListener(createMessageListener(chrome.runtime));
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { validateSender, validateBridgeRequest, mapNativeError, parseChatIdFromUrl, createMessageListener };
}
