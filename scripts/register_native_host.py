"""Register an isolated, per-user native host shared by plugin installations."""

import argparse
from contextlib import closing, nullcontext
import errno
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    if sys.version_info < (3, 10):
        sys.exit("Python 3.10 or newer is required")
    sys.path.insert(0, str(ROOT))

from plugin.server import protocol, store
from scripts.check_release import extension_id
from scripts.patch_mcp_config import unique_object

HOST = protocol.HOST_NAME
PACKAGE = "antigravity-gemini-bridge"
MANIFEST = ROOT / "extension/manifest.json"
BROWSERS = {
    # Linux, macOS, Windows (HKCU)
    "chrome": ("google-chrome", "Google/Chrome", r"Google\Chrome"),
    "chromium": ("chromium", "Chromium", "Chromium"),
    "brave": ("BraveSoftware/Brave-Browser", "BraveSoftware/Brave-Browser", r"BraveSoftware\Brave-Browser"),
    "edge": ("microsoft-edge", "Microsoft Edge", r"Microsoft\Edge"),
}
WINDOWS = sys.platform == "win32"
child = protocol.safe_child_path


def read_json(path):
    obj = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
    if not isinstance(obj, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return obj


def derive_extension_id(manifest_path):
    return extension_id(read_json(Path(manifest_path)).get("key"))


def windows_base(home, env):
    return Path(env.get("LOCALAPPDATA") or home / "AppData/Local").absolute() / PACKAGE


def manifest_path(browser, platform=sys.platform, home=None, env=None):
    home = home or Path.home()
    env = os.environ if env is None else env
    linux, mac, _ = BROWSERS[browser]
    if platform == "win32":
        return windows_base(home, env) / "manifests" / browser / f"{HOST}.json"
    if platform == "darwin":
        base = home / "Library/Application Support" / mac
    else:
        base = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / linux
    return base / "NativeMessagingHosts" / f"{HOST}.json"


def registry_key(browser):
    return rf"Software\{BROWSERS[browser][2]}\NativeMessagingHosts\{HOST}"


def write_json(path, obj):
    store.atomic_write_text(path, json.dumps(obj, indent=2) + "\n")


def register(browser, launcher, ext_id):
    path = manifest_path(browser)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(child(path.parent, path.name), {
        "name": HOST, "description": "Antigravity Gemini Bridge", "type": "stdio",
        "path": str(launcher), "allowed_origins": [f"chrome-extension://{ext_id}/"],
    })
    if WINDOWS:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry_key(browser)) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(path))


def unregister(browser, launcher):
    path = manifest_path(browser)
    if WINDOWS:
        import winreg
        key = registry_key(browser)
        try:
            if Path(winreg.QueryValue(winreg.HKEY_CURRENT_USER, key)) == path:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except FileNotFoundError:
            pass
    if path.is_file() and read_json(path).get("path") == str(launcher):
        path.unlink()


def launcher_text(python, script, data_dir, windows):
    if windows:
        if re.search(r'[%!"\r\n]', str(python) + str(script) + str(data_dir)):
            raise ValueError("Unsafe path for Windows batch launcher")
        return (
            "@echo off\r\n"
            "@chcp 65001 >nul\r\n"
            "setlocal\r\n"
            f'if not defined AGY_GEMINI_BRIDGE_HOME set "AGY_GEMINI_BRIDGE_HOME={data_dir}"\r\n'
            f'"{python}" -I -B "{script}" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
        )
    return (
        "#!/bin/sh\n"
        f'if [ -z "${{AGY_GEMINI_BRIDGE_HOME:-}}" ]; then export AGY_GEMINI_BRIDGE_HOME={shlex.quote(str(data_dir))}; fi\n'
        f'exec {shlex.quote(str(python))} -I -B {shlex.quote(str(script))} "$@"\n'
    )


def read_ledger(runtime):
    path = child(runtime, "owners.json")
    if not path.exists():
        return set(), set()
    ledger = read_json(path)
    for key in ("owners", "browsers"):
        if not isinstance(ledger.get(key), list) or not all(
                isinstance(item, str) and item for item in ledger[key]):
            raise ValueError(f"Invalid ownership record: {path}")
    if not set(ledger["browsers"]) <= BROWSERS.keys():
        raise ValueError(f"Invalid ownership record: {path}")
    return set(ledger["owners"]), set(ledger["browsers"])


