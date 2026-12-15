"""Native export-dialog adapters; only observed Qt controls and actual files."""
from collections import deque
from pathlib import Path
import os
import re
import time
import zipfile
from substance_mcp_common.errors import PreconditionError


FORMATS = {"usda": (7, "USDA"), "usd": (8, "USD"), "usdz": (9, "USDZ")}
SUPPORTED_UI_EXPORT_OS = frozenset({"nt"})


def check_ui_export_os_profile(os_name=None):
    """Preflight OS profile check BEFORE clicking any UI export control (S06)."""
    actual = os.name if os_name is None else os_name
    if actual not in SUPPORTED_UI_EXPORT_OS:
        raise PreconditionError(
            "unsupported_ui_profile",
            "UI USD export completion verification requires a supported OS writer-lock profile (Windows). "
            "No UI control was clicked.",
            {"os": actual, "supported_os": sorted(SUPPORTED_UI_EXPORT_OS), "ui_clicked": False},
        )
    return {"os": actual, "supported": True, "writer_lock_probe": "win32_CreateFileW_FILE_SHARE_READ"}


def bases(obj):
    result, meta = [], obj.metaObject()
    for _ in range(20):
        if meta is None:
            break
        result.append(meta.className())
        meta = meta.superClass()
    return result


def ancestor(obj, name):
    from PySide6.QtQuick import QQuickItem
    from shiboken6 import getCppPointer, isValid
    queue, seen = deque([obj]), set()
    while queue and len(seen) < 128:
        item = queue.popleft()
        if item is None or not isValid(item):
            continue
        identity = getCppPointer(item)[0]
        if identity in seen:
            continue
        seen.add(identity)
        if any(value.split("_QMLTYPE_")[0] == name for value in bases(item)):
            return item
        if isinstance(item, QQuickItem):
            queue.append(item.parentItem())
        queue.append(item.parent())
    return None


def items(root):
    from PySide6.QtCore import QObject
    from PySide6.QtQuick import QQuickItem
    from shiboken6 import getCppPointer, isValid
    queue, seen, result = deque([root]), set(), []
    while queue and len(seen) < 2000:
        item = queue.popleft()
        if item is None or not isValid(item):
            continue
        identity = getCppPointer(item)[0]
        if identity in seen:
            continue
        seen.add(identity)
        ancestry = bases(item)
        if isinstance(item, QQuickItem):
            result.append(item)
            queue.extend(item.childItems())
        elif "QQuickPopup" in ancestry:
            queue.append(item.property("contentItem"))
        else:
            continue
        queue.extend(child for child in item.children() if isinstance(child, QObject) and isValid(child)
                     and (isinstance(child, QQuickItem) or "QQuickPopup" in bases(child)))
    if queue:
        raise PreconditionError("export_ui_budget", "The export-dialog observation exceeded its fixed bound.")
    return result


def export_items(root):
    """Read the export subtree with downward context, including inactive pages.

    Keep wrappers for the complete read. Rewalking QObject parents can replace
    PySide wrappers; inactive book pages still contain the live export settings.
    """
    from PySide6.QtCore import QObject
    from PySide6.QtQuick import QQuickItem
    from shiboken6 import getCppPointer, isValid
    queue, seen, result, retained = deque([(root, frozenset())]), set(), [], []
    while queue and len(seen) < 8192:
        item, context = queue.popleft()
        if item is None or not isinstance(item, QObject) or not isValid(item):
            continue
        identity = getCppPointer(item)[0]
        if identity in seen:
            continue
        seen.add(identity)
        retained.append(item)
        ancestry = bases(item)
        context = context | frozenset(value.split("_QMLTYPE_")[0] for value in ancestry)
        if isinstance(item, QQuickItem):
            result.append((item, ancestry, context))
            children = list(item.childItems())
        elif "QQuickPopup" in ancestry:
            # Other dialogs (such as overwrite confirmation) are not settings.
            if item is not root:
                continue
            children = [item.property("contentItem")]
        else:
            continue
        children.extend(item.children())
        queue.extend((child, context) for child in children)
    if queue:
        raise PreconditionError("export_ui_budget", "The export settings subtree exceeded its fixed bound.")
    return result, retained


