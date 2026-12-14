"""Backed-up, ownership-verified, transactional host installation and restoration (R12/R13/R14)."""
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
import tempfile
import tomllib
from .build_info import package_build_info


def documents_folder():
    buffer = ctypes.create_unicode_buffer(32768)
    if sys.platform == "win32":
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buffer):
            raise OSError("Cannot resolve the Windows Documents known folder.")
        return Path(buffer.value)
    return Path.home() / "Documents"


def sampler_plugin_root():
    default = documents_folder() / "Adobe" / "Adobe Substance 3D Sampler" / "plugins" / "MCPNext"
    settings = Path(os.environ.get("APPDATA", str(Path.home() / ".config"))) / "Adobe" / "Adobe Substance 3D Sampler" / "userSettings.json"
    if settings.is_file():
        data = json.loads(settings.read_text(encoding="utf-8"))
        field = data.get("AlchemistObject", {}).get("Fields", {}).get("pluginsPath", {})
        value = field.get("value")
        if value:
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise ValueError("Sampler's configured plugin directory must be an absolute path.")
            if Path(value).is_dir():
                return Path(value).resolve() / "MCPNext"
    return default


def _digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def _bytes_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _inside(path, root):
    path = path.resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("Install/restore path escapes its product plugin root.")
    return path


def _atomic_write_bytes(target: Path, payload: bytes):
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mcp-inst-", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _atomic_write_text(target: Path, text: str):
    _atomic_write_bytes(target, text.encode("utf-8"))


def _check_disk_space(directory: Path, required_bytes: int):
    probe = directory
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    # Require payload + backup overhead (3x + 2 MiB margin)
    needed = max(2 * 1024 * 1024, required_bytes * 3)
    if usage.free < needed:
        raise OSError(f"Insufficient disk space at {probe}: free={usage.free}, needed={needed}")


def _classify_destination(root: Path, rel_key: str, previous_manifest: dict):
    """Classify a single target path into absent | owned_unchanged | owned_modified | user_unowned (R12)."""
    target = _inside(root / rel_key, root)
    if not target.exists():
        return {"status": "absent", "existed_before": False, "prior_sha256": None}
    if not target.is_file() or target.is_symlink():
        return {"status": "user_unowned", "existed_before": True, "prior_sha256": None, "reason": "not_regular_file"}
    current_sha = _digest(target)
    prev_records = previous_manifest.get("file_records") or {}
    prev_files = previous_manifest.get("files") or {}
    # Normalize key slashes for lookup
    rec = prev_records.get(rel_key) or prev_records.get(rel_key.replace("/", "\\"))
    expected = None
    if isinstance(rec, dict) and rec.get("ownership") == "installer":
        expected = rec.get("deployed_sha256")
    elif rel_key in prev_files or rel_key.replace("/", "\\") in prev_files:
        # Legacy manifest without explicit file_records: only treat as owned if hash matches.
        expected = prev_files.get(rel_key) or prev_files.get(rel_key.replace("/", "\\"))
    if expected is None:
        return {"status": "user_unowned", "existed_before": True, "prior_sha256": current_sha}
    if current_sha == expected:
        return {"status": "owned_unchanged", "existed_before": True, "prior_sha256": current_sha}
    return {"status": "owned_modified", "existed_before": True, "prior_sha256": current_sha, "expected_sha256": expected}


def _remove_codex_section(path: Path, name: str, expected_entry: dict, backup_path: Path):
    """Remove a Codex config section ONLY if its current parsed entry matches expected_entry (R13)."""
    if not path.is_file():
        return {"removed": False, "reason": "config_missing"}
    text = path.read_text(encoding="utf-8")
    actual = tomllib.loads(text).get("mcp_servers", {}).get(name)
    if actual != expected_entry:
        return {"removed": False, "modified_entry_preserved": True}
    pattern = re.compile(r"(?m)^\[mcp_servers\." + re.escape(name) + r"\][^\r\n]*\r?\n(?:(?!^\[).*(?:\n|$))*")
    changed, count = pattern.subn("", text)
    if count != 1:
        return {"removed": False, "modified_entry_preserved": True}
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, backup_path)
    _atomic_write_text(path, changed)
    return {"removed": True, "name": name, "backup": str(backup_path)}


