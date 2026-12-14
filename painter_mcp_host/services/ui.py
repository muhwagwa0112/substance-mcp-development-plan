import base64
import enum
import hashlib
import math
import re
import traceback
import shiboken6
from collections import deque
from PySide6.QtGui import QAction, QColor, QKeySequence, QContextMenuEvent
from PySide6.QtCore import (QObject, QMetaMethod, QMetaObject, QAbstractItemModel, QPoint, QPointF,
                            QRect, QRectF, QSize, QSizeF, Qt, QTimer, QUrl, QModelIndex)
from PySide6.QtWidgets import QWidget, QApplication, QMenu, QAbstractItemView
from substance_painter import ui
from painter_mcp_contract.ui import TOOLS
from ..errors import PainterError
from ..host_versions import require_supported, version_requirement

_LAYER_VERSION = "12.1.5"
_LAYER_CLASS = "Alg::LayersStackView"
_LAYER_LIST_CLASS = "Alg::ListView"
_LAYER_UPDATE_SLOT = "updateContextMenuActions()"
_LAYER_MENU_SLOT = "onContextMenuRequested(QPoint,MenuRole)"
_OBJECT_BUDGET = 4096


def _root():
    # Keep Adobe's wrapped main window alive across calls and plugin reloads.
    import painter_mcp_host
    root = getattr(painter_mcp_host, "_ui_root", None)
    if root is None or not shiboken6.isValid(root):
        root = ui.get_main_window()
        painter_mcp_host._ui_root = root
    return root


def catalog(ctx, args):
    root = _root()
    query = args.get("filter", "").lower()
    limit = args.get("limit", 400)
    actions = []
    for action in root.findChildren(QAction):
        text, name = action.text(), action.objectName()
        if query and query not in (text + " " + name).lower():
            continue
        actions.append({"ref": ctx.refs.put(action, "ui_action"), "object_name": name,
                        "text": text, "enabled": action.isEnabled(), "checkable": action.isCheckable(),
                        "checked": action.isChecked(), "shortcut": action.shortcut().toString()})
        if len(actions) >= limit:
            break
    widgets = []
    if args.get("widgets"):
        for widget in root.findChildren(QWidget):
            name = widget.objectName()
            if query and query not in (name + " " + widget.metaObject().className()).lower():
                continue
            widgets.append({"ref": ctx.refs.put(widget, "ui_widget"), "object_name": name, "class": widget.metaObject().className(),
                            "visible": widget.isVisible(), "enabled": widget.isEnabled()})
            if len(widgets) >= limit:
                break
    return {"actions": actions, "widgets": widgets, "mode": ctx.encode(ui.get_current_mode()),
            "root_owned_by_python": shiboken6.ownedByPython(root),
            "active_modal": QApplication.activeModalWidget().objectName() if QApplication.activeModalWidget() else None,
            "active_popup": _object_info(ctx, QApplication.activePopupWidget()) if QApplication.activePopupWidget() else None}


def mode(ctx, args):
    if "mode" in args:
        ui.switch_to_mode(ctx.enum("ui.UIMode", args["mode"]))
    return {"mode": ctx.encode(ui.get_current_mode())}


def capture(ctx, args):
    from .capture import capture as capture_pixels
    from .viewport_display import viewport
    root = _root()
    target = viewport(root, args["viewport"]) if "viewport" in args else root
    return capture_pixels(root, target, args)


def action(ctx, args):
    if QApplication.activeModalWidget():
        raise PainterError("modal_dialog", "Resolve the host modal dialog before triggering an action.")
    native = _resolve_ui(ctx, args["target"], ("ui_action",))
    if not native.isEnabled():
        raise PainterError("action_disabled", "Observed action is currently disabled.")
    before = {"checked": native.isChecked(), "text": native.text(), "object_name": native.objectName()}
    native.trigger()
    return {"triggered": before, "checked": native.isChecked(), "mode": ctx.encode(ui.get_current_mode()),
            "result_state": "action_triggered_result_requires_observation"}


def layout(ctx, args):
    target = ctx.enum("ui.UIMode", args.get("mode", "Edition"))
    if args.get("reset"):
        ui.reset_layout(target)
    if "layout_base64" in args:
        ui.set_layout(base64.b64decode(args["layout_base64"], validate=True))
    return {"mode": ctx.encode(target), "layout_base64": base64.b64encode(ui.get_layout(target)).decode()}