def closed_for_writing(path):
    if os.name != "nt":
        return False  # No equivalent cross-process writer proof is implemented.
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
                       ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
    create.restype = ctypes.c_void_p
    # FILE_SHARE_READ allows other readers, refusing a currently open writer.
    handle = create(str(path), 0x80000000, 1, None, 3, 0x80, None)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        return False
    close = kernel.CloseHandle
    close.argtypes = [ctypes.c_void_p]
    close.restype = ctypes.c_int
    return bool(close(handle))


_PRIM_DEF_RE = re.compile(r'^\s*(?:def|over)\s+(?:([A-Za-z_][A-Za-z0-9_]*)\s+)?"([^"]+)"')
_ASSET_URI_RE = re.compile(r'@([^@\r\n]+)@')
_COLORSPACE_RE = re.compile(r'colorSpace\s*=\s*"([^"]+)"')
_SHADER_ID_RE = re.compile(r'info:id\s*=\s*"([^"]+)"')
_MAT_BINDING_RE = re.compile(r'rel\s+material:binding(?::[A-Za-z0-9_]+)?\s*=\s*(\[[^\]]+\]|<[^>]+>)')
_PRIM_PATH_RE = re.compile(r'<([^>]+)>')


def _is_non_relocatable_uri(uri):
    normalized = uri.replace("\\", "/")
    return (
        normalized.startswith("/")
        or normalized.startswith("file:")
        or (len(normalized) >= 2 and normalized[1] == ":")
    )


def _inspect_usda_text(text, *, base_dir=None, archive_members=None):
    """Parse USDA text for prims, UsdShade materials, bindings, texture URIs, and colorspaces (SAM-A05)."""
    material_prims = set()
    defined_prims = set()
    stack = []  # list of (brace_depth, prim_name)
    brace_depth = 0
    pending_prim = None

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0]
        match = _PRIM_DEF_RE.match(line)
        if match:
            prim_type, prim_name = match.group(1), match.group(2)
            pending_prim = (prim_type, prim_name)
        opens = line.count("{")
        closes = line.count("}")
        for _ in range(opens):
            brace_depth += 1
            if pending_prim is not None:
                prim_type, prim_name = pending_prim
                pending_prim = None
                parent_path = "/" + "/".join(name for _, name in stack) if stack else ""
                full_path = f"{parent_path}/{prim_name}"
                stack.append((brace_depth, prim_name))
                defined_prims.add(full_path)
                if prim_type == "Material":
                    material_prims.add(full_path)
        for _ in range(closes):
            while stack and stack[-1][0] >= brace_depth:
                stack.pop()
            brace_depth = max(0, brace_depth - 1)

    shader_ids = list(dict.fromkeys(_SHADER_ID_RE.findall(text)))
    colorspaces_declared = list(dict.fromkeys(_COLORSPACE_RE.findall(text)))
    texture_uris = list(dict.fromkeys(_ASSET_URI_RE.findall(text)))
    non_relocatable_uris = [u for u in texture_uris if _is_non_relocatable_uri(u)]

    material_bindings = []
    broken_material_bindings = []
    for raw_target in _MAT_BINDING_RE.findall(text):
        for target_path in _PRIM_PATH_RE.findall(raw_target):
            target_norm = target_path.strip()
            exists_mat = target_norm in material_prims
            material_bindings.append({"target": target_norm, "resolved_material": exists_mat})
            if not exists_mat:
                broken_material_bindings.append(target_norm)

    missing_dependencies = []
    existing_dependencies = []
    if archive_members is not None:
        normalized_members = {m.replace("\\", "/").lstrip("./") for m in archive_members}
        for uri in texture_uris:
            norm_uri = uri.replace("\\", "/").lstrip("./")
            if norm_uri in normalized_members:
                existing_dependencies.append(uri)
            else:
                missing_dependencies.append(uri)
    elif base_dir is not None:
        base = Path(base_dir)
        for uri in texture_uris:
            candidate = Path(uri) if Path(uri).is_absolute() else (base / uri)
            if candidate.is_file() and candidate.stat().st_size > 0:
                existing_dependencies.append(uri)
            else:
                missing_dependencies.append(uri)

    has_usd_shade = bool(
        material_prims
        or any(
            token in sid
            for sid in shader_ids
            for token in ("UsdPreviewSurface", "UsdUVTexture", "MaterialX", "ND_")
        )
    )
    errors = []
    if missing_dependencies:
        errors.append("missing_dependencies:" + ",".join(missing_dependencies))
    if broken_material_bindings:
        errors.append("broken_material_bindings:" + ",".join(broken_material_bindings))
    if not material_prims:
        errors.append("missing_usd_shade_material")
    if not material_bindings:
        errors.append("missing_material_binding")

    dependencies_verified = len(missing_dependencies) == 0
    material_bindings_valid = bool(material_prims) and len(broken_material_bindings) == 0
    material_semantics_verified = bool(
        has_usd_shade and dependencies_verified and material_bindings_valid and bool(material_bindings)
    )
    return {
        "semantic_inspection_mode": "usda_text_parser",
        "usd_shade_materials": sorted(material_prims),
        "shader_ids": shader_ids,
        "material_bindings": material_bindings,
        "broken_material_bindings": broken_material_bindings,
        "texture_uris": texture_uris,
        "existing_dependencies": existing_dependencies,
        "missing_dependencies": missing_dependencies,
        "non_relocatable_uris": non_relocatable_uris,
        "colorspaces_declared": colorspaces_declared,
        "dependencies_verified": dependencies_verified,
        "material_bindings_valid": material_bindings_valid,
        "material_semantics_verified": material_semantics_verified,
        "errors": errors,
    }


