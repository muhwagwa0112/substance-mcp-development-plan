"""Independent copies of groups whose instance sources are inside the group."""
from collections import Counter
from pathlib import Path
import tempfile
import time
import uuid

from PySide6.QtWidgets import QApplication
from substance_painter import layerstack, resource, ui as painter_ui
from ..errors import PainterError, PreconditionError
from . import layers, recipe_cleanup


def _resource_bindings(expected, actual):
    bindings = {}

    def visit(left, right):
        if isinstance(left, dict) and isinstance(right, dict):
            old_url, new_url = left.get("resource_url"), right.get("resource_url")
            if isinstance(old_url, str) and isinstance(new_url, str) and old_url != new_url:
                old_id, new_id = resource.ResourceID.from_url(old_url), resource.ResourceID.from_url(new_url)
                if not old_id.version or (old_id.name, old_id.version) != (new_id.name, new_id.version):
                    raise PainterError("duplicate_resource_binding_mismatch", "The copy changed a resource name/version; its different URL cannot be treated as a container relocation.")
                if old_url not in bindings:
                    original, copied = resource.Resource.retrieve(old_id), resource.Resource.retrieve(new_id)
                    if len(original) != 1 or len(copied) != 1:
                        raise PainterError("duplicate_resource_binding_mismatch", "Both versioned resource bindings must resolve to exactly one native resource.")
                    for native, identifier in ((original[0], old_id), (copied[0], new_id)):
                        resolved = native.identifier()
                        if (resolved.context, resolved.name, resolved.version) != (identifier.context, identifier.name, identifier.version):
                            raise PainterError("duplicate_resource_binding_mismatch", "Native resource readback differs from the requested versioned identifier.")
                    if original[0].type() != copied[0].type() or set(original[0].usages()) != set(copied[0].usages()):
                        raise PainterError("duplicate_resource_binding_mismatch", "The copied native resource type or usages changed.")
                    bindings[old_url] = {"original_url": old_url, "copied_url": new_url,
                                         "resource_name": old_id.name, "native_version": old_id.version,
                                         "native_bindings_resolved": True, "file_bytes_compared": False}
                elif bindings[old_url]["copied_url"] != new_url:
                    raise PainterError("duplicate_resource_binding_mismatch", "One original resource was rebound inconsistently inside the copy.")
            for key in left.keys() & right.keys():
                visit(left[key], right[key])
        elif isinstance(left, list) and isinstance(right, list):
            for a, b in zip(left, right):
                visit(a, b)

    visit(expected, actual)

    def rebind(value):
        if isinstance(value, dict):
            return {key: bindings[item]["copied_url"] if key == "resource_url" and isinstance(item, str) and item in bindings
                    else rebind(item) for key, item in value.items()}
        if isinstance(value, list):
            return [rebind(item) for item in value]
        return value

    return rebind(expected), list(bindings.values())


def _copied_properties(ctx, original, cloned, uid_map, baseline):
    from .layer_clipboard_move import _portable, _source_definitions, _map_settings
    actual = _portable(ctx, cloned)
    source_map = {}
    for old, new in uid_map.items():
        old_slots = _source_definitions(baseline[old])
        new_slots = _source_definitions(actual[new])
        if old_slots.keys() != new_slots.keys():
            raise PainterError("duplicate_source_values_mismatch", "The copied native source slots differ from the original.")
        for path, (old_uid, old_type) in old_slots.items():
            new_uid, new_type = new_slots[path]
            if old_type != new_type or (old_uid in source_map and source_map[old_uid] != new_uid):
                raise PainterError("duplicate_source_values_mismatch", "The copy changed a native source type or source sharing relationship.")
            source_map[old_uid] = new_uid
    if len(source_map) != len(set(source_map.values())) or set(source_map) & set(source_map.values()):
        raise PainterError("duplicate_source_values_mismatch", "Copied editable sources are shared with the original or merged.")
    expected = {}
    for old, value in baseline.items():
        mapped = _map_settings(value, uid_map, source_map)
        # Existing instances outside the copied subtree stay attached to the
        # original source; duplication must not invent corresponding copies.
        mapped["native_settings"]["instances"] = [item for item in mapped["native_settings"].get("instances", [])
            if item["$native_ref"]["uid"] in uid_map.values()]
        if "instances" not in value["native_settings"]:
            mapped["native_settings"].pop("instances", None)
        if old == original.uid():
            mapped["name"] = cloned[0].get_name()
        expected[uid_map[old]] = mapped
    normalized_actual = {key: _map_settings(value, {}, {}) for key, value in actual.items()}
    expected, resource_bindings = _resource_bindings(expected, normalized_actual)
    if normalized_actual != expected:
        raise PainterError("duplicate_native_values_mismatch", "The copied native parameters, blending, projection, geometry mask or references differ from the original.")
    return source_map, resource_bindings


