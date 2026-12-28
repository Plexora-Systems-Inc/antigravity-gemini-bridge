# Shared State & Hardened Contracts (Single Writer: Coordinator)

Version: `0.1.0` | Host name: `com.local.antigravity_gemini_bridge` | Plugin name: `gemini-bridge` | MCP server key: `web`
Data dir env: `AGY_GEMINI_BRIDGE_HOME` (default `~/.gemini/gemini-web-context/`)

## 1. Identifier & Path Containment
- `chat_id` & `brief_id`: `^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$`; reject Windows reserved names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`-`COM9`, `LPT1`-`LPT9`, case-insensitive).
- `safe_child_path(base_dir, filename)`: reject symlinks/junctions; assert `resolved.parent == base_dir.resolve()`.
- Data marker: `<data_dir>/.bridge_data_marker.json` = `{"managed_by": "antigravity-gemini-bridge", "schema_version": 1}`.

## 2. Canonical Storage (`store.py`)
- Cross-process lock: `<data_dir>/.bridge.lock` (`fcntl.flock` POSIX / `msvcrt.locking` Windows).
- `chats/<chat_id>.md`: YAML-compatible JSON-value frontmatter (`format_version: 1`, `chat_id`, `title`, `url`, `project_tag`, `updated_at`, `turns_count`, `content_hash`) + turn blocks:
  `<!-- agb-turn-v1 {"index": 0, "role": "user", "chars": 123} -->\n### Turn 0 — User\n\n<exact 123 chars>\n\n`
- SQLite `index.db` (WAL, `busy_timeout=3000`): `chats`, `turns`, `turns_fts` (`unicode61` over pure-Python CJK-bigram + Latin `tokenize_for_fts`); 1-char CJK fallback via parameterized `LIKE`.
- Shrinkage guard: if `len(turns) < existing.turns_count` and not `force_replace`, return `status: "partial_shrink_blocked"`.
- Outbox: `outbox/<chat_id>.md` (JSON-value frontmatter with `brief_id`, `title`, `created_at`, `source_workspace`, `chat_id`); default `overwrite=False` refuses unread overwrite; `overwrite=True` archives old brief to `outbox/superseded/<chat_id>__<brief_id>.md`; `ack_outbox` atomic CAS moves to `outbox/sent/<chat_id>__<brief_id>.md` with `delivery_state: "injected_into_composer"`.

## 3. Native Messaging Protocol (`protocol.py`, `protocol_version: 1`)
- Framing: native-endian uint32 (`=I`), binary stdio, exact-read loop, flush. Inbound max `16 MiB` (checked before alloc), outbound max `950 KiB`. `publish_to_gemini` brief max `512 KiB` UTF-8.
- `ping`: `{}` -> `{"ok": true, "protocol_version": 1, "version": "0.1.0", "data_dir": "..."}`
- `upsert_chat`: `{"chat": {chat_id, url, title, project_tag?, captured_at?, turns: [{role: "user"|"model", content}]}, "force_replace"?: bool}` -> `{"ok": true, "status": "created"|"updated"|"unchanged"|"partial_shrink_blocked", "chat_id", "turns_count", "previous_turns_count", "has_outbox", "outbox_brief_id"}`
- `get_outbox`: `{"chat_id"}` -> `{"ok": true, "exists", "chat_id", "brief_id", "title", "markdown", "created_at"}`
- `ack_outbox`: `{"chat_id", "brief_id"}` -> `{"ok": true, "status": "acked"|"already_acked", "chat_id", "brief_id"}`
- Errors: `{"ok": false, "error": {"code", "message"}}`.

## 4. MCP Tools (`mcp_server.py`, prefix `mcp_gemini-bridge_web_` = 22 chars)
1. `list_gemini_chats(limit=15, project="")` (`limit` 1..100)
2. `get_latest_gemini_chat(last_n_turns=6, max_chars=12000, project="")`
3. `search_gemini_chats(query, limit=10, project="")`
4. `get_gemini_chat_turns(chat_id, start_turn=0, end_turn=10, max_chars=16000, char_offset=0)`
5. `publish_to_gemini(chat_id, title, markdown_brief, workspace="", overwrite=False)`

## 5. Isolated Native Host Runtime & Owners
- Unix runtime: `<data_dir>/runtime/` (0o700) with `native_host.sh` (absolute Python path) -> `native_host.py`.
- Windows runtime: `%LOCALAPPDATA%\antigravity-gemini-bridge\runtime\` with `native_host.bat` (`@echo off`, quoted absolute Python path, `%*`, `exit /b %ERRORLEVEL%`) + manifest JSON.
- `<runtime_dir>/owners.json`: list/set of active install owners (`"global"` or canonical workspace paths). Host & runtime removed only when empty.
- `--purge-data` requires `--uninstall`, marker present, no symlinks, not root/`$HOME`, no remaining owners; deletes only bridge-owned paths.

## 6. Extension Contract (`extension/`)
- `manifest.json`: `version: "0.1.0"`, RSA-2048 public `key` (no private key), derived Chromium ID: `aohghamfgdknnnlcmlbhjkmcbnbnobmc`, real PNG icons 16/48/128, `permissions: ["nativeMessaging"]`, `host_permissions` & `content_scripts[0].matches` = `["https://gemini.google.com/*"]`, `action: {"default_title": "Antigravity Gemini Bridge"}`.
- `service_worker.js`: validates `sender.id`, `sender.frameId === 0`, origin `https://gemini.google.com`, action allowlist; async `return true`; zero mutable global state.

## 7. Wave 1 Completed Exports (`plugin/server/` & `extension/`)
- `protocol.py`: `PROTOCOL_VERSION=1`, `HOST_NAME`, `MAX_INBOUND_BYTES`, `MAX_OUTBOUND_BYTES`, `MAX_BRIEF_BYTES`, `ProtocolError(code, message)`, `validate_identifier`, `safe_child_path`, `validate_url`, `read_message`, `encode_frame`, `write_message`, `make_error_response`, `validate_chat`, `validate_request`, `configure_binary_stdio`, `get_data_dir`, `setup_logger`.
- `store.py`: `DATA_MARKER_NAME`, `DATA_MARKER_PAYLOAD`, `LOCK_FILENAME`, `FORMAT_VERSION`, `BridgeStore(data_dir=None)` methods: `upsert_chat(chat, force_replace=False)`, `list_chats(limit=15, project="")`, `get_latest_chat(last_n_turns=6, max_chars=12000, project="")`, `get_chat_turns(chat_id, start_turn=0, end_turn=10, max_chars=16000, char_offset=0)`, `search_chats(query, limit=10, project="")`, `publish_outbox(chat_id, title, markdown_brief, workspace="", overwrite=False)`, `get_outbox(chat_id)`, `ack_outbox(chat_id, brief_id)`, `rebuild_index()`.
- `cli.py`: expects Unix launcher at `<data_dir>/runtime/native_host.sh` and Windows launcher at `%LOCALAPPDATA%\antigravity-gemini-bridge\runtime\native_host.bat`. Checks manifest paths for Chrome/Chromium/Brave/Edge.
