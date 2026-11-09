"""UV/position-to-viewport mapping over the actual open document mesh."""
import hashlib
import math
from pathlib import Path
import tempfile

from substance_painter import display, export, project
from ..errors import PainterError, PreconditionError
from .. import obj_geometry
from . import uv_coordinates, uv_affine


_MAX_MESH_BYTES = 32 * 1024 * 1024


def camera_state():
    camera = display.Camera.get_default_camera()
    return {"position": list(camera.position), "rotation": list(camera.rotation),
            "projection_type": camera.projection_type.name,
            "field_of_view": camera.field_of_view,
            "orthographic_height": camera.orthographic_height}


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _profile(camera):
    if camera["projection_type"] not in {"Orthographic", "Perspective"}:
        raise PreconditionError("mesh_uv_camera_profile_required",
                                "Mesh input requires an Orthographic or Perspective camera.",
                                {"observed_camera": camera})
    if any(not math.isfinite(value) for key in ("position", "rotation") for value in camera[key]):
        raise PreconditionError("mesh_uv_camera_invalid", "The camera pose must contain finite values.")
    if camera["projection_type"] == "Orthographic" and (not math.isfinite(camera["orthographic_height"]) or camera["orthographic_height"] <= 0):
        raise PreconditionError("mesh_uv_camera_invalid", "The orthographic camera height must be positive.")
    if camera["projection_type"] == "Perspective" and (not math.isfinite(camera["field_of_view"]) or not 0 < camera["field_of_view"] < 180):
        raise PreconditionError("mesh_uv_camera_invalid", "The camera field of view must be between 0 and 180 degrees.")


def _basis(camera):
    # Painter's XYZ Euler pose composes Rx*Ry*Rz. In particular, the SDK's
    # [90,180,-180] and [-90,0,0] representations must produce the same basis.
    # Qt's fromEulerAngles uses a different order and reverses that view.
    x, y, z = (math.radians(value) for value in camera["rotation"])
    sx, cx, sy, cy, sz, cz = math.sin(x), math.cos(x), math.sin(y), math.cos(y), math.sin(z), math.cos(z)
    return {"right": [cy * cz, cx * sz + sx * sy * cz, sx * sz - cx * sy * cz],
            "up": [-cy * sz, cx * cz - sx * sy * sz, sx * cz + cx * sy * sz],
            "forward": [-sy, sx * cy, -cx * cy]}


def document_mesh():
    """Snapshot the loaded mesh through the public exporter, not its source path."""
    option = export.MeshExportOption.BaseMesh if export.scene_is_triangulated() else export.MeshExportOption.TriangulatedMesh
    with tempfile.TemporaryDirectory(prefix="painter-mcp-mesh-") as folder:
        path = Path(folder) / "mesh.obj"
        native = export.export_mesh(str(path), option)
        if native.status != export.ExportStatus.Success or not path.is_file():
            raise PainterError("mesh_uv_export_failed", "The actual document mesh could not be exported.",
                               {"native_status": str(native.status), "message": native.message})
        if path.stat().st_size > _MAX_MESH_BYTES:
            raise PreconditionError("mesh_uv_mesh_too_large", "Mesh mapping is limited to a 32 MiB native OBJ snapshot.")
        payload = path.read_bytes()
        try:
            mesh = obj_geometry.parse_obj(payload.decode("utf-8-sig"))
        except (UnicodeError, ValueError) as exc:
            raise PreconditionError("mesh_uv_geometry_unsupported", str(exc)) from exc
    return mesh, {"source": "native_document_mesh_export", "option": option.name,
                  "sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload),
                  "triangle_count": len(mesh.triangles)}


def require_unchanged(snapshot, viewport=None, ctx=None, frame_attempt=None):
    if snapshot.get("viewport") == "2d":
        if viewport is None:
            raise PainterError("uv_viewport_required", "The mapped 2D viewport is required for the frame guard.")
        if snapshot["uv_frame"]["profile"] in {uv_affine.PROFILE, uv_affine.MASK_PROFILE}:
            uv_affine.require(ctx, viewport, mesh_sha=snapshot["mesh_snapshot"]["sha256"],
                              mask_target=snapshot["uv_frame"].get("mask_target"))
        else:
            uv_coordinates.require_unchanged(ctx, viewport, frame_attempt, snapshot["uv_frame"])
        if export.scene_has_tessellation() or project.get_scene_bounding_box().radius != snapshot["scene_radius"]:
            raise PainterError("mesh_uv_geometry_changed", "The mapped mesh scene/tessellation state changed before input.")
        return
    if (camera_state() != snapshot["camera"] or export.scene_has_tessellation()
            or project.get_scene_bounding_box().radius != snapshot["scene_radius"]):
        raise PainterError("mesh_uv_camera_changed", "The mapped camera or mesh tessellation state changed before input.")


