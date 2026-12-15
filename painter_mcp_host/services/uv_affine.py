"""Measured screen/UV affine transforms and their native input lifetime."""
import itertools
import math
import os
import weakref

import shiboken6
from PySide6.QtCore import QObject, QEvent
from PySide6.QtWidgets import QApplication, QAbstractItemView, QWidget
from substance_painter import application, event, textureset

from ..errors import PainterError, PreconditionError
from ..host_versions import require_supported


_PROOFS = weakref.WeakKeyDictionary()
_MASK_PROOFS = weakref.WeakKeyDictionary()
PROFILE = "native_raster_uv_affine"
MASK_PROFILE = "native_mask_raster_uv_affine"
RESOLUTION = 512
MAX_ERROR = 2 / RESOLUTION


def require_platform(operation="painter_uv_calibrate"):
    require_supported(application.version(), operation, current_os=os.name)


def binding(ctx, viewport, stack, mesh_sha):
    require_platform()
    if not stack.material().has_uv_tiles():
        raise PreconditionError("uv_affine_udim_required", "Native affine calibration requires a UV-tile stack.")
    tiles = tuple(sorted((tile.u, tile.v) for tile in stack.material().all_uv_tiles()))
    return (ctx.session_id, ctx.document_id, stack.stack_id, stack.material().original_name,
            tiles, mesh_sha, viewport.width(), viewport.height(), viewport.devicePixelRatioF())


def screen_points(points, viewport):
    if len(points) != 4:
        raise ValueError("Exactly four observed native viewport pixel points are required.")
    for point in points:
        if (len(point) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in point)
                or not 2 <= point[0] < viewport.width() - 2 or not 51 <= point[1] < viewport.height() - 2):
            raise ValueError("Calibration points must be finite logical viewport pixels inside the canvas, below its toolbar.")
    if any(math.dist(a, b) < 64 for a, b in itertools.combinations(points, 2)):
        raise ValueError("Observed calibration points must be at least 64 logical pixels apart.")
    a, b, c = points[:3]
    area = abs((b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0]))
    if area < viewport.width() * viewport.height() * .01:
        raise ValueError("The first three observed points must span at least one percent of the viewport double-area.")


