"""Sampler-owned domain adapter for the shared, authenticated HostBridge."""
import math
from PySide6.QtCore import QObject, Signal, Slot, Qt, QCoreApplication, QThread
import substance_sampler
from sampler_mcp_contract import tools
from substance_mcp_common.errors import HostError, PreconditionError
from .native import ENUMS, enum_name
from .references import References
from .catalog import CatalogService
from .project import ProjectService
from .assets import AssetService
from .layers import LayerService
from .parameters import ParameterService
from .output import ExportService
from .workflows import WorkflowService
from .ui import UIService
from .crop import CropService
from .tiling import TilingService
from .clone_patch import ClonePatchService
from .ui_tiling import TilingUIService
from .ui_clone_patch import CloneBrushUIService
from .document_state import DocumentState
from .request_snapshot import RequestSnapshot
from . import phases


class CallbackDispatcher(QObject):
    requested = Signal(object)

    def __init__(self, adapter):
        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() != app.thread():
            raise RuntimeError("Create the callback dispatcher on Sampler's Qt main thread.")
        super().__init__(app)
        self.adapter = adapter
        self.requested.connect(self.run, Qt.ConnectionType.QueuedConnection)

    @Slot(object)
    def run(self, callback):
        if self.adapter is None:
            return
        try:
            self.adapter.run_callback(callback)
        except Exception as exc:
            self.adapter.last_error = str(exc)
            if self.adapter.ctx is not None:
                for job in self.adapter.ctx.jobs.active():
                    job.fail("sampler_callback_failed", str(exc))


