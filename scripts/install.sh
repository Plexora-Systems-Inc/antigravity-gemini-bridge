#!/usr/bin/env bash
set -euo pipefail

REPO_SLUG="antigravity-gemini-bridge"
PLUGIN_NAME="gemini-bridge"
DEFAULT_REPO="${AGB_REPO:-Plexora-Systems-Inc/antigravity-gemini-bridge}"

fail() { printf 'Error: %s\n' "$*" >&2; exit 2; }

usage() {
    cat <<EOF
Usage: $(basename "${BASH_SOURCE[0]:-install.sh}") [OPTIONS]

Install, upgrade, or uninstall Antigravity Gemini Bridge on Linux / macOS.
Supports both local checkout installs and one-line remote installs via curl | bash.

Options:
  --global                Install into \$HOME/.gemini/config/plugins/$PLUGIN_NAME (default)
  --workspace <DIR>       Install into <DIR>/.agents/plugins/$PLUGIN_NAME
  --browser <NAME>        Browser target: chrome (default), chromium, brave, edge, all
  --ext-id <ID>           Override pinned 32-char extension ID ([a-p]{32})
  --repo <owner/repo>     GitHub repo for remote install (default: $DEFAULT_REPO)
  --version <tag>         Release tag to download (e.g. v0.1.0; default: latest release,
                          falling back to main branch archive if no release exists yet)
  --patch-global-mcp      Opt-in compatibility patch for ~/.gemini/config/mcp_config.json (--global only)
  --no-check              Skip post-install diagnostic card
  --uninstall             Remove plugin (and shared host/extension when last owner is removed)
  --purge-data            With --uninstall, delete verified bridge-owned data only
  --dry-run               Print planned operations without downloading or modifying disk
  -h, --help              Show this help message
EOF
}

scope=
workspace=
browser=chrome
ext_id=
repo="$DEFAULT_REPO"
version=
action=install
dry=0
check=1
patch=0
purge=0

while (($#)); do
    case "$1" in
        --global) [[ -z $scope ]] || fail "Choose one installation scope"; scope=global ;;
        --workspace)
            [[ -z $scope && -n ${2:-} ]] || fail "Choose one scope and supply a workspace path"
            scope=workspace
            workspace=$2
            shift ;;
        --browser) browser=${2:?Missing browser}; shift ;;
        --ext-id) ext_id=${2:?Missing extension ID}; shift ;;
        --repo) repo=${2:?Missing <owner/repo>}; shift ;;
        --version) version=${2:?Missing release tag}; shift ;;
        --dry-run) dry=1 ;;
        --no-check) check=0 ;;
        --patch-global-mcp) patch=1 ;;
        --uninstall) action=uninstall ;;
        --purge-data) purge=1 ;;
        -h|--help) usage; exit 0 ;;
        *) fail "Unknown option: $1" ;;
    esac
    shift
done

