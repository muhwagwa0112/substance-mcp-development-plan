"""Ownership-strict, transactional Painter installation and restoration (R12/R13/R14).

Never adopts unrelated user files from target directories into installer ownership,
never silently overwrites user-owned or user-modified files, and rolls back only
files created or updated by the failing transaction.
"""
import argparse
import ctypes
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tomllib
from substance_mcp_common.build_info import package_build_info
from substance_mcp_common.install import (
    _atomic_write_bytes,
    _atomic_write_text,
    _check_disk_space,
    _classify_destination,
    _digest,
    _inside,
    _remove_codex_section,
)

LOADER_CONTENT = "from painter_mcp_host import start as start_plugin, stop as close_plugin\n"
STARTER_CONTENT = (
    "from PySide6.QtCore import QTimer\n"
    "import painter_mcp_host\n\n"
    "def start_plugin():\n"
    "    QTimer.singleShot(1500, painter_mcp_host.start)\n\n"
    "def close_plugin():\n"
    "    painter_mcp_host.stop()\n"
)


def documents_folder():
    if os.name != "nt":
        return Path.home() / "Documents"
    # CSIDL_PERSONAL resolves the user's actual redirected Documents folder.
    buffer = ctypes.create_unicode_buffer(32768)
    result = ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buffer)
    if result:
        raise OSError("Cannot resolve the Windows Documents folder.")
    return Path(buffer.value)


def _painter_python_root(python_root=None):
    if python_root is not None:
        return Path(python_root).resolve()
    return documents_folder() / "Adobe" / "Adobe Substance 3D Painter" / "python"


def _collect_painter_payload(source_root: Path):
    """Build explicit source-only payload map (relative posix path -> bytes) (R12)."""
    payload = {
        "plugins/painter_mcp_next.py": LOADER_CONTENT.encode("utf-8"),
        "startup/painter_mcp_next_startup.py": STARTER_CONTENT.encode("utf-8"),
    }
    for name in ("painter_mcp_contract", "painter_mcp_host", "substance_mcp_common"):
        folder = source_root / name
        if not folder.is_dir():
            raise FileNotFoundError(folder)
        for source in sorted(folder.rglob("*")):
            if source.is_file() and "__pycache__" not in source.parts and source.suffix != ".pyc":
                rel = (Path("modules") / name / source.relative_to(folder)).as_posix()
                payload[rel] = source.read_bytes()
    return payload


