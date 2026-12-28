"""Command-line tools for importing, searching and diagnosing the bridge."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

if __package__:
    from . import protocol
    from .store import BridgeStore, DATA_MARKER_NAME, DATA_MARKER_PAYLOAD
else:
    import protocol
    from store import BridgeStore, DATA_MARKER_NAME, DATA_MARKER_PAYLOAD


def _manifest_paths():
    name = protocol.HOST_NAME
    if sys.platform == "win32":
        import winreg
        for vendor in (r"Google\Chrome", "Chromium", r"BraveSoftware\Brave",
                       r"BraveSoftware\Brave-Browser", r"Microsoft\Edge"):
            key = rf"Software\{vendor}\NativeMessagingHosts\{name}"
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
                    path, _ = winreg.QueryValueEx(handle, None)
            except OSError:
                continue
            if isinstance(path, str):
                yield Path(path)
        return
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
        browsers = ("Google/Chrome", "Chromium", "BraveSoftware/Brave-Browser", "Microsoft Edge")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        browsers = ("google-chrome", "chromium", "BraveSoftware/Brave-Browser", "microsoft-edge")
    for browser in browsers:
        yield base / browser / "NativeMessagingHosts" / f"{name}.json"


def _launcher(data_dir):
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        return local / "antigravity-gemini-bridge/runtime/native_host.bat"
    return data_dir / "runtime/native_host.sh"


def doctor() -> dict:
    data_dir = protocol.get_data_dir()
    checks = {"python_3_10": sys.version_info >= (3, 10)}
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
        checks["sqlite_fts5"] = True
    except sqlite3.Error:
        checks["sqlite_fts5"] = False
    try:
        protocol.safe_child_path(data_dir, ".doctor")
        with tempfile.TemporaryFile(dir=data_dir):
            checks["data_dir_writable"] = True
    except (OSError, protocol.ProtocolError):
        checks["data_dir_writable"] = False
    try:
        marker = protocol.safe_child_path(data_dir, DATA_MARKER_NAME)
        checks["data_marker"] = json.loads(marker.read_text(encoding="utf-8")) == DATA_MARKER_PAYLOAD
    except (OSError, ValueError, protocol.ProtocolError):
        checks["data_marker"] = False

    launcher = _launcher(data_dir)
    manifests = []
    for path in _manifest_paths():
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if (isinstance(manifest, dict) and manifest.get("name") == protocol.HOST_NAME
                    and isinstance(manifest.get("path"), str)
                    and Path(manifest["path"]).is_absolute()
                    and Path(manifest["path"]).resolve() == launcher.resolve()):
                manifests.append(str(path))
        except (OSError, ValueError, RuntimeError):
            continue
    checks["native_host_manifest"] = bool(manifests)
    try:
        protocol.safe_child_path(launcher.parent, launcher.name)
        checks["native_host_launcher"] = (
            launcher.is_file() and (sys.platform == "win32" or os.access(launcher, os.X_OK))
        )
    except protocol.ProtocolError:
        checks["native_host_launcher"] = False
    return {"ok": all(checks.values()), "checks": checks, "data_dir": str(data_dir),
            "launcher": str(launcher), "manifests": manifests}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("ingest", help="Import a chat JSON file")
    ingest.add_argument("json_file", type=Path)
    ingest.add_argument("--force-replace", action="store_true")
    search = commands.add_parser("search", help="Find matching turns")
    search.add_argument("query")
    listing = commands.add_parser("list", help="List recently updated chats")
    for command, default in ((search, 10), (listing, 15)):
        command.add_argument("--limit", type=int, default=default)
        command.add_argument("--project", default="")
    commands.add_parser("rebuild-index", help="Restore the index from Markdown")
    check = commands.add_parser("doctor", help="Check the local installation")
    check.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "doctor":
        report = doctor()
        if args.json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            print(f"Data directory: {report['data_dir']}")
            print(f"Expected launcher: {report['launcher']}")
            for name, passed in report["checks"].items():
                print(f"{name}: {'ok' if passed else 'FAILED'}")
            print(f"ok: {report['ok']}")
        return 0 if report["ok"] else 1

    try:
        store = BridgeStore()
        if args.command == "ingest":
            chat = json.loads(args.json_file.read_text(encoding="utf-8"))
            result = store.upsert_chat(chat, force_replace=args.force_replace)
        elif args.command == "search":
            result = store.search_chats(args.query, args.limit, args.project)
        elif args.command == "list":
            result = store.list_chats(args.limit, args.project)
        else:
            result = store.rebuild_index()
    except protocol.ProtocolError as exc:
        print(json.dumps(protocol.make_error_response(exc.code, exc.message)))
        return 1
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps(protocol.make_error_response("cli_error", str(exc))))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
