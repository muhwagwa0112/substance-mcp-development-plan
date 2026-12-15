"""Native project creation through observed standard Qt wizard controls."""
from pathlib import Path
from substance_mcp_common.errors import PreconditionError
from .ui_export import ExportUIService, export_items


from .host_versions import PROJECT_CREATION_UI_VERSIONS


class ProjectCreationUIService:
    SUPPORTED_VERSIONS = PROJECT_CREATION_UI_VERSIONS

    def __init__(self, adapter):
        self.a = adapter
        self.pending = None

    @classmethod
    def require_supported_version(cls):
        from PySide6.QtCore import QCoreApplication
        app = QCoreApplication.instance()
        version = app.applicationVersion() if app else None
        if version not in cls.SUPPORTED_VERSIONS:
            raise PreconditionError(
                "project_creation_ui_version_unprobed",
                "The Custom Project Qt UI wizard route is verified only for Sampler 6.0.4; refusing unprobed host version before clicking UI controls.",
                {"host_version": version, "supported_versions": list(cls.SUPPORTED_VERSIONS), "route_kind": "version_specific_qt_ui"},
            )

    context = staticmethod(ExportUIService.context)

    @staticmethod
    def configuration(root, scope):
        from .qt_controls import QtControls
        names, directories, models = [], [], []
        observed, retained = export_items(root)
        for item, ancestry, context in observed:
            if scope not in context:
                continue
            if "QQuickTextInput" in ancestry and "QQuickComboBox" not in context:
                if QtControls.echo_mode(item) != 0:
                    continue
                (directories if "AlgBrowseField" in context else names).append(item.property("text"))
            if "QQuickComboBox" in ancestry and item.property("count") == 2:
                models.append((item.property("currentIndex"), item.property("currentText")))
        return {"names": names, "directories": directories, "models": models}

    def owned(self, ctx):
        pending = self.pending
        if pending is None or pending["epoch"] != self.a.document_state.epoch:
            raise PreconditionError("owned_project_creation_required",
                "Start this bridge's native Custom Project flow with sampler_ui_project_begin first.")
        return pending

    def begin(self, ctx, args):
        from PySide6.QtCore import QCoreApplication
        self.require_supported_version()
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        root = self.context(control, "QuickStart")
        if control.role != "button" or root is None:
            raise PreconditionError("project_create_control_unconfirmed", "Observe the Custom Project page's actual Create button.",
                {"role": control.role, "observed_contexts": [name for name, _ in control.observed_ancestors]})
        if control.state["text"] != QCoreApplication.translate("QuickStart", "Create"):
            raise PreconditionError("project_create_control_unconfirmed", "Observe the Custom Project confirmation button.")
        self.a.ui.controls.validate(control, action=True)
        name, folder, candidate = self.a.project.destination(args)
        if not folder.is_dir() or candidate.exists():
            raise PreconditionError("project_destination_unavailable", "Use an existing folder and a new SSA destination.")
        before = self.configuration(root, "QuickStart")
        if (before["names"] != [name] or len(before["directories"]) != 1
                or not Path(before["directories"][0]).is_absolute()
                or Path(before["directories"][0]).resolve() != folder):
            raise PreconditionError("project_settings_unconfirmed", "Configure the native Custom Project name and folder first.", before)
        self.a.project.preserve(ctx, args)
        previous = self.a.document_state.snapshot()
        previous["pending_previous_path"] = self.a.document_state.pending_previous_path
        previous_path = self.a.read_project_path()

        def preflight():
            from .qt_project_navigation import page_state
            heading = QCoreApplication.translate("QuickStart", "Create a blank project with custom settings")
            if (not page_state(root, control.window, control.window_key, heading)["verified"]
                    or self.configuration(root, "QuickStart") != before or candidate.exists()):
                raise PreconditionError("project_settings_changed", "The native Custom Project page changed before input. No Create was sent.")

        preflight()
        self.a.replace_document(path="", uncertain=True)
        self.a.document_state.record_creation(name, candidate)
        self.a.document_state.pending_previous_path = previous_path
        ctx.sync_document(fingerprint=False)
        self.pending = {"epoch": self.a.document_state.epoch, "name": name, "path": str(candidate)}

        def verify():
            self.owned(ctx)
            observed = self.a.ui.observe(ctx, {"max_items": 2000, "max_depth": 32}, _issue_refs=False)
            dialogs = [item for item in observed["current_dialogs"] if item.get("visible") and any(
                value.split("_QMLTYPE_")[0] == "CreateNewMaterialDialog" for value in item.get("qt_bases", ()))]
            return {"verified": len(dialogs) == 1, "material_dialog_open": len(dialogs) == 1,
                    "project_created": False, "saved": False, "expected_path": str(candidate),
                    "next": "Select Adobe Standard Material, then sampler_ui_project_finish"}

        try:
            return self.a.ui.controls.perform(ctx, args, control, None, preflight=preflight, verify=verify,
                job_kind="sampler_ui_project_begin", verify_timeout=8)
        except Exception:
            # perform raises only before scheduling its one input callback.
            # Preserve prior document knowledge, with old refs still invalidated.
            for key in ("path", "confirmed_unsaved", "replacement_uncertain", "created_name", "expected_path", "pending_previous_path"):
                setattr(self.a.document_state, key, previous[key])
            self.pending = None
            ctx.sync_document(fingerprint=False)
            raise

    def model(self, ctx, args):
        from .qt_selection import select_combo
        self.require_supported_version()
        pending = self.owned(ctx)
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        root = self.context(control, "CreateNewMaterialDialog")
        scope = self.context(control, "CreateNewMaterialPresetSelection")
        if (root is None or scope is None or control.role != "combo_box" or control.state["count"] != 2):
            raise PreconditionError("project_material_model_unconfirmed", "Observe the two-option New Material model picker in this owned creation dialog.")
        before = self.configuration(root, "CreateNewMaterialPresetSelection")

        def preflight():
            self.owned(ctx)
            if root.property("visible") is not True or self.configuration(root, "CreateNewMaterialPresetSelection") != before:
                raise PreconditionError("project_material_dialog_changed", "The owned material settings changed before selection.")

        def verify():
            self.owned(ctx)
            observed = self.configuration(root, "CreateNewMaterialPresetSelection")
            return {"verified": observed["models"] == [(0, "Adobe Standard Material")]
                    and observed["names"] == before["names"], "settings": observed,
                    "project_created": False, "saved": False}

        values = {**args, "index": 0, "selected_text": "Adobe Standard Material"}
        return select_combo(self.a.ui.controls, ctx, values, verify=verify, preflight=preflight,
                            job_kind="sampler_ui_project_material_model")

    def finish(self, ctx, args):
        from PySide6.QtCore import QCoreApplication
        self.require_supported_version()
        pending = self.owned(ctx)
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        root = self.context(control, "CreateNewMaterialDialog")
        scope = self.context(control, "CreateNewMaterialPresetSelection")
        labels = {QCoreApplication.translate(context, "Create")
                  for context in ("CreateNewMaterialDialog", "CreateNewMaterialPresetSelection")}
        if (root is None or scope is None or control.role != "button" or control.state["text"] not in labels):
            raise PreconditionError("project_material_create_unconfirmed", "Observe the owned New Material dialog's actual Create button.")
        before = self.configuration(root, "CreateNewMaterialPresetSelection")
        name, target = args["asset_name"], Path(pending["path"])
        if (not name.strip() or before["names"] != [name]
                or before["models"] != [(0, "Adobe Standard Material")]):
            raise PreconditionError("project_initial_material_unconfirmed", "Confirm the exact native asset name and Adobe Standard Material picker first.", before)
        last_stamp, stable = None, 0

        def preflight():
            self.owned(ctx)
            if (root.property("visible") is not True or target.exists()
                    or self.configuration(root, "CreateNewMaterialPresetSelection") != before):
                raise PreconditionError("project_material_dialog_changed", "The initial material settings or destination changed. No Create was sent.")

        def verify():
            nonlocal last_stamp, stable
            from shiboken6 import isValid
            self.owned(ctx)
            actual = self.a.read_project_path()
            ready = bool(actual and Path(actual).resolve() == target and target.is_file()
                         and (not isValid(root) or root.property("visible") is not True))
            stamp = None
            if ready:
                stat = target.stat()
                stamp = (stat.st_size, stat.st_mtime_ns)
                ready = stat.st_size > 0
            stable = stable + 1 if ready and stamp == last_stamp else 0
            last_stamp = stamp
            witness = self.a.ui.project_witness(pending["name"]) if ready else {"confirmed": False}
            if ready and stable >= 2 and witness["confirmed"]:
                self.a.document_state.confirm_created()
                self.a._asset_read_requires_reopen = False
                try:
                    assets = self.a.project_assets(refresh=True)
                    valid = len(assets) == 1 and assets[0].name == name
                    if valid:
                        self.pending = None
                        return {"verified": True, "project_created": True, "saved": True,
                                "path": str(target), "initial_asset_name": name, "initial_asset_count": 1,
                                "witness": witness, "native_create_project_called": False,
                                "route_kind": "version_specific_qt_ui", "reopen_persistence_verified": False}
                finally:
                    if self.pending is not None:
                        self.a.document_state.replacement_uncertain = True
            return {"verified": False, "project_created": False, "saved": False,
                    "expected_path": str(target), "observed_path": actual or None,
                    "stable_file_ticks": stable, "witness": witness}

        return self.a.ui.controls.perform(ctx, args, control, None, preflight=preflight, verify=verify,
            job_kind="sampler_ui_project_finish", verify_timeout=30)
