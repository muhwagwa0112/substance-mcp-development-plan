"""Named native Undo/Redo menu routes with an explicit domain state witness."""
from substance_mcp_common.errors import PreconditionError
from .native import enum_name


def without_refs(value):
    if isinstance(value, dict):
        return {key: without_refs(item) for key, item in value.items() if key != "ref"}
    if isinstance(value, list):
        return [without_refs(item) for item in value]
    return value


class HistoryUIService:
    def __init__(self, adapter):
        self.a = adapter
        self.verified = set()

    def capture(self, ctx, asset, witness):
        self.a.ui.named.selected(ctx, asset)
        if witness["kind"] == "parameter":
            if not witness.get("layer") or not witness.get("path"):
                raise PreconditionError("history_parameter_target", "A parameter witness requires a layer reference and identifier path.")
            layer = self.a.layers.resolve(ctx, witness["layer"])
            if layer.asset.token != asset.token:
                raise PreconditionError("history_parameter_asset", "The parameter layer must belong to the referenced selected asset.")
            parameter = self.a.parameters.resolve(layer.native, witness.get("namespace", "layer"), witness["path"])
            return without_refs(self.a.parameters.encode_value(ctx, parameter.value))
        if witness["kind"] != "structure":
            raise PreconditionError("history_witness_kind", "Use structure or parameter witness.")
        native = asset.native
        return {"asset_name": native.name, "model": enum_name(native.material_model),
                "resolution": list(native.document_resolution),
                "layers": [{"name": layer.name, "position": layer.position, "type": enum_name(layer.type),
                            "image_names": list(layer.image_names)}
                           for layer in sorted(native.get_layers(), key=lambda layer: layer.position)]}

    def state(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        return {"kind": args["witness"]["kind"], "value": self.capture(ctx, asset, args["witness"])}

    def menu_open(self, ctx, args):
        from PySide6.QtCore import QCoreApplication, QObject
        from shiboken6 import isValid
        from .ui_export import ancestor, bases, items
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        self.a.ui.controls.validate(control)
        if control.role != "button" or "QQuickMenuBarItem" not in bases(control.native):
            raise PreconditionError("history_bar_item_unconfirmed", "Observe the actual Edit MenuBarItem in the native application menu bar.")
        label = control.native.property("text")
        if label not in {"Edit", QCoreApplication.translate("FileMenu", "Edit")}:
            raise PreconditionError("history_bar_item_unconfirmed", "This observed menu bar item must present the shipped editMenu.")

        # Resolve the unique existing QObject in this owning menu bar, using
        # QObject children rather than reading the unsupported pointer type.
        # Full bounded traversal is required so duplicate names fail closed.
        from collections import deque
        from PySide6.QtQuick import QQuickItem
        from shiboken6 import getCppPointer
        menu_bar = ancestor(control.native, "QQuickMenuBar")
        if menu_bar is None:
            raise PreconditionError("history_bar_item_unconfirmed", "The observed item must belong to a live Qt menu bar.")
        queue, seen, matches = deque([menu_bar]), set(), []
        while queue and len(seen) < 8192:
            obj = queue.popleft()
            if not isinstance(obj, QObject) or not isValid(obj):
                continue
            key = getCppPointer(obj)[0]
            if key in seen:
                continue
            seen.add(key)
            if "QQuickMenu" in bases(obj) and obj.property("title") == label:
                matches.append(obj)
            queue.extend(obj.children())
            if isinstance(obj, QQuickItem):
                queue.extend(obj.childItems())
        if queue or len(matches) != 1 or matches[0].objectName() != "editMenu":
            raise PreconditionError("history_menu_unconfirmed", "The owning menu bar must contain exactly one bounded, observed editMenu QObject.",
                                    {"visited": len(seen), "matches": len(matches), "truncated": bool(queue)})
        menu = matches[0]
        # MenuBarItem.menu has no QQuickMenu* converter in this host. Associate
        # the unique same-title native menu under this exact owning menu bar,
        # and keep its existing wrappers alive for the returned control refs.
        binding = (menu, menu_bar)
        control.keepalive = binding

        def preflight():
            if not all(isValid(obj) for obj in binding):
                raise PreconditionError("history_menu_unconfirmed", "The observed menu binding expired before delivery.")
            self.a.ui.named.selected(ctx, asset)

        def verify():
            preflight()
            if not isValid(menu) or menu.property("visible") is not True:
                return {"verified": False, "history_menu_open": False}
            controls = {}
            for action, source in (("undo", "Undo…"), ("redo", "Redo…")):
                labels = {source, QCoreApplication.translate("FileMenu", source)}
                matches = [item for item in items(menu) if item.isVisible() and "QQuickMenuItem" in bases(item)
                           and item.property("text") in labels]
                if len(matches) == 1:
                    item = matches[0]
                    observed = self.a.ui.controls.capture(ctx, item, item.window(), bases(item),
                                                          keepalive=binding, history_menu=menu)
                    if observed is not None:
                        controls[action] = observed
            return {"verified": len(controls) == 2, "history_menu_open": True, "controls": controls,
                    "history_action_submitted": False, "next_operation": "sampler_ui_history"}

        if menu.property("visible") is True:
            observed = verify()
            return {**observed, "already_open": True, "feature_result_verified": observed["verified"]}
        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify, preflight=preflight,
            job_kind="sampler_ui_history_menu_open")

    def apply(self, ctx, args):
        from PySide6.QtCore import QCoreApplication
        from .ui_export import bases
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        action, witness = args["action"], args["witness"]
        if action not in ("undo", "redo") or "before" not in witness or "after" not in witness:
            raise PreconditionError("history_arguments", "Supply undo/redo and explicit before/after witness values.")
        source = "Undo…" if action == "undo" else "Redo…"
        try:
            from shiboken6 import isValid
            self.a.ui.controls.validate(control)
            # menu_open captured this exact item from the native menu's
            # content tree. Rewalking QObject parents here specializes PySide
            # wrappers and invalidates the original item in Sampler 6.0.4.
            # Accept only that host-issued association, never a client name.
            menu = control.history_menu
            confirmed = (control.role == "button" and "QQuickMenuItem" in bases(control.native)
                         and menu is not None and isValid(menu) and menu.property("visible") is True
                         and menu.objectName() == "editMenu" and control.native.property("text") in
                         {source, QCoreApplication.translate("FileMenu", source)})
        except RuntimeError as exc:
            import traceback
            raise PreconditionError("history_menu_reference_expired",
                                    "The observed menu ancestry became invalid; observe the menu again.",
                                    {"frames": [{"function": f.name, "line": f.lineno}
                                                for f in traceback.extract_tb(exc.__traceback__)[-4:]]}) from exc
        if not confirmed:
            raise PreconditionError("history_menu_unconfirmed", "Use an Undo/Redo item returned by sampler_ui_history_menu_open for the visible native editMenu.")
        if witness["before"] == witness["after"]:
            raise PreconditionError("history_witness_unchanged", "A distinct expected result is required; event delivery alone is not history completion.")

        def preflight():
            observed = self.capture(ctx, asset, witness)
            if observed != witness["before"]:
                raise PreconditionError("history_before_mismatch", "The current domain state differs from the declared pre-action witness.", {"observed": observed})

        def verify():
            observed = self.capture(ctx, asset, witness)
            verified = observed == witness["after"]
            if verified:
                self.verified.add(action)
            return {"verified": verified, "feature": action, "kind": witness["kind"], "readback": observed,
                    "completion": "shipped_native_history_menu_and_expected_domain_state", "automatic_retry": False}

        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify, preflight=preflight,
            job_kind="sampler_ui_" + action)