def _instance_sources(nodes):
    return {node.uid(): layers._resolved_instance_source(node).uid() for node in nodes
            if isinstance(node, layerstack.InstanceLayerNode)}


def _anchors(nodes):
    return {node.uid(): Counter(value.anchor.uid() if value.anchor is not None else None
                               for value in recipe_cleanup._source_references(node))
            for node in nodes}


def duplicate_group(ctx, args, original, original_nodes, signature, source_uids):
    # Import at call time: the UI adapter supplies common native tree readers.
    from . import history, layer_ui
    from .layer_clipboard_move import _portable
    if not isinstance(original, layerstack.GroupLayerNode):
        raise PreconditionError("independent_instance_copy_unavailable",
                                "A single instance cannot be detached through smart-material group serialization.")
    original_uids = {node.uid() for node in original_nodes}
    instance_sources = _instance_sources(original_nodes)
    outside = {uid: target for uid, target in instance_sources.items() if target not in original_uids}
    if outside:
        raise PreconditionError("independent_instance_copy_unavailable",
                                "All instance sources must be contained in the copied group.",
                                {"external_instance_sources": outside})
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition:
        raise PreconditionError("edition_mode_required", "Group serialization requires Edition mode.")
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PreconditionError("modal_dialog", "Resolve the host modal/popup before duplication.")
    original_anchors = _anchors(original_nodes)
    original_properties = _portable(ctx, original_nodes)
    original_uid = original.uid()
    stack = original.get_stack()
    parent = original.get_parent()
    parent_uid = parent.uid() if parent is not None else None
    region = parent.sub_layers if parent is not None else lambda: layerstack.get_root_layer_nodes(stack)
    previous = [node.uid() for node in region()]
    name = args.get("name", original.get_name() + " copy")
    visible, collapsed = original.is_visible(), original.is_collapsed()
    deadline = ctx.request_deadline
    watch = history.Watch("layer_duplicate", group=False)
    native_count = watch.stack.count()
    try:
        job = ctx.jobs.create("layer_duplicate")
    except Exception:
        watch.close()
        raise
    job.add_cleanup(watch.close)
    job.start()
    created_uids = []
    imported_url = None
    insert_attempted = False

    def unchanged():
        if ctx.document_id != job.document or time.time() >= deadline:
            raise PainterError("document_or_deadline_changed", "The copy document or operation deadline changed.")
        if watch.user_input or watch.stack.index() != watch.index or watch.stack.count() != native_count:
            raise PainterError("copy_input_interrupted", "User input or intervening native history interrupted duplication.")
        if painter_ui.get_current_mode() != painter_ui.UIMode.Edition or QApplication.activeModalWidget() or QApplication.activePopupWidget():
            raise PainterError("copy_context_changed", "Native copy mode or modal/popup state changed.")
        current = layerstack.get_node_by_uid(original_uid)
        current_parent = current.get_parent()
        if current.get_stack().stack_id != stack.stack_id or (current_parent.uid() if current_parent else None) != parent_uid:
            raise PainterError("copy_context_changed", "The original group moved during duplication.")
        nodes = layer_ui._subtree(current)
        if ({node.uid() for node in nodes} != original_uids or layer_ui._signature(nodes) != signature
                or layer_ui._source_uids(nodes) != source_uids
                or _instance_sources(nodes) != instance_sources or _anchors(nodes) != original_anchors
                or _portable(ctx, nodes) != original_properties
                or [node.uid() for node in region()] != previous):
            raise PainterError("copy_context_changed", "The original group or its sibling region changed.")
        return current

    def run():
        nonlocal imported_url, insert_attempted
        if job.state not in {"queued", "running"}:
            return
        try:
            current = unchanged()
            # Export on disk and import into Session; never add to a user shelf
            # or touch the clipboard. The unique resource lives for this session.
            resource_name = "Painter_MCP_Copy_" + uuid.uuid4().hex
            with tempfile.TemporaryDirectory(prefix="painter-mcp-copy-") as directory:
                layerstack.export_as_smart_material(current, resource_name, directory)
                files = list(Path(directory).glob("*.spsm"))
                if len(files) != 1 or files[0].stat().st_size == 0:
                    raise PainterError("copy_serialization_failed", "Expected one nonempty native smart-material file.")
                unchanged()
                imported = resource.import_session_resource(str(files[0]), resource.Usage.SMART_MATERIAL,
                                                            name=resource_name)
                imported_url = imported.identifier().url()
                current = unchanged()
                insert_attempted = True
                with layerstack.ScopedModification("Painter MCP: duplicate closed instance group"):
                    clone = layerstack.insert_smart_material(layerstack.InsertPosition.above_node(current),
                                                            imported.identifier())
                    created_uids.append(clone.uid())
                    clone.set_name(name)
                    clone.set_visible(visible)
                    clone.set_collapsed(collapsed)
            if ctx.document_id != job.document or watch.user_input:
                raise PainterError("copy_context_changed", "The copy document or user input changed during insertion.")
            roots = [node.uid() for node in region()]
            expected_roots = list(previous)
            expected_roots.insert(expected_roots.index(original_uid), clone.uid())
            if roots != expected_roots:
                raise PainterError("duplicate_result_mismatch", "The native copy did not occupy the requested sibling position.")
            clone_nodes = layer_ui._subtree(clone)
            clone_uids = {node.uid() for node in clone_nodes}
            clone_sources = layer_ui._source_uids(clone_nodes)
            if (layer_ui._signature(clone_nodes) != signature or original_uids & clone_uids
                    or source_uids & clone_sources):
                raise PainterError("duplicate_result_mismatch", "The copied hierarchy/masks differ or editable UIDs are shared.",
                                   {"shared_source_uids": sorted(source_uids & clone_sources)})
            uid_map = {old.uid(): new.uid() for old, new in zip(original_nodes, clone_nodes)}
            expected_instances = {uid_map[uid]: uid_map[target] for uid, target in instance_sources.items()}
            if _instance_sources(clone_nodes) != expected_instances:
                raise PainterError("duplicate_instance_links_mismatch", "Instance sources were not rebound within the copied group.")
            expected_anchors = {uid_map[uid]: Counter({uid_map.get(target, target): count
                                                     for target, count in targets.items()})
                                for uid, targets in original_anchors.items()}
            if _anchors(clone_nodes) != expected_anchors:
                raise PainterError("duplicate_anchor_links_mismatch", "Internal anchor targets were not rebound, or external targets changed.")
            source_map, resource_bindings = _copied_properties(ctx, original, clone_nodes, uid_map, original_properties)
            current_nodes = layer_ui._subtree(layerstack.get_node_by_uid(original_uid))
            if (layer_ui._signature(current_nodes) != signature
                    or {node.uid() for node in current_nodes} != original_uids
                    or layer_ui._source_uids(current_nodes) != source_uids
                    or _instance_sources(current_nodes) != instance_sources or _anchors(current_nodes) != original_anchors):
                raise PainterError("copy_original_changed", "The original group changed during insertion.")
            if _portable(ctx, current_nodes) != original_properties:
                raise PainterError("copy_original_values_changed", "An original native parameter or reference changed during duplication.")
            ctx.registry.evidence.add("painter_layer_duplicate")
            job.succeed({"original_uid": original_uid, "independent": True,
                         "route": "python_smart_material_serialization",
                         "semantics": "Group instances retain links to corresponding new sources inside the clone; external anchor targets stay external.",
                         "session_resource_url": imported_url, "native_cancellation": False,
                         "uid_map": uid_map,
                         "source_uid_map": source_map,
                         "resource_bindings": resource_bindings,
                         "raster_pixels_verified": False,
                         "checks": {"distinct_node_uids": True, "distinct_source_uids": True,
                                    "matching_node_types_and_masks": True, "native_instances": True,
                                    "internal_instance_sources_rebound": True, "anchor_targets_preserved": True,
                                    "matching_native_parameters_and_settings": True,
                                    "original_native_values_unchanged": True},
                         "node": layers._snapshot(ctx, clone, True)})
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                     {"changes_may_remain": insert_attempted, "original_uid": original_uid,
                      "created_root_uids": created_uids, "session_resource_url": imported_url,
                      "details": getattr(exc, "data", None)})

    layer_ui._when_idle(job, run)
    return job.accepted({"original_uid": original_uid, "route": "python_smart_material_serialization",
                         "native_cancellation": False})
