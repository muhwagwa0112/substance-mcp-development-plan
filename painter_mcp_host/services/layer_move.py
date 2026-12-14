"""Move existing native layer UIDs through observed rows and row edges."""
import copy
import os

import shiboken6
from PySide6.QtCore import QObject, QEvent, QPoint, QTimer
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import QApplication, QWidget
from substance_painter import layerstack, project, source, textureset, ui as painter_ui

from substance_mcp_common.pointer_drag import PointerDrag
from substance_mcp_common.windows_capture import _api, _rectangle, _visible
from ..errors import PreconditionError, PainterError
from . import ui, layers, layer_ui, history, layer_drag, effect_move, assets, recipe_cleanup


def _properties(ctx, nodes):
    def stable(value):
        if isinstance(value, dict):
            reference = {"session", "document", "kind", "handle", "revision"} <= value.keys()
            return {key: stable(item) for key, item in value.items() if not (reference and key == "revision")}
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value

    def source_value(native, context, seen):
        if native is None:
            return None
        uid = native.uid()
        reference = ctx.refs.put(native, "source", key=uid)
        if uid in seen:
            return {"ref": reference, "uid": uid, "type": type(native).__name__}
        seen = seen | {uid}
        value = {**assets._source_describe(ctx, {"source": reference}), "uid": uid, "type": type(native).__name__}
        if isinstance(native, source.SourceSubstance):
            value["resolution"] = assets._wire(ctx, native.resolution)
            value["inputs"] = {identifier: source_value(native.get_source(identifier), "single", seen)
                               for identifier in native.image_inputs}
            if context is not None:
                value["output_selection"] = assets._source_outputs_get(ctx, {"source": reference, "context": context})
        elif isinstance(native, source.SourceReference) and context is not None:
            value["reference_selection"] = assets._source_reference_get(ctx, {"source": reference, "context": context})
        return value

    result = {}
    for node in nodes:
        value = {"name": node.get_name(), "visible": node.is_visible(), "sources": layer_ui._source_uids([node])}
        value["native_settings"] = stable(layers._details(ctx, node))
        context = None
        if isinstance(node, source.SourceEditorMixin):
            context = "multiple" if node.source_mode == source.SourceMode.Material else "single"
        value["source_values"] = stable([source_value(native, context, set()) for native in recipe_cleanup._sources(node)])
        if isinstance(node, layerstack.LayerNode):
            value["mask"] = (node.has_mask(), node.is_mask_enabled(), str(node.get_mask_background())) if node.has_mask() else (False,)
        if isinstance(node, layerstack.GroupLayerNode):
            value["collapsed"] = node.is_collapsed()
        if isinstance(node, layerstack.InstanceLayerNode):
            value["instance_source"] = layers._resolved_instance_source(node).uid()
        result[node.uid()] = value
    return result