def install(config=None, *, source_root=None, python_root=None,
            allow_overwrite_modified=False, _inject_fail_after=None):
    source_root = Path(source_root or Path(__file__).resolve().parent.parent).resolve()
    root = _painter_python_root(python_root)
    manifest = root / "painter_mcp_next_install.json"

    # 1. Pre-validate inputs, external config, ownership, and disk space BEFORE writing (R12/R13).
    previous_install = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    config_path = Path(config) if config else None
    config_text = ""
    parsed_config = None
    if config_path is not None:
        config_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
        parsed_config = tomllib.loads(config_text)

    payload = _collect_painter_payload(source_root)
    classifications = {}
    conflicts = []
    if root.exists():
        for rel_key in payload:
            info = _classify_destination(root, rel_key, previous_install)
            classifications[rel_key] = info
            if info["status"] == "user_unowned":
                conflicts.append({"path": rel_key, "status": "user_unowned"})
            elif info["status"] == "owned_modified" and not allow_overwrite_modified:
                conflicts.append({"path": rel_key, "status": "owned_modified"})
    else:
        for rel_key in payload:
            classifications[rel_key] = {"status": "absent", "existed_before": False, "prior_sha256": None}
    if conflicts:
        raise ValueError(
            "Refusing to overwrite unowned or user-modified Painter files: "
            + json.dumps(conflicts, ensure_ascii=False)
        )
    _check_disk_space(root, sum(len(v) for v in payload.values()))

    # 2. Backup + write-ahead transaction journal + atomic swaps (R13).
    for subdir in ("modules", "startup", "plugins"):
        (root / subdir).mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = root / "mcp-next-backups" / stamp
    backup.mkdir(parents=True, exist_ok=True)
    journal_path = backup / "install-journal.json"
    if manifest.exists():
        shutil.copy2(manifest, backup / manifest.name)

    applied_files = []
    config_entry = previous_install.get("config_entry")
    config_written = False

    def _flush_journal(stage):
        _atomic_write_text(journal_path, json.dumps({
            "product": "painter",
            "stage": stage,
            "applied_files": applied_files,
            "config_entry": config_entry,
            "config_written": config_written,
        }, ensure_ascii=False, indent=2))

    try:
        _flush_journal("writing_files")
        for idx, (rel_key, data_bytes) in enumerate(sorted(payload.items())):
            target = _inside(root / rel_key, root)
            cls = classifications[rel_key]
            backup_rel = None
            if target.exists():
                old = backup / rel_key
                old.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, old)
                backup_rel = rel_key
            _atomic_write_bytes(target, data_bytes)
            applied_files.append({
                "rel": rel_key,
                "existed_before": cls["existed_before"],
                "prior_sha256": cls["prior_sha256"],
                "deployed_sha256": _digest(target),
                "backup_relpath": backup_rel,
                "ownership": "installer",
            })
            if _inject_fail_after == f"file:{idx}":
                raise RuntimeError("Injected Painter install failure after file write.")
        if _inject_fail_after == "files":
            raise RuntimeError("Injected Painter install failure after payload.")

        _flush_journal("updating_config")
        if config_path is not None:
            actual = parsed_config.get("mcp_servers", {}).get("substance-painter-next")
            section = "[mcp_servers.substance-painter-next]"
            executable = str(Path(sys.executable).resolve()).replace("\\", "/")
            intended = {
                "command": executable,
                "args": ["-m", "painter_mcp.server"],
                "cwd": str(source_root.resolve()).replace("\\", "/"),
            }
            if actual is None:
                if config_path.exists():
                    shutil.copy2(config_path, backup / "codex-config.toml")
                config_path.parent.mkdir(parents=True, exist_ok=True)
                addition = (
                    "\n" + section + "\n"
                    + "\n".join(key + " = " + json.dumps(val) for key, val in intended.items())
                    + "\n"
                )
                _atomic_write_text(config_path, config_text.rstrip() + "\n" + addition)
                config_entry = {"path": str(config_path), "name": "substance-painter-next", "added": True, "entry": intended}
                config_written = True
            elif not config_entry or config_entry.get("path") != str(config_path) or config_entry.get("entry") != actual:
                config_entry = None
        if _inject_fail_after == "config":
            raise RuntimeError("Injected Painter install failure after config.")

        # 3. Record ONLY explicit installer-owned payload files in manifest (R12).
        prev_records = dict(previous_install.get("file_records") or {})
        prev_files = dict(previous_install.get("files") or {})
        new_records = {**prev_records}
        new_files = {**prev_files}
        created_this_install = []
        for rec in applied_files:
            new_records[rec["rel"]] = rec
            new_files[rec["rel"]] = rec["deployed_sha256"]
            if not rec["existed_before"]:
                created_this_install.append(rec["rel"])
        metadata = {
            "manifest_version": 2,
            "product": "painter",
            "root": str(root.resolve()),
            "build_info": package_build_info("painter", source_root=source_root),
            "backup": previous_install.get("backup", str(backup)),
            "latest_backup": str(backup),
            "files": new_files,
            "file_records": new_records,
            "created_in_latest_install": created_this_install,
        }
        if config_entry:
            metadata["config_entry"] = config_entry
        if previous_install.get("config"):
            metadata["config"] = previous_install["config"]
        if config_path is not None:
            metadata["config"] = str(config_path)
        _atomic_write_text(manifest, json.dumps(metadata, ensure_ascii=False, indent=2))
        _flush_journal("committed")
    except Exception:
        for rec in reversed(applied_files):
            target = _inside(root / rec["rel"], root)
            try:
                if target.is_file() and _digest(target) == rec["deployed_sha256"]:
                    if rec["existed_before"] and rec["backup_relpath"]:
                        src = backup / rec["backup_relpath"]
                        if src.is_file():
                            _atomic_write_bytes(target, src.read_bytes())
                    elif not rec["existed_before"]:
                        target.unlink(missing_ok=True)
            except OSError:
                pass
        if config_written and config_entry:
            try:
                _remove_codex_section(
                    Path(config_entry["path"]),
                    "substance-painter-next",
                    config_entry["entry"],
                    backup / "codex-config-before-rollback.toml",
                )
            except Exception:
                pass
        _flush_journal("rolled_back")
        raise

    result = {
        "plugin": str(root / "plugins" / "painter_mcp_next.py"),
        "backup": str(backup),
        "python_root": str(root),
        "build_info": metadata["build_info"],
    }
    if config_path is not None:
        result["config"] = str(config_path)
    return result