def inspect_usd_artifact(path, kind=None):
    """Inspect exported USD/USDA/USDZ artifact signature, dependencies, URIs, colorspace, and UsdShade bindings (SAM-A05)."""
    p = Path(path)
    inferred_kind = (kind or p.suffix.lstrip(".")).lower()
    base = {
        "path": str(p),
        "kind": inferred_kind,
        "valid": False,
        "signature": None,
        "signature_verified": False,
        "dependencies_verified": False,
        "missing_dependencies": [],
        "existing_dependencies": [],
        "texture_uris": [],
        "non_relocatable_uris": [],
        "colorspaces_declared": [],
        "usd_shade_materials": [],
        "shader_ids": [],
        "material_bindings": [],
        "broken_material_bindings": [],
        "material_bindings_valid": False,
        "material_semantics_verified": False,
        "semantic_inspection_mode": "none",
        "errors": [],
    }
    if not p.is_file():
        base["errors"].append("file_missing")
        return base
    size = p.stat().st_size
    if size <= 0:
        base["errors"].append("empty_file")
        return base
    try:
        with p.open("rb") as stream:
            header = stream.read(32)
    except OSError as exc:
        base["errors"].append("read_error:" + str(exc))
        return base

    if inferred_kind == "usda":
        if not header.startswith(b"#usda 1.0"):
            base["errors"].append("invalid_usda_signature")
            return base
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            base["errors"].append("invalid_utf8:" + str(exc))
            return base
        parsed = _inspect_usda_text(text, base_dir=p.parent)
        base.update(parsed)
        base["signature"] = "usda"
        base["signature_verified"] = True
        base["valid"] = bool(
            base["signature_verified"]
            and not base["missing_dependencies"]
            and not base["broken_material_bindings"]
            and bool(base["usd_shade_materials"])
        )
        return base

    if inferred_kind == "usd":
        if header.startswith(b"#usda 1.0"):
            try:
                text = p.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                base["errors"].append("invalid_utf8:" + str(exc))
                return base
            parsed = _inspect_usda_text(text, base_dir=p.parent)
            base.update(parsed)
            base["signature"] = "usda"
            base["signature_verified"] = True
            base["valid"] = bool(
                base["signature_verified"]
                and not base["missing_dependencies"]
                and not base["broken_material_bindings"]
                and bool(base["usd_shade_materials"])
            )
            return base
        if header.startswith(b"PXR-USDC"):
            base.update({
                "signature": "usdc",
                "signature_verified": True,
                "valid": True,
                "semantic_inspection_mode": "binary_header_only",
                "dependencies_verified": False,
                "material_semantics_verified": False,
            })
            return base
        base["errors"].append("invalid_usd_signature")
        return base

    if inferred_kind == "usdz":
        if not zipfile.is_zipfile(p):
            base["errors"].append("invalid_usdz_zip")
            return base
        try:
            with zipfile.ZipFile(p) as archive:
                members = archive.infolist()
                if not members or len(members) > 4096:
                    base["errors"].append("invalid_usdz_member_count")
                    return base
                if any(info.compress_type != zipfile.ZIP_STORED for info in members):
                    base["errors"].append("usdz_requires_uncompressed_zip_stored")
                    return base
                root = members[0]
                if Path(root.filename).suffix.casefold() not in (".usd", ".usda", ".usdc"):
                    base["errors"].append("usdz_root_not_usd_layer")
                    return base
                with archive.open(root) as stream:
                    layer_bytes = stream.read()
                if not (layer_bytes.startswith(b"PXR-USDC") or layer_bytes.startswith(b"#usda 1.0")):
                    base["errors"].append("invalid_usdz_root_header")
                    return base
                member_names = [info.filename for info in members]
                base["members"] = len(members)
                base["member_names"] = member_names
                if layer_bytes.startswith(b"#usda 1.0"):
                    text = layer_bytes.decode("utf-8")
                    parsed = _inspect_usda_text(text, archive_members=member_names)
                    base.update(parsed)
                    base["signature"] = "usdz_zip_with_root_usda"
                    base["signature_verified"] = True
                    base["valid"] = bool(
                        base["signature_verified"]
                        and not base["missing_dependencies"]
                        and not base["broken_material_bindings"]
                        and bool(base["usd_shade_materials"])
                    )
                    return base
                base.update({
                    "signature": "usdz_zip_with_root_usdc",
                    "signature_verified": True,
                    "valid": True,
                    "semantic_inspection_mode": "zip_and_binary_header_only",
                    "dependencies_verified": False,
                    "material_semantics_verified": False,
                })
                return base
        except (OSError, zipfile.BadZipFile, RuntimeError, UnicodeDecodeError) as exc:
            base["errors"].append("usdz_read_error:" + str(exc))
            return base

    base["errors"].append("unsupported_usd_kind")
    return base