def _verify_md_dir(path, allowed_subdirs=()):
    if not path.exists():
        return
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"Unexpected non-directory in place of {path}")
    for entry in path.iterdir():
        if entry.is_symlink():
            raise ValueError(f"Refusing to purge symlink: {entry}")
        if entry.is_dir():
            if entry.name not in allowed_subdirs:
                raise ValueError(f"Unexpected directory in {path}: {entry.name}")
            _verify_md_dir(entry)
        elif not entry.is_file() or entry.suffix != ".md":
            raise ValueError(f"Unexpected non-bridge file in {path}: {entry.name}")


def purge(data, runtime, args):
    if not args.confirm_purge:
        raise ValueError("purge-data requires --confirm-purge")
    marker = child(data, store.DATA_MARKER_NAME)
    lock = child(data, store.LOCK_FILENAME)
    # Serialize with installers and store writers without creating a lock on dry runs.
    with store.FileLock(lock) if lock.exists() and not args.dry_run else nullcontext():
        payload = read_json(marker)
        if payload != store.DATA_MARKER_PAYLOAD or type(payload["schema_version"]) is not int:
            raise ValueError("Invalid bridge data marker")
        for directory in {runtime, child(data, "runtime")}:
            if read_ledger(directory)[0]:
                raise ValueError("Cannot purge while installations still own the host")
        directories = [child(data, name) for name in ("chats", "outbox", "runtime", "extension")]
        ext_dir = child(data, "extension")
        if ext_dir.exists():
            ext_manifest = child(ext_dir, "manifest.json")
            if read_json(ext_manifest).get("name") != "Antigravity Gemini Bridge":
                raise ValueError(f"Unrecognized extension directory at {ext_dir}")
        files = [child(data, name) for name in ("index.db", "index.db-wal", "index.db-shm",
                                               "bridge.log", "bridge.log.1", "bridge.log.2")]
        if any(p.exists() and not p.is_file() for p in files):
            raise ValueError("Unexpected directory in place of a bridge file")
        _verify_md_dir(child(data, "chats"))
        _verify_md_dir(child(data, "outbox"), allowed_subdirs=("sent", "superseded"))
        print(f"Purge bridge data in {data}")
        if args.dry_run:
            return
        for path in directories:
            if path.is_dir():
                shutil.rmtree(path)
        for path in [*files, marker]:
            path.unlink(missing_ok=True)
    lock.unlink(missing_ok=True)
    try:
        data.rmdir()
    except OSError as exc:
        if exc.errno != errno.ENOTEMPTY:
            raise


def plugin_target(owner):
    if owner == "global":
        base = Path.home() / ".gemini/config"
    else:
        base = child(Path(owner), ".agents")
    return child(child(base, "plugins"), "gemini-bridge")


