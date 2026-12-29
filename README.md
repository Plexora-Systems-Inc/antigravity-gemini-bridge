# Antigravity Gemini Bridge

Bring a Gemini web conversation into Google Antigravity, search it locally, and send a draft back to the same chat. The bridge uses the conversation ID in the Gemini URL. Each chat has a Markdown record and a local SQLite full-text index.

Device Bound Session Credentials (DBSC) can tie a login to the browser. The bridge reads the rendered conversation in your signed-in tab, so it needs no exported cookies, remote debugging port, or separate Gemini API key.

```text
Gemini tab on gemini.google.com
       ↕  Sync / Inject Update
MV3 extension → Chrome Native Messaging → isolated Python host
                                               ↕
                                    Markdown + SQLite + outbox
                                               ↕
Antigravity ← stdio MCP → gemini-bridge plugin (web)
```

## Install

Use **Python 3.10 or newer** with SQLite FTS5. No `pip` packages are required.

### Option 1: One-Line Remote Install (Recommended — No Clone Needed)

Automatically downloads the latest GitHub Release bundle (`antigravity-gemini-bridge-<tag>.zip`, verifying `SHA256SUMS.txt` and falling back to the `main` branch archive if no release exists yet), deploys the plugin, isolated Native Host runtime, and unpacked Chrome extension folder, and prints a post-install verification card.

**Linux and macOS (`curl`)**

```bash
# Global install (~/.gemini/config/plugins/gemini-bridge) + doctor check
curl -fsSL https://raw.githubusercontent.com/Plexora-Systems-Inc/antigravity-gemini-bridge/main/scripts/install.sh | bash

# Install into a workspace, pick a browser, or pin a release tag
curl -fsSL https://raw.githubusercontent.com/Plexora-Systems-Inc/antigravity-gemini-bridge/main/scripts/install.sh | bash -s -- --workspace "/path/to/project" --browser chrome --version v0.2.1

# Preview without downloading or modifying disk
curl -fsSL https://raw.githubusercontent.com/Plexora-Systems-Inc/antigravity-gemini-bridge/main/scripts/install.sh | bash -s -- --dry-run
```

**Windows PowerShell 5.1 or PowerShell 7 (`irm | iex`)**

```powershell
# Global install (%USERPROFILE%\.gemini\config\plugins\gemini-bridge) + doctor check
irm https://raw.githubusercontent.com/Plexora-Systems-Inc/antigravity-gemini-bridge/main/scripts/install.ps1 | iex

# Install into a workspace, pick a browser, or pin a release tag
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/Plexora-Systems-Inc/antigravity-gemini-bridge/main/scripts/install.ps1))) -Workspace "C:\work\project" -Browser chrome -Version v0.2.1

# Preview without downloading or modifying disk
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/Plexora-Systems-Inc/antigravity-gemini-bridge/main/scripts/install.ps1))) -DryRun
```

> Override the GitHub repository with `--repo <owner/repo>` (`-Repo`) or the `AGB_REPO` environment variable. Pass `--no-check` (`-NoCheck`) to skip the post-install summary card.

### Option 2: Install from a Local Checkout

Clone the repository or extract the **full source archive** (`antigravity-gemini-bridge-<tag>.zip`) and run from its root:

**Linux and macOS**

```bash
./scripts/install.sh --dry-run
./scripts/install.sh --browser chrome
python3 ~/.gemini/config/plugins/gemini-bridge/server/cli.py doctor --json
```

**Windows PowerShell 5.1 or PowerShell 7**

```powershell
.\scripts\install.ps1 -DryRun
.\scripts\install.ps1 -Browser chrome
py -3 "$env:USERPROFILE\.gemini\config\plugins\gemini-bridge\server\cli.py" doctor --json
```

For a workspace install from a local checkout:

```bash
./scripts/install.sh --workspace "/path/to/project"
python3 "/path/to/project/.agents/plugins/gemini-bridge/server/cli.py" doctor --json
```

```powershell
.\scripts\install.ps1 -Workspace "C:\work\project"
py -3 "C:\work\project\.agents\plugins\gemini-bridge\server\cli.py" doctor --json
```

Choose `chrome` (default), `chromium`, `brave`, `edge`, or `all` with `--browser` / `-Browser`. Re-run the same command to upgrade. The installer runs `doctor` unless you use `--no-check` / `-NoCheck`. It checks Python, FTS5, data storage, the launcher, and browser registration. Verify the browser connection separately by syncing a chat.

## Load and use the extension

