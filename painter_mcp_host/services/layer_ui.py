"""Semantic layer operations over observed Painter-owned Qt context commands."""
import shiboken6
from PySide6.QtCore import QTimer
from substance_painter import layerstack, source, project
from painter_mcp_contract.layer_ui import TOOLS
from ..errors import PainterError
from . import ui, layers


def _command(menu, text, shortcut):
    actions = [a for a in menu.actions() if a.text() == text and a.shortcut().toString() == shortcut]
    if len(actions) != 1 or not actions[0].isEnabled():
        raise PainterError("ui_command_unprobed", "The observed unique enabled layer command is unavailable.",
                           {"text": text, "shortcut": shortcut, "matches": len(actions)})
    return actions[0]


def _subtree(node):
    result, pending, seen = [], [node], set()
    while pending:
        current = pending.pop()
        uid = current.uid()
        if uid in seen:
            raise PainterError("invalid_native_tree", "Native node UID occurs twice in the subtree.")
        seen.add(uid)
        result.append(current)
        if isinstance(current, layerstack.GroupLayerNode):
            pending.extend(current.sub_layers())
        if isinstance(current, layerstack.LayerNode):
            pending.extend(current.content_effects())
            if current.has_mask():
                pending.extend(current.mask_effects())
    return result


def _source_uids(nodes):
    identifiers = set()
    for node in nodes:
        values = []
        if isinstance(node, source.SourceEditorMixin):
            if node.source_mode == source.SourceMode.Material:
                values.append(node.get_material_source())
            elif node.is_in_mask_stack():
                values.append(node.get_source(None))
            else:
                values.extend(node.get_source(channel) for channel in node.active_channels)
        elif isinstance(node, (layerstack.FilterEffectNode, layerstack.GeneratorEffectNode)):
            values.append(node.get_source())
        # Procedural image inputs are editable sources too. Distinct top-level
        # SBS UIDs alone cannot establish independence of their nested inputs.
        while values:
            value = values.pop()
            if value is None or value.uid() in identifiers:
                continue
            identifiers.add(value.uid())
            if isinstance(value, source.SourceSubstance):
                values.extend(value.get_source(identifier) for identifier in value.image_inputs)
    return identifiers


def _signature(nodes):
    def shape(node):
        children = [shape(n) for n in node.sub_layers()] if isinstance(node, layerstack.GroupLayerNode) else []
        content = [shape(n) for n in node.content_effects()] if isinstance(node, layerstack.LayerNode) else []
        mask = [shape(n) for n in node.mask_effects()] if isinstance(node, layerstack.LayerNode) and node.has_mask() else []
        background = (str(node.get_mask_background()), node.is_mask_enabled()) if isinstance(node, layerstack.LayerNode) and node.has_mask() else None
        return type(node).__name__, node.is_in_mask_stack(), background, tuple(children), tuple(content), tuple(mask)
    return shape(nodes[0])


def duplicate(ctx, args):
    original = layers._node(ctx, args["node"], layerstack.LayerNode)
    original_nodes = _subtree(original)
    signature = _signature(original_nodes)
    sources = _source_uids(original_nodes)
    if any(isinstance(node, layerstack.InstanceLayerNode) for node in original_nodes):
        from .layer_serialization import duplicate_group
        return duplicate_group(ctx, args, original, original_nodes, signature, sources)
    parent = original.get_parent()
    region = parent.sub_layers if parent is not None else lambda: layerstack.get_root_layer_nodes(original.get_stack())
    previous = {node.uid() for node in region()}

    def observed(menu, job, uid, stack):
        action = _command(menu, "레이어 복제", "Ctrl+D")
        action.trigger()
        if shiboken6.isValid(menu):
            menu.close()
        def completed():
            if job.state not in {"running", "queued"}:
                return
            created_uids = []
            try:
                if job.document != ctx.document_id:
                    raise PainterError("document_changed", "Document changed during duplication.")
                created = [node for node in region() if node.uid() not in previous]
                created_uids = [node.uid() for node in created]
                if len(created) != 1:
                    raise PainterError("duplicate_result_mismatch", "Expected exactly one independent copied layer root.",
                                       {"new_uids": [node.uid() for node in created]})
                clone = created[0]
                clone_nodes = _subtree(clone)
                if any(isinstance(node, layerstack.InstanceLayerNode) for node in clone_nodes):
                    raise PainterError("duplicate_result_is_instance", "Native result includes instance nodes.")
                clone_sources = _source_uids(clone_nodes)
                if _signature(clone_nodes) != signature or sources & clone_sources:
                    raise PainterError("duplicate_result_mismatch", "Copy has a different hierarchy or shared editable source UID.",
                                       {"shared_source_uids": sorted(sources & clone_sources)})
                if {node.uid() for node in original_nodes} & {node.uid() for node in clone_nodes}:
                    raise PainterError("duplicate_result_mismatch", "Copy shares an original subtree UID.")
                layerstack.get_node_by_uid(uid)  # The source must still exist.
                if "name" in args:
                    clone.set_name(args["name"])
                ctx.registry.evidence.add("painter_layer_duplicate")
                job.succeed({"original_uid": uid, "independent": True,
                             "checks": {"distinct_node_uids": True, "distinct_source_uids": True,
                                        "matching_node_types_and_masks": True, "native_instances": False},
                             "node": layers._snapshot(ctx, clone, True)})
            except Exception as exc:
                job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                         {"changes_may_remain": True, "original_uid": uid,
                          "created_root_uids": created_uids, "details": getattr(exc, "data", None)})
        _when_idle(job, completed)

    return ui.layer_context_menu(ctx, args, on_menu=observed, job_kind="layer_duplicate")


def _when_idle(job, callback):
    def schedule():
        try:
            project.execute_when_not_busy(callback)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {"changes_may_remain": True})
    QTimer.singleShot(0, schedule)


def register(registry):
    registry.add(TOOLS[0], duplicate)
