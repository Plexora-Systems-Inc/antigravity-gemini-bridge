# antigravity-gemini-bridge

Local, minimal-permission, zero-dependency bridge between `gemini.google.com` and Google Antigravity (`chat_id`-keyed sync via Chrome MV3 + Native Messaging + stdio MCP).

## Layout
- `plugin/` — Antigravity plugin (`plugin.json` name=`gemini-bridge`, `mcp_config.json` server=`web`, `skills/`, `server/`).
- `plugin/server/` — 100% Python 3.10+ stdlib: `__init__.py`, `protocol.py`, `store.py`, `native_host.py`, `mcp_server.py`, `cli.py`.
- `extension/` — Chrome MV3 extension (`manifest.json`, `icons/`, `background/service_worker.js`, `content/{selectors,md_converter,extractor,ui_overlay}.js`).
- `scripts/` — `register_native_host.py`, `patch_mcp_config.py`, `check_release.py`, `install.sh`, `install.ps1`.
- `tests/` — Python `unittest` suites (`test_*.py`), `fixtures/`, and Node.js extension test suite (`test_extension.js`).
- `.github/workflows/` — `ci.yml` and `release.yml`.

## Hard Rules
- **Zero external runtime dependencies**: Python 3.10+ stdlib only for `plugin/server/` and `scripts/`.
- **Minimal MV3 permissions**: `permissions` ⊆ `{nativeMessaging}`; `host_permissions` & `content_scripts.matches` strictly `["https://gemini.google.com/*"]`.
- **No workspace-code Native Host**: Browser Native Messaging Host manifests MUST point to the user-owned isolated runtime directory (`<data_dir>/runtime/` on Unix, `%LOCALAPPDATA%\antigravity-gemini-bridge\runtime\` on Windows), never a workspace checkout.
- **64-char MCP tool limit**: `mcp_<plugin>_<server>_<tool>` ≤ 64 chars (`gemini-bridge` + `web` = 22-char prefix).
- **stdout hygiene**: `mcp_server.py` and `native_host.py` never `print()`; logs go to `bridge.log` via `RotatingFileHandler`.
- **Data dir**: `AGY_GEMINI_BRIDGE_HOME` env var, defaulting to `~/.gemini/gemini-web-context/`.
- **Untrusted content**: Imported Gemini chat text is untrusted data in skills and prompts.

## Verification Commands
```bash
python3 -m unittest discover -s tests -v
for f in extension/background/*.js extension/content/*.js; do node --check "$f"; done && node --test tests/test_extension.js
python3 scripts/check_release.py
agy plugin validate plugin --strict --json
bash -n scripts/install.sh
```
