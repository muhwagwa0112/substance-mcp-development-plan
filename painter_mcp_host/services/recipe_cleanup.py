"""Best-effort removal of recipe-owned nodes without deleting existing work."""
from substance_painter import layerstack, textureset, source
from . import layers


def document_nodes():
    nodes = {}
    for material in textureset.all_texture_sets():
        for stack in material.all_stacks():
            for root in layerstack.get_root_layer_nodes(stack):
                for node in layers._descendants(root):
                    nodes[node.uid()] = node
    return nodes


def insertion_nodes(result):
    if not isinstance(result, dict):
        return []
    data = result.get("data", {}).get("result", {}) if result.get("status") == "partial_failure" else result
    if not isinstance(data, dict):
        return []
    data = data.get("readable_state", data)
    if not isinstance(data, dict):
        return []
    nodes = data.get("nodes")
    if isinstance(nodes, list):
        return nodes
    single = data.get("node")
    if isinstance(single, dict) and "uid" in single:
        return [single]
    return []


def _sources(node):
    if isinstance(node, (layerstack.GeneratorEffectNode, layerstack.FilterEffectNode)):
        return [node.get_source()]
    if not isinstance(node, source.SourceEditorMixin):
        return []
    mode = node.source_mode
    if mode == source.SourceMode.Material:
        return [node.get_material_source()]
    if mode is None or node.is_in_mask_stack():
        return [node.get_source(None)]
    if mode != source.SourceMode.Split:
        raise ValueError("Unknown fill source mode; anchor dependencies cannot be determined.")
    return [node.get_source(channel) for channel in node.active_channels]


def _source_references(node):
    """Follow public procedural inputs without treating unreadable sources as absent."""
    pending = list(_sources(node))
    visited = set()
    while pending:
        value = pending.pop()
        if value is None:
            continue
        if isinstance(value, source.SourceReference):
            yield value
        elif isinstance(value, source.SourceSubstance):
            uid = value.uid()
            if uid in visited:
                continue
            visited.add(uid)
            pending.extend(value.get_source(identifier) for identifier in value.image_inputs)
        elif not isinstance(value, (source.SourceUniformColor, source.SourceBitmap,
                                    source.SourceFont, source.SourceVectorial)):
            raise TypeError("Unknown native source type; anchor dependencies cannot be determined.")


def _protected_dependencies(preexisting, created):
    protected = {}
    for uid, node in document_nodes().items():
        if uid not in preexisting:
            continue
        if isinstance(node, layerstack.InstanceLayerNode):
            original = layers._resolved_instance_source(node)
            if original is not None and original.uid() in created:
                protected.setdefault(original.uid(), []).append(uid)
        for value in _source_references(node):
            anchor = value.anchor
            if anchor is not None and anchor.uid() in created:
                protected.setdefault(anchor.uid(), []).append(uid)
    return protected


def surviving(ctx, records, document=None):
    if document is not None and ctx.document_id != document:
        return [{"step": item["step"], "uid": item["uid"], "state": "unobserved_document_changed"} for item in records]
    result = []
    seen = set()
    for item in records:
        if item["uid"] in seen:
            continue
        seen.add(item["uid"])
        try:
            node = layerstack.get_node_by_uid(item["uid"])
        except ValueError:
            continue
        result.append({**item, "ref": ctx.refs.put(node, "node", key=node.uid())})
    return result


def remove_created(ctx, roots, preexisting, document):
    """Only remove identified insertion roots and their new native descendants."""
    if ctx.document_id != document:
        return {"attempted": False, "deleted_uids": [], "errors": [{"code": "document_changed"}],
                "preexisting_edits_reverted": False, "_owned": []}
    root_steps = {item["uid"]: item["step"] for item in roots}
    owned, already_missing = {}, []
    for item in roots:
        try:
            root = layerstack.get_node_by_uid(item["uid"])
        except ValueError:
            already_missing.append(item["uid"])
            continue
        for node in layers._descendants(root):
            if node.uid() not in preexisting:
                owned.setdefault(node.uid(), {"step": root_steps.get(node.uid(), item["step"]), "uid": node.uid()})
    skipped, errors = [], []
    for item in reversed(roots):
        try:
            if ctx.document_id != document:
                raise RuntimeError("Document changed; recipe cleanup cannot target the new document.")
            ctx.require_idle()
            try:
                root = layerstack.get_node_by_uid(item["uid"])
            except ValueError:
                continue
            descendants = {node.uid() for node in layers._descendants(root)}
            existing = descendants & preexisting
            if existing:
                skipped.append({"uid": root.uid(), "reason": "contains_preexisting_nodes", "protected_uids": sorted(existing)})
                continue
            protected = _protected_dependencies(preexisting, set(owned))
            dependencies = {uid: protected[uid] for uid in descendants if uid in protected}
            if dependencies:
                skipped.append({"uid": root.uid(), "reason": "referenced_by_preexisting_nodes", "dependencies": dependencies})
                continue
            ctx.write_revision = ctx.revision
            result = layers.layer_delete(ctx, {"node": ctx.refs.put(root, "node", key=root.uid())})
            if result.get("status") == "partial_failure":
                errors.append({"uid": item["uid"], "result": result})
        except Exception as exc:
            errors.append({"uid": item["uid"], "error": {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}})
    return {"attempted": True, "skipped": skipped, "errors": errors, "already_missing_uids": sorted(set(already_missing)),
            "preexisting_edits_reverted": False, "preserved_preexisting_count": len(preexisting),
            "_owned": list(owned.values())}


def finish_cleanup(ctx, result, document):
    # Each removal has finalized its own native scope before this readback.
    owned = result.pop("_owned", [])
    remaining = surviving(ctx, owned, document)
    live = {item["uid"] for item in remaining}
    result["deleted_uids"] = sorted({item["uid"] for item in owned} - live)
    result["surviving_nodes"] = remaining
    return result
