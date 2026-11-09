"""Read bounded native Designer scene configuration; never apply XML as code.

The result describes a saved file. An optional completed Save Current State
job associates its write time/viewer with that file; neither is a live SDK
environment getter or proof of a GPU frame.
"""
import hashlib
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname
import xml.etree.ElementTree as ET

from substance_mcp_common.errors import PreconditionError


MAX_SCENE_BYTES = 2 * 1024 * 1024


class _SceneBuilder(ET.TreeBuilder):
    """Keep comments/PIs, including siblings outside the document element."""

    def __init__(self):
        super().__init__(insert_comments=True, insert_pis=True)
        self.depth = 0
        self.started = False
        self.before, self.after = [], []

    def start(self, tag, attrs):
        self.depth += 1
        self.started = True
        return super().start(tag, attrs)

    def end(self, tag):
        result = super().end(tag)
        self.depth -= 1
        return result

    def comment(self, text):
        if self.depth:
            return super().comment(text)
        (self.after if self.started else self.before).append(ET.Comment(text))

    def pi(self, target, text=None):
        if self.depth:
            return super().pi(target, text)
        (self.after if self.started else self.before).append(ET.ProcessingInstruction(target, text))

    def doctype(self, name, pubid, system):
        raise PreconditionError("scene_file_xml", "DTD and entity declarations are not accepted.")


def _read_scene(path):
    before = path.stat()
    if not 0 < before.st_size <= MAX_SCENE_BYTES:
        raise PreconditionError("scene_file_size", "The bounded scene reader accepts a nonempty file up to 2 MiB.")
    with path.open("rb") as stream:
        payload = stream.read(MAX_SCENE_BYTES + 1)
    if not 0 < len(payload) <= MAX_SCENE_BYTES:
        raise PreconditionError("scene_file_size", "The scene exceeds the 2 MiB bound.")
    # Also detect declarations in UTF-16/32; the parser target rejects DTDs
    # independently of the input encoding.
    declarations = payload.replace(b"\x00", b"").upper()
    if b"<!DOCTYPE" in declarations or b"<!ENTITY" in declarations:
        raise PreconditionError("scene_file_xml", "DTD and entity declarations are not accepted.")
    builder = _SceneBuilder()
    try:
        root = ET.fromstring(payload, parser=ET.XMLParser(target=builder))
    except (ET.ParseError, ValueError) as exc:
        raise PreconditionError("scene_file_xml", "The file is not valid native scene XML.") from exc
    version = root.findtext("settingsinfo/version")
    if root.tag != "root" or version != "10" or root.find("database/scene") is None:
        raise PreconditionError("scene_file_profile", "This reader supports the observed Designer native scene XML version 10.", {"version": version})
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise PreconditionError("scene_file_changed", "The native scene file changed while being read.")
    return payload, root, builder, after


def file_binding(adapter, raw, scene_path):
    result = {"raw": raw, "loader": None, "uri": None, "resolved_path": None}
    match = re.fullmatch(r"\[\(loaderType\)\(file\)\]\[\(file\)\((.+)\)\]", raw or "")
    if match is None:
        return {**result, "resolution": "unrecognized_or_nonfile_native_loader"}
    uri = match.group(1)
    result.update(loader="file", uri=uri)
    parts = urlsplit(uri)
    if parts.query or parts.fragment:
        return {**result, "resolution": "uri_query_or_fragment_not_resolved"}
    if parts.scheme == "sd-3dview-maps":
        from sd.api.sdapplication import SDApplicationPath
        root = (Path(adapter.app.getPath(SDApplicationPath.InstallationDir)) / "resources" / "view3d" / "maps").resolve()
        relative = unquote(parts.netloc + parts.path)
        path = (root / relative).resolve()
        if not relative or not path.is_relative_to(root):
            raise PreconditionError("scene_asset_alias_escape", "The native maps alias escapes the installed maps directory.")
        result["resolution"] = "Designer_v10_sd-3dview-maps_InstallationDir_resources_view3d_maps"
    elif parts.scheme == "file" and not parts.netloc:
        path = Path(url2pathname(parts.path)).resolve()
        result["resolution"] = "local_file_URI"
    elif Path(uri).is_absolute():
        path = Path(uri).resolve()
        result["resolution"] = "absolute_file_path"
    elif not parts.scheme and not parts.netloc:
        path = (scene_path.parent / uri).resolve()
        result["resolution"] = "relative_to_scene_file"
    else:
        return {**result, "resolution": "unresolved_native_alias_or_remote_URI"}
    return {**result, "resolved_path": str(path), "exists": path.is_file()}