def deploy_plugin(target, uninstall):
    # Stage a fresh tree so upgrades cannot follow links inside an old copy.
    if target.exists():
        metadata = child(target, "plugin.json")
        if read_json(metadata).get("name") != "gemini-bridge":
            raise ValueError(f"Unrecognized plugin at {target}")
    if uninstall:
        if target.exists():
            shutil.rmtree(target)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged, old = Path(tmp) / "new", Path(tmp) / "old"
        shutil.copytree(ROOT / "plugin", staged,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
        (staged / "server/native_host.py").chmod(0o755)
        if target.exists():
            target.rename(old)
        try:
            staged.rename(target)
        except OSError:
            if old.exists():
                old.rename(target)
            raise


def deploy_extension(target, uninstall):
    if target.exists():
        metadata = child(target, "manifest.json")
        if read_json(metadata).get("name") != "Antigravity Gemini Bridge":
            raise ValueError(f"Unrecognized extension at {target}")
    if uninstall:
        if target.exists():
            shutil.rmtree(target)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged, old = Path(tmp) / "new", Path(tmp) / "old"
        shutil.copytree(ROOT / "extension", staged,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store", "Thumbs.db"))
        if target.exists():
            target.rename(old)
        try:
            staged.rename(target)
        except OSError:
            if old.exists():
                old.rename(target)
            raise


def extension_target(data):
    return child(windows_base(Path.home(), os.environ) if WINDOWS else data, "extension")


def manage(args, data, runtime):
    owner = "global" if args.owner == "global" else str(Path(args.owner).expanduser().resolve())
    uninstall = args.action == "uninstall"
    launcher = child(runtime, "native_host.bat" if WINDOWS else "native_host.sh")
    target = plugin_target(owner) if args.deploy_plugin else None
    ext_target = extension_target(data) if args.deploy_extension else None
    if not uninstall:
        ext_id = args.ext_id if args.ext_id is not None else derive_extension_id(args.manifest)
        if not re.fullmatch("[a-p]{32}", ext_id):
            raise ValueError("Invalid --ext-id (expected 32 lowercase letters a-p)")
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
        script = child(runtime, "native_host.py")
        command = launcher_text(Path(sys.executable).resolve(), script, data.resolve(), WINDOWS)
        if runtime.resolve().is_relative_to(ROOT) or (
                owner != "global" and runtime.resolve().is_relative_to(owner)):
            raise ValueError("Native runtime must be outside the checkout and workspace")
    print(f"{args.action} {owner} ({args.browser}) at {launcher}")
    if target:
        print(f"Plugin: {target}")
    if ext_target:
        print(f"Extension: {ext_target}")
    if args.dry_run:
        return
    if not uninstall:
        store.BridgeStore(data)
    lock = child(data, store.LOCK_FILENAME)
    with store.FileLock(lock) if lock.exists() else nullcontext():
        owners, browsers = read_ledger(runtime)
        if target:
            deploy_plugin(target, uninstall)
        if uninstall:
            if owner not in owners:
                return
            owners.remove(owner)
            if not owners:
                for browser in browsers:
                    unregister(browser, launcher)
                shutil.rmtree(runtime)
                ext_cleanup = extension_target(data)
                if args.deploy_extension and ext_cleanup.exists():
                    deploy_extension(ext_cleanup, True)
                return
            print("Remaining owners:", ", ".join(sorted(owners)))
        else:
            owners.add(owner)
            browsers.update(BROWSERS if args.browser == "all" else [args.browser])
            runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
            runtime.chmod(0o700)
            for name in ("__init__.py", "protocol.py", "store.py", "agy_reader.py", "native_host.py"):
                source = ROOT / "plugin/server" / name
                store.atomic_write_text(child(runtime, name), source.read_text(encoding="utf-8"),
                                        0o755 if name == "native_host.py" else 0o600)
            store.atomic_write_text(launcher, command, 0o755)
            if ext_target:
                deploy_extension(ext_target, False)
        # Record every selected browser before registering so a partial failure
        # can be cleaned up by uninstall or retried by an upgrade.
        write_json(child(runtime, "owners.json"),
                   {"owners": sorted(owners), "browsers": sorted(browsers)})
        if not uninstall:
            for browser in browsers:
                register(browser, launcher, ext_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    derive = actions.add_parser("derive-id")
    patch = actions.add_parser("patch-plugin-mcp")
    patch.add_argument("--config", type=Path, required=True)
    install = actions.add_parser("install")
    uninstall = actions.add_parser("uninstall")
    clean = actions.add_parser("purge-data")
    for sub in (install, derive):
        sub.add_argument("--manifest", type=Path, default=MANIFEST)
    for sub in (install, uninstall, clean):
        sub.add_argument("--dry-run", action="store_true")
        sub.add_argument("--data-dir", type=Path, default=protocol.get_data_dir())
    for sub in (install, uninstall):
        sub.add_argument("--owner", default="global")
        sub.add_argument("--browser", choices=(*BROWSERS, "all"), default="chrome")
        sub.add_argument("--deploy-plugin", action="store_true")
        sub.add_argument("--deploy-extension", action="store_true")
    install.add_argument("--ext-id")
    clean.add_argument("--confirm-purge", action="store_true")
    args = parser.parse_args()
    try:
        if args.action == "derive-id":
            print(derive_extension_id(args.manifest))
        elif args.action == "patch-plugin-mcp":
            config = read_json(args.config)
            config["mcpServers"]["web"]["command"] = str(Path(sys.executable).resolve())
            write_json(args.config, config)
        else:
            data = args.data_dir.expanduser().absolute()
            if data.resolve() in (Path(data.resolve().anchor), Path.home().resolve()):
                raise ValueError("Refusing filesystem root or home as data directory")
            child(data, store.DATA_MARKER_NAME)
            runtime = child(windows_base(Path.home(), os.environ) if WINDOWS else data, "runtime")
            if args.action == "purge-data":
                purge(data, runtime, args)
            else:
                manage(args, data, runtime)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, protocol.ProtocolError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
