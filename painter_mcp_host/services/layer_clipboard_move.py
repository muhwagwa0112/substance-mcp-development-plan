"""Native cut/paste movement relative to an actual layer insertion target."""
import copy
import hashlib

import shiboken6
from PySide6.QtCore import QMimeData, QMetaObject, QTimer, Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QApplication
from substance_painter import layerstack, project, textureset, ui as painter_ui

from ..errors import PainterError, PreconditionError
from . import effect_move, history, layer_move, layer_ui, layers, recipe_cleanup, ui


def _clipboard_value(mime, save=False):
    copied = QMimeData() if save else None
    digest, size = hashlib.sha256(), 0
    if mime is None:
        return copied, digest.hexdigest()
    for name in sorted(mime.formats()):
        payload = bytes(mime.data(name))
        size += len(payload)
        if size > 16 * 1024 * 1024:
            raise PreconditionError("move_clipboard_too_large", "The clipboard exceeds this route's preservation limit.")
        digest.update(name.encode("utf-8") + b"\0" + len(payload).to_bytes(8, "little") + payload)
        if copied is not None:
            copied.setData(name, payload)
    if mime.hasImage():
        image = mime.imageData()
        if isinstance(image, QPixmap):
            image = image.toImage()
        if not isinstance(image, QImage) or image.isNull() or image.width() * image.height() > 4_000_000:
            raise PreconditionError("move_clipboard_image_unavailable", "The clipboard image cannot be preserved within the bounded profile.")
        image = image.convertToFormat(QImage.Format.Format_RGBA8888)
        digest.update(bytes(image.constBits()))
        if copied is not None:
            copied.setImageData(image.copy())
    return copied, digest.hexdigest()


