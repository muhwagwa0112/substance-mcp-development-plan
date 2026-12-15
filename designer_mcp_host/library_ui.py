"""Native Library selection and HDR drag data, scoped to observed Qt views.

Reading a model or its MIME data never starts a drag or touches the clipboard.
Selection, native drop acceptance, asset binding and rendered effect are
separate results. Unknown native MIME formats are retained, never fabricated.
"""
import hashlib
import json
import math
from pathlib import Path

from substance_mcp_common.errors import PreconditionError


def qt_model_value(value, depth=0):
    from PySide6.QtCore import QByteArray, QFileInfo, QUrl
    if depth > 8:
        return {"state": "depth_limit"}
    if value is None or type(value) in (str, bool, int):
        return value[:65536] if isinstance(value, str) else value
    if type(value) is float:
        return value if math.isfinite(value) else {"state": "nonfinite"}
    if isinstance(value, QUrl):
        return {"url": value.toString(), "local_file": value.toLocalFile() if value.isLocalFile() else None}
    if isinstance(value, QFileInfo):
        return {"local_file": value.absoluteFilePath()}
    if isinstance(value, QByteArray):
        data = bytes(value)
        result = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        if len(data) <= 65536:
            try:
                decoded = data.decode("utf-8")
                if "\0" not in decoded:
                    result["text"] = decoded
            except UnicodeDecodeError:
                pass
        return result
    if isinstance(value, (list, tuple)):
        return [qt_model_value(item, depth + 1) for item in value[:256]]
    if isinstance(value, dict):
        return {str(key): qt_model_value(item, depth + 1) for key, item in list(value.items())[:256]
                if type(key) in (str, int)}
    return {"state": "opaque_native_value", "python_type": type(value).__name__}