case "$browser" in chrome|chromium|brave|edge|all) ;; *) fail "Invalid browser: $browser" ;; esac
[[ $purge == 0 || $action == uninstall ]] || fail "--purge-data requires --uninstall"
[[ $patch == 0 || $scope != workspace ]] || fail "--patch-global-mcp is only supported with --global"
[[ "$repo" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || fail "Invalid --repo format '$repo' (expected <owner/repo>)"
if [[ -n "$version" && ! "$version" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)([.-][0-9A-Za-z.-]+)?$ ]]; then
    fail "Invalid --version tag '$version' (expected e.g. v0.1.0)"
fi
if [[ -n "$ext_id" && ! "$ext_id" =~ ^[a-p]{32}$ ]]; then
    fail "Invalid --ext-id '$ext_id' (expected 32 lowercase letters a-p)"
fi

owner=global
target="$HOME/.gemini/config/plugins/$PLUGIN_NAME"
if [[ $scope == workspace ]]; then
    [[ $workspace == /* ]] || workspace="$PWD/$workspace"
    owner=$workspace
    target="$workspace/.agents/plugins/$PLUGIN_NAME"
fi
data_dir="${AGY_GEMINI_BRIDGE_HOME:-$HOME/.gemini/gemini-web-context}"
ext_target="$data_dir/extension"
runtime_target="$data_dir/runtime"

local_root=""
if [[ -n ${BASH_SOURCE[0]:-} && -f "${BASH_SOURCE[0]}" ]]; then
    candidate="$(CDPATH="" cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
    if [[ -f "$candidate/plugin/plugin.json" && -f "$candidate/scripts/register_native_host.py" && -f "$candidate/extension/manifest.json" ]]; then
        local_root="$candidate"
    fi
fi

use_remote=0
if [[ -n "$version" || -z "$local_root" ]]; then
    use_remote=1
fi

verify_sha256() {
    local checksums_file="$1"
    local zip_file="$2"
    python3 -B - "$checksums_file" "$zip_file" <<'PY'
import hashlib, pathlib, sys
checksums_path = pathlib.Path(sys.argv[1])
zip_path = pathlib.Path(sys.argv[2])
target_name = zip_path.name
expected = None
for line in checksums_path.read_text(encoding="utf-8").splitlines():
    parts = line.strip().split()
    if len(parts) >= 2 and pathlib.Path(parts[-1].lstrip("*")).name == target_name:
        expected = parts[0].lower()
        break
if not expected or len(expected) != 64:
    raise SystemExit(f"Missing valid SHA-256 entry for {target_name} in {checksums_path}")
actual = hashlib.sha256(zip_path.read_bytes()).hexdigest().lower()
if actual != expected:
    raise SystemExit(f"SHA-256 mismatch for {target_name}: expected {expected}, got {actual}")
PY
}

safe_extract_bundle() {
    local zip_file="$1"
    local out_dir="$2"
    python3 -B - "$zip_file" "$out_dir" <<'PY'
import pathlib, stat, sys, zipfile
zip_path = pathlib.Path(sys.argv[1])
out_dir = pathlib.Path(sys.argv[2]).resolve()
with zipfile.ZipFile(zip_path) as zf:
    for info in zf.infolist():
        name = info.filename
        if not name or name.startswith("/") or "\\" in name:
            raise SystemExit(f"Unsafe archive entry path: {name}")
        rel = pathlib.PurePosixPath(name)
        if ".." in rel.parts or (rel.parts and ":" in rel.parts[0]):
            raise SystemExit(f"Unsafe path traversal entry: {name}")
        mode = (info.external_attr >> 16) & 0o170000
        if stat.S_ISLNK(mode):
            raise SystemExit(f"Refusing symlink in archive: {name}")
    zf.extractall(out_dir)

def is_bundle_root(p: pathlib.Path) -> bool:
    return (
        (p / "plugin" / "plugin.json").is_file()
        and (p / "scripts" / "register_native_host.py").is_file()
        and (p / "extension" / "manifest.json").is_file()
    )

candidates = [out_dir] if is_bundle_root(out_dir) else []
for p in out_dir.iterdir():
    if p.is_dir() and is_bundle_root(p):
        candidates.append(p)
if len(candidates) != 1:
    raise SystemExit(f"Expected exactly 1 bridge source root in archive, found {len(candidates)}")
print(str(candidates[0]))
PY
}

print_post_install_card() {
    local py="$1"
    local plugin_dir="$2"
    local ext_dir="$3"
    local source_label="$4"
    local register_script="$5"
    "$py" -B - "$plugin_dir" "$ext_dir" "$source_label" "$register_script" <<'PY'
import json, pathlib, platform, subprocess, sys
plugin_dir = pathlib.Path(sys.argv[1])
ext_dir = pathlib.Path(sys.argv[2])
source_label = sys.argv[3]
register_script = sys.argv[4]

manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
version = manifest.get("version", "unknown")
cli = plugin_dir / "server" / "cli.py"
doc_proc = subprocess.run([sys.executable, "-B", str(cli), "doctor", "--json"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
doctor = json.loads(doc_proc.stdout) if doc_proc.stdout.strip() else {}
checks = doctor.get("checks", {})
ext_id = ""
try:
    id_proc = subprocess.run([sys.executable, "-B", register_script, "derive-id", "--manifest", str(ext_dir / "manifest.json")],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    if id_proc.returncode == 0:
        ext_id = id_proc.stdout.strip()
except Exception:
    pass

def flag(ok):
    return "[OK]" if ok else "[WARN]"

print("")
print("┌──────────────────────────────────────────────────────────────────────────")
print(f"│ Antigravity Gemini Bridge v{version} · Post-Install Verification")
print("├──────────────────────────────────────────────────────────────────────────")
print(f"│ Plugin path  : {plugin_dir}")
print(f"│ Extension    : {ext_dir}")
if ext_id:
    print(f"│ Extension ID : {ext_id} (pinned via public key)")
print(f"│ Source       : {source_label}")
print(f"│ Python/FTS5  : {flag(checks.get('python_3_10') and checks.get('sqlite_fts5'))} Python {platform.python_version()} + SQLite FTS5")
print(f"│ Native Host  : {flag(checks.get('native_host_launcher') and checks.get('native_host_manifest'))} {doctor.get('launcher', '')}")
manifests = doctor.get("manifests") or []
if manifests:
    print(f"│ Manifests    : {', '.join(manifests)}")
print(f"│ Data dir     : {doctor.get('data_dir', '')}")
print("├──────────────────────────────────────────────────────────────────────────")
print("│ Next steps:")
print(f"│   1. Open chrome://extensions -> Developer mode -> Load unpacked: {ext_dir}")
print("│   2. Restart Antigravity (or refresh MCP) and reload your gemini.google.com tab")
print("│   3. Click Sync on a Gemini conversation to test the bridge")
print("└──────────────────────────────────────────────────────────────────────────")
PY
}

if ((dry && use_remote)); then
    if [[ -n "$version" ]]; then
        remote_desc="https://github.com/$repo/releases/download/$version/${REPO_SLUG}-${version}.zip (SHA-256 verified)"
    else
        remote_desc="https://github.com/$repo/releases/latest (fallback: https://github.com/$repo/archive/refs/heads/main.zip)"
    fi
    printf '[dry-run] Mode: remote bootstrap (no downloads or disk modifications performed)\n'
    printf '[dry-run] Action: %s (%s)\n' "$action" "$browser"
    printf '[dry-run] Source repository: %s\n' "$repo"
    printf '[dry-run] Remote source: %s\n' "$remote_desc"
    printf '[dry-run] Plugin target: %s\n' "$target"
    printf '[dry-run] Runtime target: %s\n' "$runtime_target"
    printf '[dry-run] Extension target: %s\n' "$ext_target"
    printf 'Would %s %s and %s native host at %s (patch MCP=%s, purge=%s)\n' \
        "$action" "$target" "$browser" "$runtime_target" "$patch" "$purge"
    exit 0
fi

command -v python3 >/dev/null 2>&1 || fail "python3 (3.10+) is required."
python=$(python3 -B -c 'import sys; assert sys.version_info >= (3, 10); print(sys.executable)') \
    || fail "Python 3.10 or newer is required."

download_dir=""
cleanup() {
    if [[ -n "$download_dir" && -d "$download_dir" ]]; then
        rm -rf "$download_dir"
    fi
}
trap cleanup EXIT

root="$local_root"
install_source="Local checkout ($local_root)"

if ((use_remote)); then
    command -v curl >/dev/null 2>&1 || fail "curl is required for remote installation."
    download_dir="$(mktemp -d)"
    extract_dir="$download_dir/extracted"
    mkdir -p "$extract_dir"

    release_tag="$version"
    if [[ -z "$release_tag" ]]; then
        release_json="$download_dir/latest.json"
        if curl -fsSL -H "Accept: application/vnd.github+json" \
            "https://api.github.com/repos/$repo/releases/latest" -o "$release_json" 2>/dev/null; then
            release_tag="$("$python" -B - "$release_json" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    print(data.get("tag_name") or "")
except Exception:
    print("")
PY
)"
        fi
    fi

    if [[ -n "$release_tag" ]]; then
        zip_name="${REPO_SLUG}-${release_tag}.zip"
        base_url="https://github.com/$repo/releases/download/$release_tag"
        printf 'Downloading %s %s from %s...\n' "$REPO_SLUG" "$release_tag" "$repo"
        curl -fsSL "$base_url/$zip_name" -o "$download_dir/$zip_name"
        curl -fsSL "$base_url/SHA256SUMS.txt" -o "$download_dir/SHA256SUMS.txt"
        verify_sha256 "$download_dir/SHA256SUMS.txt" "$download_dir/$zip_name"
        printf 'SHA-256 verified: %s\n' "$zip_name"
        root="$(safe_extract_bundle "$download_dir/$zip_name" "$extract_dir")"
        install_source="GitHub Release $repo@$release_tag (SHA-256 verified)"
    else
        printf 'No GitHub Release published yet for %s; falling back to main branch archive...\n' "$repo"
        archive_zip="$download_dir/main.zip"
        curl -fsSL "https://github.com/$repo/archive/refs/heads/main.zip" -o "$archive_zip"
        root="$(safe_extract_bundle "$archive_zip" "$extract_dir")"
        install_source="GitHub archive $repo@main"
    fi
fi

register="$root/scripts/register_native_host.py"
host_args=("$action" --owner "$owner" --browser "$browser" --deploy-plugin --deploy-extension)
patch_args=(--python "$python" --server-script "$target/server/mcp_server.py")
if [[ $action == install && -n $ext_id ]]; then host_args+=(--ext-id "$ext_id"); fi
if [[ $action == uninstall ]]; then patch_args+=(--action remove); fi
if ((dry)); then
    host_args+=(--dry-run)
    patch_args+=(--dry-run)
fi

"$python" -B "$register" "${host_args[@]}"
if ((patch)); then
    "$python" -B "$root/scripts/patch_mcp_config.py" "${patch_args[@]}"
fi
if ((purge)); then
    if ((dry)); then
        printf 'Would purge bridge data after the last owner is removed.\n'
    else
        "$python" -B "$register" purge-data --confirm-purge
    fi
fi
if [[ $check == 1 && $dry == 0 && $action == install ]]; then
    print_post_install_card "$python" "$target" "$ext_target" "$install_source" "$register"
fi
