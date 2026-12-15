import collections
import uuid

from designer_mcp_contract import tools
from .base import Base, handle, package_key, native_boundary, NATIVE_ERRORS
from .codec import Codec
from .packages import Packages
from .graphs import Graphs
from .patch import Patches
from .output import Outputs
from .ui import UI
from .specialized import Specialized
from .cli_jobs import CLIJobs
from .resources import Resources
from .viewer import Viewers
from .library import LibraryIndex
from .dependencies import Dependencies
from .inspector import Inspectors
from .library_ui import LibraryUI
from .lifecycle import install_reload_entrypoint


class Adapter(Base, Packages, Graphs, Patches, Outputs, UI, Specialized, CLIJobs, Resources, Viewers, LibraryIndex, Dependencies, Inspectors, LibraryUI):
    def __init__(self):
        import sd
        self.app = sd.getContext().getSDApplication()
        self.ctx = None
        self.codec = Codec(self)
        self.node_graphs, self.graph_owners, self.object_graphs = {}, {}, {}
        self._graph_definition_properties = {}
        self._epoch = str(uuid.uuid4())
        self._package_lifetimes = {}
        self._callbacks, self._timers, self._cli = [], [], {}
        self._processes = []
        self._sent = {}
        self._sent_index = {}
        self._docks = {}
        self._verified_inventories = {}
        self._current_request_id = None
        self._current_operation = None
        self._current_op_mutates = False
        self._fp_cache = {}
        self._fp_dirty_packages = set()
        self._fp_dirty_graphs = set()
        self._fp_events_trusted = False
        self._fp_stats = {"cache_hits": 0, "cache_misses": 0, "full_scans": 0, "selective_scans": 0, "sdk_graph_captures": 0}
        self._sequence, self._events = 0, collections.deque(maxlen=1000)
        self.tools = tools()
        self._tool_mutates = {item["name"]: bool(item.get("mutates", False)) for item in self.tools}
        self.handlers = {item["name"]: self._handler(getattr(self, "op_" + item["name"][9:])) for item in self.tools}
        try:
            self.register_callbacks()
            self._fp_events_trusted = bool(self._callbacks)
        except NATIVE_ERRORS:
            self.close()
            raise
        install_reload_entrypoint()

    def begin_request(self, request_id, operation):
        self._current_request_id = request_id
        self._current_operation = operation
        self._current_op_mutates = bool(self._tool_mutates.get(operation, False))

    def end_request(self):
        self._current_request_id = None
        self._current_operation = None
        self._current_op_mutates = False

    def invalidate_fingerprint(self, *, package=None, graph=None, all_entries=False):
        """Selectively invalidate cached graph/package fingerprints (D07)."""
        if all_entries or (package is None and graph is None):
            self._fp_cache.clear()
            self._fp_dirty_packages.clear()
            self._fp_dirty_graphs.clear()
            return
        if package is not None:
            uid = package.getUID()
            self._fp_dirty_packages.add(uid)
            self._fp_dirty_packages.add((uid, package.getFilePath()))
        if graph is not None:
            try:
                uid = self.package_of(graph).getUID()
                self._fp_dirty_graphs.add((uid, graph.getUrl()))
            except NATIVE_ERRORS:
                pass
            if hasattr(graph, "getUrl"):
                self._fp_dirty_graphs.add(graph.getUrl())

    @staticmethod
    def _handler(method):
        return native_boundary(lambda ctx, args: method(args))

    def encode(self, value):
        return self.codec.encode(value)

    @native_boundary
    def document_key(self):
        # SDK mHandle values identify transient wrappers, not packages. Public
        # UIDs plus lifecycle callbacks identify a loaded document epoch.
        packages = list(self.app.getPackageMgr().getUserPackages())
        active = {package_key(p) for p in packages}
        if len(active) != len(packages):
            from substance_mcp_common.errors import PreconditionError
            raise PreconditionError("ambiguous_package_identity", "Loaded user package identities are not unique.")
        for old in set(self._package_lifetimes) - active:
            del self._package_lifetimes[old]
        result = []
        for package in packages:
            identity = package_key(package)
            self._package_lifetimes.setdefault(identity, str(uuid.uuid4()))
            result.append((identity, self._package_lifetimes[identity]))
        key = self._epoch, tuple(sorted(result))
        if getattr(self, "_owner_document_key", None) != key:
            self.node_graphs.clear()
            self.graph_owners.clear()
            self.object_graphs.clear()
            self._graph_definition_properties.clear()
            # DS-08 & D07: Clear/rotate interop history and fingerprint cache on document transitions.
            self._sent.clear()
            if hasattr(self, "_sent_index"):
                self._sent_index.clear()
            self.invalidate_fingerprint(all_entries=True)
            self._owner_document_key = key
        return key

    @native_boundary
    def status(self):
        packages = list(self.app.getPackageMgr().getUserPackages())
        return {"host_version": self.app.getVersion(), "project_open": bool(packages),
                "path": packages[0].getFilePath() if len(packages) == 1 else None,
                "dirty": any(p.isModified() for p in packages), "busy": False,
                "packages_open": len(packages), "multi_document": True}

    @native_boundary
    def fingerprint(self):
        # D07: Use event-invalidated selective caching for read operations,
        # enforcing mandatory full recheck before mutating operations and
        # automatic full-scan fallback when invalidation events are absent.
        force_full = bool(getattr(self, "_current_op_mutates", False)) or not bool(getattr(self, "_fp_events_trusted", False))
        return self.document_fingerprint(force_full=force_full)

    @native_boundary
    def capabilities(self):
        return {"product": "designer", "native_api": "installed sd Python SDK", "runtime_verification": "unprobed_until_observed",
                "value_codec": self.codec.support(), "document_identity": "usable public UID, or normalized path for zero-UID archives, plus load lifecycle epoch; wrapper-handle independent",
                "graph_families": {"compositing": "native_factory", "function": "native_factory_and_property_graph",
                    "fxmap": "owner_node_referenced_graph_only", "pixel_processor": "runtime_definition_and_property_graph_context",
                    "sdf": "installed_library_function_instances_and_explicit_compositing_renderer_scene_graph; compute_export_separate"},
                "package_dependencies": "native_recursive_read_and_saved_owner_reload_with_updatePackages; unresolved_entries_preserved",
                "dynamic_properties": "SDNode_or_SDResource_newProperty_deleteProperty; native_owner_context_required",
                "removed": {name: {"state": "removed_in_host"} for name in ("mdl", "iray", "model")},
                "compute": {"thread": "host Qt main thread", "synchronous_native": True, "cancellable": False},
                "thumbnail": {"cancellable": True, "result": "graph icon; not proof of 3D viewer/SDF result"},
                "cloning": "snapshot-supported values, nested property/FX graphs and internal edges; rejects opaque state",
                "resource_source_change_reload": {"state": "replacement_resource_and_instance_rebinding", "native_ids_preserved": False,
                    "original_resource_retained": True, "metadata_url_references_rebound": "explicit_keys_only; native_URL_setter_and_resolution_readback"},
                "ui": {"native": ["current_graph", "selection", "open", "focus", "callbacks"],
                       "qt": "observed viewer actions/buttons/scene-tree selection, typed choice/numeric/toggle controls, paired viewer/native-output capture",
                       "viewer_capture": "Windows_desktop_composition; foreground_unoccluded_host_required; saved_PNG_decode_checked",
                       "viewer_camera_environment_mesh": "actual initialized viewer menus, scene tree and Properties controls; no public SDK camera transform object or inferred material assignment",
                       "properties_panel": "observed_subject_labels_and_typed_controls; exact_state_digest_required; owned_action_dialogs",
                       "library_selection": "native_Qt_models_and_MIME_readback; selection_does_not_establish_environment_binding",
                       "environment_file_binding": {"state": "implemented_native_URI_drag_and_saved_scene_readback",
                           "scene_file_route": "viewer_scene_environment_prepare_creates_distinct_same_directory_v10_input; explicit_native_Load_State_then_Save_Current_State_and_binding_readback",
                           "scene_preparation_is_live_application": False,
                           "input_delivery": "manual_real_gesture_or_optional_bounded_Windows_PointerDrag; automatic_route_not_live_verified",
                           "native_acceptance": "QDrag_Copy_Link_result_and_exact_target_Drop; IgnoreAction_can_leave_native_changes_and_returns_outcome_unknown",
                           "binding_readback": "viewer_scene_environment_read_of_explicit_native_sbsscn_v10; optional_Save_Current_State_job_time_correlation",
                           "current_live_environment_getter": False, "generic_drop_acceptance_is_edit_completion": False,
                           "requires": "explicit_native_Library_HDR_EXR_URI_and_viewer_target; automatic_requires_unoccluded_foreground_own_host; saved_scene_binding_and_GPU_effect_checked_separately"},
                       "undo_redo": "discovered Qt actions only; no native rollback API"},
                "cli": self.cli_capabilities(),
                "sat_runner": {"module": "designer_mcp.sat_runner", "qt_free": True, "designer_independent": True},
                "preview_receipt": {"sources": ["live_graph", "exported_material"], "appearance_states": ["evaluated", "not_evaluated", "preview_source_mismatch"]},
                "fingerprint_cache": {"mode": "event_invalidated_selective", "pre_mutation_recheck": True, "fallback_without_events": "full_scan"},
                "interop_receipt": "native dispatch only; receiver import remains unobserved"}

    def close(self):
        owner = getattr(self, "_environment_uri_drag", None)
        if owner is not None:
            owner.cancel()
            owner.close()
        for process in list(self._processes):
            process.kill()
            process.waitForFinished(1000)
            process.deleteLater()
        self._processes.clear()
        for manager, callback_id in self._callbacks:
            try:
                manager.unregisterCallback(callback_id)
            except NATIVE_ERRORS as exc:
                if self.ctx is not None:
                    self.ctx.cleanup_errors.append(str(exc))
        self._callbacks.clear()
        for timer in self._timers:
            timer.stop()
            timer.deleteLater()
        self._timers.clear()
        import shiboken6
        for dock in self._docks.values():
            if shiboken6.isValid(dock):
                dock.close()
                dock.deleteLater()
        self._docks.clear()