def _resolve_ui(ctx, ref, kinds=("ui_widget", "ui_action", "ui_object")):
    if not isinstance(ref, dict) or ref.get("kind") not in kinds:
        raise PainterError("invalid_reference", "Use an observed Qt object reference.")
    obj = ctx.refs.resolve(ref, ref["kind"])
    if not isinstance(obj, QObject) or not shiboken6.isValid(obj):
        ctx.refs.remove(ref)
        raise PainterError("stale_ui_reference", "Host rebuilt this object; rediscover its reference.")
    return obj


def _object_info(ctx, obj):
    kind = "ui_action" if isinstance(obj, QAction) else "ui_widget" if isinstance(obj, QWidget) else "ui_object"
    result = {"ref": ctx.refs.put(obj, kind), "object_name": obj.objectName(),
              "class": obj.metaObject().className()}
    if isinstance(obj, QWidget):
        result.update(visible=obj.isVisible(), enabled=obj.isEnabled())
    return result


def _value(ctx, value, depth=0):
    # No repr/getattr on opaque native types, and no client-supplied code or getters.
    if isinstance(value, enum.Enum):
        return {"native_type": type(value).__name__, "name": value.name}
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return value if len(value) <= 1024 else {"text": value[:1024], "truncated": True}
    if isinstance(value, float):
        return value if math.isfinite(value) else {"native_type": "nonfinite_float"}
    if isinstance(value, QObject):
        return _object_info(ctx, value) if shiboken6.isValid(value) else {"native_type": "deleted_QObject"}
    if isinstance(value, (QPoint, QPointF)):
        return {"native_type": type(value).__name__, "x": value.x(), "y": value.y()}
    if isinstance(value, (QSize, QSizeF)):
        return {"native_type": type(value).__name__, "width": value.width(), "height": value.height()}
    if isinstance(value, (QRect, QRectF)):
        return {"native_type": type(value).__name__, "x": value.x(), "y": value.y(),
                "width": value.width(), "height": value.height()}
    if isinstance(value, QColor):
        return {"native_type": "QColor", "valid": value.isValid(), "rgba": list(value.getRgb())}
    if isinstance(value, QKeySequence):
        return value.toString(QKeySequence.SequenceFormat.PortableText)
    if isinstance(value, QUrl):
        return {"native_type": "QUrl", "url": value.toString()}
    if depth < 2 and isinstance(value, (list, tuple)):
        return {"items": [_value(ctx, item, depth + 1) for item in value[:16]],
                "count": len(value), "truncated": len(value) > 16}
    if depth < 2 and isinstance(value, dict):
        items = []
        for key in value:
            items.append({"key": _value(ctx, key, depth + 1), "value": _value(ctx, value[key], depth + 1)})
            if len(items) == 16:
                break
        return {"items": items, "count": len(value), "truncated": len(value) > 16}
    return {"native_type": type(value).__name__}


def _read_value(ctx, getter):
    try:
        return _value(ctx, getter())
    except Exception as exc:
        # Unregistered Adobe QVariant types are observations, not a failed whole page.
        return {"read_error": type(exc).__name__, "message": str(exc)[:512]}


def _action_info(ctx, native):
    return {**_object_info(ctx, native), "text": native.text(), "enabled": native.isEnabled(),
            "checkable": native.isCheckable(), "checked": native.isChecked(),
            "separator": native.isSeparator(),
            "shortcut": native.shortcut().toString(QKeySequence.SequenceFormat.PortableText),
            "data": _read_value(ctx, native.data),
            "menu": _object_info(ctx, native.menu()) if native.menu() else None}


def _method_info(method, declared_by):
    parameters = method.parameterTypes()
    return {"signature": bytes(method.methodSignature()).decode(),
            "kind": str(method.methodType()), "access": str(method.access()),
            "declared_by": declared_by, "return_type": method.typeName(),
            "parameters": [{"type": bytes(name).decode(),
                            "registered": method.parameterMetaType(index).isValid()}
                           for index, name in enumerate(parameters[:16])],
            "parameters_truncated": len(parameters) > 16}


def _enum_info(native):
    return {"name": native.name(), "scope": native.scope(), "flag": native.isFlag(),
            "values": {native.key(i): native.value(i) for i in range(min(native.keyCount(), 64))},
            "values_truncated": native.keyCount() > 64}


def _model_value(ctx, model, index, role):
    def read():
        value = model.data(index, role)
        if isinstance(value, str) and role == int(Qt.ItemDataRole.ToolTipRole):
            value = re.sub(r'data:image/[^"\s]+', '[embedded_preview]', value)
        return value
    return _read_value(ctx, read)