def uninstall(*, python_root=None):
    """Uninstall ONLY installer-owned files matching deployed digest; preserve legacy/unproven/modified files (R12)."""
    root = _painter_python_root(python_root)
    manifest = root / "painter_mcp_next_install.json"
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    removed, modified, unproven_preserved = [], [], []
    root_path = root.resolve()
    is_v2 = metadata.get("manifest_version", 1) >= 2
    file_records = metadata.get("file_records") or {}
    for relative, digest in metadata.get("files", {}).items():
        target = (root / relative).resolve()
        if not target.is_relative_to(root_path):
            raise ValueError("Install record points outside the Painter python directory.")
        if not target.is_file():
            continue
        # Legacy manifest without explicit ownership proof: preserve rather than risk deleting user files (R12).
        if not is_v2:
            unproven_preserved.append(str(target))
            continue
        rec = file_records.get(relative)
        if not rec or rec.get("ownership") != "installer":
            unproven_preserved.append(str(target))
            continue
        if _digest(target) != digest:
            modified.append(str(target))
            continue
        target.unlink()
        removed.append(str(target))
    config_result = {"removed": False}
    entry = metadata.get("config_entry")
    if entry and Path(entry["path"]).is_file():
        config_result = _remove_codex_section(
            Path(entry["path"]),
            "substance-painter-next",
            entry["entry"],
            root / "mcp-next-backups" / (datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-uninstall") / "codex-config.toml",
        )
    elif metadata.get("config"):
        config_result["unowned_or_legacy_entry_preserved"] = True
    if not modified and not unproven_preserved:
        manifest.unlink(missing_ok=True)
    return {
        "removed": removed,
        "preserved_modified": modified,
        "preserved_unproven": unproven_preserved,
        "config": config_result,
        "backup": metadata.get("backup"),
    }


def restore_backup(value, *, python_root=None):
    """Restore backed-up owned files, remove unmodified newly-created files, and diff-revert config (R12/R13)."""
    root = _painter_python_root(python_root)
    backup = Path(value).resolve()
    if not backup.is_relative_to((root / "mcp-next-backups").resolve()) or not backup.is_dir():
        raise ValueError("Choose a backup inside this Painter installation's mcp-next-backups.")
    manifest = root / "painter_mcp_next_install.json"
    current = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {"files": {}, "file_records": {}, "backup": str(backup)}
    saved_manifest = backup / manifest.name
    saved = json.loads(saved_manifest.read_text(encoding="utf-8")) if saved_manifest.is_file() else None
    journal_file = backup / "install-journal.json"
    journal = json.loads(journal_file.read_text(encoding="utf-8")) if journal_file.is_file() else None

    # Pre-check Codex config conflict before changing files (R13).
    config_to_revert = None
    if journal and journal.get("config_written") and journal.get("config_entry"):
        cfg = journal["config_entry"]
        cfg_path = Path(cfg["path"])
        if cfg_path.is_file():
            actual = tomllib.loads(cfg_path.read_text(encoding="utf-8")).get("mcp_servers", {}).get("substance-painter-next")
            if actual is not None and actual != cfg["entry"]:
                raise ValueError("Codex config entry was modified externally; aborting restore to preserve user edits.")
            if actual == cfg["entry"]:
                config_to_revert = cfg

    recovery = root / "mcp-next-backups" / (datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-pre-restore")
    recovery.mkdir(parents=True)
    if manifest.is_file():
        shutil.copy2(manifest, recovery / manifest.name)

    restored = []
    removed_new = []
    preserved_modified_new = []

    # Restore ONLY files recorded in the install journal or prior manifest (never adopt arbitrary backup files!).
    restore_pairs = []
    if journal:
        for rec in journal.get("applied_files") or []:
            if rec.get("existed_before") and rec.get("backup_relpath"):
                src = backup / rec["backup_relpath"]
                if src.is_file():
                    restore_pairs.append((src, _inside(root / rec["rel"], root), rec["rel"]))
    else:
        for rel in (saved or {}).get("files", {}):
            src = backup / rel
            if src.is_file():
                restore_pairs.append((src, _inside(root / rel, root), rel))

    for src, dst, rel in restore_pairs:
        if dst.exists():
            orig = recovery / rel
            orig.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, orig)
        _atomic_write_bytes(dst, src.read_bytes())
        restored.append(str(dst))

    # Remove newly created files from the undone install ONLY if still unmodified (R13).
    if journal:
        for rec in journal.get("applied_files") or []:
            if not rec.get("existed_before"):
                dst = _inside(root / rec["rel"], root)
                if dst.is_file():
                    if _digest(dst) == rec["deployed_sha256"]:
                        dst.unlink()
                        removed_new.append(str(dst))
                    else:
                        preserved_modified_new.append(str(dst))

    config_reverted = {"removed": False}
    if config_to_revert is not None:
        config_reverted = _remove_codex_section(
            Path(config_to_revert["path"]),
            "substance-painter-next",
            config_to_revert["entry"],
            recovery / "codex-config-before-restore.toml",
        )

    if saved is not None:
        saved["latest_backup"] = str(recovery)
        _atomic_write_text(manifest, json.dumps(saved, ensure_ascii=False, indent=2))
    elif manifest.is_file() and not restored and not preserved_modified_new:
        manifest.unlink(missing_ok=True)

    return {
        "restored": restored,
        "removed_new_files": removed_new,
        "preserved_modified_new_files": preserved_modified_new,
        "config_reverted": config_reverted,
        "recovery_backup": str(recovery),
        "restart_required": True,
    }


def migrate_legacy(*, python_root=None):
    root = _painter_python_root(python_root)
    legacy_files = [root / "startup" / "substance_painter_mcp_startup.py",
                    root / "plugins" / "painter_plugin.py"]
    plugin = legacy_files[1]
    if plugin.exists():
        text = plugin.read_text(encoding="utf-8")
        if "Substance Painter MCP Plugin" not in text or 'PORT = 9876' not in text:
            raise ValueError("painter_plugin.py is not the identified legacy MCP plugin; preserve it.")
    existing = [path for path in legacy_files if path.exists()]
    if not existing:
        return {"legacy_files": "absent"}
    root_path = root.resolve()
    if any(not path.resolve().is_relative_to(root_path) for path in existing):
        raise ValueError("Legacy paths must remain inside Painter's python directory.")
    backup = root / "mcp-next-backups" / (datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-legacy")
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
