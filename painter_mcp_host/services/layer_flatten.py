"""Native FLATTEN_LAYER: retain the source and read the new bitmap Fill."""
import shiboken6
from PySide6.QtCore import QMetaObject, Qt, QTimer
from PySide6.QtWidgets import QApplication
from substance_painter import layerstack, project, source, textureset, ui as painter_ui

from ..errors import PreconditionError, PainterError
from . import ui, layers, layer_ui, history


def _parent(node):
    parent = node.get_parent()
    return parent.uid() if parent is not None else None


def _record(node):
    return {"parent": _parent(node), "name": node.get_name(), "visible": node.is_visible(),
            "shape": layer_ui._signature([node]), "sources": layer_ui._source_uids([node]),
            "instance_source": layers._resolved_instance_source(node).uid()
            if isinstance(node, layerstack.InstanceLayerNode) else None}


def flatten(ctx, args):
    original = layers._node(ctx, args["node"], layerstack.LayerNode)
    stack, uid = original.get_stack(), original.uid()
    current = original
    while current is not None:
        if not current.is_visible():
            raise PreconditionError("flatten_hidden_source", "The layer and its ancestor groups must be visible before native flattening.")
        current = current.get_parent()
    parent = original.get_parent()
    region = parent.sub_layers if parent is not None else lambda: layerstack.get_root_layer_nodes(stack)
    siblings = [node.uid() for node in region()]
    all_before = {node.uid(): _record(node) for root in layerstack.get_root_layer_nodes(stack)
                  for node in layer_ui._subtree(root)}
    view, _ = ui._layer_view()
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition or QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PreconditionError("flatten_ui_context", "Use the native Edition layer panel without another dialog or popup.")
    if ui._public_slot(view, ui._LAYER_UPDATE_SLOT) is None:
        raise PreconditionError("flatten_action_unavailable", "The observed native layer action refresh is unavailable.")
    watch = history.Watch("layer_flatten", group=False)
    try:
        job = ctx.jobs.create("layer_flatten")
    except Exception:
        watch.close()
        raise
    state = {"triggered": False, "created": []}
    timer = QTimer(ui._root())
    timer.setSingleShot(True)
    job.start()

    def outcome():
        return {"source_uid": uid, "native_command_triggered": state["triggered"],
                "created_root_uids": state["created"], "changes_may_remain": state["triggered"],
                "route": "native_FLATTEN_LAYER", "automatic_rollback": False}

    def cleanup():
        timer.stop()
        timer.deleteLater()
        watch.close()

    def fail(exc):
        if job.state in {"running", "queued"}:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                     {**outcome(), "details": getattr(exc, "data", None)})

    def guard():
        if job.document != ctx.document_id or not project.is_open():
            raise PreconditionError("document_changed", "The document changed during native flattening.")
        if watch.user_input:
            raise PainterError("flatten_input_interrupted", "User input interrupted native flattening.")
        active = textureset.get_active_stack()
        if active is None or active.stack_id != stack.stack_id:
            raise PainterError("flatten_stack_changed", "The active stack changed during native flattening.")
        if (not shiboken6.isValid(view) or not view.isVisible() or not view.isEnabled()
                or painter_ui.get_current_mode() != painter_ui.UIMode.Edition
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
            raise PainterError("flatten_ui_context", "The native layer panel context changed during flattening.")

    def completed():
        if job.state not in {"running", "queued"}:
            return
        try:
            guard()
            after_roots = list(region())
            created = [node for node in after_roots if node.uid() not in siblings]
            state["created"] = [node.uid() for node in created]
            if len(created) != 1 or not isinstance(created[0], layerstack.FillLayerNode):
                raise PainterError("flatten_result_unconfirmed", "Native flattening did not produce exactly one Fill layer.")
            result = created[0]
            expected = list(siblings)
            expected.insert(expected.index(uid), result.uid())
            if [node.uid() for node in after_roots] != expected or not result.is_visible():
                raise PainterError("flatten_result_unconfirmed", "The flattened Fill has an unexpected position or visibility.")
            generated = layer_ui._subtree(result)
            after = {node.uid(): _record(node) for root in layerstack.get_root_layer_nodes(stack)
                     for node in layer_ui._subtree(root)}
            if set(after) != set(all_before) | {node.uid() for node in generated}:
                raise PainterError("flatten_existing_tree_changed", "Flattening lost or unexpectedly added native nodes.")
            for old_uid, record in all_before.items():
                expected_record = {**record, "visible": False} if old_uid == uid else record
                if after[old_uid] != expected_record:
                    raise PainterError("flatten_existing_tree_changed", "An existing node changed beyond source visibility.", {"uid": old_uid})
            if result.source_mode != source.SourceMode.Split:
                raise PainterError("flatten_bitmap_sources_missing", "The flattened layer did not expose per-channel bitmap sources.")
            bitmaps = []
            for channel in result.active_channels:
                value = result.get_source(channel)
                if value is None:
                    continue
                if not isinstance(value, source.SourceBitmap):
                    raise PainterError("flatten_bitmap_source_unconfirmed", "A flattened channel is not a native bitmap source.")
                bitmaps.append({"channel": ctx.encode(channel), "source_uid": value.uid(),
                                "resource_url": value.resource_id.url(), "color_space": ctx.encode(value.get_color_space())})
            if not bitmaps:
                raise PainterError("flatten_bitmap_sources_missing", "Native flattening returned no populated bitmap channels.")
            if "name" in args:
                result.set_name(args["name"])
            ctx.registry.evidence.add("painter_layer_flatten")
            job.succeed({**outcome(), "source_retained": True, "source_visible": False,
                         "flattened": layers._snapshot(ctx, result, True), "bitmaps": bitmaps,
                         "checks": {"existing_node_uids_and_sources_preserved": True,
                                    "only_original_visibility_changed": True, "new_native_bitmap_fill": True},
                         "pixel_equivalence_verified": False,
                         "semantics": "native visible-channel flatten; source remains disabled, editable source structure is retained"})
        except Exception as exc:
            fail(exc)

    def trigger():
        if job.state not in {"running", "queued"}:
            return
        try:
            guard()
            if [node.uid() for node in region()] != siblings:
                raise PreconditionError("flatten_stack_changed", "Sibling order changed before flattening.")
            if [node.uid() for node in layerstack.get_selected_nodes(stack)] != [uid]:
                raise PreconditionError("flatten_selection_changed", "Native UID selection changed before flattening.")
            for old_uid, record in all_before.items():
                if _record(layerstack.get_node_by_uid(old_uid)) != record:
                    raise PreconditionError("flatten_stack_changed", "The source tree changed before flattening.")
            if not QMetaObject.invokeMethod(view, "updateContextMenuActions", Qt.ConnectionType.DirectConnection):
                raise PreconditionError("flatten_action_unavailable", "The native action refresh did not execute.")
            actions = [action for action in view.actions() if action.objectName() == "FLATTEN_LAYER"
                       and action.shortcut().toString() == "Ctrl+M" and action.isEnabled()]
            if len(actions) != 1:
                raise PreconditionError("flatten_action_unavailable", "Expected the observed unique enabled FLATTEN_LAYER action.")
            guard()
            state["triggered"] = True
            job.set_cancel(None)  # The native flatten operation is not cancellable.
            actions[0].trigger()
            layer_ui._when_idle(job, completed)
        except Exception as exc:
            fail(exc)

    def prepare():
        if job.state not in {"running", "queued"}:
            return
        try:
            if job.document != ctx.document_id or watch.user_input:
                raise PreconditionError("flatten_input_interrupted", "The document or user input changed before selection.")
            textureset.set_active_stack(stack)
            layerstack.set_selected_nodes([layerstack.get_node_by_uid(uid)])
            layerstack.set_selection_type(layerstack.get_node_by_uid(uid), layerstack.SelectionType.Content)
            guard()
            QTimer.singleShot(100, trigger)
        except Exception as exc:
            fail(exc)

    def cancel():
        job.finish("cancelled", outcome())
        return True

    job.add_cleanup(cleanup)
    job.set_cancel(cancel)
    timer.timeout.connect(lambda: fail(PainterError("flatten_deadline", "Native flatten did not finish within the requested timeout.")))
    timer.start(args.get("timeout_seconds", 120) * 1000)
    QTimer.singleShot(0, prepare)
    return job.accepted({"source_uid": uid, "source_is_retained": True})