def _one(parent, tag):
    matches = parent.findall(tag)
    if len(matches) != 1:
        raise PreconditionError("scene_bindings_ambiguous", "Expected exactly one native scene element: " + tag)
    return matches[0]


def _environment_nodes(root):
    settings = _one(root, "settingsinfo")
    version = _one(settings, "version")
    if version.text != "10" or len(version):
        raise PreconditionError("scene_file_profile", "Expected a plain native scene version 10.")
    database = _one(root, "database")
    textures = _one(database, "scene_textures")
    entities = _one(_one(database, "scene"), "entities")
    candidates = []
    for entity in entities:
        for display in entity.findall("components/display"):
            if display.find("panorama_texture") is not None or display.find("environment_texture") is not None:
                candidates.append((entity, display))
    if len(candidates) != 1:
        raise PreconditionError("scene_bindings_ambiguous", "Expected exactly one environment entity display.")
    entity, display = candidates[0]
    if sum(child.tag == entity.tag for child in entities) != 1:
        raise PreconditionError("scene_bindings_ambiguous", "The environment entity key is duplicated.")
    if _one(_one(entity, "components"), "display") is not display:
        raise PreconditionError("scene_bindings_ambiguous", "The environment display is ambiguous.")
    nodes = [("scene_textures/" + key, _one(textures, key)) for key in ("panorama", "environment")]
    nodes += [(entity.tag + "/display/" + key, _one(display, key))
              for key in ("panorama_texture", "environment_texture")]
    if any(len(node) or not node.text for _, node in nodes):
        raise PreconditionError("scene_bindings_malformed", "All four bindings must be nonempty plain text elements.")
    return nodes


