"""Reorder an existing effect through observed native layer-panel actions."""
import shiboken6
from PySide6.QtCore import QMetaObject, QTimer, Qt
from PySide6.QtWidgets import QApplication
from substance_painter import layerstack, project, textureset, ui as painter_ui

from ..errors import PainterError, PreconditionError
from . import history, layers, layer_ui, ui


_COMMANDS = {"up": ("효과를 위로 이동", "Alt+Up"),
             "down": ("효과를 아래로 이동", "Alt+Down"),
             "top": ("효과를 맨 위로 이동", "Alt+Shift+Up"),
             "bottom": ("효과를 맨 아래로 이동", "Alt+Shift+Down")}


def _tree(stack):
    result = {}
    for root in layerstack.get_root_layer_nodes(stack):
        for node in layer_ui._subtree(root):
            if len(result) >= 10000:
                raise PreconditionError("effect_move_stack_too_large", "Effect movement is limited to 10000 native nodes in one stack.")
            parent = node.get_parent()
            entry = {"parent": parent.uid() if parent else None, "type": type(node).__name__,
                     "mask_stack": node.is_in_mask_stack()}
            if isinstance(node, layerstack.GroupLayerNode):
                entry["children"] = [child.uid() for child in node.sub_layers()]
            if isinstance(node, layerstack.LayerNode):
                entry["content"] = [effect.uid() for effect in node.content_effects()]
                entry["mask"] = [effect.uid() for effect in node.mask_effects()] if node.has_mask() else []
            result[node.uid()] = entry
    return result


def move(ctx, args):
    effect = layers._node(ctx, args["node"], layerstack.EffectNode)
    owner, stack = effect.get_parent(), effect.get_stack()
    if not isinstance(owner, layerstack.LayerNode):
        raise PreconditionError("effect_move_parent_required", "The effect must belong to a native layer Content or Mask stack.")
    part = "mask" if effect.is_in_mask_stack() else "content"
    region = owner.mask_effects if part == "mask" else owner.content_effects
    before = [node.uid() for node in region()]
    if before.count(effect.uid()) != 1:
        raise PreconditionError("effect_move_stack_changed", "The requested effect UID does not occur exactly once in its native stack.")
    direction = args["direction"]
    index = before.index(effect.uid())
    destination = {"up": max(0, index - 1), "down": min(len(before) - 1, index + 1),
                   "top": 0, "bottom": len(before) - 1}[direction]
    view, _ = ui._layer_view()
    if (painter_ui.get_current_mode() != painter_ui.UIMode.Edition
            or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
        raise PreconditionError("effect_move_context_required", "Effect movement requires Edition mode without a Painter modal/popup.")
    if ui._public_slot(view, ui._LAYER_UPDATE_SLOT) is None:
        raise PreconditionError("ui_slot_unavailable", "The observed public layer-action refresh slot is unavailable.")
    expected = list(before)
    expected.insert(destination, expected.pop(index))
    before_tree = _tree(stack)
    roots = [node.uid() for node in layerstack.get_root_layer_nodes(stack)]
    subtree = [node for root in layerstack.get_root_layer_nodes(stack) for node in layer_ui._subtree(root)]
    sources = layer_ui._source_uids(subtree)
    expected_tree = {uid: dict(entry) for uid, entry in before_tree.items()}
    expected_tree[owner.uid()][part] = expected
    if destination == index:
        return {"changed": False, "reason": "already_at_requested_boundary", "uid": effect.uid(),
                "parent_uid": owner.uid(), "part": part, "before_order": before, "after_order": before,
                "node": layers._snapshot(ctx, effect, False)}
    watch = history.Watch("effect_move", group=False)
    try:
        job = ctx.jobs.create("effect_move")
    except Exception:
        watch.close()
        raise
    job.start()
    timer = QTimer()
    timer.setSingleShot(True)
    state = {"triggered": False, "selection_prepared": False}
    job.add_cleanup(watch.close)
    job.add_cleanup(timer.stop)
    job.add_cleanup(timer.deleteLater)

    def details():
        return {"uid": effect.uid(), "parent_uid": owner.uid(), "part": part, "direction": direction,
                "before_order": before, "expected_order": expected, "native_action_triggered": state["triggered"],
                "changes_may_remain": True}

    def guard():
        if ctx.document_id != job.document or not project.is_open() or watch.user_input:
            raise PainterError("effect_move_interrupted", "Document or user input changed during effect movement.")
        if (painter_ui.get_current_mode() != painter_ui.UIMode.Edition
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                or not shiboken6.isValid(view) or not view.isVisible()):
            raise PainterError("effect_move_context_changed", "The observed native layer panel context changed.")
        if textureset.get_active_stack().stack_id != stack.stack_id:
            raise PainterError("effect_move_stack_changed", "The active native stack changed.")
        if [node.uid() for node in layerstack.get_selected_nodes(stack)] != [effect.uid()]:
            raise PainterError("effect_move_selection_changed", "The exact effect UID is no longer selected.")

    def completed():
        if job.state != "running":
            return
        try:
            guard()
            if [node.uid() for node in layerstack.get_root_layer_nodes(stack)] != roots or _tree(stack) != expected_tree:
                raise PainterError("effect_move_result_mismatch", "Native order, UIDs or an unrelated parent/stack changed.")
            current = [node for root in layerstack.get_root_layer_nodes(stack) for node in layer_ui._subtree(root)]
            if layer_ui._source_uids(current) != sources:
                raise PainterError("effect_move_source_changed", "A native editable source UID changed during effect movement.")
            ctx.registry.evidence.add("painter_effect_move")
            job.succeed({**details(), "changed": True, "after_order": [node.uid() for node in region()],
                         "checks": {"preserved_node_uids": True, "preserved_parents_and_parts": True,
                                    "exact_native_order": True, "preserved_source_uids": True},
                         "node": layers._snapshot(ctx, layerstack.get_node_by_uid(effect.uid()), False)})
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), details())

    def run():
        try:
            if job.state != "running":
                return
            if not state["selection_prepared"]:
                textureset.set_active_stack(stack)
                layerstack.set_selected_nodes([effect])
                guard()
                state["selection_prepared"] = True
                timer.start(100)
                return
            guard()
            if not QMetaObject.invokeMethod(view, ui._LAYER_UPDATE_SLOT[:-2], Qt.ConnectionType.DirectConnection):
                raise PainterError("ui_slot_unavailable", "Native effect-action refresh failed.")
            text, shortcut = _COMMANDS[direction]
            matches = [action for action in view.actions() if action.text() == text and action.shortcut().toString() == shortcut]
            if len(matches) != 1 or not matches[0].isEnabled():
                raise PainterError("effect_move_action_unavailable", "The observed enabled native effect movement action is unavailable.")
            if _tree(stack) != before_tree:
                raise PainterError("effect_move_stack_changed", "The stack changed before the native action.")
            guard()
            state["triggered"] = True
            matches[0].trigger()
            project.execute_when_not_busy(completed)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), details())

    job.set_cancel(lambda: job.finish("cancelled", details()))
    timer.timeout.connect(run)
    timer.start(0)
    return job.accepted({"uid": effect.uid(), "part": part, "direction": direction})