def _tile_layout(info, expected_tiles, width, height):
    tiles = info.get("tiles") or []
    if [x["uv_tile"] for x in tiles] != expected_tiles:
        raise PainterError("uv_affine_raster_invalid", "Native tile identities, resolution or decoded byte layout changed.")
    layout = []
    for item in tiles:
        ch = int(item.get("channels") or 4)
        bd = int(item.get("bit_depth") or (16 if item.get("sample_type") == "uint16" else 8))
        if ch not in (1, 2, 3, 4) or bd not in (8, 16):
            raise PainterError("uv_affine_raster_invalid", "Unsupported canonical pixel layout for UV calibration.")
        bpp = ch * (bd // 8)
        layout.append((ch, bd, bpp, width * height * bpp))
    return layout


def changed_pixel_indices(before, after, before_info, after_info, width, height, expected_tiles):
    """Compare canonical multi-tile rasters preserving 1/2/3/4 channels and 8/16-bit precision."""
    b_info = before_info if before_info is not None else after_info
    b_layout = _tile_layout(b_info, expected_tiles, width, height)
    a_layout = _tile_layout(after_info, expected_tiles, width, height)
    if len(before) != sum(x[3] for x in b_layout) or len(after) != sum(x[3] for x in a_layout):
        raise PainterError("uv_affine_raster_invalid", "Native tile identities, resolution or decoded byte layout changed.")
    pixels_per_tile = width * height
    changed = []
    b_off = a_off = 0
    for t_idx, ((b_ch, b_bd, b_bpp, b_len), (a_ch, a_bd, a_bpp, a_len)) in enumerate(zip(b_layout, a_layout)):
        b_slice = memoryview(before)[b_off:b_off + b_len]
        a_slice = memoryview(after)[a_off:a_off + a_len]
        b_off += b_len
        a_off += a_len
        base_px = t_idx * pixels_per_tile
        if b_slice == a_slice and b_ch == a_ch and b_bd == a_bd:
            continue
        if b_ch == a_ch and b_bd == a_bd:
            bpp = b_bpp
            b_bytes = bytes(b_slice)
            a_bytes = bytes(a_slice)
            for p in range(pixels_per_tile):
                o = p * bpp
                if b_bytes[o:o + bpp] != a_bytes[o:o + bpp]:
                    changed.append(base_px + p)
        elif b_bd == a_bd and {b_ch, a_ch} in ({3, 4}, {1, 2}):
            # Compare RGB vs RGBA (or L vs LA) with opaque default alpha so opaque channel stripping is lossless.
            opaque = b"\xff" if b_bd == 8 else b"\xff\xff"
            b_bytes = bytes(b_slice)
            a_bytes = bytes(a_slice)
            for p in range(pixels_per_tile):
                bp = b_bytes[p * b_bpp:(p + 1) * b_bpp]
                ap = a_bytes[p * a_bpp:(p + 1) * a_bpp]
                if b_ch < a_ch:
                    bp = bp + opaque
                else:
                    ap = ap + opaque
                if bp != ap:
                    changed.append(base_px + p)
        else:
            raise PainterError("uv_affine_raster_invalid", "Native tile channel count or bit depth changed incompatibly.")
    return changed


def changed_dot(before, after, info, expected_tiles, *, raster_scope="composed_stack_channel", before_info=None):
    if (raster_scope not in {"composed_stack_channel", "composed_layer_mask", "layer_mask"}
            or info.get("raster_scope") != raster_scope or info.get("width") != RESOLUTION
            or info.get("height") != RESOLUTION):
        raise PainterError("uv_affine_raster_invalid", "Native tile identities, resolution or decoded byte layout changed.")
    changed = changed_pixel_indices(before, after, before_info, info, RESOLUTION, RESOLUTION, expected_tiles)
    if not 3 <= len(changed) <= 128:
        raise PainterError("uv_affine_dot_unmeasurable", "A probe must change 3..128 decoded pixels in exactly one compact native component.", {"changed_pixels": len(changed)})
    pixels = {(p // (RESOLUTION*RESOLUTION), p % RESOLUTION, (p // RESOLUTION) % RESOLUTION) for p in changed}
    first = next(iter(pixels))
    visited, pending = {first}, [first]
    while pending:
        tile, x, y = pending.pop()
        for dx, dy in itertools.product((-1, 0, 1), repeat=2):
            other = (tile, x+dx, y+dy)
            if other in pixels and other not in visited:
                visited.add(other)
                pending.append(other)
    xs, ys = [p[1] for p in pixels], [p[2] for p in pixels]
    if visited != pixels or max(xs)-min(xs) > 12 or max(ys)-min(ys) > 12:
        raise PainterError("uv_affine_dot_unmeasurable", "The native change is not exactly one compact dot in one UV tile.")
    tile = expected_tiles[first[0]]
    return {"uv": [tile[0]+(sum(xs)/len(xs)+.5)/RESOLUTION,
                   tile[1]+1-(sum(ys)/len(ys)+.5)/RESOLUTION],
            "uv_tile": tile, "udim": 1001+tile[0]+10*tile[1], "changed_pixels": len(pixels),
            "bbox": [min(xs), min(ys), max(xs), max(ys)]}


def _apply(matrix, point):
    return [row[0]*point[0]+row[1]*point[1]+row[2] for row in matrix]


def fit(samples):
    p, q, r = [sample["screen_pixel"] for sample in samples[:3]]
    dx1, dy1, dx2, dy2 = q[0]-p[0], q[1]-p[1], r[0]-p[0], r[1]-p[1]
    det = dx1*dy2-dx2*dy1
    if abs(det) < 1e-8:
        raise PainterError("uv_affine_singular", "Native screen samples are collinear.")
    matrix = []
    for axis in (0, 1):
        a, b, c = [sample["uv"][axis] for sample in samples[:3]]
        x, y = ((b-a)*dy2-(c-a)*dy1)/det, (dx1*(c-a)-dx2*(b-a))/det
        matrix.append([x, y, a-x*p[0]-y*p[1]])
    a, b, c = matrix[0]
    d, e, f = matrix[1]
    determinant = a*e-b*d
    if not all(math.isfinite(x) for row in matrix for x in row) or abs(determinant) < 1e-12:
        raise PainterError("uv_affine_singular", "Measured native UV samples do not define an invertible affine mapping.")
    inverse = [[e/determinant, -b/determinant, (b*f-e*c)/determinant],
               [-d/determinant, a/determinant, (d*c-a*f)/determinant]]
    residual = max(math.dist(_apply(matrix, s["screen_pixel"]), s["uv"]) for s in samples[:3])
    fourth = math.dist(_apply(matrix, samples[3]["screen_pixel"]), samples[3]["uv"])
    if residual > 1e-8 or fourth > MAX_ERROR:
        raise PainterError("uv_affine_fourth_point_mismatch", "The independent fourth native dot does not confirm the fitted affine transform.",
                           {"fit_residual_texels": residual*RESOLUTION, "fourth_error_texels": fourth*RESOLUTION})
    return {"profile": PROFILE, "screen_to_uv": matrix, "uv_to_screen": inverse,
            "fit_residual_texels": residual*RESOLUTION, "fourth_error_texels": fourth*RESOLUTION,
            "maximum_fourth_error_texels": MAX_ERROR*RESOLUTION, "samples": samples,
            "valid_screen_hull": _hull([sample["screen_pixel"] for sample in samples])}


def _cross(o, a, b):
    return (a[0]-o[0])*(b[1]-o[1])-(a[1]-o[1])*(b[0]-o[0])


def _hull(points):
    ordered = sorted(tuple(p) for p in points)
    chains = []
    for values in (ordered, ordered[::-1]):
        chain = []
        for p in values:
            while len(chain) >= 2 and _cross(chain[-2], chain[-1], p) <= 0:
                chain.pop()
            chain.append(p)
        chains.append(chain[:-1])
    return [list(p) for chain in chains for p in chain]


class InputLifetime(QObject):
    """Observe input and the public native texture-set selection model."""
    def __init__(self, ctx, viewport):
        super().__init__()
        from . import ui
        self.ctx, self.root, self.viewport = ctx, ui._root(), viewport
        self.reason, self.closed = None, False
        self.stack_id = textureset.get_active_stack().stack_id
        self.connections, self.unbinds = [], []
        self.actions = list(viewport.actions())
        try:
            panels = [w for w in self.root.findChildren(QWidget)
                      if w.objectName() == "TextureSetsView" and w.metaObject().className() == "Alg::TextureSetsView"]
            views = [v for p in panels for v in p.findChildren(QAbstractItemView)
                     if v.metaObject().className() == "Alg::TreeView"]
            if len(panels) != 1 or len(views) != 1:
                raise PreconditionError("uv_affine_selection_model_unavailable", "Expected the observed native TextureSetsView/Alg::TreeView selection model.")
            self.texture_view = views[0]
            self.selection = self.texture_view.selectionModel()
            self.model = self.texture_view.model()
            if (self.selection is None or self.model is None or self.selection.model() is not self.model
                    or self.selection.metaObject().className() != "Alg::SelectionModel"):
                raise PreconditionError("uv_affine_selection_model_unavailable", "The observed public texture-set selection model is unavailable.")
            for signal in (self.selection.selectionChanged, self.selection.currentChanged, self.selection.modelChanged,
                           self.model.modelReset, self.model.layoutChanged, self.model.rowsInserted, self.model.rowsRemoved):
                self._connect(signal, self.texture_selection_changed)
            for action in self.actions:
                self._connect(action.triggered, self.view_action)
            for native_event in (event.ProjectEditionLeft, event.ProjectAboutToClose, event.CameraPropertiesChanged):
                self.unbinds.append(ctx.events.bind(native_event, self.native_context_changed))
            self.unbinds.append(ctx.events.bind(event.LayerStacksModelDataChanged, self.check_native_stack))
            QApplication.instance().installEventFilter(self)
        except Exception:
            self.close()
            raise

    def _connect(self, signal, callback):
        connection = signal.connect(callback)
        self.connections.append(connection)

    def expire(self, reason):
        if self.reason is None:
            self.reason = reason

    def texture_selection_changed(self, *_):
        # Latch the transition even if the active stack subsequently returns to
        # the same ID. This is the real 12.1.5 TextureSetsView model, not Layers.
        self.expire("native_texture_set_selection_or_model_changed")

    def native_context_changed(self, native):
        self.expire("native_" + type(native).__name__)

    def check_native_stack(self, _=None):
        if self.closed or self.reason is not None:
            return
        try:
            if (not shiboken6.isValid(self.texture_view) or not shiboken6.isValid(self.selection)
                    or not shiboken6.isValid(self.model) or self.texture_view.model() is not self.model
                    or self.texture_view.selectionModel() is not self.selection
                    or textureset.get_active_stack().stack_id != self.stack_id):
                self.expire("native_texture_set_selection_or_model_changed")
        except (RuntimeError, ValueError):
            self.expire("native_texture_set_context_unavailable")

    def view_action(self, _checked=False):
        self.expire("native_viewport_action")

    def eventFilter(self, receiver, event):
        if self.closed:
            return False
        if receiver is self.viewport and event.type() in {QEvent.Type.Resize, QEvent.Type.Hide, QEvent.Type.Destroy,
                                                       QEvent.Type.ActionAdded, QEvent.Type.ActionRemoved}:
            self.expire("viewport_geometry_actions_or_lifetime_changed")
        if event.spontaneous() and event.type() in {QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
                QEvent.Type.TabletPress, QEvent.Type.KeyPress, QEvent.Type.Wheel, QEvent.Type.NativeGesture, QEvent.Type.TouchBegin}:
            from .paint_layer_raster import _parented_to
            modal = QApplication.activeModalWidget()
            if (not shiboken6.isValid(self.root)
                    or isinstance(receiver, QWidget) and _parented_to(receiver, self.root)
                    or receiver is self.root.windowHandle()
                    or modal is not None and _parented_to(modal, self.root) and receiver is modal.windowHandle()):
                self.expire("native_user_input")
        return False

    def close(self):
        if self.closed:
            return
        self.closed = True
        QApplication.instance().removeEventFilter(self)
        failures = []
        for cleanup in self.unbinds:
            try:
                cleanup()
            except Exception as exc:
                failures.append(str(exc))
        self.unbinds.clear()
        for connection in self.connections:
            try:
                QObject.disconnect(connection)
            except RuntimeError as exc:
                failures.append(str(exc))
        self.connections.clear()
        self.deleteLater()
        if failures:
            raise PainterError("uv_affine_watch_cleanup_failed", "Native affine observer cleanup was incomplete.", {"errors": failures})


def invalidate(ctx):
    errors = []
    for table in (_PROOFS, _MASK_PROOFS):
        previous = table.pop(ctx, None)
        if previous is not None:
            try:
                previous["watch"].close()
            except Exception as exc:
                errors.append(str(exc))
    if errors:
        raise PainterError("uv_affine_watch_cleanup_failed", "Previous affine observers could not all be closed.", {"errors": errors})


def status(ctx):
    proof = _PROOFS.get(ctx)
    current = proof is not None and proof["binding"][:2] == (ctx.session_id, ctx.document_id)
    if current:
        proof["watch"].check_native_stack()
    reason = proof["watch"].reason if current else "no_current_session_calibration"
    return {"available": bool(current and reason is None and not proof["watch"].closed), "reason": reason,
            "profile": PROFILE, "requires_frame_view": False, "persists_across_reload": False,
            "scope": "Measured screen hull only; every stroke checks the native stack, mesh, tile set, viewport size/DPR and input lifetime."}


def mask_status(ctx):
    proof = _MASK_PROOFS.get(ctx)
    current = proof is not None and proof["binding"][:2] == (ctx.session_id, ctx.document_id)
    if current:
        proof["watch"].check_native_stack()
    reason = proof["watch"].reason if current else "no_current_session_mask_calibration"
    return {"available": bool(current and reason is None and not proof["watch"].closed), "reason": reason,
            "profile": MASK_PROFILE, "mask_target": proof["mask_target"] if current else None,
            "requires_frame_view": False, "persists_across_reload": False,
            "scope": "Measured Mask screen hull and exact original Mask/effect UID only; Content proofs never authorize this route."}


def mask_key(target):
    if target.part != "mask":
        raise PreconditionError("uv_affine_mask_target_required", "A native Mask selection is required.")
    return {"uid": target.uid, "owner_uid": target.owner_uid}


def approve_mask(ctx, viewport, stack, mesh_sha, mapping, restoration, target):
    required = ("owned_undo_verified", "exact_before_hash_restored", "temporary_layer_deleted",
                "original_mask_all_tile_hashes_restored", "selection_restored",
                "original_tree_sources_settings_restored", "mask_view_pixels_restored", "cleanup_complete")
    if not all(restoration.get(key) is True for key in required) or not target.matches():
        raise PainterError("uv_affine_mask_restoration_required", "Exact native Mask undo, original Mask tile/view restoration, selection and completed temporary cleanup must precede approval.")
    invalidate(ctx)
    watch = InputLifetime(ctx, viewport)
    try:
        key = mask_key(target)
        proof = {"binding": binding(ctx, viewport, stack, mesh_sha), "viewport": viewport, "watch": watch,
                 "mask_target": key,
                 "mapping": {**mapping, "profile": MASK_PROFILE, "mask_target": key,
                             "restoration": restoration, "viewport_size": [viewport.width(), viewport.height()],
                             "device_pixel_ratio": viewport.devicePixelRatioF(), "mesh_sha256": mesh_sha}}
        _MASK_PROOFS[ctx] = proof
        ctx.runtime_cleanup.append(watch.close)
        return proof["mapping"]
    except Exception:
        watch.close()
        raise


def approve(ctx, viewport, stack, mesh_sha, mapping, restoration):
    if not restoration.get("owned_undo_verified") or not restoration.get("exact_before_hash_restored") or not restoration.get("temporary_layer_deleted"):
        raise PainterError("uv_affine_restoration_required", "Native owned undo, exact raster restoration and temporary-layer cleanup must precede approval.")
    invalidate(ctx)
    watch = InputLifetime(ctx, viewport)
    proof = {"binding": binding(ctx, viewport, stack, mesh_sha), "viewport": viewport, "watch": watch,
             "mapping": {**mapping, "restoration": restoration, "viewport_size": [viewport.width(), viewport.height()],
                         "device_pixel_ratio": viewport.devicePixelRatioF(), "mesh_sha256": mesh_sha}}
    _PROOFS[ctx] = proof
    ctx.runtime_cleanup.append(watch.close)
    return proof["mapping"]


def require(ctx, viewport, stack=None, mesh_sha=None, *, mask_target=None):
    proof = (_MASK_PROOFS if mask_target is not None else _PROOFS).get(ctx)
    stack = stack or textureset.get_active_stack()
    key = binding(ctx, viewport, stack, mesh_sha)
    observed = mask_status(ctx) if mask_target is not None else status(ctx)
    if (proof is None or not observed["available"] or proof["viewport"] is not viewport
            or proof["binding"][:5] != key[:5] or proof["binding"][6:] != key[6:]
            or mesh_sha is not None and proof["binding"][5] != mesh_sha):
        raise PreconditionError("uv_affine_calibration_required", "A restored, unexpired native affine calibration of the exact target kind is required for the current view.", observed)
    if mask_target is not None:
        from . import paint_targets
        selected = paint_targets.selected()
        if proof["mask_target"] != mask_target or selected.part != "mask" or mask_key(selected) != mask_target:
            proof["watch"].expire("mask_target_selection_changed")
            raise PreconditionError("uv_affine_mask_target_changed", "The native Mask/effect selection differs from the exact restored calibration target; no Content proof is accepted.")
    from . import uv_coordinates, ui
    if not uv_coordinates._foreground(ui._root()):
        raise PreconditionError("uv_viewport_not_foreground", "Painter must remain the actual foreground window for native UV input.")
    if viewport.property("hasPendingAnimation") is not False:
        raise PreconditionError("uv_affine_view_animating", "The calibrated native viewport is animating.")
    uv_coordinates.require_unoccluded(viewport)
    return proof["mapping"]


def map_uv(mapping, uv):
    point = _apply(mapping["uv_to_screen"], uv)
    hull = mapping["valid_screen_hull"]
    if any(_cross(a, b, point) < -1e-6 for a, b in zip(hull, hull[1:]+hull[:1])):
        raise PreconditionError("uv_affine_outside_measured_hull", "The target lies outside the native calibration points' screen hull.", {"uv": list(uv), "screen_pixel": point})
    width, height = mapping["viewport_size"]
    if not (2 <= point[0] < width-2 and 51 <= point[1] < height-2):
        raise PreconditionError("mesh_uv_target_offscreen", "The mapped target is outside the observed native canvas.")
    return [point[0]/(width-1), point[1]/(height-1)]