class LibraryUI:
    def library_panels(self):
        import shiboken6
        from PySide6.QtWidgets import QLabel
        from .qt_lifetime import retain_window
        result = []
        for label in self.qt_window().findChildren(QLabel):
            if (not shiboken6.isValid(label) or label.objectName() != "title-label"
                    or label.text() not in ("Library", "LIBRARY", "라이브러리")):
                continue
            toolbar = label.parentWidget()
            if toolbar is not None and toolbar.objectName() == "main-toolbar" and toolbar.parentWidget() is not None:
                # Retain borrowed intermediate wrappers as well as the main
                # window. Letting the toolbar/panel chain go out of scope
                # invalidated a discovered QListView before its first read.
                retain_window(toolbar)
                result.append(retain_window(toolbar.parentWidget()))
        return result

    def library_views(self):
        import shiboken6
        from PySide6.QtWidgets import QAbstractItemView
        from .qt_lifetime import retain_window
        result = []
        for panel in self.library_panels():
            for view in panel.findChildren(QAbstractItemView):
                if shiboken6.isValid(view) and view.isVisible() and view.model() is not None:
                    result.append(retain_window(view))
        return result

    def library_view(self, ref):
        view = self.resolve(ref, "qt_library_view")
        if not any(view is candidate for candidate in self.library_views()):
            raise PreconditionError("library_view_closed", "The referenced view is no longer in the visible native Library panel.")
        return view

    @staticmethod
    def model_path(index):
        path = []
        while index.isValid():
            path.append(index.row())
            index = index.parent()
        return list(reversed(path))

    def library_index(self, view, path):
        from PySide6.QtCore import QModelIndex
        if (not isinstance(path, list) or not 1 <= len(path) <= 32
                or any(type(row) is not int or row < 0 for row in path)):
            raise PreconditionError("library_item_path", "Use an exact nonempty model path returned by the native Library view.")
        root_path = self.model_path(view.rootIndex())
        if path[:len(root_path)] != root_path or len(path) <= len(root_path):
            raise PreconditionError("library_item_scope", "The item is outside this view's displayed model root.")
        index = QModelIndex()
        for row in path:
            if row >= view.model().rowCount(index):
                raise PreconditionError("library_item_changed", "The model no longer has this item path.")
            index = view.model().index(row, 0, index)
            if not index.isValid():
                raise PreconditionError("library_item_changed", "The native model returned an invalid item index.")
        return index

    def library_row(self, view, index):
        from PySide6.QtCore import Qt
        flags, model = view.model().flags(index), view.model()
        return {"path": self.model_path(index), "text": qt_model_value(model.data(index, Qt.ItemDataRole.DisplayRole)),
                "tooltip": qt_model_value(model.data(index, Qt.ItemDataRole.ToolTipRole)),
                "selected": view.selectionModel().isSelected(index),
                "enabled": bool(flags & Qt.ItemFlag.ItemIsEnabled),
                "selectable": bool(flags & Qt.ItemFlag.ItemIsSelectable),
                "draggable": bool(flags & Qt.ItemFlag.ItemIsDragEnabled),
                "children": model.rowCount(index)}

    def library_view_state(self, view):
        from PySide6.QtCore import Qt
        model, root = view.model(), view.rootIndex()
        count = model.rowCount(root)
        items, truncated = [], False
        def visit(parent, depth=0):
            nonlocal truncated
            if depth >= 32:
                truncated = model.rowCount(parent) > 0 or truncated
                return
            for row in range(model.rowCount(parent)):
                if len(items) >= 500:
                    truncated = True
                    return
                index = model.index(row, 0, parent)
                items.append(self.library_row(view, index))
                if model.rowCount(index) > 0:
                    visit(index, depth + 1)
        visit(root)
        selected = [self.library_row(view, index) for index in view.selectionModel().selectedRows(0)]
        state = {"class": view.metaObject().className(), "object_name": view.objectName(),
                 "model_class": model.metaObject().className(), "root_path": self.model_path(root),
                 "model_drag_actions": [action.name for action in (Qt.DropAction.CopyAction, Qt.DropAction.MoveAction, Qt.DropAction.LinkAction)
                                        if model.supportedDragActions() & action],
                 "view_default_drop_action": view.defaultDropAction().name,
                 "view_drag_mode": view.dragDropMode().name, "view_drag_enabled": view.dragEnabled(),
                 "rows": count, "items": items, "selected": selected,
                 "visible": view.isVisible(), "enabled": view.isEnabled(), "truncated": truncated}
        digest = hashlib.sha256(json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        return {**state, "view": self.ref(view, "qt_library_view"), "state_sha256": digest,
                "selection_is_viewer_binding": False}

    def op_library_ui(self, args):
        return {"views": [self.library_view_state(view) for view in self.library_views()],
                "scope": "observed_native_Library_models_and_selection; no_menu_drag_clipboard_or_foreground_action"}

    def op_viewer_scene_environment_read(self, args):
        from .environment_scene import read_environment
        return read_environment(self, args)

    def op_viewer_scene_environment_prepare(self, args):
        from .environment_scene import prepare_environment
        return prepare_environment(self, args)

    def library_item_data(self, view, index):
        from PySide6.QtCore import Qt, QUrl
        model = view.model()
        names = {int(role): bytes(name).decode("utf-8", errors="replace") for role, name in model.roleNames().items()}
        for role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.StatusTipRole,
                     Qt.ItemDataRole.AccessibleDescriptionRole, Qt.ItemDataRole.UserRole):
            names.setdefault(int(role), role.name)
        roles = []
        for role, name in sorted(names.items()):
            try:
                value = qt_model_value(model.data(index, role))
                roles.append({"id": role, "name": name, "value": value})
            except (TypeError, RuntimeError) as exc:
                roles.append({"id": role, "name": name, "state": "native_conversion_failed", "message": str(exc)})
        mime = model.mimeData([index])
        mime_info = {"formats": [], "urls": [], "payloads": []}
        if mime is not None:
            mime_info["formats"] = list(mime.formats())
            mime_info["urls"] = [qt_model_value(url) for url in mime.urls()]
            mime_info["payloads"] = [{"format": fmt, **qt_model_value(mime.data(fmt))} for fmt in mime.formats()]
        paths = {}
        def collect(value, source):
            if isinstance(value, str):
                url = QUrl(value)
                path = url.toLocalFile() if url.isLocalFile() else value
                if path and not any(c in path for c in "\0\r\n") and len(path) < 32768 and Path(path).is_absolute():
                    file = Path(path)
                    paths.setdefault(str(file.resolve()), []).append(source)
            elif isinstance(value, dict):
                for key, child in value.items():
                    collect(child, source + "/" + key)
            elif isinstance(value, list):
                for offset, child in enumerate(value):
                    collect(child, source + "/" + str(offset))
        collect(roles, "model_roles")
        collect(mime_info, "native_mime")
        return {"item": self.library_row(view, index), "roles": roles, "mime": mime_info,
                "declared_files": [{"path": path, "exists": Path(path).is_file(), "sources": sources}
                                   for path, sources in paths.items()],
                "file_path_state": "native_model_or_MIME_declarations" if paths else "not_exposed_by_observed_model_or_MIME",
                "viewer_binding_verified": False}, mime

    def op_library_item_read(self, args):
        view = self.library_view(args["view"])
        before = self.library_view_state(view)
        if "expected_state" in args and before["state_sha256"] != args["expected_state"]:
            raise PreconditionError("library_state_changed", "Read the Library model again before resolving its item path.")
        index = self.library_index(view, args["path"])
        data, _ = self.library_item_data(view, index)
        data["children"] = [self.library_row(view, view.model().index(row, 0, index))
                            for row in range(min(view.model().rowCount(index), 500))]
        after = self.library_view_state(view)
        if before["state_sha256"] != after["state_sha256"]:
            raise PreconditionError("library_state_changed", "Native Library state changed while reading its drag data.")
        return {**data, "state_sha256": after["state_sha256"], "model_unchanged": True,
                "clipboard_used": False, "drag_started": False}

    def op_library_item_select(self, args):
        from PySide6.QtCore import QItemSelectionModel
        from PySide6.QtWidgets import QApplication
        view = self.library_view(args["view"])
        if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
            raise PreconditionError("modal_blocked", "Finish the native dialog/menu before changing Library selection.")
        if self.library_view_state(view)["state_sha256"] != args["expected_state"]:
            raise PreconditionError("library_state_changed", "Read the actual Library state again before selecting an item.")
        index = self.library_index(view, args["path"])
        row = self.library_row(view, index)
        if not view.isEnabled() or not row["enabled"] or not row["selectable"]:
            raise PreconditionError("library_item_unavailable", "Choose an enabled selectable native Library item.")
        view.selectionModel().setCurrentIndex(index, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)
        return {"selected": view.selectionModel().isSelected(index), "state": self.library_view_state(view),
                "viewer_binding_verified": False, "clipboard_used": False, "drag_started": False}

    def viewer_drop_targets(self, panel):
        import shiboken6
        from PySide6.QtWidgets import QWidget
        return [w for w in [panel] + panel.findChildren(QWidget)
                if shiboken6.isValid(w) and w.isVisible() and w.isEnabled() and w.acceptDrops()]

    def op_viewer_drop_targets(self, args):
        from PySide6.QtCore import QPoint
        panel = self.viewer_widget(args["viewer"])
        result = []
        for target in self.viewer_drop_targets(panel):
            origin = target.mapToGlobal(QPoint(0, 0))
            result.append({"target": self.ref(target, "qt_viewer_drop_target"), "class": target.metaObject().className(),
                           "object_name": target.objectName(), "path": self.widget_path(target),
                           "screen_rect": [origin.x(), origin.y(), target.width(), target.height()]})
        return {"targets": result, "accepts_drops_is_format_support": False,
                "scope": "observed_visible_enabled_acceptDrops_widgets_inside_explicit_viewer"}

    def op_viewer_environment_drop(self, args):
        # Compatibility name; uses the same genuine native URI gesture route.
        return self.op_viewer_environment_uri_drag(args)

    def op_viewer_environment_uri_drag(self, args):
        import shiboken6
        from PySide6.QtCore import QPersistentModelIndex, Qt
        from PySide6.QtWidgets import QApplication
        from .environment_drag import EnvironmentURIDrag
        panel, view = self.viewer_widget(args["viewer"]), self.library_view(args["view"])
        source_model = view.model()
        target = self.resolve(args["target"], "qt_viewer_drop_target")
        if self.viewer_state(panel)["kind"] != "3d":
            raise PreconditionError("environment_3d_viewer", "Environment assets require an explicitly observed 3D viewer.")
        source = self.file_path(args["source_path"], exists=True)
        if Path(source).suffix.lower() not in (".hdr", ".exr"):
            raise PreconditionError("environment_file", "Select an explicit HDR/EXR file declared by the native Library item.")
        def guard():
            if not shiboken6.isValid(target) or not any(target is w for w in self.viewer_drop_targets(panel)):
                raise PreconditionError("viewer_drop_target_changed", "The observed native viewer drop target is no longer available.")
            if self.viewer_state(panel)["control_state_sha256"] != args["expected_viewer_state"]:
                raise PreconditionError("viewer_state_changed", "Read the native viewer state again before binding its environment.")
            if self.library_view_state(view)["state_sha256"] != args["expected_library_state"]:
                raise PreconditionError("library_state_changed", "Read the exact Library item again before binding its native file URI.")
            if not shiboken6.isValid(source_model) or view.model() is not source_model:
                raise PreconditionError("library_model_changed", "The native Library model was replaced before dispatch.")
            if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
                raise PreconditionError("modal_blocked", "Finish the existing native menu/dialog before binding an environment.")
        guard()
        index = self.library_index(view, args["path"])
        item = self.library_row(view, index)
        if not item["enabled"] or not item["draggable"]:
            raise PreconditionError("library_item_not_draggable", "The native Library model does not advertise this asset as draggable.")
        data, native_mime = self.library_item_data(view, index)
        declared = {str(Path(entry["path"]).resolve()).casefold() for entry in data["declared_files"] if entry["exists"]}
        if str(Path(source).resolve()).casefold() not in declared:
            raise PreconditionError("environment_path_unverified", "The native model/MIME does not declare the exact requested HDR file.",
                                    {"requested_path": source, "declared_files": data["declared_files"]})
        urls = list(native_mime.urls()) if native_mime is not None else []
        if len(urls) != 1 or not urls[0].isLocalFile():
            raise PreconditionError("environment_local_uri_required", "This route requires exactly one native-declared local-file URI.")
        if str(Path(urls[0].toLocalFile()).resolve()).casefold() != str(Path(source).resolve()).casefold():
            raise PreconditionError("environment_uri_mismatch", "The native URI must identify only the explicit HDR/EXR file.")
        facts = {"route": "native_QDrag_local_file_URI_Copy_Link", "source_path": source,
                 "viewer": self.ref(panel, "qt_viewer"),
                 "source_item": data["item"], "native_source_mime_formats": list(native_mime.formats()),
                 "submitted_mime_formats": ["text/uri-list"], "submitted_uri": urls[0].toString(),
                 "model_supported_drag_actions": [action.name for action in (Qt.DropAction.CopyAction, Qt.DropAction.MoveAction, Qt.DropAction.LinkAction)
                                                   if source_model.supportedDragActions() & action],
                 "submitted_uri_actions": ["CopyAction", "LinkAction"], "submitted_uri_default_action": "CopyAction",
                 "opaque_model_payload_submitted": False, "clipboard_used": False,
                 "source_rows_moved_by_adapter": False}
        owner = EnvironmentURIDrag(self, panel, view, target, QPersistentModelIndex(index), urls, guard, facts,
                                   automatic=args.get("automatic", False))
        self._environment_uri_drag = owner
        try:
            return owner.arm()
        except Exception as exc:
            owner.failed(exc)
            raise