def _sampler_registry_path():
    return Path(os.environ.get("APPDATA", str(Path.home() / ".config"))) / "Adobe" / "Adobe Substance 3D Sampler" / "plugins" / "plugins.json"


def _register_sampler(root, backup, previous):
    path = _sampler_registry_path()
    if not all((root / name).is_file() for name in ("MCPNext.py", "MCPNext.qml", "MCPNext.svg")):
        raise FileNotFoundError("Sampler requires its Python/QML/icon entry files before registration.")
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        shutil.copy2(path, backup / "sampler-plugin-registry-before-install.json")
    else:
        data = {"AlchemistObject": {"Fields": {"plugins": {"className": "FieldArray", "value": []}},
                                    "className": "Alg::Data::SerializableData"}}
    plugins = data["AlchemistObject"]["Fields"]["plugins"]["value"]
    key = root.as_posix()
    existing = next((item for item in plugins if item["Fields"].get("folderPath", {}).get("value") == key), None)
    if existing is not None and previous.get("registration", {}).get("entry") != existing:
        return {"path": str(path), "entry": None, "existing_preserved": True}
    number = max((item["Fields"].get("number", {}).get("value", 0) for item in plugins), default=0) + 1
    entry = {"Fields": {
        "displayName": {"className": "QString", "value": "MCP Next"},
        "enabled": {"className": "bool", "value": existing["Fields"]["enabled"]["value"] if existing else
                    json.loads((root / "config.json").read_text(encoding="utf-8")).get("enabled", False)},
        "folderPath": {"className": "QString", "value": key},
        "iconPath": {"className": "QString", "value": (root / "MCPNext.svg").as_posix()},
        "number": {"className": "int", "value": existing["Fields"]["number"]["value"] if existing else number},
        "qmlPath": {"className": "QString", "value": (root / "MCPNext.qml").as_posix()},
        "scriptPath": {"className": "QString", "value": (root / "MCPNext.py").as_posix()},
        "valid": {"className": "bool", "value": True}},
        "className": "Alg::PythonBinding::PythonPlugin", "classVersion": 200}
    if existing is not None:
        plugins[plugins.index(existing)] = entry
    else:
        plugins.append(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    return {"path": str(path), "entry": entry, "previous_entry": existing}


def _collect_payload(product, source_root, loader_files, *, code_only=False):
    payload = {}
    for name in (product + "_mcp_contract", product + "_mcp_host", "substance_mcp_common"):
        folder = source_root / name
        if not folder.is_dir():
            raise FileNotFoundError(folder)
        for source in sorted(folder.rglob("*")):
            if source.is_file() and "__pycache__" not in source.parts and source.suffix != ".pyc":
                rel = (Path(name) / source.relative_to(folder)).as_posix()
                payload[rel] = source.read_bytes()
    if not code_only:
        for relative, content in loader_files.items():
            rel = Path(relative).as_posix()
            payload[rel] = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    return payload


def install(product, loader_files, config=None, source_root=None, *, code_only=False,
            allow_overwrite_modified=False, _inject_fail_after=None):
    """Transactional, ownership-checked install with rollback on failure (R12/R13/R14)."""
    if product not in {"sampler", "designer"}:
        raise ValueError("Use the existing Painter installer for Painter.")
    source_root = Path(source_root or Path(__file__).resolve().parent.parent).resolve()
    application = documents_folder() / "Adobe" / ("Adobe Substance 3D " + product.title())
    root = (sampler_plugin_root() if product == "sampler" else
            application / "python" / "sduserplugins" / "substance_designer_mcp_next")
    manifest = root / "mcp-next-install.json"

    # 1. Pre-install validation BEFORE mutating any destination file (R13).
    if code_only:
        if config:
            raise ValueError("Code-only refresh cannot modify Codex configuration.")
        previous = json.loads(manifest.read_text(encoding="utf-8"))
        if (previous.get("product") != product or not previous.get("root")
                or Path(previous["root"]).resolve() != root.resolve()):
            raise ValueError("Code-only refresh requires this product's existing owned installation.")
    else:
        previous = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}

    if product == "sampler" and not code_only:
        registry = _sampler_registry_path()
        if registry.exists():
            data = json.loads(registry.read_text(encoding="utf-8"))
            if not isinstance(data["AlchemistObject"]["Fields"]["plugins"]["value"], list):
                raise ValueError("Sampler's plugin registry must contain a plugin list.")

    # Pre-validate Codex config file BEFORE touching any plugin files (R13).
    parsed_config = None
    config_text = ""
    config_path = Path(config) if config else None
    if config_path is not None:
        config_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
        parsed_config = tomllib.loads(config_text)

    payload = _collect_payload(product, source_root, loader_files, code_only=code_only)

    # Preserve Sampler enabled flag from current or legacy config.json.
    legacy_settings = None
    if product == "sampler" and not (root / "config.json").exists():
        legacy_root = application / "plugins" / "MCPNext"
        legacy_manifest = legacy_root / "mcp-next-install.json"
        legacy_config = legacy_root / "config.json"
        if legacy_root.resolve() != root.resolve() and legacy_manifest.is_file() and legacy_config.is_file():
            legacy = json.loads(legacy_manifest.read_text(encoding="utf-8"))
            if (legacy.get("product") == "sampler" and Path(legacy["root"]).resolve() == legacy_root.resolve()
                    and legacy.get("files", {}).get("config.json") == _digest(legacy_config)):
                legacy_settings = json.loads(legacy_config.read_text(encoding="utf-8"))
    if product == "sampler" and "config.json" in payload:
        updated = json.loads(payload["config.json"].decode("utf-8"))
        existing_cfg = root / "config.json"
        if existing_cfg.is_file():
            current_cfg = json.loads(existing_cfg.read_text(encoding="utf-8"))
            if isinstance(current_cfg.get("enabled"), bool):
                updated["enabled"] = current_cfg["enabled"]
        elif legacy_settings is not None and isinstance(legacy_settings.get("enabled"), bool):
            updated["enabled"] = legacy_settings["enabled"]
        payload["config.json"] = json.dumps(updated, ensure_ascii=False).encode("utf-8")

    # Classify every destination path and detect user-file conflicts BEFORE writing (R12).
    classifications = {}
    conflicts = []
    if root.exists():
        for rel_key in payload:
            info = _classify_destination(root, rel_key, previous)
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
            "Refusing to overwrite unowned or user-modified files: "
            + json.dumps(conflicts, ensure_ascii=False)
        )

    total_bytes = sum(len(b) for b in payload.values())
    _check_disk_space(root, total_bytes)

    # 2. Prepare backup + write-ahead transaction journal (R13).
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = root / ".mcp-next-backups" / stamp
    backup.mkdir(parents=True)
    journal_path = backup / "install-journal.json"
    if manifest.exists():
        shutil.copy2(manifest, backup / manifest.name)

    applied_files = []  # list of {rel, target, existed_before, prior_sha256, deployed_sha256, backup_path}
    config_entry = None
    config_written = False
    registration = previous.get("registration")
    registration_written = False

    def _flush_journal(stage):
        _atomic_write_text(journal_path, json.dumps({
            "product": product,
            "stage": stage,
            "code_only": code_only,
            "applied_files": applied_files,
            "config_entry": config_entry,
            "config_written": config_written,
            "registration_written": registration_written,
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
            deployed_sha = _digest(target)
            applied_files.append({
                "rel": rel_key,
                "existed_before": cls["existed_before"],
                "prior_sha256": cls["prior_sha256"],
                "deployed_sha256": deployed_sha,
                "backup_relpath": backup_rel,
                "ownership": "installer",
            })
            if _inject_fail_after == f"file:{idx}":
                raise RuntimeError("Injected install failure after file write.")
        if _inject_fail_after == "files":
            raise RuntimeError("Injected install failure after payload files.")

        _flush_journal("updating_config")
        if config_path is not None:
            name = "substance-" + product + "-next"
            existing = parsed_config.get("mcp_servers", {}).get(name)
            intended = {
                "command": str(Path(sys.executable).resolve()).replace("\\", "/"),
                "args": ["-m", product + "_mcp.server"],
                "cwd": str(source_root.resolve()).replace("\\", "/"),
            }
            if existing is None:
                if config_path.exists():
                    shutil.copy2(config_path, backup / "codex-config.toml")
                config_path.parent.mkdir(parents=True, exist_ok=True)
                addition = "\n[mcp_servers." + name + "]\n" + "\n".join(key + " = " + json.dumps(value) for key, value in intended.items()) + "\n"
                _atomic_write_text(config_path, config_text.rstrip() + "\n" + addition)
                config_entry = {"path": str(config_path), "name": name, "added": True, "entry": intended}
                config_written = True
            else:
                old_config = previous.get("config") or {}
                config_entry = (old_config if old_config.get("added") and old_config.get("entry") == existing
                                and old_config.get("path") == str(config_path) else
                                {"path": str(config_path), "name": name, "added": False, "existing_preserved": True})
        if _inject_fail_after == "config":
            raise RuntimeError("Injected install failure after config update.")

        _flush_journal("updating_registration")
        if product == "sampler" and not code_only:
            registration = _register_sampler(root, backup, previous)
            registration_written = bool(registration and registration.get("entry"))
        if _inject_fail_after == "registration":
            raise RuntimeError("Injected install failure after registration.")

        # 3. Commit manifest LAST (R13).
        prev_records = dict(previous.get("file_records") or {})
        prev_files = dict(previous.get("files") or {})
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
            "product": product,
            "root": str(root.resolve()),
            "build_info": package_build_info(product, source_root=source_root),
            "files": new_files,
            "file_records": new_records,
            "created_in_latest_install": created_this_install,
            "registration": registration,
            "latest_backup": str(backup),
            "config": config_entry or previous.get("config"),
            "config_added_in_latest_install": config_entry if config_written else None,
        }
        _atomic_write_text(manifest, json.dumps(metadata, ensure_ascii=False, indent=2))
        _flush_journal("committed")
    except Exception:
        # Automatic transactional rollback of ONLY files/config mutated in THIS install (R13).
        _rollback_failed_install(root, backup, applied_files, config_entry if config_written else None,
                                 registration if registration_written else None)
        _flush_journal("rolled_back")
        raise

    result = {
        "product": product,
        "plugin_root": str(root),
        "backup": str(backup),
        "config": config_entry,
        "build_info": metadata["build_info"],
    }
    if code_only:
        result.update(
            mode="code_only", registration_checked=False, registration_changed=False,
            loader_files_changed=False, activation_changed=False,
            next="Reload the product bridge to use updated domain code; this does not register or enable a plugin.",
        )
    return result


def _rollback_failed_install(root: Path, backup: Path, applied_files: list, config_entry, registration):
    for rec in reversed(applied_files):
        target = _inside(root / rec["rel"], root)
        try:
            # Never touch a file externally modified after we wrote it.
            if target.is_file() and _digest(target) == rec["deployed_sha256"]:
                if rec["existed_before"] and rec["backup_relpath"]:
                    src = backup / rec["backup_relpath"]
                    if src.is_file():
                        _atomic_write_bytes(target, src.read_bytes())
                elif not rec["existed_before"]:
                    target.unlink(missing_ok=True)
        except OSError:
            pass
    if config_entry and config_entry.get("added"):
        try:
            _remove_codex_section(
                Path(config_entry["path"]),
                config_entry["name"],
                config_entry["entry"],
                backup / "codex-config-before-rollback.toml",
            )
        except Exception:
            pass
    if registration and registration.get("entry"):
        try:
            reg_path = Path(registration["path"])
            if reg_path.is_file():
                data = json.loads(reg_path.read_text(encoding="utf-8"))
                plugins = data["AlchemistObject"]["Fields"]["plugins"]["value"]
                if registration["entry"] in plugins:
                    idx = plugins.index(registration["entry"])
                    if registration.get("previous_entry") is not None:
                        plugins[idx] = registration["previous_entry"]
                    else:
                        plugins.pop(idx)
                    _atomic_write_text(reg_path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        except Exception:
            pass


def uninstall(root):
    root = Path(root).resolve()
    manifest = root / "mcp-next-install.json"
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    if Path(metadata["root"]).resolve() != root:
        raise ValueError("Install manifest belongs to another directory.")
    removed, modified, unproven_preserved = [], [], []
    file_records = metadata.get("file_records") or {}
    for relative, expected in metadata.get("files", {}).items():
        target = _inside(root / relative, root)
        if not target.is_file():
            continue
        rec = file_records.get(relative)
        # If manifest v2 exists, require explicit installer ownership.
        if metadata.get("manifest_version", 1) >= 2 and (not rec or rec.get("ownership") != "installer"):
            unproven_preserved.append(str(target))
            continue
        if _digest(target) == expected:
            target.unlink()
            removed.append(str(target))
        else:
            modified.append(str(target))
    config_result = {"removed": False}
    registration = metadata.get("registration") or {}
    if registration.get("entry"):
        path = Path(registration["path"])
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            plugins = data["AlchemistObject"]["Fields"]["plugins"]["value"]
            if registration["entry"] in plugins:
                shutil.copy2(path, Path(metadata["latest_backup"]) / "sampler-plugin-registry-before-uninstall.json")
                plugins.remove(registration["entry"])
                _atomic_write_text(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    config = metadata.get("config") or {}
    if config.get("added"):
        config_result = _remove_codex_section(
            Path(config["path"]),
            config["name"],
            config["entry"],
            Path(metadata["latest_backup"]) / "codex-config-before-uninstall.toml",
        )
    return {
        "removed": removed,
        "modified_preserved": modified,
        "unproven_preserved": unproven_preserved,
        "config": config_result,
        "backup": metadata["latest_backup"],
    }


def restore(root, backup):
    """Restore backed-up files, remove unmodified newly-created files, and diff-revert config (R13)."""
    root, backup = Path(root).resolve(), Path(backup).resolve()
    if not backup.is_relative_to(root / ".mcp-next-backups") or not backup.is_dir():
        raise ValueError("Choose a backup inside this product's own backup directory.")
    manifest = root / "mcp-next-install.json"
    current = json.loads(manifest.read_text(encoding="utf-8"))
    if Path(current["root"]).resolve() != root:
        raise ValueError("Install manifest belongs to another directory.")
    saved_manifest = backup / manifest.name
    saved = json.loads(saved_manifest.read_text(encoding="utf-8")) if saved_manifest.is_file() else None
    if saved is not None and (Path(saved["root"]).resolve() != root or saved["product"] != current["product"]):
        raise ValueError("Backup belongs to another product installation.")
    journal_file = backup / "install-journal.json"
    journal = json.loads(journal_file.read_text(encoding="utf-8")) if journal_file.is_file() else None

    registry_update = None
    previous_registration = (saved or {}).get("registration") or {}
    registration = current.get("registration") or {}
    if current["product"] == "sampler" and previous_registration.get("entry"):
        if not registration.get("entry") or registration.get("path") != previous_registration.get("path"):
            raise ValueError("Sampler registration ownership changed; restore has not modified files.")
        registry = Path(registration["path"])
        data = json.loads(registry.read_text(encoding="utf-8"))
        entries = data["AlchemistObject"]["Fields"]["plugins"]["value"]
        if entries.count(registration["entry"]) != 1:
            raise ValueError("Sampler registration was changed externally; restore has not modified files.")
        entries[entries.index(registration["entry"])] = previous_registration["entry"]
        registry_update = registry, data

    # Pre-check external Codex config diff revert: only remove if added by THIS backup's install and unmodified!
    config_to_revert = None
    if journal and journal.get("config_written") and journal.get("config_entry"):
        cfg = journal["config_entry"]
        cfg_path = Path(cfg["path"])
        if cfg_path.is_file():
            actual = tomllib.loads(cfg_path.read_text(encoding="utf-8")).get("mcp_servers", {}).get(cfg["name"])
            if actual is not None and actual != cfg["entry"]:
                raise ValueError("Codex config entry was modified externally; aborting restore to preserve user edits.")
            if actual == cfg["entry"]:
                config_to_revert = cfg

    # Registry/config/journal snapshots are external backups, not plugin payload files.
    payload = [
        (source, _inside(root / source.relative_to(backup), root))
        for source in backup.rglob("*")
        if source.is_file()
        and source.name != "install-journal.json"
        and not source.name.startswith("sampler-plugin-registry-before-")
        and not source.name.startswith("sampler-user-settings-before-")
        and not (source.name.startswith("codex-config") and source.suffix == ".toml")
    ]
    recovery = root / ".mcp-next-backups" / datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    recovery.mkdir(parents=True)
    restored = []
    removed_new = []
    preserved_modified_new = []

    for source, target in payload:
        if target.exists():
            original = recovery / target.relative_to(root)
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, original)
        _atomic_write_bytes(target, source.read_bytes())
        restored.append(str(target))

    # Remove files newly created by the undone install ONLY if still unmodified (R13).
    created_candidates = []
    if journal:
        for rec in journal.get("applied_files") or []:
            if not rec.get("existed_before"):
                created_candidates.append((rec["rel"], rec["deployed_sha256"]))
    elif current.get("created_in_latest_install"):
        for rel in current["created_in_latest_install"]:
            created_candidates.append((rel, (current.get("files") or {}).get(rel)))
    for rel, deployed_sha in created_candidates:
        target = _inside(root / rel, root)
        if target.is_file():
            if deployed_sha and _digest(target) == deployed_sha:
                target.unlink()
                removed_new.append(str(target))
            else:
                preserved_modified_new.append(str(target))

    if registry_update is not None:
        registry, data = registry_update
        shutil.copy2(registry, recovery / "sampler-plugin-registry-before-restore.json")
        _atomic_write_text(registry, json.dumps(data, ensure_ascii=False, separators=(",", ":")))

    config_reverted = {"removed": False}
    if config_to_revert is not None:
        config_reverted = _remove_codex_section(
            Path(config_to_revert["path"]),
            config_to_revert["name"],
            config_to_revert["entry"],
            recovery / "codex-config-before-restore.toml",
        )
    return {
        "restored": restored,
        "removed_new_files": removed_new,
        "preserved_modified_new_files": preserved_modified_new,
        "backup": str(recovery),
        "sampler_registration_restored": registry_update is not None,
        "config_reverted": config_reverted,
        "config_backup": str(backup / "codex-config.toml") if (backup / "codex-config.toml").is_file() else None,
    }


def set_enabled(product, enabled):
    if product != "sampler":
        raise ValueError("Designer activation is managed by its native plugin manager.")
    root = sampler_plugin_root()
    manifest = root / "mcp-next-install.json"
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    if Path(metadata["root"]).resolve() != root.resolve():
        raise ValueError("Install manifest belongs to another directory.")
    registration = metadata.get("registration") or {}
    if not registration.get("entry"):
        raise ValueError("The native plugin registration is not owned by this installation.")
    registry = Path(registration["path"])
    data = json.loads(registry.read_text(encoding="utf-8"))
    entries = data["AlchemistObject"]["Fields"]["plugins"]["value"]
    if registration["entry"] not in entries:
        raise ValueError("The native registration was changed externally; it has been preserved.")
    settings = root / "config.json"
    values = json.loads(settings.read_text(encoding="utf-8"))
    backup = root / ".mcp-next-backups" / datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup.mkdir(parents=True)
    shutil.copy2(settings, backup / "config.json")
    shutil.copy2(manifest, backup / manifest.name)
    shutil.copy2(registry, backup / "sampler-plugin-registry-before-enable.json")
    entry = entries[entries.index(registration["entry"])]
    entry["Fields"]["enabled"]["value"] = enabled
    values["enabled"] = enabled
    _atomic_write_text(settings, json.dumps(values, ensure_ascii=False))
    _atomic_write_text(registry, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    metadata["registration"]["entry"] = entry
    new_digest = _digest(settings)
    metadata["files"]["config.json"] = new_digest
    if "file_records" in metadata and "config.json" in metadata["file_records"]:
        metadata["file_records"]["config.json"]["deployed_sha256"] = new_digest
    _atomic_write_text(manifest, json.dumps(metadata, ensure_ascii=False, indent=2))
    return {"product": product, "enabled": enabled, "effective": "next_native_plugin_load", "backup": str(backup), "application_restarted": False}


def repair_sampler_plugin_path():
    root = documents_folder() / "Adobe" / "Adobe Substance 3D Sampler" / "plugins" / "MCPNext"
    manifest = root / "mcp-next-install.json"
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    if metadata.get("product") != "sampler" or Path(metadata["root"]).resolve() != root.resolve():
        raise ValueError("Install manifest belongs to another product directory.")
    if not all((root / name).is_file() for name in ("MCPNext.py", "MCPNext.qml", "MCPNext.svg")):
        raise FileNotFoundError("Install the complete Sampler plugin before repairing its native search path.")
    settings = Path(os.environ.get("APPDATA", str(Path.home() / ".config"))) / "Adobe" / "Adobe Substance 3D Sampler" / "userSettings.json"
    data = json.loads(settings.read_text(encoding="utf-8"))
    field = data["AlchemistObject"]["Fields"]["pluginsPath"]
    previous = field["value"]
    if not isinstance(previous, str) or not previous or not Path(previous).is_absolute():
        raise ValueError("Native pluginsPath is not an existing absolute-path setting.")
    if Path(previous).is_dir():
        return {"product": "sampler", "changed": False, "existing_path_preserved": previous}
    if Path(previous).exists():
        raise ValueError("Native pluginsPath exists but is not a directory; it has been preserved.")
    backup = root / ".mcp-next-backups" / datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup.mkdir(parents=True)
    shutil.copy2(settings, backup / "sampler-user-settings-before-path-repair.json")
    shutil.copy2(manifest, backup / manifest.name)
    intended = root.parent.as_posix()
    field["value"] = intended
    _atomic_write_text(settings, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    metadata["plugin_path_repair"] = {"path": str(settings), "previous": previous, "value": intended, "backup": str(backup)}
    _atomic_write_text(manifest, json.dumps(metadata, ensure_ascii=False, indent=2))
    return {"product": "sampler", "changed": True, "previous": previous, "plugins_path": intended,
            "backup": str(backup), "effective": "next_native_plugin_scan", "application_restarted": False}


def installer_main(product, loader_files):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--codex-config")
    parser.add_argument("--uninstall", metavar="PLUGIN_ROOT")
    parser.add_argument("--restore-backup", nargs=2, metavar=("PLUGIN_ROOT", "BACKUP"))
    parser.add_argument("--set-enabled", choices=("true", "false"))
    parser.add_argument("--repair-plugin-path", action="store_true")
    parser.add_argument("--code-only", action="store_true", help="Refresh an existing owned installation's modules without registry, loader, activation or Codex configuration changes.")
    args = parser.parse_args()
    if args.code_only and any((args.codex_config, args.uninstall, args.restore_backup,
                              args.set_enabled is not None, args.repair_plugin_path)):
        parser.error("--code-only cannot be combined with other installation actions or configuration changes.")
    if args.repair_plugin_path and product != "sampler":
        parser.error("--repair-plugin-path applies only to Sampler.")
    result = (repair_sampler_plugin_path() if args.repair_plugin_path else
              set_enabled(product, args.set_enabled == "true") if args.set_enabled is not None else
              uninstall(args.uninstall) if args.uninstall else restore(*args.restore_backup) if args.restore_backup else
              install(product, loader_files, args.codex_config, code_only=args.code_only))
    print(json.dumps(result, ensure_ascii=False, indent=2))