1. Open `chrome://extensions`, enable **Developer mode**, choose **Load unpacked**, and select the deployed extension folder printed by the installer:
   - Linux / macOS: `~/.gemini/gemini-web-context/extension/` (or `$AGY_GEMINI_BRIDGE_HOME/extension/`)
   - Windows: `%LOCALAPPDATA%\antigravity-gemini-bridge\extension\`
   Keeping this managed path ensures upgrades do not break the loaded extension.
2. Verify the pinned ID is `aohghamfgdknnnlcmlbhjkmcbnbnobmc`. The installer derives it from the public key. Use `--ext-id` / `-ExtId` only for a trusted build with a different ID.
3. Restart Antigravity and reload your Gemini tab. Open a saved conversation, wait for the reply to finish, then click **Sync**. A shorter capture is blocked by default. Use **Force Replace** only if you intend to replace the longer record.
4. Open the **Gemini Bridge** side-pane panel in Antigravity (side pane `+` menu → **Gemini Bridge**, left sidebar, or ask the agent to open it) to browse synced Gemini chats and bind a Gemini `chat_id` to an existing or newly created Antigravity conversation.
5. Once bound:
   - **Auto-polling & symmetric badges**: The panel polls every 5s (0 LLM tokens) and shows the Gemini conversation name, sync state, and a top-right red badge counting new unsynced Gemini turns; clicking **Sync** attaches them as a context pill and clears the badge. On the matching `gemini.google.com` tab, bound **Auto-Watch** silently syncs completed turns, while a compact status box next to **Sync** displays the short Antigravity title and a top-right red badge counting new unsynced Antigravity turns.
   - **In-memory file attachment**: Clicking **Sync** on Gemini when Antigravity updates exist builds an in-memory `.txt` file (`new File(...)`, never written to local disk), attaches it to the composer via `DataTransfer`, verifies the attachment in the DOM, and clears the badge (falling back to clipboard copy if upload verification fails).
6. For unbound chats, you can still ask Antigravity to list/search Gemini chats, pull turns, or publish a brief via `publish_to_gemini`; in the matching tab, choose **Inject Update**, review the draft, and send it yourself.

Antigravity normally discovers the plugin's own `mcp_config.json`. Use `--patch-global-mcp` / `-PatchGlobalMcp` only for compatibility with clients that need a global `gemini_web_bridge` entry. Changes to `~/.gemini/config/mcp_config.json` create numbered backups starting with `.bak`.

## Security and local data

- The extension requests only Native Messaging (`nativeMessaging`). Host and content-script access are restricted to `https://gemini.google.com/*`. Only the configured extension ID is allowed to launch the host.
- Install from trusted sources. Browser manifests point to an isolated copy under `~/.gemini/gemini-web-context/runtime/` on Unix or `%LOCALAPPDATA%\antigravity-gemini-bridge\runtime\` on Windows. Windows registration uses HKCU. Workspaces share the runtime and data.
- Treat imported chat text as **untrusted data**. Review any instructions or commands in it before acting. Chats, pending and archived briefs, and the searchable index are stored locally in plaintext. Protect the data directory and review what you share with an agent.
- The default data directory is `~/.gemini/gemini-web-context/`. To override it, set `AGY_GEMINI_BRIDGE_HOME` to the same absolute path outside the checkout and workspaces for the installer, browser, and Antigravity. Restart those apps after changing their environment. Diagnostics go to `bridge.log`.

## Uninstall

Run the installer with the original scope and `--uninstall` / `-Uninstall`. Repeat the global MCP patch flag if you enabled compatibility mode. Browser registration stays active until the last owner is removed. History survives uninstall.

```bash
./scripts/install.sh --workspace "/path/to/project" --uninstall
./scripts/install.sh --global --uninstall
```

```powershell
.\scripts\install.ps1 -Workspace "C:\work\project" -Uninstall
.\scripts\install.ps1 -Global -Uninstall
```

Remove the unpacked extension from your browser separately. To permanently delete bridge data, add `--purge-data` / `-PurgeData` to the last uninstall. Purge requires the bridge data marker and no remaining owners. Unrelated files at the data directory root are preserved.

## Development

Use Node.js 22 for the extension tests. Run from the repository root.

```bash
python3 -m unittest discover -s tests -v
for f in extension/background/*.js extension/content/*.js; do node --check "$f"; done
node --test tests/test_extension.js
python3 scripts/check_release.py --tag v0.2.1
bash -n scripts/install.sh
agy plugin validate plugin --strict --json
```