def map_points(ctx, stack, viewport, points, face_indices=None, coordinate_space="mesh_uv", *, framed_2d=False, frame_attempt=None, calibrating=False, mask_target=None):
    if coordinate_space not in {"mesh_uv", "mesh_position"}:
        raise ValueError("Expected mesh_uv or mesh_position coordinates.")
    # The public default camera is the scene camera, not the TextureViewer
    # camera. Never apply its 3D projection to a 2D viewport, even if called
    # outside paint.stroke's preflight.
    is_2d = viewport.objectName() == "TextureViewer"
    if mask_target is not None and (not is_2d or framed_2d or calibrating or coordinate_space != "mesh_uv"):
        raise PreconditionError("uv_mask_mapping_context_unsupported", "Mask affine mapping is restricted to unframed 2D mesh_uv input with its separate exact-target calibration.")
    uv_frame = None
    if is_2d:
        if framed_2d:
            uv_frame = uv_coordinates.fit_mapping(ctx, viewport, frame_attempt)
        else:
            uv_affine.require(ctx, viewport, stack, mask_target=mask_target)
    camera = None if is_2d else camera_state()
    if camera is not None:
        _profile(camera)
    if export.scene_has_tessellation():
        raise PreconditionError("mesh_uv_tessellation_unsupported",
                                "Mesh input currently requires displacement/tessellation disabled.")
    if face_indices is not None and len(face_indices) != len(points):
        raise ValueError("Face indices must contain one exported face index for every mapped point.")
    mesh, mesh_snapshot = document_mesh()
    if len(mesh.triangles) * len(points) > 2_000_000:
        raise PreconditionError("mesh_uv_query_too_large", "Reduce the point count or mesh complexity; mapping is limited to two million triangle-point queries.")
    material = stack.material().original_name
    native_tiles = sorted((tile.u, tile.v) for tile in stack.material().all_uv_tiles()) if stack.material().has_uv_tiles() else None
    if is_2d and framed_2d and (native_tiles is None or (0, 0) not in native_tiles):
        raise PreconditionError("uv_frame_tiles_unprobed", "The observed 2D fit profile currently requires a UV-tile project containing tile 1001.")
    if is_2d and not framed_2d:
        uv_frame = uv_affine.require(ctx, viewport, stack, mesh_snapshot["sha256"], mask_target=mask_target)
    elif is_2d and not calibrating:
        uv_frame["calibration"] = uv_coordinates.require_calibration(ctx, viewport, stack, mesh_snapshot["sha256"])
    if calibrating:
        if not is_2d or not framed_2d or coordinate_space != "mesh_uv":
            raise PreconditionError("uv_frame_calibration_input_required", "Provisional calibration mapping requires framed 2D mesh_uv input.")
        uv_coordinates.require_calibration_points(points)
        uv_frame["provisional_for_calibration"] = True
    width, height = viewport.width(), viewport.height()
    scene_radius = project.get_scene_bounding_box().radius
    if not math.isfinite(scene_radius) or scene_radius <= 0:
        raise PreconditionError("mesh_uv_scene_scale_invalid", "The native scene radius must be positive.")
    surface_tolerance = max(1e-6, scene_radius * 1e-6)
    # In this native profile orthographic_height is normalized by scene
    # radius. Using it directly as OBJ world units gives the wrong zoom.
    height_world = camera["orthographic_height"] * scene_radius if camera else None
    basis = _basis(camera) if camera else None
    eye = camera["position"] if camera else None
    perspective = camera is not None and camera["projection_type"] == "Perspective"
    mapped, records = [], []
    for index, point in enumerate(points):
        face = face_indices[index] if face_indices is not None else None
        try:
            if coordinate_space == "mesh_position":
                candidates = obj_geometry.geometry_at_position(mesh, point, material, face, surface_tolerance)
            else:
                candidates = [{"uv": list(point), **item} for item in obj_geometry.geometry_at_uv(mesh, point, material, face)]
        except ValueError as exc:
            raise PreconditionError("mesh_geometry_lookup_invalid", str(exc), {"point_index": index}) from exc
        unique = []
        for candidate in candidates:
            # A triangulation diagonal can describe the same surface twice.
            # Coincident UV seams or different face normals are not equivalent.
            if not any(math.dist(candidate["position"], other["position"]) < 1e-6
                       and math.dist(candidate["normal"], other["normal"]) < 1e-6
                       and ((candidate["uv"] is None and other["uv"] is None)
                            or (candidate["uv"] is not None and other["uv"] is not None
                                and math.dist(candidate["uv"], other["uv"]) < 1e-8)) for other in unique):
                unique.append(candidate)
        if len(unique) != 1:
            raise PreconditionError(coordinate_space + ("_target_ambiguous" if unique else "_target_missing"),
                                    "Mesh input must resolve to one surface point on the target material; position input must lie on a native triangle. Use mesh_face_indices to resolve overlapping islands/surfaces.",
                                    {"point_index": index, "requested_point": list(point), "coordinate_space": coordinate_space,
                                     "surface_tolerance": surface_tolerance, "material": material,
                                     "candidate_face_indices": [item["face_index"] for item in unique]})
        candidate = unique[0]
        tile_matches = ([] if candidate["uv"] is None else
                        [(u, v) for u, v in (native_tiles if native_tiles is not None else [(0, 0)])
                         if u - 1e-8 <= candidate["uv"][0] <= u + 1 + 1e-8
                         and v - 1e-8 <= candidate["uv"][1] <= v + 1 + 1e-8])
        if len(tile_matches) != 1:
            raise PreconditionError("mesh_target_uv_unsupported" if not tile_matches else "mesh_uv_tile_ambiguous",
                                    "The target UV must resolve to one declared native tile. Choose a point away from a shared tile boundary.",
                                    {"point_index": index, "face_index": candidate["face_index"], "uv": candidate["uv"]})
        tile_u, tile_v = tile_matches[0]
        candidate["uv_tile"] = [tile_u, tile_v] if native_tiles is not None else None
        candidate["udim"] = 1001 + tile_u + 10 * tile_v if native_tiles is not None else None
        candidate["tile_uv"] = [candidate["uv"][0] - tile_u, candidate["uv"][1] - tile_v]
        if is_2d:
            if framed_2d and (tile_u, tile_v) != (0, 0):
                raise PreconditionError("uv_frame_tile_unprobed", "The fixed 2D profile is calibrated only for tile 1001; other UDIM tiles remain unsupported.",
                                        {"point_index": index, "uv_tile": [tile_u, tile_v]})
            screen = (uv_coordinates.map_uv if framed_2d else uv_affine.map_uv)(uv_frame, candidate["uv"])
            mapped.append(screen)
            records.append({"requested_point": list(point), **candidate, "viewport_point": screen})
            continue
        delta = [value - origin for value, origin in zip(candidate["position"], eye)]
        depth = _dot(delta, basis["forward"])
        horizontal, vertical = _dot(delta, basis["right"]), _dot(delta, basis["up"])
        if perspective:
            distance = math.hypot(*delta)
            direction = [value / distance for value in delta] if distance else [0, 0, 0]
            origin = eye
            visible_height = 2 * depth * math.tan(math.radians(camera["field_of_view"]) / 2)
        else:
            direction, distance = basis["forward"], depth
            origin = [eye[i] + horizontal * basis["right"][i] + vertical * basis["up"][i] for i in range(3)]
            visible_height = height_world
        if depth <= 1e-6 or _dot(candidate["normal"], direction) >= -1e-8:
            raise PreconditionError("mesh_uv_surface_not_facing_camera", "The surface point is behind the camera or on a back-facing surface.",
                                    {"point_index": index, "face_index": candidate["face_index"],
                                     "camera_basis": basis, "camera_space_depth": depth})
        # Include all materials in the depth query so another texture set
        # cannot silently occlude the target.
        hits = obj_geometry.ray_hits(mesh, origin, direction)
        depth_tolerance = max(1e-5, abs(distance) * 1e-6)
        if not hits or abs(hits[0]["distance"] - distance) > depth_tolerance:
            raise PreconditionError("mesh_uv_target_occluded", "Another surface occludes this point in the 3D viewport.",
                                    {"point_index": index, "face_index": candidate["face_index"]})
        # Face selection disambiguates lookup, but viewport input cannot force
        # Painter to pick one of two coincident surfaces. Every nearest hit
        # must belong to the same resolved surface candidates.
        surfaces = {(item["face_index"], item["triangle_index"]) for item in candidates}
        nearest = [hit for hit in hits if abs(hit["distance"] - distance) <= depth_tolerance]
        if any(hit["material"] != material or (hit["face_index"], hit["triangle_index"]) not in surfaces for hit in nearest):
            raise PreconditionError("mesh_target_pick_ambiguous", "Native viewport picking cannot force the requested face among coincident surfaces; choose a point away from the seam/overlap.",
                                    {"point_index": index, "face_index": candidate["face_index"],
                                     "nearest_faces": [{"face_index": hit["face_index"], "material": hit["material"]} for hit in nearest]})
        visible_width = visible_height * width / height
        local_x = width * (.5 + horizontal / visible_width)
        local_y = height * (.5 - vertical / visible_height)
        screen = [local_x / (width - 1), local_y / (height - 1)]
        if not all(0 <= value <= 1 for value in screen):
            raise PreconditionError("mesh_uv_target_offscreen", "The surface point is outside the observed 3D viewport.",
                                    {"point_index": index, "viewport_point": screen})
        mapped.append(screen)
        records.append({"requested_point": list(point), **candidate, "viewport_point": screen})
    result = {"coordinate_space": coordinate_space, "profile": uv_frame["profile"] if is_2d else "native_camera_perspective" if perspective else "native_camera_orthographic", "camera": camera,
                    "camera_basis": basis, "scene_radius": scene_radius,
                    "rotation_convention": None if is_2d else "Rx*Ry*Rz (Euler XYZ degrees)",
                    "orthographic_world_height": height_world if not perspective else None,
                    "viewport_size": [width, height], "material": material, "points": records,
                    "surface_tolerance": surface_tolerance if coordinate_space == "mesh_position" else None,
                    "mesh_snapshot": mesh_snapshot,
                    "uv_tiles": [list(tile) for tile in native_tiles] if native_tiles is not None else None,
                    "limitations": ["Tessellation/displacement must be disabled.",
                                    "Targets must have UVs in one declared tile; intervening surfaces along a stroke are governed by native viewport painting.",
                                    "Native mesh export has no cancellation; painting input can be cancelled after export."]}
    if is_2d:
        result.update(viewport="2d", uv_frame=uv_frame)
        if not framed_2d:
            result["limitations"].extend(["2D affine input requires a restored current-session native dot calibration; no frame/zoom command is sent.",
                                          "Targets must lie inside the measured screen hull; the fourth point verifies only that calibrated region.",
                                          "Real Painter user input, native view actions and viewport size/DPR changes invalidate the calibration.",
                                          "Native mesh/tile bindings and foreground are checked for every stroke; a direct arbitrary pan/zoom getter is unavailable.",
                                          "2D painting changes shared UV texture pixels and cannot isolate one 3D face among UV overlaps."])
            if mask_target is not None:
                result["limitations"].append("Mask uses only its separate restored native Mask calibration for this exact layer/effect UID; Content calibration and fixed F profiles do not authorize it.")
        else:
            result["limitations"].extend(["2D input requires frame_view:true, Windows Painter 12.1.5, 505x914 logical viewport pixels and DPR 1.",
                                          "Fresh native point/raster calibration in this session, document, viewport, stack, mesh snapshot and UV tile set is mandatory.",
                                          "The native U0/V0 axes and V1 grid must remain visible in the observed profile; arbitrary pan/zoom is unsupported.",
                                          "Only visible canvas points in tile 1001 are accepted; other UDIM tiles have no native calibration in this fixed frame.",
                                          "2D painting affects shared texture pixels and does not select a single 3D face among UV overlaps."])
    return mapped, result
