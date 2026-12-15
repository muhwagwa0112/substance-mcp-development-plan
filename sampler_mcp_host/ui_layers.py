"""Named layer/model UI adapters with native domain postconditions."""
from substance_mcp_common.errors import PreconditionError
from .native import enum, enum_name


class LayerUIService:
    def __init__(self, adapter):
        self.a = adapter
        self.verified = set()
        self.pending_models = {}

    def selected(self, ctx, asset):
        ctx.require_project()
        # get_selected_asset() pumped a Qt turn in the observed native path,
        # expiring the request's already-read membership snapshot. Do not retry
        # that enumeration or relax expiration. Use the actual viewport header
        # and retain the normal membership/reference/stack guards instead.
        witness = self.a.ui.asset_witness(asset.native.name)
        if not witness["confirmed"]:
            raise PreconditionError("ui_selected_asset_mismatch",
                "The unique visible asset viewport header must match this referenced asset.", witness)
        self.a.refs.validate(asset, "sampler_asset")
        return witness

    def stack(self, asset):
        with self.a._asset_snapshot.readonly_native_read():
            return [(layer.name, layer.position, enum_name(layer.type), tuple(layer.image_names))
                    for layer in asset.native.get_layers()]

    def rename(self, ctx, args):
        layer = self.a.layers.resolve(ctx, args["layer"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        name, old = args["name"], layer.native.name
        if not isinstance(name, str) or not name.strip() or len(name) > 1000 or name == old:
            raise PreconditionError("invalid_layer_name", "Supply a different nonempty layer name of at most 1000 characters.")
        if control.role != "input" or args["expected_text"] != old:
            raise PreconditionError("ui_layer_editor_unconfirmed", "Observe the writable Qt layer-name editor containing this layer's exact current name.")
        from .ui_export import ancestor
        if ancestor(control.native, "LayerBase") is None:
            raise PreconditionError("ui_layer_editor_unconfirmed", "The name editor must belong to the shipped LayerBase row.")
        before = self.stack(layer.asset)
        if sum(item[0] == old for item in before) != 1 or any(item[0] == name for item in before):
            raise PreconditionError("ambiguous_layer_name", "Use unique old and new layer names for the UI/native association.")
        expected = [(name if item[1] == layer.native.position else item[0], *item[1:]) for item in before]

        def preflight():
            self.selected(ctx, layer.asset)
            self.a.refs.validate(layer, "sampler_layer")
            if self.stack(layer.asset) != before:
                raise PreconditionError("layer_stack_changed", "The layer stack changed before editing the name.")

        def verify():
            self.selected(ctx, layer.asset)
            observed = self.stack(layer.asset)
            if layer.native.name != name or observed != expected:
                return {"verified": False, "native_name": layer.native.name, "structure": observed}
            self.a.refs.observe_stack(layer.asset)
            self.verified.add("layer_rename")
            return {"verified": True, "feature": "layer_rename", "old_name": old,
                    "layer": self.a.layers.describe(ctx, self.a.refs.layer(layer.asset, layer.native)),
                    "other_layer_structure_preserved": True}

        values = {**args, "text": name, "commit": True}
        return self.a.ui.controls.perform(ctx, values, control, name, verify=verify,
            preflight=preflight, job_kind="sampler_ui_layer_rename")

    def rename_open(self, ctx, args):
        from .ui_export import ancestor, bases, items
        layer = self.a.layers.resolve(ctx, args["layer"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        row = ancestor(control.native, "LayerBase")
        old = layer.native.name
        if row is None or control.role != "layer_name" or control.native.property("text") != old:
            raise PreconditionError("layer_row_label_unconfirmed", "Observe this native layer's actual name label inside its LayerBase row.")
        before = self.stack(layer.asset)
        if sum(entry[0] == old for entry in before) != 1:
            raise PreconditionError("ambiguous_layer_name", "This native layer name must be unique before opening its editor.")

        def preflight():
            self.selected(ctx, layer.asset)
            self.a.refs.validate(layer, "sampler_layer")
            if self.stack(layer.asset) != before:
                raise PreconditionError("layer_stack_changed", "The stack changed before opening the name editor.")

        def verify():
            preflight()
            editors = [item for item in items(row) if "QQuickTextInput" in bases(item)
                       and item.isVisible() and item.property("text") == old]
            if len(editors) != 1:
                return {"verified": False, "matching_editors": len(editors), "native_name_changed": False}
            editor = editors[0]
            observed = self.a.ui.controls.capture(ctx, editor, editor.window(), bases(editor))
            return {"verified": observed is not None, "rename_editor_ready": observed is not None,
                    "editor": observed,
                    "layer": self.a.layers.describe(ctx, self.a.refs.layer(layer.asset, layer.native)),
                    "native_name_changed": False, "next_operation": "sampler_ui_layer_rename"}

        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify, preflight=preflight,
            job_kind="sampler_ui_layer_rename_open", double_click=True, hit_target=row)

    def menu_open(self, ctx, args):
        from PySide6.QtCore import QCoreApplication
        from .ui_export import ancestor, bases, items
        layer = self.a.layers.resolve(ctx, args["layer"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        row = ancestor(control.native, "LayerBase")
        old = layer.native.name
        if row is None or control.role != "layer_name" or control.native.property("text") != old:
            raise PreconditionError("layer_row_label_unconfirmed", "Observe this native layer's actual name label inside LayerBase.")
        before = self.stack(layer.asset)
        if sum(entry[0] == old for entry in before) != 1:
            raise PreconditionError("ambiguous_layer_name", "A unique native layer name is required for this row association.")

        def preflight():
            self.selected(ctx, layer.asset)
            self.a.refs.validate(layer, "sampler_layer")
            if self.stack(layer.asset) != before:
                raise PreconditionError("layer_stack_changed", "The stack changed before opening this layer's native menu.")

        labels = {text: {text, QCoreApplication.translate("LayerBase", text)} for text in ("Duplicate", "Rename", "Delete", "Flatten")}

        def verify():
            preflight()
            found = {}
            for item in items(row):
                if not item.isVisible() or "QQuickMenuItem" not in bases(item):
                    continue
                text = item.property("text")
                for action, candidates in labels.items():
                    if text in candidates:
                        observed = self.a.ui.controls.capture(ctx, item, item.window(), bases(item),
                            keepalive=(row, control.native), layer_menu=(row, control.native, layer.token))
                        if observed is not None:
                            found.setdefault(action, []).append(observed)
            ready = all(len(found.get(action, ())) == 1 for action in ("Duplicate", "Rename"))
            return {"verified": ready, "layer_menu_open": ready, "native_structure_changed": False,
                    "controls": {action: matches[0] for action, matches in found.items() if len(matches) == 1},
                    "layer": self.a.layers.describe(ctx, layer),
                    "next_operation": "sampler_ui_layer_duplicate"}

        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify, preflight=preflight,
            job_kind="sampler_ui_layer_menu_open", mouse_button="right", hit_target=row)

    def blend(self, ctx, args):
        layer = self.a.layers.resolve(ctx, args["layer"])
        if layer.native.type != self.a.api.LayerType.layer_material:
            raise PreconditionError("not_material_layer", "Blend mode is only meaningful on a material layer.")
        target = enum(self.a.api, "BlendMode", args["blend_mode"])
        if target == layer.native.blend_mode:
            raise PreconditionError("ui_value_already_set", "The referenced layer already has this native blend mode; no UI mutation is necessary.")
        from .ui_viewport import has_named_ancestor, has_ancestor
        editor = ctx.refs.resolve(args["control"], "sampler_qt_control")
        if not has_named_ancestor(editor.native, "create_BlendModeComboBox") or not has_ancestor(editor.native, "TreePanel"):
            raise PreconditionError("blend_editor_unconfirmed", "Observe the actual create_BlendModeComboBox inside the native TreePanel.")
        before = self.stack(layer.asset)

        def preflight():
            self.selected(ctx, layer.asset)
            self.a.refs.validate(layer, "sampler_layer")
            if self.stack(layer.asset) != before:
                raise PreconditionError("layer_stack_changed", "The layer stack changed before selecting blend mode.")

        def verify():
            self.selected(ctx, layer.asset)
            current = layer.native.blend_mode
            if current != target or self.stack(layer.asset) != before:
                return {"verified": False, "blend_mode": None if current is None else enum_name(current)}
            self.verified.add("layer_blend_mode")
            return {"verified": True, "feature": "layer_blend_mode", "layer": self.a.layers.describe(ctx, layer),
                    "layer_structure_preserved": True}

        from .qt_selection import select_combo
        return select_combo(self.a.ui.controls, ctx, args, verify=verify, preflight=preflight,
                            job_kind="sampler_ui_layer_blend_mode")

    def duplicate(self, ctx, args):
        import math
        from PySide6.QtCore import QCoreApplication
        from .ui_export import bases
        from shiboken6 import isValid
        layer = self.a.layers.resolve(ctx, args["layer"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        binding = control.layer_menu
        if len(binding) != 3 or binding[2] != layer.token:
            raise PreconditionError("duplicate_layer_association", "Use the Duplicate item returned by sampler_ui_layer_menu_open for this exact layer.")
        row, row_label, _ = binding
        labels = {"Duplicate", QCoreApplication.translate("LayerBase", "Duplicate")}
        if (not isValid(row) or not isValid(row_label) or control.role != "button" or "QQuickMenuItem" not in bases(control.native)
                or control.native.property("text") not in labels):
            raise PreconditionError("duplicate_control_unconfirmed", "Observe the shipped LayerBase row's Duplicate menu item.")
        if not row_label.isVisible() or row_label.property("text") != layer.native.name:
            raise PreconditionError("duplicate_layer_association", "The observed row does not display this native layer's name.")
        before = sorted(self.stack(layer.asset), key=lambda entry: entry[1])
        if len({entry[0] for entry in before}) != len(before):
            raise PreconditionError("ambiguous_layer_names", "Existing layer names must be unique to associate this native UI row conservatively.")
        old_values = [(entry[0], *entry[2:]) for entry in before]
        edit = args.get("independent_edit")
        edit_state = {"sent": False, "error": None}
        original_value = requested_value = requested_encoded = None
        if edit is not None:
            if edit["value"]["kind"] not in {"bool", "int", "float", "enum", "vector", "color"}:
                raise PreconditionError("duplicate_independent_value_type", "Use a typed numeric, boolean, color or enum value for the copy-only edit.")
            parameter = self.a.parameters.resolve(layer.native, edit.get("namespace", "layer"), edit["path"])
            original_value = ctx.encode(self.a.parameters.encode_value(ctx, parameter.value))
            requested_value = self.a.parameters.typed_value(ctx, parameter, edit["value"])
            requested_encoded = ctx.encode(self.a.parameters.encode_value(ctx, requested_value))

        def matches(left, right):
            if isinstance(left, list) and isinstance(right, list):
                return len(left) == len(right) and all(matches(a, b) for a, b in zip(left, right))
            if type(left) is float or type(right) is float:
                return type(left) in (int, float) and type(right) in (int, float) and math.isclose(left, right, rel_tol=1e-6, abs_tol=1e-6)
            return left == right

        if edit is not None and matches(original_value, requested_encoded):
            raise PreconditionError("duplicate_independent_value_unchanged", "Choose a copy value differing from the original by more than native numeric readback tolerance.")

        def preflight():
            self.selected(ctx, layer.asset)
            self.a.refs.validate(layer, "sampler_layer")
            if sorted(self.stack(layer.asset), key=lambda entry: entry[1]) != before:
                raise PreconditionError("layer_stack_changed", "The stack changed before the native Duplicate command.")
            if edit is not None:
                parameter = self.a.parameters.resolve(layer.native, edit.get("namespace", "layer"), edit["path"])
                if ctx.encode(self.a.parameters.encode_value(ctx, parameter.value)) != original_value:
                    raise PreconditionError("duplicate_original_parameter_changed", "The original parameter changed before duplication.")

        def verify():
            self.selected(ctx, layer.asset)
            current = sorted(layer.asset.native.get_layers(), key=lambda entry: entry.position)
            if len(current) != len(before) + 1:
                return {"verified": False, "layer_count": len(current)}
            values = [(entry.name, enum_name(entry.type), tuple(entry.image_names)) for entry in current]
            candidates = [entry for index, entry in enumerate(current)
                          if entry.position != layer.native.position and entry.type == layer.native.type
                          and tuple(entry.image_names) == tuple(layer.native.image_names)
                          and values[:index] + values[index + 1:] == old_values]
            if len(candidates) != 1:
                return {"verified": False, "candidate_count": len(candidates), "layer_count": len(current)}
            self.a.refs.observe_stack(layer.asset)
            duplicate = self.a.refs.layer(layer.asset, candidates[0])
            independence = {"independence_verified": False,
                            "independence_note": "Native Duplicate was used. Independent parameter edits were not requested."}
            if edit is not None:
                originals = [entry for entry in current if entry.name == layer.native.name]
                if len(originals) != 1 or duplicate.native.name == originals[0].name:
                    return {"verified": False, "duplicate_created": True, "copy_edit_sent": edit_state["sent"],
                            "reason": "Native original/copy names are not independently identifiable."}
                original = self.a.parameters.resolve(originals[0], edit.get("namespace", "layer"), edit["path"])
                copied = self.a.parameters.resolve(duplicate.native, edit.get("namespace", "layer"), edit["path"])
                old_now = ctx.encode(self.a.parameters.encode_value(ctx, original.value))
                copy_now = ctx.encode(self.a.parameters.encode_value(ctx, copied.value))
                if not edit_state["sent"]:
                    if old_now != original_value or copy_now != original_value:
                        return {"verified": False, "duplicate_created": True, "copy_edit_sent": False,
                                "reason": "The original/copy parameter baseline differs from the captured source value.",
                                "original_value": old_now, "copy_value": copy_now}
                    # Exactly once, after the actual native Duplicate structure
                    # and both parameter baselines have been confirmed.
                    edit_state["sent"] = True
                    try:
                        copied.value = requested_value
                    except Exception as exc:
                        edit_state["error"] = str(exc)
                    old_now = ctx.encode(self.a.parameters.encode_value(ctx, original.value))
                    copy_now = ctx.encode(self.a.parameters.encode_value(ctx, copied.value))
                independent = edit_state["error"] is None and old_now == original_value and matches(copy_now, requested_encoded)
                independence = {"independence_verified": independent, "copy_edit_sent": edit_state["sent"],
                                "independence_scope": "one_declared_parameter_value", "rendered_result_verified": False,
                                "parameter_path": edit["path"], "parameter_namespace": edit.get("namespace", "layer"),
                                "original_before": original_value, "original_after": old_now,
                                "copy_after": copy_now, "requested_copy_value": requested_encoded,
                                "copy_edit_error": edit_state["error"], "automatic_retry": False}
                if not independent:
                    return {"verified": False, "duplicate_created": True,
                            "layer": self.a.layers.describe(ctx, duplicate), **independence}
            self.verified.add("layer_duplicate")
            if independence["independence_verified"]:
                self.verified.add("layer_duplicate_independent")
            return {"verified": True, "feature": "layer_duplicate", "layer": self.a.layers.describe(ctx, duplicate),
                    "native_route": "shipped_LayerBase_Duplicate_menu_to_TreePanel_duplicateStage",
                    "original_layer_structure_preserved": True, **independence}

        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify, preflight=preflight,
            job_kind="sampler_ui_layer_duplicate")

    def model(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        target = enum(self.a.api, "MaterialModel", args["model"])
        if target == asset.native.material_model:
            raise PreconditionError("ui_value_already_set", "The referenced asset already has this native material model; no UI mutation is necessary.")
        if enum_name(target) != "openpbr" or enum_name(asset.native.material_model) != "asm":
            raise PreconditionError("unsupported_model_conversion_direction", "The shipped channel panel exposes ASM to OpenPBR conversion only. OpenPBR to ASM is not a supported setter; immediate Undo is a separate native history action.")
        editor = ctx.refs.resolve(args["control"], "sampler_qt_control")
        if (self.a.ui.exports.context(editor, "MaterialModelPicker") is None
                or self.a.ui.exports.context(editor, "ChannelActivationPanel") is None):
            raise PreconditionError("model_picker_unconfirmed", "Observe MaterialModelPicker inside the native ChannelActivationPanel.")
        before = self.stack(asset)

        def preflight():
            self.selected(ctx, asset)
            if self.stack(asset) != before:
                raise PreconditionError("layer_stack_changed", "The layer stack changed before selecting the material model.")

        def verify():
            self.selected(ctx, asset)
            current = asset.native.material_model
            if current != target and self.stack(asset) == before:
                from PySide6.QtCore import QCoreApplication
                title = "Convert to OpenPBR Surface"
                titles = {title, QCoreApplication.translate("ApplicationWidgets", title)}
                observed = self.a.ui.observe(ctx, {"scope": "main_window", "max_items": 2000, "max_depth": 32}, _issue_refs=False)
                dialogs = {item["item_index"] for item in observed["current_dialogs"]
                           if any(value.split("_QMLTYPE_")[0] == "AlgStandardDialog" for value in item.get("qt_bases", ()))}
                matches = set()
                for item in observed["items"]:
                    if item.get("text") not in titles or not item.get("visible"):
                        continue
                    parent = item["parent_index"]
                    for _ in range(32):
                        if parent is None:
                            break
                        if parent in dialogs:
                            matches.add(parent)
                            break
                        parent = observed["items"][parent]["parent_index"]
                if len(matches) != 1:
                    return {"verified": False, "conversion_completed": False,
                            "confirmation_dialog_verified": False, "native_model": enum_name(current)}
                # Source: ChannelActivationPanel opens the native warning; it
                # does not convert until ApplicationWidgets' Convert button.
                self.pending_models[asset.token] = {"before": before, "target": target}
                return {"verified": True, "feature": "material_model_prepare", "feature_result_verified": False,
                        "conversion_completed": False, "confirmation_required": True,
                        "confirmation_dialog_verified": True,
                        "expected_dialog_title": "Convert to OpenPBR Surface", "native_model": enum_name(current),
                        "next_operation": "sampler_ui_material_model_confirm"}
            if current != target:
                return {"verified": False, "material_model": enum_name(current)}
            self.verified.add("material_model")
            return {"verified": True, "feature": "material_model", "asset": self.a.assets.describe(ctx, asset),
                    "conversion_completed": True, "structure_changed": self.stack(asset) != before,
                    "channel_semantics": "Material model conversion can change supported channels; inspect the resulting asset before export."}

        from .qt_selection import select_combo
        return select_combo(self.a.ui.controls, ctx, args, verify=verify, preflight=preflight,
                            job_kind="sampler_ui_material_model_prepare")

    def model_confirm(self, ctx, args):
        from PySide6.QtCore import QCoreApplication
        from .ui_export import bases, items
        asset = self.a.assets.resolve(ctx, args["asset"])
        pending = self.pending_models.get(asset.token)
        if not args["confirm_conversion"] or pending is None:
            raise PreconditionError("owned_model_preparation_required", "Confirm only a conversion prepared by this bridge, with confirm_conversion=true. Conversion cannot be reverted to ASM after save/reopen.")
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        dialog = self.a.ui.exports.context(control, "AlgStandardDialog")
        title = "Convert to OpenPBR Surface"
        titles = {title, QCoreApplication.translate("ApplicationWidgets", title)}
        labels = {"Convert", QCoreApplication.translate("ApplicationWidgets", "Convert")}
        if dialog is None or control.role != "button" or control.native.property("text") not in labels:
            raise PreconditionError("model_conversion_dialog_unconfirmed", "Observe the native conversion warning's Convert button.")
        shown_titles = [item.property("text") for item in items(dialog)
                        if item.isVisible() and "QQuickText" in bases(item) and item.property("text") in titles]
        if len(shown_titles) != 1:
            raise PreconditionError("model_conversion_dialog_unconfirmed", "The exact visible native conversion warning title was not confirmed.")

        def preflight():
            self.selected(ctx, asset)
            if self.stack(asset) != pending["before"] or enum_name(asset.native.material_model) != "asm":
                raise PreconditionError("model_conversion_target_changed", "The prepared conversion's native asset changed; no confirmation was sent.")

        def verify():
            # Sampler 6.0.4 hangs in get_project_assets() when validating
            # membership immediately after this native conversion. Do not
            # probe a retained Asset either: conversion can replace it. Keep
            # the actual click route, but report its unverified outcome using
            # Qt-only evidence instead of blocking the entire bridge/app.
            observed = self.a.ui.observe(ctx, {"scope": "main_window",
                "max_items": 2000, "max_depth": 32}, _issue_refs=False)
            warning_visible = any(item.get("visible") and item.get("text") in titles
                                  for item in observed["items"])
            if warning_visible:
                return {"verified": False, "confirmation_warning_visible": True}
            self.pending_models.pop(asset.token, None)
            return {"verified": False, "terminal_unverified": True,
                    "feature": "material_model", "conversion_completed": None,
                    "confirmation_warning_visible": None if observed["partial"] or observed["truncated"] else False,
                    "native_readback": "unavailable_after_conversion",
                    "reason": "Sampler 6.0.4 native asset enumeration hung after conversion.",
                    "structure_before": pending["before"], "structure_after": None,
                    "observation_partial": observed["partial"],
                    "observation_truncated": observed["truncated"],
                    "recovery": "Inspect the UI, save through the native application, and reopen before querying the native asset model. Do not repeat conversion.",
                    "reverse_sdk_setter": False}

        def before_delivery():
            # Set before entering the native click handler, which can pump
            # nested events. Only a confirmed document replacement clears it.
            self.a._asset_read_requires_reopen = True

        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify, preflight=preflight,
            job_kind="sampler_ui_material_model_confirm", verify_timeout=30,
            before_delivery=before_delivery)
