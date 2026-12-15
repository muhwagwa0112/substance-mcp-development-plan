"""Evidence-bound S4R states. No guessed QML object names or synthesized clicks."""
from substance_mcp_common.errors import PreconditionError
from .native import enum, enum_name

RELEASES = "https://experienceleague.adobe.com/en/docs/substance-3d-sampler/using/release-notes/version-6-0"
CAPTIS = "https://experienceleague.adobe.com/en/docs/substance-3d-sampler/using/pipeline-and-integrations/hp-z-captis-support/your-first-capture-step-by-step"
INSTALL = "Resources/pythonapi-doc/html/_generate/substance_sampler."


class UIService:
    def __init__(self, adapter):
        self.a = adapter
        self._controls = None
        self._named = None
        self._layer_move = None
        self._viewport = None
        self._export = None
        self._dirty_observed = False
        self._history = None
        self._settings = None
        self._project_creation = None

    @property
    def project_creation(self):
        if self._project_creation is None:
            from .ui_project_creation import ProjectCreationUIService
            self._project_creation = ProjectCreationUIService(self.a)
        return self._project_creation

    @property
    def controls(self):
        if self._controls is None:
            from .qt_controls import QtControls
            self._controls = QtControls(self.a)
        return self._controls

    @property
    def named(self):
        if self._named is None:
            from .ui_layers import LayerUIService
            self._named = LayerUIService(self.a)
        return self._named

    @property
    def layer_move(self):
        if self._layer_move is None:
            from .ui_layer_move import LayerMoveUIService
            self._layer_move = LayerMoveUIService(self.a)
        return self._layer_move

    @property
    def viewport(self):
        if self._viewport is None:
            from .ui_viewport import ViewportUIService
            self._viewport = ViewportUIService(self.a)
        return self._viewport

    @property
    def exports(self):
        if self._export is None:
            from .ui_export import ExportUIService
            self._export = ExportUIService(self.a)
        return self._export

    @property
    def history(self):
        if self._history is None:
            from .ui_history import HistoryUIService
            self._history = HistoryUIService(self.a)
        return self._history

    @property
    def settings(self):
        if self._settings is None:
            from .ui_settings import SettingsUIService
            self._settings = SettingsUIService(self.a)
        return self._settings

    @staticmethod
    def writable(cls, name):
        descriptor = getattr(cls, name, None)
        # Native property objects expose fset. __set__ alone is not evidence:
        # Python's read-only property also has __set__.
        return getattr(descriptor, "fset", None) is not None

    def capabilities(self):
        from sampler_mcp_contract.ui import FEATURES
        result = {name: {"implementation_state": "unimplemented", "runtime_state": "not_observed",
                         "reason": "No verified public API or host-owned Qt/QML action/state adapter.",
                         "required": ["live Qt/QML control identity", "target and result readback"],
                         "evidence": [RELEASES]} for name in FEATURES}
        setters = {"layer_rename": (self.a.api.Layer, "name"),
                   "layer_blend_mode": (self.a.api.Layer, "blend_mode"), "material_model": (self.a.api.Asset, "material_model")}
        for feature, (cls, prop) in setters.items():
            writable = self.writable(cls, prop)
            result[feature].update(implementation_state="native_setter_adapter" if writable else "unimplemented",
                native_property=prop, documented_access="getter_only", runtime_setter=writable,
                reason="Writable descriptor observed; assignment has not yet been exercised." if writable else "Installed documentation and runtime descriptor expose no setter.",
                evidence=[INSTALL + cls.__name__ + ".html"])
        for feature, operation in (("layer_rename", "sampler_ui_layer_rename"),
                                   ("layer_blend_mode", "sampler_ui_layer_blend_mode"),
                                   ("material_model", "sampler_ui_material_model")):
            if not result[feature]["runtime_setter"]:
                result[feature].update(implementation_state="guarded_qt_adapter",
                    runtime_state="verified" if self._named and feature in self._named.verified else "not_exercised",
                    operation=operation,
                    reason="Requires a live observed standard Qt editor in the selected asset; completion requires the native domain value and structure readback. No property setter is synthesized.")
        result["layer_move"].update(implementation_state="guarded_qt_adapter", operation="sampler_ui_layer_move",
            verification_operation="sampler_ui_layer_move_verify",
            runtime_state="verified" if self._layer_move and self._layer_move.verified else "not_exercised",
            reason="Uses captured flat regular LayerBase rows and actual indices/direction with the fixed public QVariant moveStage signal. Immediate SDK readback stalled in 6.0.4; save/reopen then use layer_move_verify with the owned job and fresh asset ref. Exact structure/parameter/channel/preset/blend-mode comparison is required; opaque Resources are refused. No rendered equality claim.",
            evidence=[":/qt/qml/Create/LayerBase.qml", ":/qt/qml/Create/LayerDropArea.qml", ":/qt/qml/Panels/TreePanel.qml"])
        result["layer_duplicate"].update(implementation_state="guarded_qt_adapter", operation="sampler_ui_layer_duplicate",
            runtime_state="verified" if self._named and "layer_duplicate" in self._named.verified else "not_exercised",
            reason="Uses the shipped LayerBase Duplicate menu and checks one inserted native layer. Optional independent_edit performs one typed copy parameter change and requires the original value to remain unchanged. No retry or rollback is performed.",
            independence_verified=bool(self._named and "layer_duplicate_independent" in self._named.verified),
            evidence=[":/qt/qml/Create/LayerBase.qml", ":/qt/qml/Panels/TreePanel.qml"])
        result["material_model"].update(direction="asm_to_openpbr_only",
            confirmation_operation="sampler_ui_material_model_confirm", permanent_after_save_reopen=True,
            evidence=[":/qt/qml/Panels/ChannelActivationPanel.qml", ":/qt/qml/Components/ApplicationWidgets.qml"],
            reason="Two-phase native UI conversion: choose OpenPBR, then confirm its exact warning. Immediate native enumeration hung after confirmation in Sampler 6.0.4. Confirmation therefore returns outcome_unknown with Qt-only evidence; save and reopen before reading the native model. Conversion completion remains unverified.")
        for feature in ("undo", "redo"):
            result[feature].update(implementation_state="guarded_qt_domain_adapter", operation="sampler_ui_history",
                runtime_state="verified" if self._history and feature in self._history.verified else "not_exercised",
                reason="Uses the observed native editMenu item and distinct expected before/after asset structure or parameter values. Asset lifecycle history is outside this witness scope.",
                evidence=[":/qt/qml/Components/FileMenu.qml"])
        import os as _os
        from .ui_export import SUPPORTED_UI_EXPORT_OS
        formats = self.a.catalog.types(self.a.ctx, {}).get("MaterialExportFormat", [])
        result["usd_export"].update(native_formats=formats, implementation_state="guarded_qt_export_adapter",
            route_kind="version_specific_qt_ui",
            os_profile_supported=_os.name in SUPPORTED_UI_EXPORT_OS,
            supported_os_profiles=sorted(SUPPORTED_UI_EXPORT_OS),
            overwrite_supported=False,
            overwrite_error_code="overwrite_not_supported",
            runtime_state="file_verified" if self._export and "file_export" in self._export.verified else "not_exercised",
            verified_formats=sorted(value.split(":", 1)[1] for value in self._export.verified
                                    if value.startswith("file_export:")) if self._export else [],
            verification_scope="current_bridge_session_only",
            operations=["sampler_ui_export_open", "sampler_ui_export_format", "sampler_ui_export_destination",
                        "sampler_ui_export_subfolder", "sampler_ui_export_settings", "sampler_ui_usd_export"],
            reason="Installed ExportMaterialParameters.qml exposes USDA/USD/USDZ at indices 7/8/9; the native Python enum does not. Preflight enforces a supported Windows OS writer-lock profile before clicking any control; non-Windows returns unsupported_ui_profile. Post-export inspects container signature, USDA/USDZ texture dependencies, colorspaces and UsdShade bindings. Native UI controller callbacks and overwrite confirmation remain unimplemented.",
            evidence=[":/qt/qml/Components/ExportMaterialParameters.qml", ":/qt/qml/Components/ExportPopup.qml"],
            material_semantics_verified=False)
        for feature in ("captis_capture", "captis_roi", "captis_focus", "captis_calibration"):
            result[feature].update(runtime_state="device_absent_user_confirmed",
                reason="The user has no Captis hardware. Official integration is a dedicated Captis UI flow; no public device-control API is installed/documented. Hardware capture is outside this runtime scope.",
                required=["connected HP Z Captis", "device availability readback", "capture UI/state adapter", "material result association"],
                evidence=[CAPTIS, INSTALL + "Asset.html"])
        result["snapshot"].update(implementation_state="application_window_capture",
            runtime_state="foreground_guarded_adapter", operation="sampler_ui_snapshot",
            reason="Captures the visible OS rectangle of the own foreground window as PNG. Material-only renderer capture remains unimplemented.",
            material_render_snapshot=False, required=["own foreground mainWindow", "PNG destination"])
        result["view_2d"].update(implementation_state="partial_qt_domain_adapter", operation="sampler_ui_view_channel",
            runtime_state="verified" if self._viewport and "channel" in self._viewport.verified else "not_exercised",
            reason="Selects a live observed OutputsViewer/Viewer2D channel tab and checks its exclusive selected state. Pan/zoom/layout and native usage binding remain unimplemented.")
        for feature in ("view_3d", "mesh", "light"):
            result[feature].update(implementation_state="partial_settings_panel_adapter", operation="sampler_ui_view_settings",
                reason="Opens/closes the observed named Viewport3D settings button with checked-state readback. Changing the actual viewport/mesh/light parameters remains unimplemented.",
                runtime_state="not_exercised")
        result["light"].update(implementation_state="partial_guarded_qt_settings",
            operations=["sampler_ui_view_settings", "sampler_ui_light_set_number", "sampler_ui_light_set_toggle"],
            runtime_state="verified_fields" if self._settings and any(feature == "light" for feature, field in self._settings.verified) else "not_exercised",
            reason="Named light controls use the shipped LightSettings bindings and standard Qt value/checked readback. HDR environment selection and rendered appearance are not verified.",
            evidence=[":/qt/qml/Substance/LightSettings.qml"], rendered_result_verified=False)
        result["camera"].update(implementation_state="partial_guarded_qt_settings",
            operations=["sampler_ui_view_settings", "sampler_ui_camera_select", "sampler_ui_camera_field_of_view"],
            runtime_state="verified_fields" if self._settings and any(feature == "camera" for feature, field in self._settings.verified) else "not_exercised",
            reason="Named ViewSettings point-of-view/projection Pickers and the field-of-view editor use fixed installed bindings with standard Qt state readback. Orbit, pan and rendered appearance remain unverified.",
            evidence=[":/qt/qml/Substance/ViewSettings.qml"], rendered_result_verified=False)
        result["legacy_environment"].update(implementation_state="legacy_unprobed",
            reason="AssetType.environment_light is deprecated while HDR import enums remain. No current authoring route was exercised.",
            evidence=[INSTALL + "AssetType.html", INSTALL + "ImageImportOption.html"])
        result["crop_wizard"].update(implementation_state="native_ui_crop_and_axis_aligned_rectangle_adapter",
            runtime_state="native_parameter_readback" if "rectangle" in self.a.crop.verified else "not_exercised",
            reason="The native UI Crop and legacy catalog Crop share a preset name but expose different parameter/output signatures. Add through the guarded native side tool above an observed source row; edit the current Crop with normalized top-left rectangle coordinates and inverse extents. Native rectangle readback does not itself establish rendered pixels or persistence. Rotated/sheared editing and per-channel overrides are outside this rectangle adapter.",
            evidence=[":/qt/qml/TextureTools/Tools/CropTextureToolGizmo.qml"],
            operations=["sampler_ui_crop_add", "sampler_crop_get", "sampler_crop_set"],
            wizard_action_verified="add" in self.a.crop.verified, rendered_crop_verified=False,
            saved_result_verified=False, coordinates="normalized_input_image_origin_top_left")
        result["tiling_wizard"].update(implementation_state="guarded_public_and_qt_tiling_settings",
            operations=["sampler_catalog", "sampler_layer_insert", "sampler_tiling_get", "sampler_tiling_set", "sampler_ui_tiling_commit"],
            runtime_state="native_parameter_readback" if "settings" in self.a.tiling.verified else "not_exercised",
            native_commit_required=True, native_commit_verified=self.a.ui_tiling.verified,
            reason="Uses the exact installed Tiling filter also shipped in Tile an organic material. SDK parameter edits require a separately observed native Threshold text commit before save in 6.0.4. The dedicated commit guards the selected layer/asset and unchanged full settings, and verifies a clean-to-dirty transition; an already-dirty document cannot prove a new commit. Save/reopen and rendered verification remain separate.",
            evidence=["Resources/assets/StarterAssets/Tiling.sbsar", "Resources/assets/QuickActions/tileanorganicmaterial.saqa",
                      ":/qt/qml/Components/Tweak.qml", ":/qt/qml/Substance/RenderableAssetsTweaker.qml",
                      ":/qt/qml/Panels/PropertiesPanel.qml", ":/qt-spectrum/Spectrum/Controls/SpectrumSlider.qml"],
            wizard_action_verified=False, rendered_result_verified=False, saved_result_verified=False)
        result["clone_stamp"].update(implementation_state="guarded_public_and_qt_clone_patch",
            operations=["sampler_catalog", "sampler_layer_insert", "sampler_clone_patch_get", "sampler_clone_patch_set",
                        "sampler_ui_clone_brush_observe", "sampler_ui_clone_brush_stroke"],
            runtime_state="native_parameter_readback" if "settings" in self.a.clone_patch.verified else "not_exercised",
            reason="Read/change shipped Clone Stamp common settings with full expected-state guards. The dedicated flat BrushWidget observer and straight ordinary-left stroke use standard Qt events, exact selected leaf/asset, full stack/settings and per-event geometry/foreground/hit guards. Source-selection modifiers and spherical input are refused. Event delivery alone does not prove mask pixels, output bindings, rendered effect or persistence.",
            evidence=["Resources/assets/StarterAssets/Clone Patch.sbsar", "Resources/assets/QuickActions/adjustimage.saqa",
                      ":/qt/qml/TextureTools/Tools/ClonePatchTextureTool.qml", ":/qt/qml/TextureTools/Tools/BrushWidget.qml"],
            native_commit_required=None, save_reopen_required=True, brush_strokes_verified=False,
            rendered_result_verified=False, saved_result_verified=False)
        for feature in ("capture_3d", "cloud_generation"):
            result[feature].update(implementation_state="removed_in_host", reason="Removed from current Sampler; legacy API names do not restore this feature.")
        result["dirty"].update(implementation_state="qt_header_readback", operation="sampler_ui_document_state",
            runtime_state="observed" if self._dirty_observed else "not_observed",
            reason="No public SDK dirty getter. Shipped Main.qml binds currentProjectNameText to session.saveNeeded ('*' / ' '). Read only the standard Qt label beside the exact current document name; unknown if absent or ambiguous.",
            evidence=[":/qt/qml/Sampler/AlchGUI/Main.qml"], public_sdk_getter=False)
        result["project_close"].update(implementation_state="unimplemented",
            reason="No public project-close API or independent close-project UI action has been established. The inspected FileMenu provides New/Open/Save/Quit; Main.qml's Home button only opens homeScreenLoader. Showing Home is not evidence that the native project was unloaded. Quit closes the application and is not exposed as project-close.",
            evidence=[":/qt/qml/Components/FileMenu.qml", ":/qt/qml/Sampler/AlchGUI/Main.qml"],
            home_screen_is_project_close=False, application_quit_is_project_close_adapter=False)
        return result

    def get(self, ctx, args):
        return self.capabilities()

    def panel_state(self, ctx, args):
        import sys
        module = sys.modules.get("sampler_mcp_host.plugin")
        if module is None:
            return {"qml_type_registered": False, "proxies": [], "state": "plugin_not_loaded"}
        from .ui_panel import panel_state
        return panel_state(module.panel_state())

    def panel_open(self, ctx, args):
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        if control.role != "named_side_button" or control.native.objectName() != "side_button_MCPNext":
            raise PreconditionError("bridge_panel_control_unconfirmed", "Observe the installed plugin's exact side_button_MCPNext control.")
        before = self.panel_state(ctx, {})
        if not before.get("qml_type_registered"):
            raise PreconditionError("bridge_qml_type_unregistered", "The fixed native loader must register the bridge type before opening its panel.")

        def verify():
            observed = self.panel_state(ctx, {})
            roots = [root for root in observed.get("panel_roots", ()) if root["visible"]]
            proxies = [proxy for proxy in observed.get("proxies", ()) if proxy["visible"] and proxy["bridgeEnabled"]
                       and proxy["object_name"] == "SamplerMCPNextBridgeProxy" and not proxy["error"]]
            verified = bool(roots and proxies)
            return {"verified": verified, "bridge_panel_open": bool(roots), "qml_proxy_ready": bool(proxies),
                    "panel": observed, "transport_remains_independent_of_panel": True,
                    "completion": "own_visible_QML_root_and_live_bridgeEnabled_proxy_readback"}

        if any(root["visible"] for root in before.get("panel_roots", ())):
            current = verify()
            if current["verified"]:
                return {**current, "feature_result_verified": True, "already_open": True}
            raise PreconditionError("bridge_panel_already_open_unready", "The panel is already visible but its proxy is not ready. Read the bounded proxy error; do not toggle it automatically.", before)
        return self.controls.perform(ctx, args, control, None, verify=verify,
            job_kind="sampler_ui_panel_open", verify_timeout=10)

    def definitions(self, ctx, args):
        from .ui_definitions import definitions
        return definitions(ctx, args)

    def document_state(self, ctx, args):
        from pathlib import Path
        state = self.a.document_state
        name = Path(state.path).stem if state.path else state.created_name if state.confirmed_unsaved else None
        if not name:
            return {"dirty": None, "dirty_state": "no_confirmed_document", "public_sdk_getter": False}
        witness = self.project_witness(name)
        if witness["dirty"] is not None:
            self._dirty_observed = True
        return {"dirty": witness["dirty"], "dirty_state": witness["dirty_state"],
                "expected_name": name, "matching_headers": witness["matching_headers"], "public_sdk_getter": False}

    def asset_witness(self, expected_name):
        from .qt_asset_selection import asset_witness
        return asset_witness(self, expected_name)

    def close(self):
        if self._controls is not None:
            self._controls.close()

    @staticmethod
    def main_window():
        from PySide6.QtGui import QGuiApplication
        windows = [window for window in QGuiApplication.topLevelWindows()
                   if window.objectName() == "mainWindow" and window.isVisible() and window.isExposed()]
        if len(windows) != 1:
            raise PreconditionError("main_window_unconfirmed", "Expected exactly one exposed mainWindow.")
        return windows[0]

    def dismiss(self, ctx, args):
        from PySide6.QtCore import QTimer, Qt
        from .qt_input import qtest as _qtest
        QTest = _qtest()
        window = self.main_window()
        self.controls.require_foreground(window)
        job = ctx.jobs.create("sampler_ui_dismiss")
        job.start()
        def observed():
            try:
                if self.a._closed or job.state not in {"queued", "running"}:
                    return
                ctx.sync_document(fingerprint=False)
                if ctx.document_id != job.document:
                    return
                state = self.observe(ctx, {"max_items": 2000, "max_depth": 32}, _issue_refs=False)
                job.succeed({"escape_delivered": True, "current_dialogs": state["current_dialogs"],
                             "observation_partial": state["partial"], "observation_truncated": state["truncated"]})
            except Exception as exc:
                job.finish("outcome_unknown", error={"code": "ui_dismiss_readback_failed", "message": str(exc)},
                    data={"escape_delivered": True, "automatic_retry": False})
        def apply():
            delivered = False
            try:
                if self.a._closed or job.state not in {"queued", "running"}:
                    return
                ctx.sync_document(fingerprint=False)
                if ctx.document_id != job.document:
                    return
                current = self.main_window()
                if not self.controls.same_window(current, window):
                    raise PreconditionError("qt_window_changed", "The observed main window changed before Escape delivery.")
                self.controls.require_foreground(current)
                self.a.invalidate_project_assets("qt_escape")
                delivered = True
                QTest.keyClick(current, Qt.Key.Key_Escape)
                QTimer.singleShot(150, self.a.callback(observed))
            except Exception as exc:
                job.finish("outcome_unknown" if delivered else "failed",
                    error={"code": getattr(exc, "code", "ui_dismiss_failed"), "message": str(exc)},
                    data={"event_delivery_started": delivered, "automatic_retry": False})
        # Do not enter application key handlers before the caller has a job ID.
        self.a.defer(apply)
        return job.accepted({"key": "Escape"})

    def snapshot(self, ctx, args):
        from .native import file_path
        from substance_mcp_common.errors import HostError
        path = file_path(args["path"], exists=False, suffix=".png")
        if path.exists() and not args.get("overwrite", False):
            raise PreconditionError("output_exists", "Snapshot destination already exists.")
        window = self.main_window()
        self.controls.require_foreground(window)
        # OS window pixels via QScreen; do not call the Sampler/Hydra renderer,
        # QQuickWindow.grabWindow or a native material rendering API.
        from PySide6.QtCore import QPoint
        origin = window.mapToGlobal(QPoint(0, 0))
        # Native window-DC capture can return a stale Vulkan/D3D backing image.
        # Capture the visible OS desktop rectangle occupied by our foreground
        # window, keeping caller-supplied IDs/coordinates out of this route.
        pixmap = window.screen().grabWindow(0, origin.x(), origin.y(), window.width(), window.height())
        if pixmap.isNull() or not pixmap.save(str(path), "PNG") or not path.is_file() or path.stat().st_size == 0:
            raise HostError("window_snapshot_failed", "The operating-system window capture did not produce a nonempty PNG.")
        return {"path": str(path), "bytes": path.stat().st_size, "width": pixmap.width(), "height": pixmap.height(),
                "method": "QScreen.grabWindow", "scope": "visible_OS_rectangle_of_own_foreground_window",
                "material_render_snapshot": False}

    def focus(self, ctx, args):
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtCore import QTimer
        windows = [window for window in QGuiApplication.topLevelWindows()
                   if window.objectName() == "mainWindow" and window.isVisible() and window.isExposed()]
        if len(windows) != 1:
            raise PreconditionError("main_window_unconfirmed", "Expected exactly one exposed mainWindow.")
        window = windows[0]
        job = ctx.jobs.create("sampler_ui_focus")
        job.start()
        window.requestActivate()
        def observed():
            from shiboken6 import isValid
            if job.state not in {"queued", "running"}:
                return
            if isValid(window) and window.isActive():
                try:
                    self.controls.require_foreground(window)
                except PreconditionError as exc:
                    job.fail("focus_request_not_granted", "Qt reports active but the operating system did not grant Sampler foreground. No fallback input was sent.", exc.data)
                    return
                job.succeed({"active": True, "foreground_verified": True, "method": "QWindow.requestActivate"})
            else:
                job.fail("focus_request_not_granted", "The normal window activation request was not granted. No fallback input was sent.")
        QTimer.singleShot(500, self.a.callback(observed))
        return job.accepted({"method": "QWindow.requestActivate"})

    def project_witness(self, name):
        """Recognize the observed 6.0 project header, never a model getter.

        The name label must share its immediate parent with the installed
        currentProjectNameText indicator in the exposed main window. A random
        matching library label cannot establish a native document.
        """
        observation = self.observe(self.a.ctx, {"scope": "main_window", "max_items": 300,
            "max_depth": 5, "max_windows": 12, "max_text": 1000}, _issue_refs=False)
        items = observation["items"]
        indicators = [item for item in items if item["object_name"] == "currentProjectNameText"
                      and item.get("visible") and "QQuickLabel" in item["qt_bases"]]
        matches = [(label, indicator) for indicator in indicators for label in items
                   if label["parent_index"] is not None and label["parent_index"] == indicator["parent_index"]
                   and label["window_index"] == indicator["window_index"] and label.get("visible")
                   and "QQuickLabel" in label["qt_bases"] and label.get("text") == name]
        # A standard Qt tooltip is not a document replacement/modal witness.
        # Keep menus and all other dialogs conservative, while avoiding loss
        # of our confirmed unsaved document just because a tooltip is visible.
        blocking = [dialog for dialog in observation["current_dialogs"] if not dialog.get("is_tooltip", False)]
        confirmed = bool(observation["main_window_found"] and not observation["partial"]
                         and not blocking and len(matches) == 1)
        indicator = matches[0][1].get("text") if len(matches) == 1 and not observation["partial"] else None
        dirty = True if indicator == "*" else False if indicator == " " else None
        return {"confirmed": confirmed, "expected_name": name,
                "evidence": "exposed_mainWindow_project_header_sibling_currentProjectNameText",
                "matching_headers": len(matches), "visible_dialogs": len(blocking),
                "nonblocking_tooltips": len(observation["current_dialogs"]) - len(blocking),
                "dirty": dirty, "dirty_state": "observed_Qt_session_saveNeeded_indicator" if dirty is not None else "header_unconfirmed"}

    def observe(self, ctx, args, _issue_refs=True):
        """Fixed Qt UI state only: no model values, methods, context eval or render.

        Imports are deliberately lazy. Bootstrap does not load QtQuick merely
        because the domain adapter contains this optional observation route.
        """
        import math
        from collections import deque
        from PySide6.QtCore import QObject, QCoreApplication, QThread, Qt
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQuick import QQuickItem, QQuickWindow
        from shiboken6 import getCppPointer, isValid
        from . import phases
        from .qt_state import control_state

        app = QCoreApplication.instance()
        if not isinstance(app, QGuiApplication) or QThread.currentThread() != app.thread():
            raise PreconditionError("ui_main_thread_required", "Observe Qt controls only on the host GUI main thread.")
        if QCoreApplication.closingDown():
            raise PreconditionError("ui_closing", "Do not traverse Qt controls while the application is closing.")
        limits = {"max_windows": args.get("max_windows", 12), "max_items": args.get("max_items", 500),
                  "max_depth": args.get("max_depth", 8), "max_text": args.get("max_text", 240)}
        selected_scope = args.get("scope", "main_window")
        include_hidden = args.get("include_hidden_controls", False)

        def enum_text(value):
            return value.name if hasattr(value, "name") else str(value)

        def text(value):
            return value[:limits["max_text"]] if isinstance(value, str) else None

        def finite(value):
            return float(value) if type(value) in (int, float) and math.isfinite(value) else None

        def classes(obj):
            result, meta = [], obj.metaObject()
            for _ in range(20):
                if meta is None:
                    break
                value = meta.className()
                result.append(value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value))
                meta = meta.superClass()
            return result

        phases.record("ui.observe.begin", main_thread=True)
        native_windows = QGuiApplication.topLevelWindows()
        windows, items, errors = [], [], []
        native_items = {}
        queue, seen, scheduled, retained, current_dialogs = deque(), set(), set(), [], []
        truncated_windows = len(native_windows) > limits["max_windows"]
        truncated_depth = False
        truncated_items = False
        hidden_skipped = 0
        text_bases = {"QQuickText", "QQuickTextInput", "QQuickTextEdit", "QQuickLabel",
                      "QQuickAbstractButton", "QQuickTextField", "QQuickTextArea"}

        def enqueue(obj, window_index, parent_index, depth):
            nonlocal truncated_items, hidden_skipped
            if not isinstance(obj, QObject):
                # Native QML trees may return an unrecognized value wrapper.
                # Never treat it as a QObject or inspect arbitrary attributes.
                hidden_skipped += 1
                return
            if not isValid(obj):
                return
            if not isinstance(obj, QQuickItem) and not any(name in classes(obj) for name in
                    ("QQuickPopup", "QQuickDialog", "QQuickMessageDialog")):
                # Traverse the visual tree plus known non-visual Qt popups.
                # Engine/model/connection ownership graphs are not UI controls
                # and must not consume the bounded observation budget.
                return
            identity = getCppPointer(obj)[0]
            if identity in scheduled:
                return
            if not include_hidden and isinstance(obj, QQuickItem) and not obj.isVisible():
                hidden_skipped += 1
                return
            if not include_hidden and isinstance(obj, QQuickItem) and not self.controls.same_window(obj.window(), selected[window_index]):
                hidden_skipped += 1
                return
            if len(scheduled) >= limits["max_items"]:
                truncated_items = True
                return
            scheduled.add(identity)
            queue.append((obj, window_index, parent_index, depth))

        try:
            # Read only cheap fixed QWindow state while choosing roots. Hidden
            # windows never consume the default main-window item budget.
            candidates = native_windows[:128]
            candidates.sort(key=lambda window: (
                0 if window.objectName() == "mainWindow" and window.isVisible() and window.isExposed() else
                1 if window.isVisible() and window.modality() != Qt.WindowModality.NonModal else
                2 if window.isVisible() else 3))
            selected = candidates[:limits["max_windows"]]
            main_roots = [window for window in selected if window.objectName() == "mainWindow"
                          and window.isVisible() and window.isExposed()]
            main_window = main_roots[0] if len(main_roots) == 1 else None
            if main_window is None:
                active = [window for window in selected if window.type() == Qt.WindowType.Window
                          and window.isVisible() and window.isExposed() and window.isActive()]
                main_window = active[0] if len(active) == 1 else None
            for index, window in enumerate(selected):
                record = {"window_index": index, "title": text(window.title()), "object_name": text(window.objectName()),
                          "visible": window.isVisible(), "exposed": window.isExposed(),
                          "modality": enum_text(window.modality()), "type": enum_text(window.type()),
                          "is_dialog": window.type() == Qt.WindowType.Dialog,
                          "geometry": {"x": window.x(), "y": window.y(), "width": window.width(), "height": window.height()}}
                windows.append(record)
                if record["visible"] and (record["is_dialog"] or window.modality() != Qt.WindowModality.NonModal):
                    current_dialogs.append({"kind": "modal_window", **record})
                if selected_scope == "main_window" and window is not main_window:
                    continue
                if selected_scope == "visible_windows" and not record["visible"]:
                    continue
                if isinstance(window, QQuickWindow):
                    content = window.contentItem()
                    if content is not None:
                        enqueue(content, index, None, 0)
                # Some Quick Popup/Dialog objects are QObject children rather
                # than visual childItems. Traverse ownership, reading values
                # only on recognized built-in Qt UI control base classes.
                for child in window.children():
                    enqueue(child, index, None, 0)

            while queue and len(seen) < limits["max_items"]:
                obj, window_index, parent_index, depth = queue.popleft()
                if not isValid(obj):
                    errors.append({"window_index": window_index, "depth": depth, "code": "qt_object_deleted"})
                    continue
                identity = getCppPointer(obj)[0]
                if identity in seen:
                    continue
                seen.add(identity)
                retained.append(obj)
                try:
                    ancestry = classes(obj)
                    is_item = isinstance(obj, QQuickItem)
                    is_popup = "QQuickPopup" in ancestry
                    is_dialog = any(name in ancestry for name in ("QQuickDialog", "QQuickMessageDialog"))
                    if not include_hidden and (is_popup or is_dialog) and obj.property("visible") is not True:
                        hidden_skipped += 1
                        continue
                    output_index = parent_index
                    if is_item or is_popup or is_dialog:
                        output_index = len(items)
                        native_items[output_index] = obj
                        record = {"item_index": output_index, "parent_index": parent_index, "window_index": window_index,
                                  "depth": depth, "qt_class": ancestry[0], "qt_bases": ancestry,
                                  "object_name": text(obj.objectName()), "is_dialog": is_dialog, "is_popup": is_popup,
                                  "is_tooltip": "QQuickToolTip" in ancestry}
                        if is_item:
                            record.update(geometry={"x": finite(obj.x()), "y": finite(obj.y()),
                                                    "width": finite(obj.width()), "height": finite(obj.height())},
                                          visible=obj.isVisible(), enabled=obj.isEnabled(), active_focus=obj.hasActiveFocus())
                            record["qt_control_state"] = control_state(obj, ancestry)
                            if text_bases.intersection(ancestry):
                                # Constant Qt control property; never a model,
                                # QML context, arbitrary named property or SDK value.
                                echo = self.controls.echo_mode(obj) if "QQuickTextInput" in ancestry else 0
                                echo = getattr(echo, "value", echo)
                                if echo == 0:
                                    record["text"] = text(obj.property("text"))
                                else:
                                    record.update(text=None, text_redacted=True)
                            if _issue_refs:
                                parent, layer_name = parent_index, False
                                if "QQuickText" in ancestry:
                                    for _ in range(32):
                                        if parent is None:
                                            break
                                        inherited = items[parent]
                                        if any(value.split("_QMLTYPE_")[0] == "LayerBase" for value in inherited["qt_bases"]):
                                            layer_name = True
                                            break
                                        parent = inherited["parent_index"]
                                # Bind the export button from the downward observation.
                                # Walking QObject parents again can specialize and
                                # invalidate live PySide wrappers in this host.
                                parent, export_panel, lineage, observed_ancestors = parent_index, None, [], []
                                for _ in range(32):
                                    if parent is None:
                                        break
                                    inherited = items[parent]
                                    lineage.append(native_items[parent])
                                    names = {value.split("_QMLTYPE_")[0] for value in inherited["qt_bases"]}
                                    for name in names & {"ExportPopup", "ExportGeneralParameters", "ExportMaterialParameters", "AlgBrowseField",
                                                         "MaterialModelPicker", "ChannelActivationPanel", "AlgStandardDialog", "LayerBase", "QuickStart",
                                                         "AlgBookPageValidation", "CreateNewMaterialDialog", "CreateNewMaterialPresetSelection",
                                                         "SpectrumSlider", "Tweak", "RenderableAssetsTweaker", "PropertiesPanel"}:
                                        observed_ancestors.append((name, native_items[parent]))
                                    if "ExportPanel" in names:
                                        export_panel = native_items[parent]
                                    parent = inherited["parent_index"]
                                control = self.controls.capture(ctx, obj, selected[window_index], ancestry, layer_name=layer_name,
                                    export_panel=export_panel, observed_ancestors=tuple(observed_ancestors),
                                    keepalive=tuple(lineage) if export_panel is not None or observed_ancestors else ())
                                if control is not None:
                                    record["control"] = control
                        else:
                            record["visible"] = obj.property("visible") is True
                            record["modal"] = obj.property("modal") is True
                            record["opened"] = obj.property("opened") is True
                            record["geometry"] = {"x": finite(obj.property("x")), "y": finite(obj.property("y")),
                                                  "width": finite(obj.property("width")), "height": finite(obj.property("height"))}
                        if is_dialog:
                            record["title"] = text(obj.property("title"))
                        items.append(record)
                        if (is_popup or is_dialog) and record["visible"]:
                            current_dialogs.append({"kind": "quick_dialog" if is_dialog else "quick_popup", **record})
                    if depth >= limits["max_depth"]:
                        if obj.children() or (is_item and obj.childItems()):
                            truncated_depth = True
                        continue
                    children = list(obj.children())
                    if is_item:
                        children.extend(obj.childItems())
                    children.sort(key=lambda child: 0 if isinstance(child, QQuickItem) and child.isVisible() else 1)
                    # Deduplicate visual/ownership children before enforcing
                    # the shared queue/visit bound.
                    for child in children[:limits["max_items"]]:
                        enqueue(child, window_index, output_index, depth + 1)
                    if len(children) > limits["max_items"]:
                        truncated_items = True
                except RuntimeError:
                    # A deleted C++ wrapper is a partial observation, not an
                    # absent/successfully inspected dialog.
                    errors.append({"window_index": window_index, "depth": depth, "code": "qt_object_deleted"})
            return {"windows": windows, "windows_total": len(native_windows), "items": items, "current_dialogs": current_dialogs,
                    "foreground": self.controls.foreground_state(main_window) if main_window is not None else None,
                    "visited_objects": len(seen), "limits": limits,
                    "truncated": bool(truncated_windows or truncated_depth or truncated_items or queue), "partial": bool(errors), "errors": errors,
                    "dialog_state": "visible_dialogs_observed" if current_dialogs else "no_visible_dialog_within_observed_bounds",
                    "scope": selected_scope, "control_read_scope": "fixed_qt_window_and_control_state",
                    "main_window_found": main_window is not None, "hidden_controls_skipped": hidden_skipped,
                    "include_hidden_controls": include_hidden, "native_sampler_getters_called_by_observer": False,
                    "model_properties_read": False, "render_calls": False, "ui_actions": False}
        finally:
            phases.record("ui.observe.end", main_thread=True)

    def action(self, ctx, args):
        feature = args["feature"]
        state = self.capabilities()[feature]
        values = args.get("arguments", {})
        if feature == "dirty":
            if values:
                raise PreconditionError("dirty_arguments", "Dirty UI readback accepts no arguments.")
            return self.document_state(ctx, {})
        if feature == "usd_export":
            from sampler_mcp_contract.ui import EDITOR
            required = set(EDITOR) | {"asset", "format", "name", "path"}
            if not required <= set(values) or set(values) - required - {"subfolder", "timeout_seconds"}:
                raise PreconditionError("usd_export_arguments", "Supply the named USD adapter's observed Export button, asset, format, name and path.")
            return self.exports.submit(ctx, values)
        if feature == "layer_move":
            return self.layer_move.move(ctx, values)
        if feature == "crop_wizard":
            from sampler_mcp_contract.ui import EDITOR
            required = set(EDITOR) | {"source_layer", "source_control"}
            if set(values) != required:
                raise PreconditionError("crop_arguments", "Supply the Crop side button and exact source layer/observed row.",
                    {"required": sorted(required), "operation": "sampler_ui_crop_add"})
            ctx.require_project()
            return self.a.crop.add(ctx, values)
        named = {"layer_rename": self.named.rename, "layer_duplicate": self.named.duplicate,
                 "layer_blend_mode": self.named.blend, "material_model": self.named.model}
        if feature in named and state["implementation_state"] == "guarded_qt_adapter":
            from sampler_mcp_contract.ui import EDITOR, SELECT
            required = set(EDITOR if feature in ("layer_rename", "layer_duplicate") else SELECT)
            required.update(("layer", "name") if feature == "layer_rename" else
                            ("layer",) if feature == "layer_duplicate" else
                            ("layer", "blend_mode") if feature == "layer_blend_mode" else ("asset", "model"))
            if set(values) != required:
                raise PreconditionError("ui_domain_arguments", "Supply the named adapter's exact observed-control and domain arguments.",
                    {"required": sorted(required), "operation": state["operation"]})
            return named[feature](ctx, values)
        if feature == "snapshot":
            if set(values) - {"path", "overwrite"} or not isinstance(values.get("path"), str):
                raise PreconditionError("snapshot_arguments", "Supply a PNG path and optional boolean overwrite only.")
            if "overwrite" in values and type(values["overwrite"]) is not bool:
                raise PreconditionError("snapshot_arguments", "overwrite must be boolean.")
            return self.snapshot(ctx, values)
        if state["implementation_state"] == "native_setter_adapter":
            ctx.require_project()
            if feature == "material_model":
                if set(values) != {"asset", "value"}:
                    raise PreconditionError("setter_arguments", "Supply asset and value only.")
                record = self.a.assets.resolve(ctx, values["asset"])
                record.native.material_model = enum(self.a.api, "MaterialModel", values["value"])
                self.a.refs.observe_stack(record, invalidate=True)
                return self.a.assets.describe(ctx, record)
            if set(values) != {"layer", "value"}:
                raise PreconditionError("setter_arguments", "Supply layer and value only.")
            record = self.a.layers.resolve(ctx, values["layer"])
            value = values["value"]
            if feature == "layer_rename":
                if not isinstance(value, str) or not value.strip():
                    raise PreconditionError("invalid_layer_name", "Layer name must be nonempty.")
                record.native.name = value
            else:
                if record.native.type != self.a.api.LayerType.layer_material:
                    raise PreconditionError("not_material_layer", "Blend mode applies only to material layers.")
                record.native.blend_mode = enum(self.a.api, "BlendMode", value)
            self.a.refs.observe_stack(record.asset, invalidate=True)
            return {"asset": self.a.assets.describe(ctx, record.asset), "relist_layers": True,
                    "readback": {"name": record.native.name, "position": record.native.position,
                                 "blend_mode": None if record.native.blend_mode is None else enum_name(record.native.blend_mode)}}
        code = "removed_in_host" if state["implementation_state"] == "removed_in_host" else "legacy_unprobed" if state["implementation_state"] == "legacy_unprobed" else "unimplemented"
        raise PreconditionError(code, state["reason"], {"feature": feature, **state})