def _model_mime(model, index):
    mime = model.mimeData([index])
    if mime is None:
        return None
    try:
        result = {"formats": [], "urls": [u.toString() for u in mime.urls()][:32]}
        for name in mime.formats()[:16]:
            raw = bytes(mime.data(name))
            entry = {"format": name, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
            if len(raw) <= 16384:
                entry["base64"] = base64.b64encode(raw).decode("ascii")
                try:
                    entry["text"] = raw.decode("utf-8")
                except UnicodeDecodeError:
                    pass
            else:
                entry["payload_omitted"] = True
            result["formats"].append(entry)
        return result
    finally:
        if shiboken6.ownedByPython(mime):
            mime.deleteLater()


def _inspect_object(ctx, obj, *, offset=0, limit=100, include_inherited=False, model_data=False, model_mime=False,
                    model_parent=()):
    meta = obj.metaObject()
    classes = []
    current = meta
    while current is not None:
        classes.append(current)
        current = current.superClass()
    method_start = 0 if include_inherited else meta.methodOffset()
    property_start = 0 if include_inherited else meta.propertyOffset()
    children = obj.children()
    dynamic_names = obj.dynamicPropertyNames()
    attached = obj.actions() if isinstance(obj, (QWidget, QMenu)) else []
    counts = {"methods": meta.methodCount() - method_start,
              "properties": meta.propertyCount() - property_start,
              "enums": meta.enumeratorCount(), "dynamic_properties": len(dynamic_names),
              "children": len(children), "actions": len(attached)}
    result = {**_object_info(ctx, obj), "read_only": True,
              "class_chain": [c.className() for c in classes],
              "parent": _object_info(ctx, obj.parent()) if obj.parent() else None,
              "methods": [], "properties": [], "dynamic_properties": [],
              "enums": [], "children": [], "actions": [],
              "pagination": {"offset": offset, "limit": limit, "counts": counts,
                             "next_offsets": {key: offset + limit if offset + limit < count else None
                                              for key, count in counts.items()}}}
    for index in range(method_start + offset, min(meta.methodCount(), method_start + offset + limit)):
        owner = next(c.className() for c in classes if index >= c.methodOffset())
        result["methods"].append(_method_info(meta.method(index), owner))
    for index in range(property_start + offset, min(meta.propertyCount(), property_start + offset + limit)):
        prop = meta.property(index)
        owner = next(c.className() for c in classes if index >= c.propertyOffset())
        result["properties"].append({"name": prop.name(), "type": prop.typeName(),
                                     "declared_by": owner, "readable": prop.isReadable(),
                                     "writable": prop.isWritable(), "enum": prop.isEnumType(),
                                     "value": _read_value(ctx, lambda p=prop: p.read(obj)) if prop.isReadable() else None})
    for name in dynamic_names[offset:offset + limit]:
        text = bytes(name).decode("utf-8", errors="replace")
        result["dynamic_properties"].append({"name": text, "value": _read_value(ctx, lambda n=text: obj.property(n))})
    result["enums"] = [_enum_info(meta.enumerator(i))
                       for i in range(offset, min(meta.enumeratorCount(), offset + limit))]
    result["children"] = [_object_info(ctx, child) for child in children[offset:offset + limit]
                          if shiboken6.isValid(child)]
    result["actions"] = [_action_info(ctx, a) for a in attached[offset:offset + limit]
                         if shiboken6.isValid(a)]
    if isinstance(obj, QWidget):
        bounds = obj.rect()
        result["geometry"] = [bounds.x(), bounds.y(), bounds.width(), bounds.height()]
    if isinstance(obj, QMenu):
        result["title"] = obj.title()
    if isinstance(obj, QAction):
        result["action"] = _action_info(ctx, obj)
    model = obj if isinstance(obj, QAbstractItemModel) else obj.model() if isinstance(obj, QAbstractItemView) else None
    if (model_data or model_mime) and model is not None:
        roles = {int(k): bytes(v).decode("utf-8", errors="replace") for k, v in model.roleNames().items()}
        roles.setdefault(int(Qt.ItemDataRole.UserRole), "user")
        # Decoration pixmaps and custom role payloads may be opaque; values are
        # bounded and encoded through the same read-only native-value adapter.
        selected_roles = list(roles)[:16]
        rows = []
        parent_index = QModelIndex()
        for row in model_parent:
            if row >= model.rowCount(parent_index):
                raise PainterError("invalid_model_parent", "The observed model parent row no longer exists.")
            parent_index = model.index(row, 0, parent_index)
            if not parent_index.isValid():
                raise PainterError("invalid_model_parent", "The model did not return a valid parent index.")
        row_count = model.rowCount(parent_index)
        for row in range(offset, min(row_count, offset + min(limit, 16))):
            index = model.index(row, 0, parent_index)
            entry = {"row": row, "index_valid": index.isValid(),
                     "child_count": _read_value(ctx, lambda i=index: model.rowCount(i)),
                     "flags": _read_value(ctx, lambda i=index: model.flags(i)),
                     "roles": {roles[role]: _model_value(ctx, model, index, role) for role in selected_roles}}
            if model_mime:
                try:
                    entry["mime"] = _model_mime(model, index)
                except Exception as exc:
                    entry["mime"] = {"read_error": type(exc).__name__, "message": str(exc)[:512]}
            rows.append(entry)
        result["model"] = {**_object_info(ctx, model), "row_count": row_count,
                           "column_count": _read_value(ctx, lambda: model.columnCount(parent_index)), "roles": roles, "rows": rows,
                           "role_enumeration": "roleNames_plus_UserRole_only",
                           "unnamed_custom_roles_complete": False,
                           "named_role_selection_truncated": len(roles) > 16,
                           "parent_path": list(model_parent),
                           "mime_types": _read_value(ctx, model.mimeTypes),
                           "supported_drop_actions": _read_value(ctx, model.supportedDropActions),
                           "supported_drag_actions": _read_value(ctx, model.supportedDragActions),
                           "selected_rows": [i.row() for i in obj.selectionModel().selectedIndexes()][:64]
                           if isinstance(obj, QAbstractItemView) and obj.selectionModel() is not None else None,
                           "next_offset": offset + len(rows) if offset + len(rows) < row_count else None}
    return result


def inspect_widget(ctx, args):
    obj = _resolve_ui(ctx, args["target"])
    try:
        return _inspect_object(ctx, obj,
                               offset=args.get("offset", 0), limit=args.get("limit", 100),
                               include_inherited=args.get("include_inherited", False), model_data=args.get("model_data", False),
                               model_mime=args.get("model_mime", False), model_parent=args.get("model_parent", ()))
    except RuntimeError as exc:
        if "QMetaObject) already deleted" not in str(exc):
            raise
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        raise PainterError("qt_metadata_unavailable", str(exc), {"reader": frame.name, "line": frame.lineno}) from exc


def _public_slot(obj, signature):
    meta = obj.metaObject()
    index = meta.indexOfMethod(signature)
    if index < 0:
        return None
    method = meta.method(index)
    if method.methodType() != QMetaMethod.MethodType.Slot or method.access() != QMetaMethod.Access.Public:
        return None
    return method


def _layer_view():
    from substance_painter import application
    version = application.version()
    require_supported(version, "painter_layer_ui_actions")
    views = [w for w in _root().findChildren(QWidget) if w.metaObject().className() == _LAYER_CLASS]
    if len(views) != 1:
        raise PainterError("ambiguous_ui", "Expected the observed unique layer view.", {"matches": len(views)})
    lists = [w for w in views[0].findChildren(QWidget)
             if w.objectName() == "layerListView" and w.metaObject().className() == _LAYER_LIST_CLASS]
    if len(lists) != 1:
        raise PainterError("ui_contract_changed", "Expected one Alg::ListView named layerListView beneath the layer view.",
                           {"matches": len(lists)})
    return views[0], lists[0]


def _independent_layer_operations():
    return {"duplicate": "painter_layer_duplicate (non-instance layers and groups containing all their instance sources)",
            "move": "unavailable"}


def layer_discover(ctx, args):
    from substance_painter import layerstack, textureset
    view, list_view = _layer_view()
    # Bound traversal itself, not just the returned page. No row/UID inference.
    queue = deque([view])
    objects = []
    traversal_truncated = False
    while queue:
        obj = queue.popleft()
        if not shiboken6.isValid(obj):
            continue
        objects.append(obj)
        children = obj.children()
        room = _OBJECT_BUDGET - len(objects) - len(queue)
        queue.extend(children[:room])
        traversal_truncated |= len(children) > room
    offset, limit = args.get("offset", 0), args.get("limit", 16)
    metadata_limit = args.get("metadata_limit", 32)
    roles = []
    for obj in objects:
        meta = obj.metaObject()
        for index in range(meta.enumeratorCount()):
            native = meta.enumerator(index)
            if native.name() == "MenuRole":
                item = {**_enum_info(native), "slot_type_verified": False}
                if item not in roles:
                    roles.append(item)
    stack = textureset.get_active_stack()
    selected = layerstack.get_selected_nodes(stack)
    slots = {signature: _public_slot(view, signature) for signature in (_LAYER_UPDATE_SLOT, _LAYER_MENU_SLOT)}
    return {"host_version": _LAYER_VERSION, "read_only": True, "mode": ctx.encode(ui.get_current_mode()),
            "scope": {"view": _object_info(ctx, view), "list_view": _object_info(ctx, list_view)},
            "native_selection": [{"uid": node.uid(), "ref": ctx.refs.put(node, "node", key=node.uid())}
                                 for node in selected[:64]],
            "selection_count": len(selected), "selection_truncated": len(selected) > 64,
            "slot_contracts": {signature: _method_info(method, _LAYER_CLASS) if method is not None else None
                               for signature, method in slots.items()},
            "menu_role_enums": roles,
            "context_menu_invocation": {"available": True, "tool": "painter_layer_context_menu",
                                        "route": "native_context_event_on_unique_uid_correlated_selected_widget",
                                        "menu_role_values_not_guessed": True},
            "independent_operations": _independent_layer_operations(),
            "limitation": "Automatic movement and independent conversion of instances remain unresolved. MenuRole values are never guessed; metadata and action discovery do not establish operation semantics.",
            "objects": [_inspect_object(ctx, obj, limit=metadata_limit, include_inherited=True)
                        for obj in objects[offset:offset + limit]],
            "pagination": {"offset": offset, "limit": limit, "count": len(objects),
                           "traversal_truncated": traversal_truncated,
                           "next_offset": offset + limit if offset + limit < len(objects) else None}}


def layer_actions(ctx, args):
    from substance_painter import layerstack, textureset
    view, _ = _layer_view()
    if QApplication.activeModalWidget():
        raise PainterError("modal_dialog", "Resolve the host modal dialog before changing layer selection.")
    if ui.get_current_mode() != ui.UIMode.Edition:
        raise PainterError("ui_mode_mismatch", "Layer context actions require the official Edition mode.")
    if _public_slot(view, _LAYER_UPDATE_SLOT) is None:
        raise PainterError("ui_slot_unavailable", "Observed public layer context slot is unavailable.")
    node = ctx.refs.resolve(args["node"], "node")
    node = layerstack.get_node_by_uid(node.uid())
    stack = node.get_stack()
    textureset.set_active_stack(stack)
    layerstack.set_selected_nodes([node])
    selected = [n.uid() for n in layerstack.get_selected_nodes(stack)]
    if selected != [node.uid()]:
        raise PainterError("ui_selection_mismatch", "Native selection did not match the requested UID.",
                           {"requested_uid": node.uid(), "selected_uids": selected})
    if not QMetaObject.invokeMethod(view, "updateContextMenuActions", Qt.ConnectionType.DirectConnection):
        raise PainterError("ui_slot_unavailable", "Observed layer context slot is unavailable.")
    result = catalog(ctx, {"limit": 2000})
    result["selected_uid"] = node.uid()
    result["independent_operations"] = _independent_layer_operations()
    result["layer_menus"] = [{**_object_info(ctx, menu), "title": menu.title(),
                              "actions": [_action_info(ctx, a) for a in menu.actions()]}
                             for menu in view.findChildren(QMenu)]
    return result


def layer_context_menu(ctx, args, *, on_menu=None, job_kind="layer_context_menu", existing_job=None):
    from substance_painter import layerstack, textureset
    view, _ = _layer_view()
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PainterError("ui_dialog_open", "Close the current dialog or popup before opening a layer menu.")
    if ui.get_current_mode() != ui.UIMode.Edition:
        raise PainterError("ui_mode_mismatch", "Layer context menus require Edition mode.")
    node = ctx.refs.resolve(args["node"], "node")
    node = layerstack.get_node_by_uid(node.uid())
    if not isinstance(node, layerstack.LayerNode):
        raise PainterError("wrong_node_type", "This adapter currently accepts a layer, not an effect.")
    stack, uid = node.get_stack(), node.uid()
    textureset.set_active_stack(stack)
    layerstack.set_selected_nodes([node])
    job = existing_job or ctx.jobs.create(job_kind, operation=getattr(ctx, "current_operation", None))
    if existing_job is None:
        job.start()
    observation = {"attempts": 0}

    def observe():
        if job.state not in {"running", "queued"}:
            return
        menu = QApplication.activePopupWidget()
        if isinstance(menu, QMenu) and shiboken6.isValid(menu):
            ctx._layer_context_menu = menu
            if on_menu is not None:
                try:
                    on_menu(menu, job, uid, stack)
                except Exception as exc:
                    if shiboken6.isValid(menu):
                        menu.close()
                    job.fail(getattr(exc, "code", type(exc).__name__), str(exc))
                return
            data = {"selected_uid": uid, "menu": _object_info(ctx, menu),
                    "actions": [_action_info(ctx, action) for action in menu.actions()],
                    "open": args.get("keep_open", False)}
            if not args.get("keep_open", False):
                menu.close()
            job.succeed(data)
            return
        observation["attempts"] += 1
        if observation["attempts"] >= 40:
            job.fail("context_menu_not_observed", "No native layer context menu became visible.")
        else:
            QTimer.singleShot(50, observe)

    def open_menu():
        try:
            if job.document != ctx.document_id:
                raise PainterError("document_changed", "Document changed before the native menu opened.")
            selected = [n.uid() for n in layerstack.get_selected_nodes(stack)]
            rows = [row for row in view.findChildren(QWidget)
                    if row.metaObject().className() == "Alg::LayerView" and row.property("selected") is True and row.isVisible()]
            if selected != [uid] or len(rows) != 1:
                raise PainterError("ui_selection_mismatch", "Native UID selection and visible selected LayerView did not correlate.",
                                   {"selected_uids": selected, "selected_rows": len(rows)})
            row = rows[0]
            point = row.rect().center()
            # Deliver the normal widget event; Painter chooses its own MenuRole.
            event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, row.mapToGlobal(point))
            QTimer.singleShot(50, observe)
            QApplication.sendEvent(row, event)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc))

    QTimer.singleShot(0, open_menu)
    return job.accepted({"selected_uid": uid})


