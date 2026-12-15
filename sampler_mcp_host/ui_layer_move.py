"""Fixed public LayerBase move signal, with observed rows and native readback."""
from substance_mcp_common.errors import PreconditionError
from .native import enum_name


from .host_versions import LAYER_MOVE_UI_VERSIONS


class LayerMoveUIService:
    SUPPORTED_VERSIONS = LAYER_MOVE_UI_VERSIONS

    def __init__(self, adapter):
        self.a = adapter
        self.verified = False
        self.pending = {}

    @classmethod
    def require_supported_version(cls):
        from PySide6.QtCore import QCoreApplication
        app = QCoreApplication.instance()
        version = app.applicationVersion() if app else None
        if version not in cls.SUPPORTED_VERSIONS:
            raise PreconditionError(
                "layer_move_ui_version_unprobed",
                "The LayerBase moveStage Qt UI route is verified only for Sampler 6.0.4; refusing unprobed host version before signal dispatch.",
                {"host_version": version, "supported_versions": list(cls.SUPPORTED_VERSIONS), "route_kind": "version_specific_qt_ui"},
            )

    @staticmethod
    def reject(message):
        raise PreconditionError("layer_move_unconfirmed", message)

    def snapshot(self, ctx, asset):
        # Normal membership/cache APIs retain the post-conversion refusal.
        self.a.ui.named.selected(ctx, asset)

        def parameters(values, depth=0):
            if depth > 24:
                self.reject("Nested parameter readback exceeds the supported depth.")
            result = []
            for parameter in values:
                value = parameter.value
                if isinstance(value, self.a.api.Resource):
                    self.reject("Opaque Resource parameter identity cannot be verified across a move.")
                result.append({"identifier": parameter.identifier, "type": enum_name(parameter.type),
                    "value": ctx.encode(self.a.encode(value)),
                    "children": parameters(list(parameter.texture_generator_parameters), depth + 1)})
            return result

        result = []
        for layer in sorted(self.a.refs.observe_stack(asset), key=lambda item: item.position):
            result.append({"name": layer.name, "position": layer.position,
                "type": enum_name(layer.type), "image_names": list(layer.image_names),
                "presets": list(layer.presets),
                "applied_channels": self.a.encode(layer.applied_channels),
                "blend_applied_channels": self.a.encode(layer.blend_applied_channels)
                    if layer.type == self.a.api.LayerType.layer_material else [],
                "blend_mode": enum_name(layer.blend_mode)
                    if layer.type == self.a.api.LayerType.layer_material else None,
                "parameters": parameters(self.a.parameters.parameters(layer, "layer")),
                "blend_parameters": parameters(self.a.parameters.parameters(layer, "blend"))
                    if layer.type == self.a.api.LayerType.layer_material else []})
        if len({item["name"] for item in result}) != len(result):
            self.reject("Every native layer name must be unique.")
        if [item["position"] for item in result] != list(range(len(result))):
            self.reject("The native stack must have consecutive bottom-to-top positions.")
        return result

    def dialogs(self, ctx):
        observed = self.a.ui.observe(ctx, {"scope": "visible_windows", "max_windows": 32,
            "max_items": 8192, "max_depth": 64}, _issue_refs=False)
        if (observed["partial"] or observed["truncated"] or not observed["main_window_found"]
                or any(not item.get("is_tooltip", False) for item in observed["current_dialogs"])):
            self.reject("A dialog/menu is visible or the dialog observation is incomplete.")

    def row(self, control, name):
        from shiboken6 import getCppPointer, isValid
        from .ui_export import bases
        self.a.ui.controls.validate(control)  # Lifetime/state, deliberately no pixel input/focus.
        rows = [obj for kind, obj in control.observed_ancestors if kind == "LayerBase"]
        if control.role != "layer_name" or len(rows) != 1:
            self.reject("Use an actual layer_name control from ui.observe with one captured LayerBase ancestor.")
        row = rows[0]
        if (not isValid(row) or not row.isVisible() or not row.isEnabled()
                or row.property("isDisabled") is not False
                or control.native.property("text") != name):
            self.reject("The live enabled row label must exactly match its referenced native layer.")
        # Confirm the captured wrapper is still in the label's actual visual lineage.
        item = control.native
        for _ in range(32):
            if self.a.ui.controls.same_window(item, row):
                break
            item = item.parentItem() if item is not None else None
        else:
            self.reject("The observed label no longer belongs to its captured LayerBase.")
        if type(row.property("depth")) is not int or row.property("depth") != 0:
            self.reject("Only confirmed flat depth-zero siblings are supported.")
        # PanelContent's QML default-content objects are direct QObject
        # children even when its visual contentItem reparents them. The
        # downward observer found these exact children under LayerBase.
        children = list(row.children()) + list(row.childItems())
        drops, seen = [], set()
        for child in children:
            if not isValid(child):
                continue
            identity = getCppPointer(child)[0]
            if identity not in seen and any(base.split("_QMLTYPE_")[0] == "LayerDropArea" for base in bases(child)):
                seen.add(identity)
                drops.append(child)
        top = [child for child in drops if child.property("isAtBottom") is False]
        bottom = [child for child in drops if child.property("isAtBottom") is True]
        if len(drops) != 2 or len(top) != 1 or len(bottom) != 1:
            self.reject("The two shipped direct LayerDropArea children must be identifiable.")
        top, bottom = top[0], bottom[0]
        # Installed LayerBase policy: only RegularLayer exposes both bars.
        # No guessed StackDataModelEnums value or QML expression is used.
        for child in (top, bottom):
            if not child.isVisible() or not child.isEnabled():
                self.reject("Both native drop bars must be visible and enabled under the regular-layer policy.")
            if (child.property("stageParent") != row.property("parentIndex")
                    or child.property("stageType") != row.property("layerType")):
                self.reject("The native drop area is not bound to its row.")
        index, parent = top.property("stageIndex"), top.property("stageParent")
        if (type(index) is not int or index < 0 or type(parent) is not int
                or index != bottom.property("stageIndex")):
            self.reject("Native drop-area indices/parents are unconfirmed.")
        directions = (top.property("direction"), bottom.property("direction"))
        if any(type(value) is not int for value in directions) or directions[0] == directions[1]:
            self.reject("The actual Above/Under QVariant values must be distinct native integers.")
        return row, index, parent, directions

    def signal(self, row):
        from PySide6.QtCore import QMetaMethod, QMetaType
        meta = row.metaObject()
        index = meta.indexOfSignal("moveStage(QVariant,QVariant,QVariant)")
        if index < 0:
            self.reject("The exact public moveStage QVariant signal is unavailable.")
        method = meta.method(index)
        if (method.methodType() != QMetaMethod.MethodType.Signal
                or method.access() != QMetaMethod.Access.Public
                or bytes(method.methodSignature()) != b"moveStage(QVariant,QVariant,QVariant)"
                or [bytes(name) for name in method.parameterNames()] != [b"fromIndex", b"toIndex", b"direction"]
                or [bytes(kind) for kind in method.parameterTypes()] != [b"QVariant"] * 3
                or any(not method.parameterMetaType(i).isRegistered()
                       or method.parameterMetaType(i).id() != QMetaType.Type.QVariant.value for i in range(3))):
            self.reject("The installed public signal metadata does not match the fixed registered QVariant signature.")
        return method

    def move(self, ctx, args):
        from PySide6.QtCore import QMetaObject, QTimer, Qt, Q_ARG
        self.require_supported_version()
        required = {"source_layer", "anchor_layer", "source_control", "target_control", "relation"}
        if (not required <= set(args) or set(args) - required - {"expected_revision"}
                or args["relation"] not in ("above", "below")):
            self.reject("Supply exact source/anchor layer refs, source/target observed controls, and above/below relation.")
        source = self.a.layers.resolve(ctx, args["source_layer"])
        anchor = self.a.layers.resolve(ctx, args["anchor_layer"])
        if source.asset.token != anchor.asset.token or source.native.name == anchor.native.name:
            self.reject("Source and anchor must be distinct layers in the same asset.")
        controls = [ctx.refs.resolve(args[key], "sampler_qt_control")
                    for key in ("source_control", "target_control")]
        names = (source.native.name, anchor.native.name)
        asset = source.asset
        asset_name = asset.native.name
        saved_path = self.a.read_project_path()
        if not saved_path or len(self.pending) >= 256:
            self.reject("Use a saved project and verify pending moves before starting another move.")
        document = ctx.document_id

        def context():
            if self.a._closed:
                self.reject("The adapter is closed.")
            ctx.sync_document(fingerprint=False)
            ctx.require_project()
            if ctx.document_id != document:
                self.reject("The document changed during the move command.")

        def rows():
            first = self.row(controls[0], names[0])
            second = self.row(controls[1], names[1])
            if first[2] != second[2] or not self.a.ui.controls.same_window(controls[0].window, controls[1].window):
                self.reject("Both rows must be siblings in the same owning window.")
            # Exact same-parent LayerDropArea.canDrop semantics, in UI order.
            if first[1] == second[1] or first[1] == second[1] + (-1 if args["relation"] == "above" else 1):
                self.reject("The native drop policy rejects a self move or adjacent no-op.")
            self.signal(second[0])
            return first, second

        context()
        self.dialogs(ctx)
        before = self.snapshot(ctx, asset)
        if any(entry["type"] == "layer_image_import"
               and any(channel["id"] == "opacity" for channel in entry["applied_channels"])
               for entry in before):
            raise PreconditionError("layer_move_image_opacity_unsupported",
                "Sampler 6.0.4 lost an image import layer's applied opacity channel after move/save/reopen, and public channel/parameter setters did not restore it. This stack cannot be moved losslessly by this adapter.")
        first, second = rows()
        binding = (first[1:], second[1:])
        source_entries = [entry for entry in before if entry["name"] == names[0]]
        if len(source_entries) != 1 or sum(entry["name"] == names[1] for entry in before) != 1:
            self.reject("Both referenced layers must occur exactly once in the complete native stack.")
        expected = [entry for entry in before if entry["name"] != names[0]]
        target = next(i for i, entry in enumerate(expected) if entry["name"] == names[1])
        # SDK position zero is bottom: above inserts AFTER anchor in ascending order.
        expected.insert(target + (1 if args["relation"] == "above" else 0), source_entries[0])
        expected = [{**entry, "position": index} for index, entry in enumerate(expected)]
        if expected == before:
            self.reject("The requested native order is already present.")

        def preflight():
            context()
            self.a.refs.validate(source, "sampler_layer")
            self.a.refs.validate(anchor, "sampler_layer")
            if self.snapshot(ctx, asset) != before:
                self.reject("Native structure or parameter values changed before dispatch.")
            context()
            self.dialogs(ctx)
            current = rows()
            if (current[0][1:], current[1][1:]) != binding:
                self.reject("The observed native drop indices, parent or directions changed.")
            return current

        preflight()
        job = ctx.jobs.create("sampler_ui_layer_move")
        job.start()
        dispatched, invoked = False, None

        def unknown(code, message, readback=None):
            job.finish("outcome_unknown", data={"signal_dispatch_started": dispatched, "signal_dispatched": invoked,
                "feature_result_verified": False, "automatic_retry": False, "readback": readback},
                error={"code": code, "message": message})

        def readback():
            try:
                if job.state != "running":
                    return
                context()
                self.dialogs(ctx)
                # Sampler 6.0.4 stalled in get_project_assets after this move.
                # Retain the plain-data expectation for an explicit post-reopen
                # read instead of querying old native wrappers in this callback.
                data = {"signal_dispatched": invoked,
                    "feature_result_verified": False, "verification_pending": True,
                    "asset_name": asset_name, "expected_structure": expected,
                    "structure_before": before, "automatic_retry": False,
                    "next_operation": "sampler_ui_layer_move_verify",
                    "recovery": "Save through the native UI, reopen the same project, then verify this job with a fresh asset ref. Do not repeat the move."}
                self.pending[job.id] = {"document": job.document, "path": saved_path, "data": data}
                job.finish("outcome_unknown", data=data,
                    error={"code": "layer_move_reopen_required",
                           "message": "Immediate native asset readback is unavailable after this UI edit."})
            except Exception as exc:
                unknown(getattr(exc, "code", "layer_move_readback_failed"), str(exc))

        def apply():
            nonlocal dispatched, invoked
            try:
                if job.state != "running":
                    return
                first, second = preflight()
                if job.state != "running":
                    return
                self.signal(second[0])
                direction = second[3][0 if args["relation"] == "above" else 1]
                self.a.invalidate_project_assets("ui_layer_move")
                # This callback is already queued onto the GUI thread. DirectConnection
                # avoids another unguarded turn between preflight and public signal entry.
                # Mark uncertainty BEFORE entry: a native handler can reenter or throw.
                dispatched = True
                self.a._asset_read_requires_reopen = True
                invoked = QMetaObject.invokeMethod(second[0], "moveStage", Qt.ConnectionType.DirectConnection,
                    Q_ARG("QVariant", first[1]), Q_ARG("QVariant", second[1]), Q_ARG("QVariant", direction))
                if not invoked:
                    unknown("layer_move_signal_unconfirmed", "Qt did not confirm public signal invocation.")
                    return
                QTimer.singleShot(100, self.a.callback(readback))
            except Exception as exc:
                if dispatched:
                    unknown(getattr(exc, "code", "layer_move_dispatch_failed"), str(exc))
                else:
                    job.fail(getattr(exc, "code", "layer_move_preflight_failed"), str(exc))

        QTimer.singleShot(50, self.a.callback(apply))
        return job.accepted({"completion": "queued_public_LayerBase_moveStage_then_explicit_reopen_verification",
            "feature_result_verified": False, "automatic_retry": False})

    def verify(self, ctx, args):
        from pathlib import Path
        receipt = self.pending.get(args["job_id"])
        data = receipt["data"] if receipt else {}
        if data.get("verification_pending") is not True or data.get("signal_dispatched") is not True:
            self.reject("Use this session's dispatched move job awaiting post-reopen verification.")
        if receipt["document"] == ctx.document_id or self.a._asset_read_requires_reopen:
            self.reject("Save and reopen the document before native verification; no move will be replayed.")
        if Path(self.a.read_project_path()).resolve() != Path(receipt["path"]).resolve():
            self.reject("Reopen the same saved project used by the owned move.")
        asset = self.a.assets.resolve(ctx, args["asset"])
        if asset.native.name != data["asset_name"]:
            self.reject("Select the saved move target asset using its fresh reference.")
        current = self.snapshot(ctx, asset)
        if current != data["expected_structure"]:
            raise PreconditionError("layer_move_readback_mismatch", "The reopened native stack differs from the owned move expectation.",
                                    {"observed_structure": current, "automatic_retry": False})
        self.verified = True
        self.pending.pop(args["job_id"], None)
        return {"feature_result_verified": True, "feature": "layer_move", "job_id": args["job_id"],
                "route_kind": "version_specific_qt_ui",
                "verification_scope": "reopened_native_structure_parameters_channels_presets_and_blend_mode",
                "structure": current, "rendered_equality_verified": False, "move_replayed": False}