def usd_file(path, kind):
    """Check the actual container signature and available semantic checks."""
    info = inspect_usd_artifact(path, kind)
    if not info["signature_verified"]:
        return None
    result = {
        "signature": info["signature"],
        "material_semantics_verified": info["material_semantics_verified"],
        "dependencies_verified": info["dependencies_verified"],
        "missing_dependencies": info["missing_dependencies"],
        "broken_material_bindings": info["broken_material_bindings"],
        "usd_shade_materials": info["usd_shade_materials"],
        "texture_uris": info["texture_uris"],
        "colorspaces_declared": info["colorspaces_declared"],
        "semantic_inspection_mode": info["semantic_inspection_mode"],
        "valid": info["valid"],
        "errors": info["errors"],
    }
    if "members" in info:
        result["members"] = info["members"]
    return result


class ExportUIService:
    def __init__(self, adapter):
        self.a = adapter
        self.verified = set()

    @staticmethod
    def context(control, name):
        """Use host-issued downward bindings, never recreate a native wrapper."""
        from shiboken6 import isValid
        for kind, item in control.observed_ancestors:
            if kind == name:
                if not isValid(item):
                    raise PreconditionError("observed_ancestors_expired", "Observe the export dialog again before input.")
                return item
        return None

    @staticmethod
    def configuration(popup):
        from .qt_controls import QtControls
        names, paths, subfolders, formats = [], [], [], []
        observed, retained = export_items(popup)
        for item, ancestry, context in observed:
            general = "ExportGeneralParameters" in context
            if "QQuickTextInput" in ancestry and general:
                if QtControls.echo_mode(item) != 0:
                    continue
                if "AlgBrowseField" in context:
                    paths.append(item.property("text"))
                else:
                    names.append(item.property("text"))
            if "QQuickCheckBox" in ancestry and general:
                subfolders.append(item.property("checked") is True)
            if ("QQuickComboBox" in ancestry and "ExportMaterialParameters" in context
                    and item.property("count") == 10):
                formats.append((item.property("currentIndex"), item.property("currentText")))
        return {"name_fields": names, "path_fields": paths, "format_fields": formats, "subfolder_fields": subfolders}

    @staticmethod
    def destination_name(name):
        if (not name or name != name.strip() or name.endswith(".") or Path(name).name != name
                or any(c in name for c in '<>:"/\\|?*') or any(ord(c) < 32 for c in name)
                or name.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *["COM" + str(i) for i in range(1, 10)], *["LPT" + str(i) for i in range(1, 10)]}):
            raise PreconditionError("usd_destination", "Supply a plain valid Windows export name without an extension.")
        return name

    def settings(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        self.a.ui.controls.validate(control)
        popup = self.context(control, "ExportPopup")
        if popup is None or popup.property("visible") is not True:
            raise PreconditionError("export_popup_unconfirmed", "Observe a control inside the open native ExportPopup.")
        self.a.ui.named.selected(ctx, asset)
        return {"settings": self.configuration(popup), "export_started": False,
                "read_scope": "standard_Qt_fields_including_inactive_export_pages"}

    def destination(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        field, value = args["field"], args["value"]
        popup = self.context(control, "ExportPopup")
        general = self.context(control, "ExportGeneralParameters")
        browse = self.context(control, "AlgBrowseField")
        if (control.role != "input" or popup is None or general is None
                or field not in {"name", "directory"} or (browse is not None) != (field == "directory")):
            raise PreconditionError("export_destination_control_unconfirmed", "Observe the actual name or directory text editor in the native ExportGeneralParameters page.")
        if field == "name":
            self.destination_name(value)
        elif not Path(value).is_absolute() or not Path(value).is_dir():
            raise PreconditionError("usd_destination", "The export directory must already exist and be absolute.")
        before = self.configuration(popup)
        values = before["name_fields" if field == "name" else "path_fields"]
        if len(values) != 1 or values[0] != control.state["text"]:
            raise PreconditionError("export_destination_ambiguous", "The observed native export field must be unique.")

        def preflight():
            self.a.ui.named.selected(ctx, asset)
            if self.configuration(popup) != before:
                raise PreconditionError("export_settings_changed", "The native export fields changed before input delivery.")

        def verify():
            self.a.ui.named.selected(ctx, asset)
            observed = self.configuration(popup)
            key = "name_fields" if field == "name" else "path_fields"
            values = observed[key]
            valid = len(values) == 1 and isinstance(values[0], str)
            matches = valid and (values[0] == value if field == "name" else Path(values[0]).resolve() == Path(value).resolve())
            unchanged = all(observed[key] == previous for key, previous in before.items() if key != ("name_fields" if field == "name" else "path_fields"))
            verified = bool(matches and unchanged)
            if verified:
                self.verified.add("destination")
            return {"verified": verified, "field": field, "value": values[0] if valid else None,
                    "export_settings": observed, "export_started": False}

        return self.a.ui.controls.perform(ctx, {**args, "text": value, "commit": True}, control, value,
            verify=verify, preflight=preflight, job_kind="sampler_ui_export_destination", commit_key="tab")

    def subfolder(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        popup = self.context(control, "ExportPopup")
        if (control.role != "button" or "QQuickCheckBox" not in bases(control.native) or popup is None
                or self.context(control, "ExportGeneralParameters") is None):
            raise PreconditionError("export_subfolder_control_unconfirmed", "Observe the actual subfolder checkbox in ExportGeneralParameters.")
        before = self.configuration(popup)
        if len(before["subfolder_fields"]) != 1:
            raise PreconditionError("export_subfolder_ambiguous", "The native export page must contain one subfolder checkbox.")

        def preflight():
            self.a.ui.named.selected(ctx, asset)
            if self.configuration(popup) != before:
                raise PreconditionError("export_settings_changed", "Native export settings changed before delivery.")

        def verify():
            self.a.ui.named.selected(ctx, asset)
            observed = self.configuration(popup)
            verified = observed["subfolder_fields"] == [args["enabled"]] and all(
                observed[key] == value for key, value in before.items() if key != "subfolder_fields")
            if verified:
                self.verified.add("subfolder")
            return {"verified": verified, "enabled": observed["subfolder_fields"], "export_started": False}

        preflight()
        if before["subfolder_fields"] == [args["enabled"]]:
            return {**verify(), "already_in_requested_state": True, "feature_result_verified": True}
        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify, preflight=preflight,
            job_kind="sampler_ui_export_subfolder")

    def open(self, ctx, args):
        from shiboken6 import isValid
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        panel = control.export_panel
        if (control.role != "button" or control.native.objectName() != "exportButton"
                or panel is None or not isValid(panel) or not panel.isVisible()):
            raise PreconditionError("export_open_control_unconfirmed", "Observe the native exportButton inside ExportPanel.")

        def preflight():
            if not isValid(panel) or not panel.isVisible():
                raise PreconditionError("export_panel_expired", "Observe the visible ExportPanel again before opening its dialog.")
            self.a.ui.named.selected(ctx, asset)

        def verify():
            observed = self.a.ui.observe(ctx, {"scope": "main_window", "max_items": 2000, "max_depth": 32}, _issue_refs=False)
            matches = [dialog for dialog in observed["current_dialogs"] if any(
                value.split("_QMLTYPE_")[0] == "ExportPopup" for value in dialog.get("qt_bases", ()))]
            return {"verified": len(matches) == 1, "export_dialog_open": len(matches) == 1,
                    "observation_partial": observed["partial"], "observation_truncated": observed["truncated"],
                    "export_started": False}

        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify,
            preflight=preflight, job_kind="sampler_ui_export_open")

    def format(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        kind = args["format"]
        if kind not in FORMATS:
            raise PreconditionError("usd_format", "Choose usd, usda or usdz.")
        if (control.role != "combo_box" or control.state["count"] != 10
                or self.context(control, "ExportMaterialParameters") is None or self.context(control, "ExportPopup") is None):
            raise PreconditionError("export_format_control_unconfirmed", "Observe the installed ten-option format ComboBox within the native ExportPopup material page.")
        index, label = FORMATS[kind]

        def preflight():
            self.a.ui.named.selected(ctx, asset)

        def verify():
            popup = self.context(control, "ExportPopup")
            if popup is None:
                return {"verified": False, "export_dialog_open": False}
            # The shipped ExportPopupBookTab displays formatLabel = currentValue.
            # Verify an actual standard Qt text label, never externalData/model.
            observed, retained = export_items(popup)
            labels = [item.property("text") for item, ancestry, context in observed
                      if "QQuickText" in ancestry and "ExportPopupBookTab" in context]
            verified = kind in labels
            if verified:
                self.verified.add("format")
            return {"verified": verified, "format": kind, "export_tab_format_label_verified": verified,
                    "export_started": False}

        from .qt_selection import select_combo
        values = {**args, "index": index, "selected_text": label}
        return select_combo(self.a.ui.controls, ctx, values, verify=verify, preflight=preflight,
                            job_kind="sampler_ui_export_format")

    def submit(self, ctx, args):
        # S06: Preflight OS/profile check BEFORE clicking any UI control!
        check_ui_export_os_profile()
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        popup = self.context(control, "ExportPopup")
        if control.role != "button" or popup is None:
            raise PreconditionError("usd_submit_control_unconfirmed", "Observe the standard Export confirmation button inside the native ExportPopup.")
        kind, name = args["format"], args["name"]
        folder = Path(args["path"])
        self.destination_name(name)
        if kind not in FORMATS:
            raise PreconditionError("usd_destination", "Choose usd/usda/usdz format.")
        if not folder.is_absolute() or not folder.is_dir():
            raise PreconditionError("usd_destination", "Supply an existing absolute export folder.")
        target = (folder / name if args.get("subfolder", False) else folder) / (name + "." + kind)
        if args.get("overwrite") or target.exists():
            raise PreconditionError(
                "overwrite_not_supported",
                "This UI adapter requires a new USD destination; native overwrite confirmation is unimplemented.",
                {"path": str(target), "output_exists": target.exists(), "overwrite_supported": False},
            )
        configuration = self.configuration(popup)
        names, paths, formats, checked_subfolders = (configuration[key] for key in
            ("name_fields", "path_fields", "format_fields", "subfolder_fields"))
        index, label = FORMATS[kind]
        valid_path = len(paths) == 1 and isinstance(paths[0], str) and Path(paths[0]).resolve() == folder.resolve()
        if (names != [name] or not valid_path or checked_subfolders != [args.get("subfolder", False)] or formats != [(index, label)]):
            raise PreconditionError("usd_export_settings_unconfirmed", "Native standard Qt export fields do not match the requested destination/format/subfolder. Configure the native dialog first.",
                configuration)
        from PySide6.QtCore import QCoreApplication
        export_labels = {"Export", QCoreApplication.translate("ExportPopup", "Export")}
        if self.a.ui.controls.state(control.native, "button")["text"] not in export_labels:
            raise PreconditionError("usd_submit_control_unconfirmed", "Observe the native Export confirmation button with its shipped translated label.")
        stable_since, previous = None, None

        def preflight():
            check_ui_export_os_profile()
            self.a.ui.named.selected(ctx, asset)
            if self.configuration(popup) != configuration:
                raise PreconditionError("usd_export_settings_changed", "Native destination or format changed before submission. No export was submitted.")
            if target.exists():
                raise PreconditionError(
                    "overwrite_not_supported",
                    "The destination appeared before submission; UI overwrite is unsupported. No export was submitted.",
                    {"path": str(target), "output_exists": True, "overwrite_supported": False},
                )

        def verify():
            nonlocal stable_since, previous
            if not target.is_file():
                return {"verified": False, "path": str(target), "export_completion": "not_observed"}
            stat = target.stat()
            current = (stat.st_size, stat.st_mtime_ns)
            if current != previous or stat.st_size == 0 or not closed_for_writing(target):
                stable_since = None
            elif stable_since is None:
                stable_since = time.monotonic()
            previous = current
            if stable_since is None or time.monotonic() - stable_since < 2:
                return {"verified": False, "path": str(target), "bytes": stat.st_size}
            inspection = inspect_usd_artifact(target, kind)
            if not inspection["signature_verified"]:
                return {"verified": False, "path": str(target), "signature": "unconfirmed", "inspection": inspection}
            if not inspection["valid"]:
                return {
                    "verified": False,
                    "terminal_unverified": True,
                    "feature": "usd_export",
                    "path": str(target),
                    "bytes": stat.st_size,
                    "format": kind,
                    "inspection": inspection,
                    "errors": inspection["errors"],
                    "overwrite_supported": False,
                    "native_controller_callback_observed": False,
                    "automatic_retry": False,
                }
            self.verified.add("file_export")
            self.verified.add("file_export:" + kind)
            return {
                "verified": True,
                "feature": "usd_export",
                "path": str(target),
                "bytes": stat.st_size,
                "format": kind,
                "signature": inspection["signature"],
                "material_semantics_verified": inspection["material_semantics_verified"],
                "dependencies_verified": inspection["dependencies_verified"],
                "missing_dependencies": inspection["missing_dependencies"],
                "broken_material_bindings": inspection["broken_material_bindings"],
                "usd_shade_materials": inspection["usd_shade_materials"],
                "texture_uris": inspection["texture_uris"],
                "colorspaces_declared": inspection["colorspaces_declared"],
                "inspection": inspection,
                "overwrite_supported": False,
                "os_profile": os.name,
                "native_controller_callback_observed": False,
                "completion": "native_UI_submission_new_USD_file_signature_closed_writer_and_2s_stable_size",
                "cancellation": "no_public_controller_for_UI_export",
                "automatic_retry": False,
            }

        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify, preflight=preflight,
            job_kind="sampler_ui_usd_export", verify_timeout=args.get("timeout_seconds", 120))