def menu_close(ctx, args):
    menu = _resolve_ui(ctx, args["target"], ("ui_widget",))
    if not isinstance(menu, QMenu):
        raise PainterError("wrong_widget_type", "The observed target must be a QMenu.")
    menu.close()
    return {"closed": True}


def welcome_dismiss(ctx, args):
    from substance_painter import application
    from PySide6.QtWidgets import QDialog
    dialog = _resolve_ui(ctx, args["target"], ("ui_widget",))
    require_supported(application.version(), "painter_ui_welcome_dismiss")
    if (dialog.objectName() != "WelcomeScreen"
            or dialog.metaObject().className() != "Alg::WelcomeScreen"
            or not isinstance(dialog, QDialog) or QApplication.activeModalWidget() is not dialog):
        raise PainterError("welcome_dialog_mismatch", "The target must be the observed active Painter 12.1.5 WelcomeScreen dialog.")
    dialog.reject()
    closed = not shiboken6.isValid(dialog) or not dialog.isVisible()
    if not closed or QApplication.activeModalWidget() is dialog:
        raise PainterError("welcome_dismiss_unconfirmed", "The native WelcomeScreen did not dismiss.")
    return {"dismissed": True, "object_name": "WelcomeScreen"}


def register(registry):
    from . import viewport_display
    handler_map = {
        "painter_ui_catalog": catalog,
        "painter_ui_mode": mode,
        "painter_ui_capture": capture,
        "painter_ui_action": action,
        "painter_ui_layout": layout,
        "painter_ui_show": lambda ctx, args: (ui.show_main_window(), {"shown": True})[1],
        "painter_ui_inspect": inspect_widget,
        "painter_layer_ui_actions": layer_actions,
        "painter_layer_ui_discover": layer_discover,
        "painter_layer_context_menu": layer_context_menu,
        "painter_ui_menu_close": menu_close,
        "painter_ui_welcome_dismiss": welcome_dismiss,
        "painter_viewport_display_status": lambda ctx, args: viewport_display.status(_root(), args),
        "painter_viewport_display_set": lambda ctx, args: viewport_display.set_display(ctx, _root(), args),
    }
    descriptor_names = [d["name"] for d in TOOLS]
    if len(descriptor_names) != len(set(descriptor_names)) or set(descriptor_names) != set(handler_map):
        raise ValueError("Painter UI tool/handler mismatch.")
    for descriptor in TOOLS:
        registry.add(descriptor, handler_map[descriptor["name"]])