def _selected_row(stack, uid, view, root, user, *, source_control=False):
    node = layerstack.get_node_by_uid(uid)
    if [item.uid() for item in layerstack.get_selected_nodes(stack)] != [uid]:
        raise PreconditionError("move_selection_unconfirmed", "The native UID selection did not match the observed row.")
    rows = [w for w in view.findChildren(QWidget) if w.metaObject().className() == "Alg::LayerView"
            and w.isVisible() and w.property("selected") is True]
    if len(rows) != 1:
        raise PreconditionError("move_row_unconfirmed", "Expected exactly one visible selected native layer row.")
    names = [w for w in rows[0].findChildren(QWidget) if w.objectName() == "name"
             and w.metaObject().className() == "Alg::EditLabel" and w.isVisible()]
    if len(names) != 1 or names[0].property("text") != node.get_name():
        raise PreconditionError("move_row_unconfirmed", "The selected row label does not match the selected native UID.")
    labels = [w for w in names[0].findChildren(QWidget)
              if w.metaObject().className() == "Alg::ElidedLabel" and w.isVisible()]
    if len(labels) != 1:
        raise PreconditionError("move_label_unavailable", "The observed visible native name label is unavailable.")
    label = labels[0]
    if label.width() < 12 or label.height() < 8:
        raise PreconditionError("move_label_unavailable", "The native layer label is too small for scoped dragging.")
    geometry = _rectangle(user, root, label)
    control = label
    if source_control:
        controls = [w for w in rows[0].findChildren(QWidget) if w.objectName() == "contentIcon"
                    and w.metaObject().className() == "QToolButton" and w.isVisible() and w.isEnabled()]
        if len(controls) != 1:
            raise PreconditionError("move_thumbnail_unavailable", "The UID-correlated row has no unique visible content thumbnail.")
        control = controls[0]
    control_geometry = _rectangle(user, root, control)
    if not control.visibleRegion().contains(control.rect().center()):
        raise PreconditionError("move_row_clipped", "The observed native drag control's center must actually be visible.")
    return {"row": rows[0], "name": names[0], "label": label, "text": node.get_name(), "geometry": geometry,
            "row_geometry": _rectangle(user, root, rows[0]),
            "control": control, "control_geometry": control_geometry,
            "point": (control_geometry[0] + control_geometry[2] // 2, control_geometry[1] + control_geometry[3] // 2)}


class _DragEvents(QObject):
    def __init__(self, view, driver, source_row):
        super().__init__()
        self.view, self.driver, self.drop = view, driver, False
        self.events, self.pointer_events, self.native_started = [], [], 0
        self.wrapper = source_row.parentWidget()
        while self.wrapper is not None and self.wrapper is not view:
            if self.wrapper.metaObject().className() == "Alg::DragAndDropWidget":
                break
            self.wrapper = self.wrapper.parentWidget()
        self.signal = None
        if self.wrapper is not None and self.wrapper is not view and self.wrapper.metaObject().indexOfSignal("onDragStarted()") >= 0:
            self.signal = self.wrapper.onDragStarted
            self.signal.connect(self.started)
        QApplication.instance().installEventFilter(self)

    def started(self):
        self.native_started += 1
        self.driver.drag_observed.set()

    def eventFilter(self, receiver, event):
        if (event.type() in {QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease}
                and layer_drag._layer_owner(receiver) is self.view and len(self.pointer_events) < 32):
            # Read the native events that actually reached our panel. This is
            # observation only: do not synthesize a Qt drag when Windows input
            # failed to start one, or retain text from unrelated controls.
            position = event.position()
            self.pointer_events.append({"type": event.type().name,
                                        "receiver_class": receiver.metaObject().className(),
                                        "receiver_name": receiver.objectName(),
                                        "position": [position.x(), position.y()],
                                        "buttons": event.buttons().value,
                                        "spontaneous": event.spontaneous()})
        if event.type() in {QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop}:
            if layer_drag._layer_owner(receiver) is self.view and len(self.events) < 32:
                sender = event.source()
                self.events.append({"type": event.type().name, "receiver_class": receiver.metaObject().className(),
                                    "source_class": sender.metaObject().className() if sender is not None else None,
                                    "source_in_layer_view": layer_drag._layer_owner(sender) is self.view})
            if layer_drag._layer_owner(receiver) is self.view and layer_drag._layer_owner(event.source()) is self.view:
                self.driver.drag_observed.set()
                if event.type() == QEvent.Type.Drop:
                    self.drop = True
        return False

    def close(self):
        if self.signal is not None and shiboken6.isValid(self.wrapper):
            self.signal.disconnect(self.started)
        QApplication.instance().removeEventFilter(self)


def move(ctx, args):
    return _move(ctx, args["node"], args["group"], "inside")


def relative(ctx, args):
    return _move(ctx, args["node"], args["target"], args["where"])


def _drop_point(target, position, user, root):
    if position == "inside":
        rectangle = _rectangle(user, root, target["label"])
        clip = target["label"].visibleRegion().boundingRect()
        center = clip.center()
        if clip.isEmpty() or not target["label"].visibleRegion().contains(center):
            raise PreconditionError("move_drop_position_unavailable", "The UID-correlated destination label is clipped out of view.")
        return (rectangle[0] + round(center.x() * rectangle[2] / target["label"].width()),
                rectangle[1] + round(center.y() * rectangle[3] / target["label"].height()))
    rectangle = _rectangle(user, root, target["row"])
    label = _rectangle(user, root, target["label"])
    point = label[0] + label[2] // 2, rectangle[1] + (1 if position == "above" else rectangle[3] - 2)
    if not target["row"].visibleRegion().contains(target["row"].mapFromGlobal(QPoint(*point))):
        raise PreconditionError("move_drop_position_unavailable", "The exact native destination row edge must be visible; a clipped row is not an insertion point.")
    return point


def _move(ctx, node_ref, destination_ref, position):
    if os.name != "nt":
        raise PreconditionError("native_drag_platform", "This observed native layer-drag route requires Windows.")
    node = layers._node(ctx, node_ref, layerstack.LayerNode)
    group = layers._node(ctx, destination_ref, layerstack.GroupLayerNode if position == "inside" else layerstack.LayerNode)
    stack, uid, destination = node.get_stack(), node.uid(), group.uid()
    if group.get_stack().stack_id != stack.stack_id or destination in {n.uid() for n in layer_ui._subtree(node)}:
        raise PreconditionError("move_destination_invalid", "Use a different group in the same stack, outside the moved subtree.")
    root, (view, _) = ui._root(), ui._layer_view()
    if position != "inside" and root.devicePixelRatioF() != 1:
        raise PreconditionError("move_drop_profile_unavailable", "The observed above/below row-edge profile requires DPR 1.")
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition or QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PreconditionError("move_ui_context", "Use Edition mode without a modal dialog or popup.")
    user, _ = _api()
    region = _rectangle(user, root, view)
    _visible(user, root, view, region)
    before_tree = effect_move._tree(stack)
    roots = [n.uid() for n in layerstack.get_root_layer_nodes(stack)]
    nodes = [n for item in layerstack.get_root_layer_nodes(stack) for n in layer_ui._subtree(item)]
    destination_name = group.get_name()
    unique_destination_name = sum(item.get_name() == destination_name for item in nodes) == 1
    before_properties = _properties(ctx, nodes)
    old_parent = before_tree[uid]["parent"]
    expected_tree, expected_roots = copy.deepcopy(before_tree), list(roots)
    old_siblings = expected_roots if old_parent is None else expected_tree[old_parent]["children"]
    old_siblings.remove(uid)
    parent = destination if position == "inside" else before_tree[destination]["parent"]
    new_siblings = expected_roots if parent is None else expected_tree[parent]["children"]
    new_siblings.insert(0 if position == "inside" else new_siblings.index(destination) + (position == "below"), uid)
    expected_tree[uid]["parent"] = parent
    if expected_tree == before_tree and expected_roots == roots:
        return {"changed": False, "reason": "already_at_requested_position", "uid": uid, "parent_uid": parent}
    watch = history.Watch("layer_move_prepare", group=False)
    try:
        job = ctx.jobs.create("layer_move_into_group" if position == "inside" else "layer_move_relative",
                              operation="painter_layer_move_into_group" if position == "inside" else "painter_layer_move_relative")
    except Exception:
        watch.close()
        raise
    state = {"driver": None, "events": None, "cancel_requested": False, "timeout": False,
             "row_geometry_observations": []}
    job.start()
    timer = QTimer(root)
    timer.setSingleShot(True)

    def details():
        driver = state["driver"]
        return {"uid": uid, "previous_parent_uid": old_parent,
                "requested_group_uid": destination if position == "inside" else None,
                "destination_uid": destination, "requested_parent_uid": parent, "position": position,
                "route": "native_pointer_drag_of_UID_correlated_content_thumbnail", "changes_may_remain": driver is not None,
                "pointer": driver.result if driver else None, "automatic_rollback": False,
                "native_pointer_events": state["events"].pointer_events if state["events"] else [],
                "row_geometry_observations": state["row_geometry_observations"],
                "destination_name_unique": unique_destination_name,
                "raster_pixels_verified": False,
                "native_drag_events": state["events"].events if state["events"] else [],
                "native_drag_started_signals": state["events"].native_started if state["events"] else 0}

    def cleanup():
        timer.stop()
        timer.deleteLater()
        watch.close()
        driver = state["driver"]
        if driver is not None:
            driver.close()
            if driver.drag_observed.is_set() and not driver.done.is_set():
                QDrag.cancel()
                driver.cancel_sent.set()
        if state["events"] is not None:
            state["events"].close()

    def fail(exc):
        if job.state not in {"running", "queued", "cancelling"}:
            return
        driver = state["driver"]
        if driver is not None and driver.thread is not None and not driver.done.is_set():
            driver.cancel(getattr(exc, "code", type(exc).__name__))
            state["pending_error"] = exc
            return
        job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {**details(), "details": getattr(exc, "data", None)})

    def guard():
        if ctx.document_id != job.document or not project.is_open() or watch.user_input:
            raise PreconditionError("move_prepare_interrupted", "The document or user input changed during row correlation.")
        active = textureset.get_active_stack()
        if active is None or active.stack_id != stack.stack_id:
            raise PreconditionError("move_stack_changed", "The active native stack changed.")
        if effect_move._tree(stack) != before_tree:
            raise PreconditionError("move_tree_changed", "The native tree changed before pointer input.")
        _visible(user, root, view, region)

    def poll():
        if job.state not in {"running", "queued", "cancelling"}:
            return
        driver = state["driver"]
        if driver.cancelled.is_set() and driver.drag_observed.is_set() and not driver.cancel_sent.is_set():
            QDrag.cancel()
            driver.cancel_sent.set()
        if not driver.done.is_set():
            try:
                target = state["target"]
                if driver.pressed and not state["events"].drop:
                    if (not shiboken6.isValid(target["label"]) or not target["label"].isVisible()
                            or not shiboken6.isValid(target["name"]) or target["name"].property("text") != target["text"]):
                        driver.cancel("move_destination_row_changed")
                    else:
                        actual = _rectangle(user, root, target["label"] if position == "inside" else target["row"])
                        previous = target["drop_geometry"]
                        if actual != previous:
                            if len(state["row_geometry_observations"]) < 8 and actual not in [item["actual"] for item in state["row_geometry_observations"]]:
                                state["row_geometry_observations"].append({"before": previous, "actual": actual})
                            # Hiding the dragged row may remove the scrollbar.
                            # Keep the same UID-correlated live label, origin,
                            # height and actual hit point; only its width may
                            # change. Scrolling/rebinding still cancels input.
                            x, y = target["point"]
                            if (actual[:2] != previous[:2] or actual[3] != previous[3]
                                    or not actual[0] <= x < actual[0] + actual[2]
                                    or not actual[1] <= y < actual[1] + actual[3]):
                                # Re-identification after native auto-scroll is
                                # supported only by the same live row/name and
                                # a name unique across this native stack. A
                                # duplicate name must never retarget by text.
                                clip = target["label"].visibleRegion().boundingRect()
                                if (not unique_destination_name or root.devicePixelRatioF() != 1
                                        or not shiboken6.isValid(target["row"])
                                        or not target["row"].isAncestorOf(target["label"])
                                        or clip.isEmpty()):
                                    driver.cancel("move_destination_row_changed")
                                else:
                                    driver.update_destination(_drop_point(target, position, user, root))
            except Exception as exc:
                state["pending_error"] = exc
                driver.cancel("move_destination_observation_failed")
            QTimer.singleShot(15, poll)
            return
        try:
            after_tree = effect_move._tree(stack)
            current_roots = [n.uid() for n in layerstack.get_root_layer_nodes(stack)]
            current = [n for item in layerstack.get_root_layer_nodes(stack) for n in layer_ui._subtree(item)]
            evidence = {**details(), "actual_tree": after_tree, "actual_root_uids": current_roots}
            if state["cancel_requested"]:
                job.finish("cancelled", evidence)
                return
            if "pending_error" in state:
                raise state["pending_error"]
            if state["timeout"] or not driver.result.get("input_delivered") or not state["events"].drop:
                raise PainterError("native_move_not_completed", "The owned native pointer drag did not complete; inspect the retained native tree.", evidence)
            if ctx.document_id != job.document or after_tree != expected_tree or current_roots != expected_roots:
                raise PainterError("native_move_result_mismatch", "Native UIDs, group membership or sibling order differ from the requested movement.", evidence)
            # Painter expands a collapsed destination during a native drop.
            # Restore the recorded group display state before the full value
            # comparison instead of silently excluding it from preservation.
            restored_groups = []
            changed_groups = [item for item in current if isinstance(item, layerstack.GroupLayerNode)
                              and item.is_collapsed() != before_properties[item.uid()]["collapsed"]]
            if changed_groups:
                with layerstack.ScopedModification("Painter MCP: restore group collapse after layer move"):
                    for item in changed_groups:
                        item.set_collapsed(before_properties[item.uid()]["collapsed"])
                        restored_groups.append(item.uid())
            after_properties = _properties(ctx, current)
            if after_properties != before_properties:
                differences = [{"uid": key, "fields": sorted(field for field in before_properties[key]
                                if before_properties[key][field] != after_properties.get(key, {}).get(field))}
                               for key in before_properties if before_properties[key] != after_properties.get(key)]
                raise PainterError("native_move_properties_changed", "An existing node's native settings changed.",
                                   {**evidence, "changed_settings": differences[:32]})
            job.succeed({**details(), "changed": True, "parent_uid": parent,
                         "child_uids": [n.uid() for n in group.sub_layers()] if position == "inside" else None,
                         "sibling_uids": current_roots if parent is None else after_tree[parent]["children"],
                         "node": layers._snapshot(ctx, node, True),
                         "restored_group_display_uids": restored_groups,
                         "checks": {"same_native_uids": True, "exact_parent_and_order": True,
                                    "same_editable_and_instance_sources": True, "same_names_visibility_masks": True}})
        except Exception as exc:
            fail(exc)

    def start_pointer():
        if job.state != "running":
            return
        try:
            guard()
            current = _selected_row(stack, uid, view, root, user, source_control=True)
            previous, target = state["source"], state["target"]
            if (current["row"] is not previous["row"] or current["geometry"] != previous["geometry"]
                    or current["control"] is not previous["control"] or current["control_geometry"] != previous["control_geometry"]
                    or not shiboken6.isValid(target["name"]) or target["name"].property("text") != target["text"]
                    or _rectangle(user, root, target["label"]) != target["geometry"]):
                raise PreconditionError("move_rows_changed", "Both UID-correlated row labels must remain visible at their observed positions.")
            driver = PointerDrag(int(root.winId()), current["point"], target["point"], region, current["row_geometry"],
                                 QApplication.startDragDistance(), QApplication.startDragTime())
            state["driver"] = driver
            state["events"] = _DragEvents(view, driver, current["row"])
            watch.close()
            driver.start()
            QTimer.singleShot(15, poll)
        except Exception as exc:
            fail(exc)

    def remember_target():
        if job.state != "running":
            return
        try:
            guard()
            state["target"] = _selected_row(stack, destination, view, root, user)
            state["target"]["drop_geometry"] = (state["target"]["geometry"] if position == "inside"
                                                else state["target"]["row_geometry"])
            state["target"]["point"] = _drop_point(state["target"], position, user, root)
            layerstack.set_selected_nodes([layerstack.get_node_by_uid(uid)])
            QTimer.singleShot(80, start_pointer)
        except Exception as exc:
            fail(exc)

    def remember_source():
        if job.state != "running":
            return
        try:
            guard()
            state["source"] = _selected_row(stack, uid, view, root, user, source_control=True)
            layerstack.set_selected_nodes([layerstack.get_node_by_uid(destination)])
            QTimer.singleShot(80, remember_target)
        except Exception as exc:
            fail(exc)

    def prepare():
        if job.state != "running":
            return
        try:
            textureset.set_active_stack(stack)
            layerstack.set_selected_nodes([layerstack.get_node_by_uid(uid)])
            guard()
            QTimer.singleShot(80, remember_source)
        except Exception as exc:
            fail(exc)

    def cancel():
        state["cancel_requested"] = True
        if state["driver"] is not None:
            state["driver"].cancel()
        else:
            job.finish("cancelled", details())
        return True

    def deadline():
        state["timeout"] = True
        if state["driver"] is not None:
            state["driver"].cancel("deadline")
        else:
            fail(PainterError("move_deadline", "Layer row preparation exceeded ten seconds."))

    job.add_cleanup(cleanup)
    job.set_cancel(cancel)
    timer.timeout.connect(deadline)
    timer.start(10000)
    QTimer.singleShot(0, prepare)
    return job.accepted({"uid": uid, "destination_group_uid": destination if position == "inside" else None,
                         "destination_uid": destination, "position": position, "moves_visible_pointer": True})
