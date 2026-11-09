"""Scoped installation and restoration; existing projects and account data are untouched."""
import argparse
import ctypes
import datetime
import json
import hashlib
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path


def documents_folder():
    if os.name != "nt":
        return Path.home() / "Documents"
    # CSIDL_PERSONAL resolves the user's actual redirected Documents folder.
    buffer = ctypes.create_unicode_buffer(32768)
    result = ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buffer)
    if result:
        raise OSError("Cannot resolve the Windows Documents folder.")
    return Path(buffer.value)


def copy_owned(source, target, backup):
    if target.exists():
        destination = backup / target.name
        if target.is_dir():
            shutil.copytree(target, destination)
        else:
            shutil.copy2(target, destination)
    if source.is_dir():
        # Merge source-owned files; leave any unrelated plugin files alone.
        shutil.copytree(source, target, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    else:
        shutil.copy2(source, target)


def install(config=None):
    source_root = Path(__file__).resolve().parent.parent
    python_root = documents_folder() / "Adobe" / "Adobe Substance 3D Painter" / "python"
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = python_root / "mcp-next-backups" / stamp
    backup.mkdir(parents=True, exist_ok=True)
    modules = python_root / "modules"
    startup = python_root / "startup"
    plugins = python_root / "plugins"
    manifest = python_root / "painter_mcp_next_install.json"
    previous_install = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    for directory in (modules, startup, plugins):
        directory.mkdir(parents=True, exist_ok=True)
    for name in ("painter_mcp_contract", "painter_mcp_host", "substance_mcp_common"):
        copy_owned(source_root / name, modules / name, backup)
    loader = plugins / "painter_mcp_next.py"
    if loader.exists():
        shutil.copy2(loader, backup / loader.name)
    loader.write_text("from painter_mcp_host import start as start_plugin, stop as close_plugin\n", encoding="utf-8")
    starter = startup / "painter_mcp_next_startup.py"
    if starter.exists():
        shutil.copy2(starter, backup / starter.name)
    starter.write_text("from PySide6.QtCore import QTimer\nimport painter_mcp_host\nQTimer.singleShot(1500, painter_mcp_host.start)\n", encoding="utf-8")
    result = {"plugin": str(loader), "backup": str(backup), "python_root": str(python_root)}
    config_entry = previous_install.get("config_entry")
    if config:
        config = Path(config)
        previous = config.read_text(encoding="utf-8")
        actual = tomllib.loads(previous).get("mcp_servers", {}).get("substance-painter-next")
        section = "[mcp_servers.substance-painter-next]"
        if actual is None:
            shutil.copy2(config, backup / "codex-config.toml")
            executable = str(Path(sys.executable).resolve()).replace("\\", "/")
            addition = "\n" + section + "\ncommand = " + json.dumps(executable) + "\nargs = [\"-m\", \"painter_mcp.server\"]\n"
            config.write_text(previous.rstrip() + "\n" + addition, encoding="utf-8")
            config_entry = {"path": str(config), "entry": {"command": executable, "args": ["-m", "painter_mcp.server"]}}
        elif not config_entry or config_entry.get("path") != str(config) or config_entry.get("entry") != actual:
            config_entry = None
        result["config"] = str(config)
    owned = [loader, starter]
    for name in ("painter_mcp_contract", "painter_mcp_host", "substance_mcp_common"):
        owned.extend(p for p in (modules / name).rglob("*") if p.is_file()
                     and "__pycache__" not in p.parts and p.suffix != ".pyc")
    files = dict(previous_install.get("files", {}))
    files.update({str(p.relative_to(python_root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in owned})
    metadata = {"backup": previous_install.get("backup", str(backup)), "latest_backup": str(backup), "files": files}
    if config_entry:
        metadata["config_entry"] = config_entry
    if previous_install.get("config"):
        metadata["config"] = previous_install["config"]
    if config:
        metadata["config"] = str(config)
    if manifest.exists():
        shutil.copy2(manifest, backup / manifest.name)
    manifest.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    return result


def uninstall():
    root = documents_folder() / "Adobe" / "Adobe Substance 3D Painter" / "python"
    manifest = root / "painter_mcp_next_install.json"
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    removed, modified = [], []
    root_path = root.resolve()
    for relative, digest in metadata["files"].items():
        target = (root / relative).resolve()
        if not target.is_relative_to(root_path):
            raise ValueError("Install record points outside the Painter python directory.")
        if target.is_file():
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                modified.append(str(target))
                continue
            target.unlink()
            removed.append(str(target))
    config_result = {"removed": False}
    entry = metadata.get("config_entry")
    if entry and Path(entry["path"]).is_file():
        config = Path(entry["path"])
        text = config.read_text(encoding="utf-8")
        if tomllib.loads(text).get("mcp_servers", {}).get("substance-painter-next") == entry["entry"]:
            pattern = re.compile(r"(?m)^\[mcp_servers\.substance-painter-next\][^\r\n]*\r?\n(?:(?!^\[).*(?:\n|$))*")
            changed, count = pattern.subn("", text)
            if count == 1:
                backup = root / "mcp-next-backups" / (datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-uninstall")
                backup.mkdir(parents=True)
                shutil.copy2(config, backup / "codex-config.toml")
                config.write_text(changed, encoding="utf-8")
                config_result = {"removed": True, "backup": str(backup)}
        if not config_result["removed"]:
            config_result["modified_entry_preserved"] = True
    elif metadata.get("config"):
        config_result["unowned_or_legacy_entry_preserved"] = True
    if not modified:
        manifest.unlink()
    return {"removed": removed, "preserved_modified": modified, "config": config_result, "backup": metadata["backup"]}


def restore_backup(value):
    root = documents_folder() / "Adobe" / "Adobe Substance 3D Painter" / "python"
    backup = Path(value).resolve()
    if not backup.is_relative_to((root / "mcp-next-backups").resolve()) or not backup.is_dir():
        raise ValueError("Choose a backup inside this Painter installation's mcp-next-backups.")
    restored = []
    recovery = root / "mcp-next-backups" / (datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-pre-restore")
    recovery.mkdir(parents=True)
    manifest = root / "painter_mcp_next_install.json"
    metadata = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {"files": {}, "backup": str(backup)}
    if manifest.is_file():
        shutil.copy2(manifest, recovery / manifest.name)
    for path in backup.iterdir():
        if path.name in {"painter_mcp_host", "painter_mcp_contract", "substance_mcp_common"}:
            destination = root / "modules" / path.name
        elif path.name in {"painter_mcp_next_startup.py", "substance_painter_mcp_startup.py"}:
            destination = root / "startup" / path.name
        elif path.name in {"painter_mcp_next.py", "painter_plugin.py"}:
            destination = root / "plugins" / path.name
        else:
            continue
        copy_owned(path, destination, recovery)
        payload = [p for p in path.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"] if path.is_dir() else [path]
        for source in payload:
            target = destination / source.relative_to(path) if path.is_dir() else destination
            metadata["files"][str(target.relative_to(root))] = hashlib.sha256(target.read_bytes()).hexdigest()
        restored.append(str(destination))
    metadata["latest_backup"] = str(recovery)
    manifest.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    return {"restored": restored, "recovery_backup": str(recovery), "restart_required": True}


def migrate_legacy():
    python_root = documents_folder() / "Adobe" / "Adobe Substance 3D Painter" / "python"
    legacy_files = [python_root / "startup" / "substance_painter_mcp_startup.py",
                    python_root / "plugins" / "painter_plugin.py"]
    plugin = legacy_files[1]
    if plugin.exists():
        text = plugin.read_text(encoding="utf-8")
        if "Substance Painter MCP Plugin" not in text or 'PORT = 9876' not in text:
            raise ValueError("painter_plugin.py is not the identified legacy MCP plugin; preserve it.")
    existing = [path for path in legacy_files if path.exists()]
    if not existing:
        return {"legacy_files": "absent"}
    root_path = python_root.resolve()
    if any(not path.resolve().is_relative_to(root_path) for path in existing):
        raise ValueError("Legacy paths must remain inside Painter's python directory.")
    backup = python_root / "mcp-next-backups" / (datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-legacy")
    backup.mkdir(parents=True)
    moved = []
    for legacy in existing:
        destination = backup / legacy.name
        shutil.move(str(legacy), str(destination))
        moved.append(str(destination))
    return {"legacy_backups": moved, "restart_required": True,
            "message": "An already loaded legacy server stops when Painter exits."}


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--codex-config", type=Path)
    parser.add_argument("--migrate-legacy", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--restore-backup", type=Path)
    args = parser.parse_args()
    if args.uninstall:
        result = uninstall()
    elif args.restore_backup:
        result = restore_backup(args.restore_backup)
    else:
        result = migrate_legacy() if args.migrate_legacy else install(args.codex_config)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
