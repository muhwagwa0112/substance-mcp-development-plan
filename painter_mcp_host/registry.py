import hashlib
import collections
import json
import time
from .errors import PainterError, PreconditionError
from substance_mcp_common.validation import validate as validate_schema
from substance_mcp_common.errors import PreconditionError as SchemaError
from . import codec
from .host_versions import compatibility, path_warp_limits
from painter_mcp_contract.core import TOOLS


def validate(schema, value, path="args"):
    try:
        validate_schema(schema, value, path)
    except SchemaError as exc:
        raise PreconditionError(exc.code, str(exc), exc.data) from exc


class Registry:
    def __init__(self, ctx):
        self.ctx = ctx
        ctx.registry = self
        self.operations = {}
        self.responses = {}
        self.evidence = set()
        self.outcomes = collections.deque(maxlen=100)
        handlers = [lambda c,a: c.status(), self.capabilities,
                    lambda c,a: codec.describe(a.get("module"), a.get("name")),
                    lambda c,a: c.jobs.get(a["job_id"]).snapshot(),
                    lambda c,a: [j.snapshot() for j in c.jobs.items.values()],
                    lambda c,a: c.jobs.get(a["job_id"]).cancel(), self.refresh, self.request_get,
                    lambda c,a: {"sequence": c.event_sequence, "events": [e for e in c.event_history if e["sequence"] > a.get("after", 0)]}, self.reload, self.diagnostics, self.window_target]
        for descriptor, handler in zip(TOOLS, handlers):
            self.add(descriptor, handler)

    def add(self, descriptor, handler):
        if descriptor["name"] in self.operations:
            raise ValueError("Duplicate operation: " + descriptor["name"])
        self.operations[descriptor["name"]] = (descriptor, handler)

    def request_get(self, ctx, args):
        result = self.responses.get(args["request_id"])
        if result is None:
            raise PainterError("request_not_observed", "Request is unknown or still running; this does not prove it had no effect.")
        return result[1]

    def diagnostics(self, ctx, args):
        import sys
        from PySide6 import QtCore
        prefixes = ("painter_mcp_host", "painter_mcp_contract")
        modules = [{"name": name, "path": getattr(module, "__file__", None)}
                   for name, module in list(sys.modules.items())
                   if any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)]
        return {"python": sys.version.split()[0], "qt": QtCore.qVersion(), "session": ctx.session_id,
                "modules": sorted(modules, key=lambda item: item["name"]),
                "recent_outcomes": list(self.outcomes)[-args.get("limit", 20):],
                "request_arguments_included": False, "native_document_contents_included": False,
                "cleanup_errors": ctx.cleanup_errors[-20:]}

    def window_target(self, ctx, args):
        from substance_mcp_common.window_target import describe
        from .services.ui import _root
        return {**describe(_root()), "session": ctx.session_id, "document": ctx.document_id, "revision": ctx.revision}

    def reload(self, ctx, args):
        from PySide6.QtCore import QTimer
        import importlib
        import painter_mcp_host
        def installed_reload():
            root = getattr(painter_mcp_host, "_ui_root", None)
            painter_mcp_host.stop()
            importlib.reload(painter_mcp_host)
            if root is not None:
                painter_mcp_host._ui_root = root
            painter_mcp_host.reload_installed()
        QTimer.singleShot(200, installed_reload)
        ctx.reload_pending = True
        return {"reload_scheduled": True, "message": "Rediscover the new session after reload; all old references will be invalid."}

    def refresh(self, ctx, args):
        ref = args["target"]
        obj = ctx.refs.resolve(ref, refresh=True)
        # Validate native UID, instead of returning a deleted layer as live.
        if hasattr(obj, "get_name"):
            obj.get_name()
        return {**ref, "revision": ctx.revision}

    def capabilities(self, ctx, args):
        host_version = ctx.status()["host_version"]
        return {"host_version": host_version, "operations": [
            {"id": name, "route": desc["route"], "implementation_state": "implemented",
             "runtime_state": "observed_success" if name in self.evidence else "unprobed",
             "mutates": desc["mutates"], "input_schema": desc["inputSchema"],
             "host_compatibility": compatibility(host_version, name, desc)}
            for name, (desc, handler) in self.operations.items()],
            "unresolved": path_warp_limits() + [
                {"id": "painter.layers.duplicate_instances", "state": "ui_adapter_required", "reason": "Official Python instantiation returns a linked native instance with its original source. Native Ctrl+D and ordinary Ctrl+C/Ctrl+V on sample instances both produced another InstanceLayer retaining its original source UID. The duplicate adapter now copies closed groups with internal instance sources through public smart-material serialization and verifies rebinding to new source UIDs. Export/reimport of a sample group referencing an external Paint source lost its source link; it did not materialize the paint. Single instance conversion and groups whose instance sources are outside the group remain unresolved."},
                {"id": "painter.layers.move", "state": "ui_adapter_required", "reason": "painter_layer_move_into_group completed native Windows movement of an unchanged Paint UID into an existing same-stack group, with exact parent/order, full native values and restoration of the original group collapse. The actual case tracked a ten-pixel native auto-scroll through the same live visible row; tracking requires DPR 1 and a destination name unique in that native stack. Independent before/after 512px BaseColor exports were RGBA-identical in UDIM 1001 and 1002, each with thirteen visible pixels. The tool itself does not measure raster equality on every call. painter_layer_move_relative connects same-stack above/below movement through observed native row edges and the same UID/tree/settings/collapse checks; its first input was rejected before a drag by an occluding window, so the relative route remains unprobed. Cross-stack movement remains unavailable. The observed LayerListModel does not expose a direct row-to-UID movement contract, so fabricated MIME is not used. painter_layer_cut_paste_above separately completed insertion with explicit node/source UID replacement, full settings readback and external dependency rejection; it does not fulfill UID-preserving movement. painter_effect_move reorders an existing effect UID within its same Content/Mask parent through observed native actions and checks exact order, unchanged UIDs/parents/parts and source UIDs."},
                {"id": "painter.paint.extended", "state": "ui_adapter_required", "reason": (
                    "The following UI observations belong to the 12.1.5 profile and do not establish compatibility with the installed 12.2.0 documentation baseline. The observed adapters support viewport strokes, 3D mesh UV/direct surface XYZ input and same-space clone source mapping via native document mesh export with the default camera's Orthographic/Perspective projections, mixed-axis rotation and camera/occlusion guards, 3D native path point input, tablet pressure, brush controls, Polygon Fill modes, exact resource activation with native slot readback, relative 2D/3D stencil input with pixel/settings guards and a 3D Shift rotation output observation, skew controls/pixels/exclusive native rebake completion and guarded ordinary/complete multi-command Path stroke undo/redo. UDIM 3D Content strokes support absolute UV/native surface XYZ coordinates and guarded undo/redo with every declared tile decoded through public Python composed-stack channel export. The source also connects relative stencil gestures for UDIM Content to that all-tile exporter, with distinct private baseline paths, actual foreground and unchanged all-tile pixel/settings guards; a new live UDIM stencil observation is still required, and no absolute transform readback is claimed. "
                    "The fixed 2D frame_view route requires Windows Painter 12.1.5, 505x914/DPR 1, one native TextureViewer F triggered signal, two identical initial axis/grid captures, subsequent fixed-position landmark classifications and session/document/viewport/stack/mesh/tile-bound native raster calibration. Dimensions alone never enable a session. Explicit calibrate_uv_frame dots in tile 1001 require unique decoded native UV/tile correspondence. Three native dots each changed 14 pixels with 0.5-texel UV error, tile 1002 remained unchanged and owned undo restored both original decoded tile hashes exactly. Only visible tile 1001 targets are accepted by this fixed route. "
                    "The separate painter_uv_calibrate affine source route measures four observed logical-pixel screen points on a unique temporary topmost Paint layer without F or predicted UVs. Each point must independently change one compact native component in one tile. Three decoded centroids fit the affine transform and a fourth independent dot must agree within two texels. Approval requires exclusive native owned undo, exact all-tile baseline restoration, temporary-layer deletion and original tree/source/selection/tool restoration. The measured screen hull is bound to the session/document/stack/exported mesh/tile set/viewport/size/DPR; native Painter input, viewport actions/changes, native texture-set selection/model transitions, leaving Edition mode and scene camera events expire it, including switching away and back to the former stack. A dedicated sample completed four-point calibration at the existing frame: four 14-pixel native dots, independent fourth error zero, exact all-tile owned undo and temporary UID deletion. A following unframed UV (0.5,0.5) stroke read back at exactly (0.5,0.5), changed only 16 pixels in 1001 and completed exact all-tile owned undo. A second native case changed both pan and zoom without F, confirmed shifted axes and unchanged texture hashes, then measured a fresh four-point mapping: fourth error 0.476 texels, UV (0.5,0.5) stroke centroid error 0.125 texels, 17 pixels changed only in 1001, and exact all-tile owned undo. painter_paint_status reports the current session lifetime. It does not expose a direct arbitrary pan/zoom getter or authorize points outside the measured hull. These observed 2D cases cover UV-tile Content. The new painter_uv_mask_calibrate source connects a separate exact-target Mask approval: complete original native Mask tile baseline, owned temporary Paint layer/explicit Fill-mask/Paint effect, four native Mask-raster dots with an independent fourth check, same-job asynchronous owned undo restoring every tile, temporary deletion and exact original native Mask/tree/source/settings/selection/view restoration. Content proofs and fixed-frame profiles never authorize Mask input. A shared native rectangle/z-order guard requires an unoccluded full viewport before Mask baseline/probes and following affine UV input; visible pixel captures repeat it before and after capture. Occlusion is rejected without window exceptions or overlay changes. The original and temporary views must share visible native U0/V0 and V1 grid landmarks; DPR 1 and the measured screen hull are required without fixed viewport dimensions. target:mask 2D mesh_uv strokes require that Mask UID-bound proof and native_layer_export. This integration is source-only and still needs its own live calibration/stroke/undo case. "
                    "The installed JS alg.display had state/get/set/getState/setState undefined; Qt scroll geometry is not UV camera state. The source connects opt-in native per-layer/mask export to one existing paint job with explicit native filenames, complete decoded native tile baselines and no composed-mask fallback. painter_paint_raster also exposes that exact route without a stroke. The Korean 12.1.5 native mask QFileDialog/PNG/UDIM profile was established using an explicit native Fill-mask plus an overlying Paint effect. Both 512px mask tiles exported before input, the stroke changed 960 pixels only in 1001, and asynchronous owned undo exactly restored both decoded tile hashes and the aggregate; all job cleanup errors were empty. Scope was composed_layer_mask of the effect owner, not isolated effect pixels. A bare unpainted Black Mask generated no files and failed; the tool never creates baseline effects or substitutes blank tiles. Native-layer strokes now connect a separate native_raster_history reference to exact command ownership and the same asynchronous before/after native tile exports for undo/redo, without exposing it to the synchronous composed reader. The two-tile native Mask undo case is observed; native raster redo remains unprobed. The opt-in dedicated_skew_stack source route exports documented blendingMask tiles only from the actual single-Paint native Skew map stack without masks/effects; its scope is dedicated_skew_stack_channel, not layer Mask proof, and a Baking/UDIM live case remains required. A scoped painter_uv_navigate route uses documented Alt+mouse input and native axes/canvas/all-tile guards without F; its pan and zoom jobs each observed changed native axes/canvas with unchanged all-tile texture hashes. Actual public Qt metadata for the three applied-resource slots and their SourceSelector/panel ancestors exposed resource signals but no URL property/getter; resource_slot_metadata reports this without invoking opaque C++ objects. Independent applied-resource URL readback, unmeasured arbitrary 2D transforms/regions, live validation of the new 2D mesh-UV Mask integration, UDIM Skew evidence, tessellated surfaces and imported non-default camera correlation, individual path identity/CRUD/vertex control, absolute stencil transforms/readback/reset and guarded history for skew/other edit types remain unresolved.")},
                {"id": "painter.iray.other_profiles", "state": "ui_adapter_required", "reason": "The render settings/completion/PNG-save adapter uses the observed Korean Painter 12.1.5 UI profile. Other versions/locales and non-PNG image formats remain unprobed."}]}

    def dispatch(self, request):
        request_id = request.get("request_id")
        operation = request.get("operation")
        args = request.get("args", {})
        digest = hashlib.sha256(json.dumps({"operation": operation, "args": args}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        previous = self.responses.get(request_id)
        if previous:
            if previous[0] != digest:
                return self.error(request_id, "request_id_reused", "Request ID was used with different arguments.")
            return previous[1]
        if operation not in self.operations:
            return self.error(request_id, "unsupported", "Unknown operation.")
        desc, handler = self.operations[operation]
        if len(self.responses) >= 8192:
            return self.error(request_id, "session_request_limit", "Reconnect to a fresh host session before sending more requests.")
        ctx = self.ctx
        response = {"request_id": request_id, "status": "success", "warnings": [], "changes_applied": False}
        begun = False
        try:
            if request.get("deadline", 0) < time.time():
                raise PainterError("deadline_expired", "Request expired before host execution.")
            if getattr(ctx, "reload_pending", False) and desc["mutates"]:
                raise PainterError("reload_pending", "A Painter bridge reload is pending; rediscover the new session before another mutation.")
            validate(desc["inputSchema"], args)
            if desc.get("host_versions"):
                from substance_painter import application
                version = application.version()
                if version not in desc["host_versions"]:
                    # Reject before entering a mutating handler, otherwise a
                    # known pre-input version mismatch becomes partial_failure.
                    raise PainterError("ui_version_unprobed", "This operation has no established UI profile for the running Painter version.",
                        {"host_version": version, "supported_versions": desc["host_versions"]})
            if not desc["busy_safe"]:
                ctx.sync_document()
                ctx.require_idle()
            if desc["requires_project"]:
                ctx.require_project()
            expected = args.get("expected_revision")
            if desc["mutates"] and expected is not None and expected != ctx.revision:
                raise PainterError("revision_conflict", "Document revision differs from expected_revision.")
            ctx.writing = desc["mutates"]
            ctx.write_revision = ctx.revision
            ctx.request_deadline = request["deadline"]
            begun = True
            data = handler(ctx, args)
            if isinstance(data, dict) and data.get("status") in {"accepted", "partial_failure", "outcome_unknown", "unsupported"}:
                response.update(data)
            else:
                response["data"] = ctx.encode(data)
            if desc["mutates"]:
                ctx.bump()
                ctx._fingerprint = None
                response["changes_applied"] = "pending" if response["status"] == "accepted" else True
                # Returned references are valid for the resulting revision.
                ctx.refresh_ref_revisions(response)
            if response["status"] == "success":
                self.evidence.add(operation)
        except Exception as exc:
            response.update({"status": "error", "error": {"code": getattr(exc, "code", type(exc).__name__),
                "message": str(exc), "data": getattr(exc, "data", None)}})
            if begun and desc["mutates"] and getattr(exc, "changes_applied", None) is not False:
                ctx.bump()
                ctx._fingerprint = None
                response["status"] = "partial_failure"
                response["changes_applied"] = "unknown"
                response["recovery"] = {"message": "Read affected state before retrying; changes may remain."}
        finally:
            ctx.writing = False
            ctx.write_revision = None
        response["observed_revision"] = ctx.revision
        self.outcomes.append({"time": time.time(), "request_id": request_id, "operation": operation,
                              "status": response["status"], "changes_applied": response["changes_applied"],
                              "error_code": (response.get("error") or {}).get("code")})
        self.responses[request_id] = (digest, response)
        return response

    def error(self, request_id, code, message):
        return {"request_id": request_id, "status": "error", "error": {"code": code, "message": message},
                "changes_applied": False, "observed_revision": self.ctx.revision}
