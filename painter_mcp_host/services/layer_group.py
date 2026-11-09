"""Native grouping of existing layer UIDs; no copying or synthetic movement."""
import shiboken6
from PySide6.QtCore import QMetaObject, Qt, QTimer
from PySide6.QtWidgets import QApplication
from substance_painter import layerstack, project, textureset, ui as painter_ui
from painter_mcp_contract.layer_group import TOOLS
from ..errors import PainterError
from . import ui, layers, layer_ui, history


def _parent_uid(node):
    parent = node.get_parent()
    return parent.uid() if parent is not None else None


def group(ctx, args):
    nodes = [layers._node(ctx, ref, layerstack.LayerNode) for ref in args["nodes"]]
    uids = [node.uid() for node in nodes]
    if len(uids) != len(set(uids)):
        raise ValueError("Grouping requires distinct native layer UIDs.")
    stack = nodes[0].get_stack()
    parent = nodes[0].get_parent()
    parent_uid = parent.uid() if parent is not None else None
    if any(node.get_stack().stack_id != stack.stack_id or _parent_uid(node) != parent_uid for node in nodes):
        raise ValueError("Grouping requires sibling layers in the same native stack and parent.")
    view, _ = ui._layer_view()
    if (painter_ui.get_current_mode() != painter_ui.UIMode.Edition
            or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
        raise PainterError("ui_context_changed", "Native grouping requires Edition mode without a modal/popup.")
    if ui._public_slot(view, ui._LAYER_UPDATE_SLOT) is None:
        raise PainterError("ui_slot_unavailable", "Observed public layer context refresh is unavailable.")
    region = parent.sub_layers if parent is not None else lambda: layerstack.get_root_layer_nodes(stack)
    before = region()
    before_roots = [node.uid() for node in before]
    requested = set(uids)
    if not requested <= set(before_roots):
        raise ValueError("Requested UIDs are not all children of the observed parent.")
    expected_children = [uid for uid in before_roots if uid in requested]
    untouched_roots = [uid for uid in before_roots if uid not in requested]
    before_nodes = {node.uid(): node for root in before for node in layer_ui._subtree(root)}
    before_parents = {uid: _parent_uid(node) for uid, node in before_nodes.items()}
    before_instances = {uid: layers._resolved_instance_source(node).uid() for uid, node in before_nodes.items()
                        if isinstance(node, layerstack.InstanceLayerNode)}
    before_sources = {uid: layer_ui._source_uids([node]) for uid, node in before_nodes.items()}
    shapes = {node.uid(): layer_ui._signature(layer_ui._subtree(node)) for node in nodes}
    watch = history.Watch("layer_group", group=False)
    try:
        job = ctx.jobs.create("layer_group")
    except Exception:
        watch.close()
        raise
    job.start()
    state = {"triggered": False, "created_uids": [], "selection": []}
    timer = QTimer(ui._root())
    timer.setSingleShot(True)

    def data():
        return {"requested_uids": uids, "expected_child_uids": expected_children,
                "original_parent_uid": parent_uid, "native_command_triggered": state["triggered"],
                "route": "native_attached_layer_action",
                "created_root_uids": state["created_uids"], "changes_may_remain": True}

    def cleanup():
        timer.stop()
        timer.deleteLater()
        watch.close()

    def fail(exc):
        if job.state in {"running", "queued"}:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                     {**data(), "details": getattr(exc, "data", None)})

    def guard():
        if job.document != ctx.document_id or not project.is_open():
            raise PainterError("document_changed", "Document changed during native grouping.")
        if watch.user_input:
            raise PainterError("group_input_interrupted", "User input interrupted native grouping.")
        if textureset.get_active_stack().stack_id != stack.stack_id:
            raise PainterError("ui_stack_changed", "The active native stack changed during grouping.")
        selected = [node.uid() for node in layerstack.get_selected_nodes(stack)]
        if set(selected) != set(state["selection"]) or len(selected) != len(state["selection"]):
            raise PainterError("ui_selection_mismatch", "Native selection changed during grouping.")
        if (painter_ui.get_current_mode() != painter_ui.UIMode.Edition
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                or not shiboken6.isValid(view) or not view.isVisible() or not view.isEnabled()):
            raise PainterError("ui_context_changed", "Native grouping requires its Edition layer panel without another dialog.")
        for uid in uids:
            layerstack.get_node_by_uid(uid)

    def completed():
        if job.state not in {"running", "queued"}:
            return
        try:
            guard()
            current = region()
            created = [node for node in current if node.uid() not in before_roots]
            state["created_uids"] = [node.uid() for node in created]
            if len(created) != 1 or not isinstance(created[0], layerstack.GroupLayerNode):
                raise PainterError("group_result_mismatch", "Expected exactly one new native group root.")
            folder = created[0]
            actual_children = [node.uid() for node in folder.sub_layers()]
            if actual_children != expected_children:
                raise PainterError("group_result_mismatch", "Native group children do not preserve requested sibling order.",
                                   {"actual_child_uids": actual_children})
            if [node.uid() for node in current if node.uid() != folder.uid()] != untouched_roots:
                raise PainterError("group_result_mismatch", "Untouched native sibling order changed.")
            after_nodes = {node.uid(): node for root in current for node in layer_ui._subtree(root)}
            if set(after_nodes) != set(before_nodes) | {folder.uid()}:
                raise PainterError("group_result_mismatch", "Grouping lost or added existing subtree node UIDs.")
            for uid, old_parent in before_parents.items():
                expected = folder.uid() if uid in requested else old_parent
                if _parent_uid(after_nodes[uid]) != expected:
                    raise PainterError("group_result_mismatch", "A native node has an unexpected parent.", {"uid": uid})
            for uid, source_uid in before_instances.items():
                if layers._resolved_instance_source(after_nodes[uid]).uid() != source_uid:
                    raise PainterError("group_result_mismatch", "An existing instance source changed.", {"uid": uid})
            for uid, source_uids in before_sources.items():
                if layer_ui._source_uids([after_nodes[uid]]) != source_uids:
                    raise PainterError("group_result_mismatch", "An existing editable source UID changed.", {"uid": uid})
            for uid, shape in shapes.items():
                if layer_ui._signature(layer_ui._subtree(after_nodes[uid])) != shape:
                    raise PainterError("group_result_mismatch", "A selected subtree's types or masks changed.", {"uid": uid})
            if "name" in args:
                folder.set_name(args["name"])
            ctx.registry.evidence.add("painter_layer_group")
            job.succeed({"group": layers._snapshot(ctx, folder, True),
                         "route": "native_attached_layer_action",
                         "child_uids": actual_children, "original_parent_uid": parent_uid,
                         "checks": {"preserved_node_uids": True, "preserved_child_order": True,
                                    "preserved_other_parents": True, "preserved_instance_sources": True,
                                    "preserved_source_uids": True,
                                    "preserved_subtree_types_and_masks": True}})
        except Exception as exc:
            fail(exc)

    def trigger():
        if job.state not in {"running", "queued"}:
            return
        try:
            guard()
            if [node.uid() for node in region()] != before_roots or any(_parent_uid(node) != before_parents[uid] for uid, node in before_nodes.items()):
                raise PainterError("ui_stack_changed", "The native sibling/subtree structure changed before grouping.")
            if not QMetaObject.invokeMethod(view, "updateContextMenuActions", Qt.ConnectionType.DirectConnection):
                raise PainterError("ui_slot_unavailable", "Native group context refresh failed.")
            action = layer_ui._command(view, "레이어 그룹화", "Ctrl+G")
            guard()
            state["triggered"] = True
            action.trigger()
            state["selection"] = [node.uid() for node in layerstack.get_selected_nodes(stack)]
            layer_ui._when_idle(job, completed)
        except Exception as exc:
            fail(exc)

    def prepare():
        if job.state not in {"running", "queued"}:
            return
        try:
            if job.document != ctx.document_id or not project.is_open() or watch.user_input:
                raise PainterError("group_input_interrupted", "Document or user input changed before native grouping.")
            textureset.set_active_stack(stack)
            layerstack.set_selected_nodes([layerstack.get_node_by_uid(uid) for uid in expected_children])
            state["selection"] = expected_children
            guard()
            QTimer.singleShot(100, trigger)
        except Exception as exc:
            fail(exc)

    def cancel():
        job.finish("cancelled", data())
        return True

    job.add_cleanup(cleanup)
    job.set_cancel(cancel)
    timer.timeout.connect(lambda: fail(PainterError("group_deadline", "Native grouping did not finish within ten seconds.")))
    timer.start(10000)
    QTimer.singleShot(0, prepare)
    return job.accepted({"requested_uids": uids})


def register(registry):
    from . import effect_move, layer_flatten, layer_move, layer_clipboard_move
    registry.add(TOOLS[0], group)
    registry.add(TOOLS[1], effect_move.move)
    registry.add(TOOLS[2], layer_flatten.flatten)
    registry.add(TOOLS[3], layer_move.move)
    registry.add(TOOLS[4], layer_clipboard_move.cut_paste_above)
    registry.add(TOOLS[5], layer_move.relative)