class Adapter:
    retained_after_stop = set()

    def __init__(self, api=None):
        phases.record("adapter.constructor.begin")
        self.api = api or substance_sampler
        self.ctx = None
        self.last_error = None
        self._closed = False
        self._native_released = False
        self._transport_initializing = True
        self._asset_vector_inflight = False
        self._asset_read_requires_reopen = False
        self._asset_snapshot = RequestSnapshot()
        self._request_scopes = []
        self._request_operations = []
        # --run-script can run while the application's document subsystem is
        # still starting. Transport construction must not query native projects.
        self.document_state = DocumentState()
        self._last_status = {"host_version": None, "project_open": False, "path": None,
                             "dirty": None, "busy": False}
        self.dispatcher = CallbackDispatcher(self)
        phases.record("adapter.dispatcher.created", main_thread=True)
        self.refs = References(self)
        self.catalog = CatalogService(self)
        self.project = ProjectService(self)
        self.assets = AssetService(self)
        self.layers = LayerService(self)
        self.parameters = ParameterService(self)
        self.output = ExportService(self)
        self.workflows = WorkflowService(self)
        self.ui = UIService(self)
        self.crop = CropService(self)
        self.tiling = TilingService(self)
        self.clone_patch = ClonePatchService(self)
        self.ui_tiling = TilingUIService(self)
        self.ui_clone_brush = CloneBrushUIService(self)
        self.tools = tools()
        self.handlers = {
            "sampler_tiling_get": self.tiling.get, "sampler_tiling_set": self.tiling.set,
            "sampler_clone_patch_get": self.clone_patch.get, "sampler_clone_patch_set": self.clone_patch.set,
            "sampler_ui_tiling_commit": self.ui_tiling.commit,
            "sampler_ui_clone_brush_observe": self.ui_clone_brush.observe,
            "sampler_ui_clone_brush_stroke": self.ui_clone_brush.stroke,
            "sampler_project_get": self.project.get, "sampler_project_create": self.project.create,
            "sampler_project_open": self.project.open, "sampler_project_save": self.project.save,
            "sampler_project_confirm_open": self.project.confirm_open,
            "sampler_project_recover_created": self.project.recover_created,
            "sampler_project_save_as": self.project.save_as, "sampler_catalog": self.catalog.catalog,
            "sampler_types": self.catalog.types, "sampler_preset_get": self.catalog.preset,
            "sampler_resources_import": self.catalog.import_resources, "sampler_assets_list": self.assets.list,
            "sampler_asset_selected": self.assets.selected, "sampler_asset_get": self.assets.get,
            "sampler_asset_create": self.assets.create, "sampler_asset_select": self.assets.select,
            "sampler_asset_delete": self.assets.delete, "sampler_asset_update": self.assets.update,
            "sampler_metadata_get": self.assets.metadata_get, "sampler_metadata_set": self.assets.metadata_set,
            "sampler_asset_channels": self.assets.channels, "sampler_images_import": self.assets.images_import,
            "sampler_textures_import": self.assets.textures_import, "sampler_layers_list": self.layers.list,
            "sampler_layer_get": self.layers.get, "sampler_layer_insert": self.layers.insert,
            "sampler_layer_remove": self.layers.remove, "sampler_layer_replace": self.layers.replace,
            "sampler_layer_preset": self.layers.preset, "sampler_layer_channels": self.layers.channels,
            "sampler_image_output_usage": self.layers.image_usage, "sampler_flatten": self.layers.flatten,
            "sampler_parameters_list": self.parameters.list, "sampler_parameter_set": self.parameters.set,
            "sampler_parameter_action": self.parameters.action, "sampler_export": self.output.export,
            "sampler_compute": self.output.compute, "sampler_cache_clear": self.output.clear_cache,
            "sampler_material_from_images": self.workflows.material, "sampler_batch_materials": self.workflows.batch,
            "sampler_batch_get": self.workflows.batch_get, "sampler_batch_cancel": self.workflows.batch_cancel,
            "sampler_batch_resume": self.workflows.batch_resume,
            "sampler_batch_photo_directory": self.workflows.folder,
            "sampler_ui_capabilities": self.ui.get, "sampler_ui_observe": self.ui.observe,
            "sampler_ui_action": self.ui.action,
            "sampler_ui_crop_add": self.crop.add,
            "sampler_crop_get": self.crop.get, "sampler_crop_set": self.crop.set,
            "sampler_ui_focus": self.ui.focus,
            "sampler_ui_activate": lambda c, a: self.ui.controls.activate(c, a),
            "sampler_ui_input": lambda c, a: self.ui.controls.input(c, a),
            "sampler_ui_panel_state": self.ui.panel_state,
            "sampler_ui_panel_open": self.ui.panel_open,
            "sampler_ui_dismiss": self.ui.dismiss, "sampler_ui_snapshot": self.ui.snapshot,
            "sampler_ui_layer_rename": lambda c, a: self.ui.named.rename(c, a),
            "sampler_ui_layer_rename_open": lambda c, a: self.ui.named.rename_open(c, a),
            "sampler_ui_layer_menu_open": lambda c, a: self.ui.named.menu_open(c, a),
            "sampler_ui_layer_duplicate": lambda c, a: self.ui.named.duplicate(c, a),
            "sampler_ui_layer_move": lambda c, a: self.ui.layer_move.move(c, a),
            "sampler_ui_layer_move_verify": lambda c, a: self.ui.layer_move.verify(c, a),
            "sampler_ui_layer_blend_mode": lambda c, a: self.ui.named.blend(c, a),
            "sampler_ui_material_model": lambda c, a: self.ui.named.model(c, a),
            "sampler_ui_material_model_confirm": lambda c, a: self.ui.named.model_confirm(c, a),
            "sampler_ui_view_settings": lambda c, a: self.ui.viewport.settings(c, a),
            "sampler_ui_view_channel": lambda c, a: self.ui.viewport.channel(c, a),
            "sampler_ui_definitions": self.ui.definitions,
            "sampler_ui_document_state": self.ui.document_state,
            "sampler_ui_asset_selection": lambda c, a: self.ui.asset_witness(a["expected_asset_name"]),
            "sampler_ui_export_open": lambda c, a: self.ui.exports.open(c, a),
            "sampler_ui_project_begin": lambda c, a: self.ui.project_creation.begin(c, a),
            "sampler_ui_project_material_model": lambda c, a: self.ui.project_creation.model(c, a),
            "sampler_ui_project_finish": lambda c, a: self.ui.project_creation.finish(c, a),
            "sampler_ui_export_settings": lambda c, a: self.ui.exports.settings(c, a),
            "sampler_ui_export_format": lambda c, a: self.ui.exports.format(c, a),
            "sampler_ui_export_destination": lambda c, a: self.ui.exports.destination(c, a),
            "sampler_ui_export_subfolder": lambda c, a: self.ui.exports.subfolder(c, a),
            "sampler_ui_usd_export": lambda c, a: self.ui.exports.submit(c, a),
            "sampler_ui_history_state": lambda c, a: self.ui.history.state(c, a),
            "sampler_ui_history_menu_open": lambda c, a: self.ui.history.menu_open(c, a),
            "sampler_ui_history": lambda c, a: self.ui.history.apply(c, a),
            "sampler_ui_light_set_number": lambda c, a: self.ui.settings.light_number(c, a),
            "sampler_ui_light_set_toggle": lambda c, a: self.ui.settings.light_toggle(c, a),
            "sampler_ui_camera_select": lambda c, a: self.ui.settings.camera_select(c, a),
            "sampler_ui_camera_field_of_view": lambda c, a: self.ui.settings.camera_fov(c, a),
        }
        phases.record("adapter.constructor.end")

    def defer(self, callback):
        # Even after stop, queued terminal callbacks must release controllers.
        self.dispatcher.requested.emit(callback)

    def begin_request(self, request_id, operation):
        # IDs/arguments are never logged or retained by the membership cache.
        from substance_mcp_common.request_ledger import is_control_operation
        if self.output.has_active_fence() and not is_control_operation(operation):
            descriptor = None
            if self.ctx is not None and self.ctx.registry is not None:
                entry = self.ctx.registry.operations.get(operation)
                if entry is not None:
                    descriptor = entry[0]
            if descriptor is not None and descriptor.get("mutates"):
                raise PreconditionError(
                    "native_operation_fence_active",
                    "A prior native export/compute operation is fenced pending terminal callback or verified host recovery. "
                    "Read-only status and diagnostics remain available; mutations and automatic retries are blocked.",
                    self.output.fence_status(),
                )
        self._request_scopes.append(self._asset_snapshot.begin())
        self._request_operations.append(operation)

    def end_request(self):
        if self._request_scopes:
            self._asset_snapshot.end(self._request_scopes.pop())
        if self._request_operations:
            self._request_operations.pop()

    def run_callback(self, callback, *args):
        scope = self._asset_snapshot.begin()
        try:
            return callback(*args)
        finally:
            self._asset_snapshot.end(scope)

    def callback(self, callback):
        # Timer delivery must finish before entering the SDK. A native asset
        # read hung in the timer-delivered UI preflight, whereas transport
        # requests use the QObject queued dispatcher. Use that same boundary
        # here, without carrying a request snapshot across it. Coalesce ticks
        # of periodic timers while their callback is already queued.
        pending = False
        def fresh_turn(*args):
            nonlocal pending
            if pending:
                return
            pending = True
            def invoke():
                nonlocal pending
                try:
                    callback(*args)
                finally:
                    pending = False
            try:
                self.defer(invoke)
            except Exception:
                pending = False
                raise
        return fresh_turn

    def invalidate_project_assets(self, reason):
        self._asset_snapshot.invalidate(reason)

    def transport_ready(self):
        """Arm lazy SDK reads without performing one during bootstrap."""
        self._transport_initializing = False
        phases.record("adapter.transport_ready")

    def read_project_path(self):
        self.require_sdk_thread()
        from .startup import note_native_probe
        note_native_probe()
        with self._asset_snapshot.readonly_native_read(), phases.native_call("get_project_path"):
            path = self.api.get_project_path() or ""
        if self.document_state.observe_path(path):
            self.invalidate_project_assets("observed_document_replacement")
            self.refs.clear()
            self.workflows.document_changed()
        state = self.document_state
        if not path and state.confirmed_unsaved and state.created_name:
            if not self.ui.project_witness(state.created_name)["confirmed"]:
                self.invalidate_project_assets("unsaved_document_unconfirmed")
                state.revoke_unsaved()
                self.refs.clear()
                self.workflows.document_changed()
        if self.document_state.replacement_uncertain and self.document_state.pending_previous_path:
            return self.document_state.path or ""
        return path

    @property
    def _project_known(self):
        return self.document_state.known

    @property
    def _path(self):
        return self.document_state.path

    def project_assets(self, refresh=False):
        # GUI readiness says nothing about whether the home screen has a native
        # project. Never ask for a project's asset vector without this guard.
        if self._transport_initializing or not self._project_known:
            self.invalidate_project_assets("no_confirmed_project")
            phases.record("native.get_project_assets.skipped", reason="no_confirmed_project")
            return []
        self.require_sdk_thread()
        if self.document_state.replacement_uncertain:
            raise PreconditionError("project_replacement_unconfirmed",
                "Resolve the native project dialog and confirm the owned open job before reading or editing assets.")
        if self._asset_read_requires_reopen:
            raise PreconditionError("native_ui_edit_requires_reopen",
                "Native asset enumeration is unavailable after this UI edit. Save using the application UI and reopen the project before querying assets; do not repeat the edit.")
        if self.output.operations or self.output.has_active_fence():
            raise PreconditionError("native_controller_active", "Asset enumeration is refused while this bridge owns or fences a native export/compute controller. This is not a global Sampler computation-ready getter.")
        return self._asset_snapshot.get(self.document_state.epoch, self._fetch_project_assets, refresh=refresh)

    def _fetch_project_assets(self):
        self._asset_vector_inflight = True
        phases.record("native.asset_vector.context", main_thread=True)
        try:
            with phases.native_call("get_project_assets"):
                return list(self.api.get_project_assets())
        finally:
            self._asset_vector_inflight = False

    def require_sdk_thread(self):
        """Reject wrong-thread/reentrant reads instead of waiting on a lock.

        Qt readiness is not native project/computation readiness. The installed
        API exposes no nonblocking global readiness/mutex getter, so none is
        fabricated here and wait_for_computation is never injected as a guard.
        """
        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() != app.thread() or QCoreApplication.closingDown():
            raise PreconditionError("sampler_sdk_gui_thread_required", "This host performs native document reads only on its established Sampler Qt GUI thread while the application is running.")
        if self._asset_vector_inflight:
            raise PreconditionError("native_asset_read_reentry", "A native asset enumeration is already in progress. No nested document read was attempted.")

    def adopt_path(self):
        # Do not route a successful save-as through observe_path: it changes a
        # saved filename, not the underlying native document.
        with self._asset_snapshot.readonly_native_read(), phases.native_call("get_project_path"):
            path = self.api.get_project_path() or ""
        self.document_state.adopt_saved_path(path)

    def replace_document(self, path=None, confirmed=False, uncertain=False):
        self.invalidate_project_assets("document_replacement")
        if path is None:
            with phases.native_call("get_project_path"):
                path = self.api.get_project_path() or ""
        self.document_state.replace(path, confirmed=confirmed, uncertain=uncertain)
        if confirmed and not uncertain:
            self._asset_read_requires_reopen = False
        self.refs.clear()
        if self.ctx is not None:
            # Save-before-open preserves the job's epoch, so sync_document may
            # not clear these handles. Release them before native replacement;
            # leave locally retained creation ControlRecords and jobs intact.
            self.ctx.refs.clear()
        self.workflows.document_changed()

    def document_key(self):
        if self._transport_initializing:
            return self.document_state.epoch
        if self._asset_vector_inflight and self._request_operations and self._request_operations[-1] in {
            "sampler_job_get", "sampler_job_list", "sampler_job_cancel",
            "sampler_request_get", "sampler_diagnostics", "sampler_capabilities",
        }:
            # Sampler 6.1.0.0's get_project_assets() pumps Qt internally; pure
            # control/status polling must read in-memory state without re-entering
            # the native SDK via get_project_path().
            return self.document_state.epoch
        self.read_project_path()
        # No public persistent project UUID exists. This epoch is stable across
        # our save_as, changes on replacement and on observed external path change.
        return self.document_state.epoch

    def fingerprint(self):
        if self._transport_initializing:
            return []
        if ((self._asset_read_requires_reopen or self.document_state.replacement_uncertain)
                and self._request_operations
                and self._request_operations[-1] in {"sampler_status", "sampler_window_target",
                    "sampler_diagnostics", "sampler_capabilities", "sampler_ui_observe",
                    "sampler_ui_focus", "sampler_project_confirm_open",
                    "sampler_project_open", "sampler_project_create",
                    "sampler_bridge_reload", "sampler_ui_activate", "sampler_ui_dismiss",
                    "sampler_ui_project_begin", "sampler_ui_project_material_model", "sampler_ui_project_finish"}):
            # Diagnostic/recovery/open requests still enforce idle/preservation and
            # document epoch guards; they must not enumerate the unsafe old asset
            # vector before confirmation or replacement. All asset operations remain refused.
            return {"native_asset_readback": "requires_document_confirmation", "epoch": self.document_state.epoch}
        result = []
        active_name = self.assets.active_name() if self._project_known else ""
        assets = self.project_assets()
        with self._asset_snapshot.readonly_native_read():
            for native in assets:
                asset = self.refs.asset(native)
                layers = self.refs.observe_stack(asset)
                with phases.native_call("fingerprint_asset_properties"):
                    result.append({"token": asset.token, "name": native.name, "resolution": self.assets.resolution(native, active_name),
                                   "model": enum_name(native.material_model), "generation": asset.generation,
                                   "layers": [{"name": layer.name, "position": layer.position, "type": enum_name(layer.type)} for layer in layers]})
        return result

    def validate_reference(self, record, kind):
        if kind == "sampler_qt_control":
            self.ui.controls.validate(record)
            return
        self.refs.validate(record, kind)

    def reload_state(self):
        """Copy document knowledge only; native objects and sessions never move."""
        return {**self.document_state.snapshot(),
                "asset_read_requires_reopen": self._asset_read_requires_reopen,
                "pending_layer_moves": self.ui._layer_move.pending if self.ui._layer_move else {}}

    def restore_reload_state(self, state):
        current = self.read_project_path()
        same_path = current == (state.get("path") or "")
        self.replace_document(path=current,
            confirmed=bool(same_path and state.get("confirmed_unsaved")),
            uncertain=bool(same_path and state.get("replacement_uncertain")))
        self._asset_read_requires_reopen = bool(state.get("asset_read_requires_reopen"))
        if state.get("pending_layer_moves"):
            self.ui.layer_move.pending = state["pending_layer_moves"]
        if same_path and state.get("created_name"):
            self.document_state.record_creation(state["created_name"], state.get("expected_path"))
        self.ctx.sync_document(fingerprint=False)

    def status(self):
        app = QCoreApplication.instance()
        if self._transport_initializing:
            return self._last_status
        path = self.read_project_path() or None
        dirty = self.ui.document_state(self.ctx, {}) if self._project_known else {"dirty": None, "dirty_state": "no_confirmed_document"}
        from .startup import status as startup_status
        self._last_status = {"host_version": app.applicationVersion() if app else None,
                "project_open": bool(path or self._project_known),
                "path": path, "dirty": dirty["dirty"],
                "busy": bool(self.output.operations or self.output.has_active_fence() or self.workflows.busy()),
                "native_operation_fence": self.output.fence_status(),
                "save_fence": self.project.save_fence_status(),
                "dirty_state": dirty["dirty_state"],
                "asset_read_requires_reopen": self._asset_read_requires_reopen,
                "project_state": self.document_state.state,
                "startup": startup_status()}
        return self._last_status

    def encode(self, value):
        if value is None or isinstance(value, (str, bool, int)):
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise HostError("nonfinite_result", "Sampler returned a non-finite number.")
            return value
        if isinstance(value, self.api.Usage):
            return {"id": value.id, "label": value.label}
        for name in ENUMS:
            cls = getattr(self.api, name, None)
            if cls is not None and isinstance(value, cls):
                return enum_name(value)
        if isinstance(value, dict):
            return {str(key): self.encode(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [self.encode(item) for item in value]
        raise HostError("unserialized_sampler_value", "No explicit serializer for " + type(value).__name__)

    def route_classification(self):
        stable_python = sorted(
            t["name"] for t in self.tools
            if t.get("route") in ("python", "native_domain_readback", "native_domain_adapter")
        )
        version_specific_qt = sorted(
            t["name"] for t in self.tools
            if str(t.get("route", "")).startswith(("qt_", "installed_qml_"))
        )
        return {
            "stable_python_api_routes": stable_python,
            "version_specific_qt_ui_routes": version_specific_qt,
            "total_domain_tools": len(self.tools),
            "ui_enabled_is_not_verified_support": True,
            "live_evidence_required_for_ui_support": True,
        }

    def capabilities(self):
        return {"native_api": "substance_sampler", "material_models": self.catalog.types(self.ctx, {}).get("MaterialModel", []),
                "route_classification": self.route_classification(),
                "automation_boundaries": {
                    "public_project_create": "refused_in_6_0_4_use_custom_project_ui_wizard",
                    "material_model_conversion": "asm_to_openpbr_only_requires_ui_confirmation_and_reopen",
                    "layer_move": "rejects_image_opacity_channel_and_requires_save_reopen_verification",
                    "usd_export": "windows_only_writer_lock_profile_no_overwrite",
                    "native_operation_fence": "retained_until_real_terminal_callback_or_verified_host_recovery",
                },
                "native_readiness": {"gui_thread_required_by_bridge": True,
                    "global_native_computation_ready_getter": False, "global_project_mutex_state_available": False,
                    "busy_scope": "bridge_jobs_controllers_fences_and_batches_only", "blocking_wait_injected_as_guard": False},
                "types_operation": "sampler_types", "catalog_operation": "sampler_catalog",
                "reference_identity": {"persistent_native_uid": False, "document_epoch": "session_and_observed_project_path",
                    "same_path_external_reopen": "not_authoritatively_observable", "layers": "retained_native_target_and_stack_generation",
                    "assets": "retained_native_target_unique_current_name_witness",
                    "same_name_external_replacement": "held_as_reference_ambiguous_when_detectable_public_API_has_no_UUID",
                    "confirmed_unsaved": "retained_across_unchanged_empty_path_reads",
                    "external_unsaved_close": "not_observable_without_a_host_UI_document_observer"},
                "physical_size": {"native_unit": "cm", "normalized_model_unit": "m", "input_units": ["m", "cm", "mm", "in"],
                    "evidence": "Installed 6.0.4 executable: PhysicalSizeUtils.prettyPrint uses GUIApp.Units.stringToMeter(vector3.x, cm)."},
                "computation": {"method": "temporary_png_export_controller_barrier_or_verified_final_export",
                    "temporary_outputs_removed": True,
                    "default_timeout_seconds": self.output.default_compute_timeout,
                    "default_cancel_grace_seconds": self.output.default_cancel_grace,
                    "final_export_subsumes_barrier_when_guaranteed": self.output.final_export_guarantees_compute,
                    "cost": "Temporary barrier renders and writes PNGs at native document resolution; skipped when verified final native export guarantees graph compute completion (reduces intermediate file I/O and observation calls).",
                    "wait_for_computation": "not_called_thread_context_unverified"},
                "export": {**self.output.capabilities(), "method": "Asset.export_material",
                    "completion": "native_controller_callbacks_staged_manifest_and_atomic_publish",
                    "callback_dispatch": "queued_to_Qt_main_thread", "deprecated_export": "not_used",
                    "timeout": "finite_default_deadline_native_cancel_then_cancel_grace_fence", "wait_for": "not_used_for_polling"},
                "batch": {"scope": "one_native_job_per_item_sequential", "whole_batch_tracking": "sampler_batch_get",
                    "preflight_collision_matrix": True,
                    "durable_workflow_store_optional": True,
                    "photo_directory": {"tool": "sampler_batch_photo_directory", "recursive": False,
                                        "source_grouping": "one_photo_per_asset"},
                    "accepted_job_id": "first_item_only", "rollback": False,
                    "resume": {"tool": "sampler_batch_resume", "scope": "never_started_items_same_session_or_durable_journal",
                               "automatic_retry": False, "unknown_outcome_or_cleanup_failure": "requires_recovery"}},
                "ui_features": self.ui.capabilities()}

    def close(self):
        if self._closed:
            return
        phases.record("adapter.close.begin", main_thread=True)
        self._closed = True
        self._transport_initializing = True
        self._asset_snapshot.clear()
        self._request_scopes.clear()
        self.ui.close()
        phases.record("adapter.close.qt_refs_released")
        self.output.close()
        # Retain export controller owners if cancellation is still pending. Qt
        # callback delivery may outlive a panel or a bridge stop request.
        if not self.output.operations and not self.output.has_active_fence():
            self.release_native_references()
        else:
            self.retained_after_stop.add(self)
        phases.record("adapter.close.end")

    def release_native_references(self):
        """Release only our retained wrappers on the GUI thread, before teardown."""
        if self._native_released:
            return
        self._native_released = True
        phases.record("adapter.release_native.begin", main_thread=True)
        self.refs.clear()
        if self.ctx is not None:
            self.ctx.refs.clear()
        self.handlers.clear()
        self.dispatcher.requested.disconnect(self.dispatcher.run)
        self.dispatcher.adapter = None
        self.dispatcher.deleteLater()
        phases.record("adapter.release_native.end")