def prepare_environment(adapter, args):
    """Prepare a separate native input file; never save/apply a live scene."""
    path = Path(adapter.file_path(args["path"], exists=True, suffix=".sbsscn")).resolve()
    output = Path(adapter.file_path(args["output_path"], suffix=".sbsscn"))
    source = Path(adapter.file_path(args["source_path"], exists=True)).resolve()
    if source.suffix.lower() not in (".hdr", ".exr"):
        raise PreconditionError("environment_file", "Select an existing HDR/EXR source file.")
    if output.resolve() == path or os.path.lexists(output):
        raise PreconditionError("scene_output_exists", "Output must be distinct and nonexistent, including symlinks.")
    if output.parent.resolve() != path.parent:
        raise PreconditionError("scene_output_directory", "Keep the prepared scene beside its source so unrelated relative asset references retain their meaning.")
    payload, root, builder, _ = _read_scene(path)
    nodes = _environment_nodes(root)
    originals = [{"scope": scope, **file_binding(adapter, node.text, path)} for scope, node in nodes]
    if not all(item["resolved_path"] and item.get("exists") for item in originals):
        raise PreconditionError("scene_bindings_unresolved", "All four original file bindings must resolve to existing files.",
                                {"bindings": originals})
    binding = "[(loaderType)(file)][(file)(" + source.as_uri() + ")]"
    for _, node in nodes:
        node.text = binding
    # No indentation or text normalization: only the four selected .text
    # values change. XML lexical formatting may change during serialization.
    prepared = (b'<?xml version="1.0" encoding="utf-8"?>\n'
                + b"".join(ET.tostring(node, encoding="utf-8") for node in (*builder.before, root, *builder.after)))
    if len(prepared) > MAX_SCENE_BYTES:
        raise PreconditionError("scene_file_size", "The prepared output exceeds the 2 MiB bound.")
    new_bindings = [{"scope": scope, **file_binding(adapter, node.text, output)} for scope, node in nodes]
    result = {"status": "prepared_not_applied", "path": str(path), "output_path": str(output),
              "source_path": str(source), "scene_version": "10", "source_bytes": len(payload),
              "output_bytes": len(prepared), "source_sha256": hashlib.sha256(payload).hexdigest(),
              "output_sha256": hashlib.sha256(prepared).hexdigest(),
              "source_hash_scope": "input_sbsscn_bytes", "original_bindings": originals,
              "new_bindings": new_bindings, "scope": "prepared_native_scene_file_only",
              "original_scene_written": False, "file_applied": False, "current_live_binding_verified": False,
              "gpu_effect_verified": False,
              "next_step": "Caller explicitly loads output_path using the existing native viewer action; then saves and reads back bindings separately."}
    descriptor, temporary = tempfile.mkstemp(prefix=".designer-scene-", suffix=".sbsscn", dir=output.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(prepared)
            stream.flush()
            os.fsync(stream.fileno())
        # Same-directory hard link publishes the complete file atomically and
        # fails if another writer creates output in the meantime. No fallback
        # to replace/copy: unsupported filesystems must fail closed.
        try:
            os.link(temporary, output)
        except FileExistsError as exc:
            raise PreconditionError("scene_output_exists", "Output already exists; it was not overwritten.") from exc
    finally:
        try:
            Path(temporary).unlink(missing_ok=True)
        except OSError as exc:
            result["temporary_cleanup_warning"] = {"path": temporary, "message": str(exc)}
    return result


def read_environment(adapter, args):
    path = Path(adapter.file_path(args["path"], exists=True))
    if path.suffix.lower() != ".sbsscn":
        raise PreconditionError("scene_file_type", "Read an explicit native .sbsscn scene configuration file.")
    payload, root, _, before = _read_scene(path)
    version = root.findtext("settingsinfo/version")
    entries = []
    for key in ("panorama", "environment"):
        entries.append({"scope": "scene_textures/" + key, **file_binding(adapter, root.findtext("database/scene_textures/" + key), path)})
    environments = []
    for entity in root.findall("database/scene/entities/*"):
        display = entity.find("components/display")
        if display is None or display.find("environment_texture") is None:
            continue
        identity = {"name": entity.findtext("name"), "entity_key": entity.tag}
        environments.append({**identity, "intensity": display.findtext("intensity"),
                             "rotation_angle": display.findtext("dome/rotation_angle"),
                             "visible": display.findtext("is_visible")})
        for key in ("panorama_texture", "environment_texture"):
            entries.append({"scope": entity.tag + "/display/" + key, **identity,
                            **file_binding(adapter, display.findtext(key), path)})
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise PreconditionError("scene_file_changed", "The native scene file changed while its bindings were being read.")
    expected = Path(adapter.file_path(args["expected_source_path"], exists=True)).resolve() if "expected_source_path" in args else None
    complete = len(environments) == 1 and len(entries) == 4 and all(e["resolved_path"] and e.get("exists") for e in entries)
    matched = complete and all(Path(e["resolved_path"]) == expected for e in entries) if expected is not None else None
    result = {"path": str(path), "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
              "scene_version": version, "bindings": entries, "environments": environments,
              "all_four_environment_bindings_resolved": complete,
              "expected_source_path": str(expected) if expected else None, "saved_bindings_match_expected_source": matched,
              "scope": "saved_native_scene_file_only", "current_live_binding_verified": False,
              "gpu_effect_verified": False, "file_applied_by_reader": False}
    if "save_job_id" in args:
        save = adapter.ctx.jobs.get(args["save_job_id"])
        data = save.data or {}
        if (save.kind != "designer_viewer_action" or save.state != "succeeded" or save.document != adapter.ctx.document_id
                or data.get("text") not in ("현재 상태 저장...", "Save Current State...", "Save current state...")
                or data.get("state", {}).get("kind") != "3d"):
            raise PreconditionError("scene_save_job_required", "Use this session's successful native 3D viewer Save Current State job.")
        if not save.created - 2 <= after.st_mtime <= save.updated + 2:
            raise PreconditionError("scene_file_outside_save_job", "The supplied file was not written during this native save job's time interval.")
        result.update(scope="saved_scene_file_and_completed_native_save_job_time_correlation",
                      save_job_id=save.id, saved_viewer=data["state"]["ref"], file_written_during_save_job=True,
                      file_path_correlation="explicit_caller_path_and_write_time; native_OS_dialog_filename_not_intercepted")
    return result