def _portable(ctx, nodes):
    def convert(value):
        if isinstance(value, dict):
            if {"session", "document", "kind", "handle"} <= value.keys():
                kind, native = ctx.refs.objects[value["handle"]]
                if kind not in {"node", "source"}:
                    raise PreconditionError("cut_paste_reference_unavailable", "The native settings contain a reference without a supported UID kind.")
                return {"$native_ref": {"kind": kind, "uid": native.uid()}}
            return {key: convert(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [convert(item) for item in value]
        return value
    values = convert(layer_move._properties(ctx, nodes))
    for state in values.values():
        state["sources"] = sorted(state["sources"])
    return values


def _source_definitions(value, path=()):
    result = {}
    if isinstance(value, dict):
        if {"uid", "type", "ref"} <= value.keys() and value["ref"].get("$native_ref", {}).get("kind") == "source":
            result[path] = (value["uid"], value["type"])
        for key, item in value.items():
            result.update(_source_definitions(item, (*path, key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            result.update(_source_definitions(item, (*path, index)))
    return result


def _map_settings(value, nodes, sources):
    if isinstance(value, dict):
        if "$native_ref" in value:
            item = value["$native_ref"]
            mapping = nodes if item["kind"] == "node" else sources
            return {"$native_ref": {"kind": item["kind"], "uid": mapping.get(item["uid"], item["uid"])}}
        mapped = {key: _map_settings(item, nodes, sources) for key, item in value.items()}
        if {"uid", "type", "ref"} <= value.keys() and value["ref"].get("$native_ref", {}).get("kind") == "source":
            mapped["uid"] = sources.get(value["uid"], value["uid"])
        if type(value.get("instance_source")) is int:
            mapped["instance_source"] = nodes.get(value["instance_source"], value["instance_source"])
        if "sources" in value and isinstance(value["sources"], list) and all(type(item) is int for item in value["sources"]):
            mapped["sources"] = sorted(sources.get(item, item) for item in value["sources"])
        if "instances" in mapped:
            mapped["instances"] = sorted(mapped["instances"], key=repr)
        return mapped
    if isinstance(value, list):
        return [_map_settings(item, nodes, sources) for item in value]
    return value


def cut_paste_above(ctx, args):
    node = layers._node(ctx, args["node"], layerstack.LayerNode)
    before = layers._node(ctx, args["before"], layerstack.LayerNode)
    stack, uid, target_uid = node.get_stack(), node.uid(), before.uid()
    if before.get_stack().stack_id != stack.stack_id or target_uid in {n.uid() for n in layer_ui._subtree(node)}:
        raise PreconditionError("move_destination_invalid", "Choose another layer outside the moved subtree in the same stack.")
    view, _ = ui._layer_view()
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition or QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PreconditionError("move_ui_context", "Native layer movement requires Edition mode without a modal dialog or popup.")
    tree = effect_move._tree(stack)
    roots = [n.uid() for n in layerstack.get_root_layer_nodes(stack)]
    expected, expected_roots = copy.deepcopy(tree), list(roots)
    old_parent, new_parent = tree[uid]["parent"], tree[target_uid]["parent"]
    siblings = expected_roots if old_parent is None else expected[old_parent]["children"]
    siblings.remove(uid)
    destination = expected_roots if new_parent is None else expected[new_parent]["children"]
    destination.insert(destination.index(target_uid), uid)
    expected[uid]["parent"] = new_parent
    if expected == tree and expected_roots == roots:
        return {"changed": False, "uid": uid, "reason": "already_at_requested_position"}
    moved_ids = [n.uid() for n in layer_ui._subtree(node)]
    document_nodes = recipe_cleanup.document_nodes()
    dependents = recipe_cleanup._protected_dependencies(set(document_nodes) - set(moved_ids), set(moved_ids))
    if dependents:
        raise PreconditionError("cut_paste_external_dependents", "Native cut/paste replaces UIDs; external instance/anchor dependents must not be broken.", dependents)
    properties = _portable(ctx, document_nodes.values())
    clipboard = QApplication.clipboard()
    original_clipboard, _ = _clipboard_value(clipboard.mimeData(), save=True)
    watch = history.Watch("layer_move_cut_paste", group=False)
    try:
        job = ctx.jobs.create("layer_cut_paste_above")
    except Exception:
        watch.close()
        raise
    state = {"cut_triggered": False, "paste_triggered": False, "clipboard": None, "clipboard_restored": False}
    job.start()
    timer = QTimer(ui._root())
    timer.setSingleShot(True)

    def details():
        return {"uid": uid, "before_uid": target_uid, "previous_parent_uid": old_parent,
                "requested_parent_uid": new_parent, **state,
                "route": "native_attached_cut_and_paste_above_selected_layer", "automatic_rollback": False,
                "preserves_original_node_uids": False, "raster_pixels_verified": False,
                "changes_may_remain": state["cut_triggered"]}

    def restore_clipboard():
        if state["clipboard"] is not None:
            try:
                _, current = _clipboard_value(clipboard.mimeData())
                if current == state["clipboard"]:
                    clipboard.setMimeData(original_clipboard)
                    state["clipboard_restored"] = True
                else:
                    state["foreign_clipboard_preserved"] = True
            except Exception as exc:
                state["clipboard_restore_error"] = str(exc)

    def cleanup():
        timer.stop()
        timer.deleteLater()
        watch.close()
        if not state["clipboard_restored"]:
            restore_clipboard()

    def guard(selected=None):
        if ctx.document_id != job.document or not project.is_open() or watch.user_input:
            raise PreconditionError("move_interrupted", "The native document or user input changed during movement.")
        if (painter_ui.get_current_mode() != painter_ui.UIMode.Edition or QApplication.activeModalWidget()
                or QApplication.activePopupWidget() or not shiboken6.isValid(view) or not view.isVisible()):
            raise PreconditionError("move_ui_context", "The observed native layer panel is no longer available.")
        active = textureset.get_active_stack()
        if active is None or active.stack_id != stack.stack_id:
            raise PreconditionError("move_stack_changed", "The active stack changed during movement.")
        if selected is not None and [n.uid() for n in layerstack.get_selected_nodes(stack)] != [selected]:
            raise PreconditionError("move_selection_changed", "Native UID selection does not match the requested cut/paste target.")

    def fail(exc):
        if job.state in {"running", "queued", "cancelling"}:
            restore_clipboard()
            evidence = details()
            try:
                evidence.update(actual_tree=effect_move._tree(stack), actual_root_uids=[n.uid() for n in layerstack.get_root_layer_nodes(stack)])
            except Exception as read_error:
                evidence["readback_error"] = str(read_error)
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), evidence)

    def refresh():
        if not QMetaObject.invokeMethod(view, "updateContextMenuActions", Qt.ConnectionType.DirectConnection):
            raise PreconditionError("move_action_unavailable", "The observed public layer context refresh failed.")

    def completed():
        if job.state != "running":
            return
        try:
            guard()
            actual = effect_move._tree(stack)
            current_roots = [n.uid() for n in layerstack.get_root_layer_nodes(stack)]
            expected_siblings = expected_roots if new_parent is None else expected[new_parent]["children"]
            actual_siblings = current_roots if new_parent is None else actual[new_parent]["children"]
            replacement = actual_siblings[expected_siblings.index(uid)]
            copied_ids = [n.uid() for n in layer_ui._subtree(layerstack.get_node_by_uid(replacement))]
            if len(copied_ids) != len(moved_ids):
                raise PainterError("native_cut_paste_shape_mismatch", "The pasted subtree does not contain the same number of native nodes.")
            uid_map = dict(zip(moved_ids, copied_ids))
            mapped_tree = {}
            for key, entry in expected.items():
                mapped_tree[uid_map.get(key, key)] = {name: [uid_map.get(item, item) for item in value] if isinstance(value, list)
                    else uid_map.get(value, value) if name == "parent" else value for name, value in entry.items()}
            if actual != mapped_tree or current_roots != [uid_map.get(item, item) for item in expected_roots]:
                raise PainterError("native_cut_paste_structure_mismatch", "The pasted subtree, external UIDs or requested parent/order differ from native readback.")
            current = _portable(ctx, recipe_cleanup.document_nodes().values())
            source_map = {}
            for old, new in uid_map.items():
                old_sources, new_sources = _source_definitions(properties[old]), _source_definitions(current[new])
                if old_sources.keys() != new_sources.keys():
                    raise PainterError("native_cut_paste_source_mismatch", "The native source slots changed during cut/paste.")
                for path, (source_uid, source_type) in old_sources.items():
                    new_uid, new_type = new_sources[path]
                    if source_type != new_type or source_uid in source_map and source_map[source_uid] != new_uid:
                        raise PainterError("native_cut_paste_source_mismatch", "A native source type or shared source relationship changed.")
                    source_map[source_uid] = new_uid
            if len(set(source_map.values())) != len(source_map):
                raise PainterError("native_cut_paste_source_mismatch", "Different editable sources were merged by native cut/paste.")
            expected_properties = {uid_map.get(key, key): _map_settings(value, uid_map, source_map) for key, value in properties.items()}
            actual_properties = {key: _map_settings(value, {}, {}) for key, value in current.items()}
            if actual_properties != expected_properties:
                raise PainterError("native_cut_paste_properties_changed", "Native cut/paste changed an editable value, instance/anchor relationship, name, visibility or mask.")
            replaced = [(kind, str(old)) for kind, mapping in (("node", uid_map), ("source", source_map))
                        for old, new in mapping.items() if old != new]
            stale_handles = [ctx.refs.keys[key] for key in replaced if key in ctx.refs.keys]
            for handle in stale_handles:
                ctx.refs.remove({"handle": handle})
            restore_clipboard()
            ctx.registry.evidence.add("painter_layer_cut_paste_above")
            job.succeed({**details(), "changed": True, "replacement_uid": replacement, "uid_map": uid_map, "source_uid_map": source_map,
                         "old_references_invalidated": len(stale_handles), "node": layers._snapshot(ctx, layerstack.get_node_by_uid(replacement), True),
                         "checks": {"explicit_uid_replacement": True, "exact_parent_and_order": True, "matching_native_settings_and_links": True}})
        except Exception as exc:
            fail(exc)

    def paste():
        if job.state != "running":
            return
        try:
            guard(target_uid)
            _, current = _clipboard_value(clipboard.mimeData())
            if current != state["clipboard"]:
                raise PreconditionError("move_clipboard_changed", "The clipboard changed after the identified native cut; paste was not submitted.")
            refresh()
            action = layer_ui._command(view, "레이어 붙여넣기", "Ctrl+V")
            state["paste_triggered"] = True
            action.trigger()
            layer_ui._when_idle(job, completed)
        except Exception as exc:
            fail(exc)

    def after_cut():
        if job.state != "running":
            return
        try:
            guard()
            _, state["clipboard"] = _clipboard_value(clipboard.mimeData())
            target = layerstack.get_node_by_uid(target_uid)
            if (target.get_parent().uid() if target.get_parent() else None) != new_parent:
                raise PreconditionError("move_target_changed", "The actual insertion layer moved after cut.")
            layerstack.set_selected_nodes([target])
            QTimer.singleShot(100, paste)
        except Exception as exc:
            fail(exc)

    def cut():
        if job.state != "running":
            return
        try:
            guard(uid)
            if effect_move._tree(stack) != tree or [n.uid() for n in layerstack.get_root_layer_nodes(stack)] != roots:
                raise PreconditionError("move_tree_changed", "The native tree changed before cut; nothing was submitted.")
            refresh()
            action = layer_ui._command(view, "레이어 잘라내기", "Ctrl+X")
            state["cut_triggered"] = True
            action.trigger()
            layer_ui._when_idle(job, after_cut)
        except Exception as exc:
            fail(exc)

    def prepare():
        if job.state != "running":
            return
        try:
            guard()
            layerstack.set_selected_nodes([layerstack.get_node_by_uid(uid)])
            QTimer.singleShot(100, cut)
        except Exception as exc:
            fail(exc)

    def cancel():
        restore_clipboard()
        job.finish("cancelled", details())
        return True

    job.add_cleanup(cleanup)
    job.set_cancel(cancel)
    timer.timeout.connect(lambda: fail(PainterError("move_deadline", "The native cut/paste operation did not finish within ten seconds.")))
    timer.start(10000)
    QTimer.singleShot(0, prepare)
    return job.accepted({"uid": uid, "before_uid": target_uid, "uses_system_clipboard": True})
