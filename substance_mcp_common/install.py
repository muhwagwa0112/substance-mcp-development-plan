"""Backed-up, product-scoped host installation and hash-aware restoration."""
import argparse
import ctypes
import datetime
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sys
import tomllib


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


def _inside(path, root):
    path = path.resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("Install/restore path escapes its product plugin root.")
    return path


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
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return {"path": str(path), "entry": entry}


def install(product, loader_files, config=None, source_root=None, *, code_only=False):
    if product not in {"sampler", "designer"}:
        raise ValueError("Use the existing Painter installer for Painter.")
    source_root = Path(source_root or Path(__file__).resolve().parent.parent)
    application = documents_folder() / "Adobe" / ("Adobe Substance 3D " + product.title())
    root = (sampler_plugin_root() if product == "sampler" else
            application / "python" / "sduserplugins" / "substance_designer_mcp_next")
    if code_only:
        if config:
            raise ValueError("Code-only refresh cannot modify Codex configuration.")
        installed = root / "mcp-next-install.json"
        previous_code = json.loads(installed.read_text(encoding="utf-8"))
        if (previous_code.get("product") != product or not previous_code.get("root")
                or Path(previous_code["root"]).resolve() != root.resolve()):
            raise ValueError("Code-only refresh requires this product's existing owned installation.")
    # Discover an unreadable/invalid registry before replacing any host files.
    # Registration reads again at commit time to preserve concurrent changes;
    # this is not an attempt to unlock or override the application's file.
    if product == "sampler" and not code_only:
        registry = _sampler_registry_path()
        if registry.exists():
            data = json.loads(registry.read_text(encoding="utf-8"))
            if not isinstance(data["AlchemistObject"]["Fields"]["plugins"]["value"], list):
                raise ValueError("Sampler's plugin registry must contain a plugin list.")
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = root / ".mcp-next-backups" / stamp
    backup.mkdir(parents=True)
    manifest = root / "mcp-next-install.json"
    previous = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    if manifest.exists():
        shutil.copy2(manifest, backup / manifest.name)
    owned = {}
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

    def write(relative, payload):
        target = _inside(root / relative, root)
        if product == "sampler" and str(relative) == "config.json" and target.is_file():
            current = json.loads(target.read_text(encoding="utf-8"))
            updated = json.loads(payload.decode("utf-8"))
            if isinstance(current.get("enabled"), bool):
                updated["enabled"] = current["enabled"]
            payload = json.dumps(updated, ensure_ascii=False).encode("utf-8")
        elif product == "sampler" and str(relative) == "config.json" and legacy_settings is not None:
            updated = json.loads(payload.decode("utf-8"))
            if isinstance(legacy_settings.get("enabled"), bool):
                updated["enabled"] = legacy_settings["enabled"]
            payload = json.dumps(updated, ensure_ascii=False).encode("utf-8")
        if target.exists():
            old = backup / target.relative_to(root)
            old.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, old)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        owned[str(target.relative_to(root))] = _digest(target)

    for name in (product + "_mcp_contract", product + "_mcp_host", "substance_mcp_common"):
        folder = source_root / name
        if not folder.is_dir():
            raise FileNotFoundError(folder)
        for source in folder.rglob("*"):
            if source.is_file() and "__pycache__" not in source.parts and source.suffix != ".pyc":
                write(Path(name) / source.relative_to(folder), source.read_bytes())
    for relative, payload in (() if code_only else loader_files.items()):
        write(Path(relative), payload.encode("utf-8") if isinstance(payload, str) else payload)
    config_entry = None
    if config:
        config = Path(config)
        text = config.read_text(encoding="utf-8") if config.exists() else ""
        parsed = tomllib.loads(text)
        name = "substance-" + product + "-next"
        existing = parsed.get("mcp_servers", {}).get(name)
        intended = {"command": str(Path(sys.executable).resolve()).replace("\\", "/"),
                    "args": ["-m", product + "_mcp.server"], "cwd": str(source_root.resolve()).replace("\\", "/")}
        if existing is None:
            if config.exists():
                shutil.copy2(config, backup / "codex-config.toml")
            config.parent.mkdir(parents=True, exist_ok=True)
            addition = "\n[mcp_servers." + name + "]\n" + "\n".join(key + " = " + json.dumps(value) for key, value in intended.items()) + "\n"
            config.write_text(text.rstrip() + "\n" + addition, encoding="utf-8")
            config_entry = {"path": str(config), "name": name, "added": True, "entry": intended}
        else:
            old_config = previous.get("config") or {}
            config_entry = (old_config if old_config.get("added") and old_config.get("entry") == existing
                            and old_config.get("path") == str(config) else
                            {"path": str(config), "name": name, "added": False, "existing_preserved": True})
    registration = (_register_sampler(root, backup, previous)
                    if product == "sampler" and not code_only else previous.get("registration"))
    metadata = {"product": product, "root": str(root), "files": {**previous.get("files", {}), **owned},
                "registration": registration,
                "latest_backup": str(backup), "config": config_entry or previous.get("config")}
    manifest.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    result = {"product": product, "plugin_root": str(root), "backup": str(backup), "config": config_entry}
    if code_only:
        result.update(mode="code_only", registration_checked=False, registration_changed=False,
                      loader_files_changed=False, activation_changed=False,
                      next="Reload the product bridge to use updated domain code; this does not register or enable a plugin.")
    return result


def uninstall(root):
    root = Path(root).resolve()
    manifest = root / "mcp-next-install.json"
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    if Path(metadata["root"]).resolve() != root:
        raise ValueError("Install manifest belongs to another directory.")
    removed, modified = [], []
    for relative, expected in metadata["files"].items():
        target = _inside(root / relative, root)
        if target.is_file():
            if _digest(target) == expected:
                target.unlink()
                removed.append(str(target))
            else:
                modified.append(str(target))
    config_result = {"removed": False}
    registration = metadata.get("registration") or {}
    if registration.get("entry"):
        path = Path(registration["path"])
        data = json.loads(path.read_text(encoding="utf-8"))
        plugins = data["AlchemistObject"]["Fields"]["plugins"]["value"]
        if registration["entry"] in plugins:
            shutil.copy2(path, Path(metadata["latest_backup"]) / "sampler-plugin-registry-before-uninstall.json")
            plugins.remove(registration["entry"])
            path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    config = metadata.get("config") or {}
    if config.get("added"):
        path = Path(config["path"])
        text = path.read_text(encoding="utf-8")
        actual = tomllib.loads(text).get("mcp_servers", {}).get(config["name"])
        if actual == config.get("entry"):
            pattern = re.compile(r"(?m)^\[mcp_servers\." + re.escape(config["name"]) + r"\][^\r\n]*\r?\n(?:(?!^\[).*(?:\n|$))*")
            changed, count = pattern.subn("", text)
            if count == 1:
                backup = Path(metadata["latest_backup"]) / "codex-config-before-uninstall.toml"
                shutil.copy2(path, backup)
                path.write_text(changed, encoding="utf-8")
                config_result = {"removed": True, "name": config["name"], "backup": str(backup)}
        if not config_result["removed"]:
            config_result["modified_entry_preserved"] = True
    return {"removed": removed, "modified_preserved": modified,
            "config": config_result, "backup": metadata["latest_backup"]}


def restore(root, backup):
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
    # Registry/config snapshots are external backups, not plugin payload files.
    payload = [(source, _inside(root / source.relative_to(backup), root))
               for source in backup.rglob("*") if source.is_file()
               and not source.name.startswith("sampler-plugin-registry-before-")
               and not source.name.startswith("sampler-user-settings-before-")
               and not (source.name.startswith("codex-config") and source.suffix == ".toml")]
    recovery = root / ".mcp-next-backups" / datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    recovery.mkdir(parents=True)
    restored = []
    for source, target in payload:
        if target.exists():
            original = recovery / target.relative_to(root)
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, original)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        restored.append(str(target))
    if registry_update is not None:
        registry, data = registry_update
        shutil.copy2(registry, recovery / "sampler-plugin-registry-before-restore.json")
        registry.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return {"restored": restored, "backup": str(recovery),
            "sampler_registration_restored": registry_update is not None,
            "config_backup": str(backup / "codex-config.toml") if (backup / "codex-config.toml").is_file() else None}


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
    settings.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
    registry.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    metadata["registration"]["entry"] = entry
    metadata["files"]["config.json"] = _digest(settings)
    manifest.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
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
    settings.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    metadata["plugin_path_repair"] = {"path": str(settings), "previous": previous, "value": intended, "backup": str(backup)}
    manifest.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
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
