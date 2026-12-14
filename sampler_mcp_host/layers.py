from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.request_ledger import Envelope
from .native import enum, enum_name, require_changed


def _signature_value(value):
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return tuple(_signature_value(item) for item in value)
    if isinstance(value, dict):
        return tuple(sorted((str(k), _signature_value(v)) for k, v in value.items()))
    if hasattr(value, "name") and not callable(getattr(value, "name", None)):
        return (type(value).__name__, str(value.name))
    if hasattr(value, "id"):
        return (type(value).__name__, str(value.id))
    return (type(value).__name__, repr(value))


def _parameter_signatures(parameters, depth=0):
    if depth > 8 or not parameters:
        return ()
    result = []
    for param in parameters:
        try:
            val = _signature_value(param.value)
        except Exception:
            val = ("unreadable",)
        children = getattr(param, "texture_generator_parameters", None) or ()
        result.append((
            getattr(param, "identifier", ""),
            enum_name(getattr(param, "type", "")),
            val,
            _parameter_signatures(children, depth + 1),
        ))
    return tuple(result)


def structural_signature(layer):
    """Full structural + parameter signature for layer disambiguation (SAM-003 / SAM-A03)."""
    blend_mode = getattr(layer, "blend_mode", None)
    params = _parameter_signatures(getattr(layer, "parameters", None) or ())
    blend_params = _parameter_signatures(getattr(layer, "blend_parameters", None) or ())
    return (
        layer.name,
        enum_name(layer.type),
        None if blend_mode is None else enum_name(blend_mode),
        tuple(getattr(layer, "presets", ()) or ()),
        tuple(getattr(layer, "image_names", ()) or ()),
        params,
        blend_params,
    )


def _require_unambiguous_target(layers, target_layer):
    """Reject mutations when multiple layers share an identical structural signature (SAM-A03)."""
    target_sig = structural_signature(target_layer)
    matches = [item.position for item in layers if structural_signature(item) == target_sig]
    if len(matches) > 1:
        raise PreconditionError(
            "ambiguous_layer_target",
            "Multiple layers share an identical structural and parameter signature; target cannot be disambiguated safely before mutation.",
            {
                "target_position": target_layer.position,
                "matching_positions": matches,
                "name": target_layer.name,
                "duplicate_count": len(matches),
                "automatic_retry": False,
            },
        )
    return target_sig


class LayerService:
    def __init__(self, adapter):
        self.a = adapter

    def resolve(self, ctx, reference):
        return ctx.refs.resolve(reference, "sampler_layer")

    def describe(self, ctx, record):
        native = record.native
        return {
            "ref": self.a.refs.layer_ref(ctx, record),
            "asset": self.a.refs.asset_ref(ctx, record.asset),
            "stack_generation": record.generation,
            "name": native.name,
            "position": native.position,
            "type": enum_name(native.type),
            "blend_mode": None if native.blend_mode is None else enum_name(native.blend_mode),
            "presets": list(native.presets),
            "image_names": list(native.image_names),
            "output_usages": self.a.encode(native.output_usages),
            "applied_channels": self.a.encode(native.applied_channels),
            "blend_applied_channels": self.a.encode(native.blend_applied_channels),
        }

    def list(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        layers = self.a.refs.observe_stack(asset)
        indices = {item.position: index for index, item in enumerate(layers)}
        return [
            {**self.describe(ctx, self.a.refs.layer(asset, item)), "native_index": indices[item.position]}
            for item in sorted(layers, key=lambda item: item.position)
        ]

    def get(self, ctx, args):
        return self.describe(ctx, self.resolve(ctx, args["layer"]))

    def blend(self, args):
        if args["kind"] == "material":
            if "blend_mode" not in args:
                raise PreconditionError("blend_mode_required", "Material insertion/replacement requires an explicit installed blend mode.")
            return enum(self.a.api, "BlendMode", args["blend_mode"])
        if "blend_mode" in args:
            raise PreconditionError("irrelevant_blend_mode", "Filter insertion does not accept a blend mode.")
        return None

    def insert_native(self, asset, kind, resource, position, insert_above, blend=None):
        if kind == "filter" and resource.name == "Auto Tiling":
            from PySide6.QtCore import QCoreApplication
            from .host_versions import UNSAFE_AUTO_TILING_INSERT_VERSIONS
            if QCoreApplication.instance().applicationVersion() in UNSAFE_AUTO_TILING_INSERT_VERSIONS:
                raise PreconditionError(
                    "native_auto_tiling_insert_unavailable",
                    "In this Sampler version, Auto Tiling catalog insertion is guarded because it produced an unavailable layer and stalled the bridge. Use the native Auto Tiling UI; no insert was attempted.",
                )
        layers = self.a.refs.observe_stack(asset)
        if position > max(0, len(layers) - 1):
            raise PreconditionError("invalid_layer_position", "Position is outside the stack.")
        self.a.invalidate_project_assets("layer_insert")
        try:
            layer = (
                asset.native.insert_filter(resource, position, insert_above)
                if kind == "filter"
                else asset.native.insert_material(resource, position, blend, insert_above)
            )
        finally:
            self.a.refs.observe_stack(asset, invalidate=True)
        if layer is None:
            raise HostError("layer_insert_failed", "Sampler did not return a layer.")
        return self.a.refs.layer(asset, layer)

    def insert(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        resource = self.a.refs.resolve_resource(ctx, args["resource"], args["kind"] + "s")
        blend = self.blend(args)
        return self.describe(ctx, self.insert_native(asset, args["kind"], resource, args["position"], args["insert_above"], blend))

    def remove(self, ctx, args):
        from PySide6.QtCore import QCoreApplication
        from .host_versions import LAYER_REMOVE_INVERTED_VERSIONS, LAYER_REMOVE_VERSIONS
        record = self.resolve(ctx, args["layer"])
        version = QCoreApplication.instance().applicationVersion()
        if version not in LAYER_REMOVE_VERSIONS:
            raise PreconditionError("layer_remove_index_unprobed", f"The native removal index direction has not been probed in Sampler {version}.")
        layers = sorted(self.a.refs.observe_stack(record.asset), key=lambda item: item.position)
        if [item.position for item in layers] != list(range(len(layers))):
            raise PreconditionError("layer_remove_positions", "Removal requires a consecutive native layer stack.")
        _require_unambiguous_target(layers, record.native)
        position = record.native.position
        # Live 6.0.4 remove_layer(4) removed the bottom of a five-layer
        # stack (top-to-bottom UI order). Live 6.1.0.0 fixed remove_layer()
        # to use bottom-to-top position order directly.
        native_index = (len(layers) - 1 - position) if version in LAYER_REMOVE_INVERTED_VERSIONS else position
        expected = [structural_signature(item) for item in layers if item.position != position]
        self.a.invalidate_project_assets("layer_remove")
        try:
            record.asset.native.remove_layer(native_index)
        finally:
            current = self.a.refs.observe_stack(record.asset, invalidate=True)
        ctx.refs.remove(args["layer"])
        actual = sorted(current, key=lambda item: item.position)
        observed = [structural_signature(item) for item in actual]
        if observed != expected or [item.position for item in actual] != list(range(len(expected))):
            raise HostError(
                "layer_remove_readback_mismatch",
                "Native removal did not produce the expected remaining layer structure.",
                {
                    "requested_position": position,
                    "native_remove_index": native_index,
                    "expected_count": len(expected),
                    "observed_count": len(observed),
                    "automatic_retry": False,
                    "rollback_performed": False,
                },
            )
        return {
            "removed_position": position,
            "native_remove_index": native_index,
            "stack_generation": record.asset.generation,
            "remaining_structure_verified": True,
            "verification_scope": "names_types_blend_presets_image_names_parameters_and_order",
        }

    def replace(self, ctx, args):
        record = self.resolve(ctx, args["layer"])
        resource = self.a.refs.resolve_resource(ctx, args["resource"], args["kind"] + "s")
        blend = self.blend(args)
        before_layers = sorted(self.a.refs.observe_stack(record.asset), key=lambda item: item.position)
        before_sig = _require_unambiguous_target(before_layers, record.native)
        before_native = record.native
        before_gen = record.asset.generation
        before_resource_id = getattr(before_native, "resource_id", getattr(before_native, "_resource_id", None))
        position = before_native.position

        expected_type = "layer_filter" if args["kind"] == "filter" else "layer_material"
        expected_blend = None if blend is None else enum_name(blend)
        requested_resource_name = getattr(resource, "name", None)
        requested_resource_id = getattr(resource, "resource_id", getattr(resource, "id", None))

        self.a.invalidate_project_assets("layer_replace")
        if args["kind"] == "filter":
            native_result = before_native.replace_by_filter(resource)
        else:
            native_result = before_native.replace_by_material(resource, blend)

        if native_result is False:
            return_kind = "bool_false"
        elif native_result is True:
            return_kind = "bool_true"
        elif native_result is None:
            return_kind = "none"
        elif native_result:
            return_kind = "truthy_object"
        else:
            return_kind = "falsy_value"

        # Observe without forcing generation bump first so an explicit no_change
        # preserves the original generation and surviving handle.
        current = self.a.refs.observe_stack(record.asset, invalidate=False)
        replacement = next((layer for layer in current if layer.position == position), None)
        if replacement is None:
            self.a.refs.observe_stack(record.asset, invalidate=True)
            ctx.refs.remove(args["layer"])
            return Envelope(
                "outcome_unknown",
                changes_applied="unknown",
                effect_scope="unknown",
                error={
                    "code": "replacement_missing",
                    "message": "The replacement layer is not present at its native position.",
                },
                data={
                    "outcome": "outcome_unknown",
                    "native_return_kind": return_kind,
                    "original_handle_preserved": False,
                    "automatic_retry": False,
                },
            )

        after_sig = structural_signature(replacement)
        after_resource_id = getattr(replacement, "resource_id", getattr(replacement, "_resource_id", None))
        sig_changed = after_sig != before_sig
        resource_id_changed = (
            requested_resource_id is not None
            and after_resource_id is not None
            and after_resource_id == requested_resource_id
            and after_resource_id != before_resource_id
        )
        returned_distinct_layer = (
            native_result is not None
            and not isinstance(native_result, bool)
            and native_result is replacement
            and replacement is not before_native
        )
        instance_id_changed = (
            getattr(replacement, "_instance_id", None) is not None
            and getattr(before_native, "_instance_id", None) is not None
            and getattr(replacement, "_instance_id", None) != getattr(before_native, "_instance_id", None)
        )
        layer_changed = bool(sig_changed or resource_id_changed or returned_distinct_layer or instance_id_changed)

        observed_type = enum_name(replacement.type)
        observed_blend = None if replacement.blend_mode is None else enum_name(replacement.blend_mode)
        type_matches = observed_type == expected_type
        blend_matches = expected_blend is None or observed_blend == expected_blend
        resource_name_matches = (
            not requested_resource_name
            or replacement.name == requested_resource_name
            or requested_resource_name in tuple(getattr(replacement, "presets", ()) or ())
        )
        matches_request = bool(type_matches and blend_matches and resource_name_matches)

        # Case 1: Explicit False return
        if native_result is False:
            if not layer_changed:
                return Envelope(
                    "error",
                    changes_applied=False,
                    effect_scope="none",
                    error={
                        "code": "layer_replace_no_change",
                        "message": "Sampler returned False for layer replacement and the original layer remained unchanged.",
                    },
                    data={
                        "outcome": "no_change",
                        "native_return_kind": return_kind,
                        "original_handle_preserved": True,
                        "stack_generation": before_gen,
                        "automatic_retry": False,
                        "recovery": "Original layer handle remains valid; do not auto-retry. Reopen saved project if state is suspect.",
                    },
                )
            self.a.refs.observe_stack(record.asset, invalidate=True)
            ctx.refs.remove(args["layer"])
            return Envelope(
                "outcome_unknown",
                changes_applied="unknown",
                effect_scope="unknown",
                error={
                    "code": "layer_replace_outcome_unknown",
                    "message": "Sampler returned False, yet the post-call layer witness changed.",
                },
                data={
                    "outcome": "outcome_unknown",
                    "native_return_kind": return_kind,
                    "original_handle_preserved": False,
                    "automatic_retry": False,
                },
            )

        # Case 2: Ambiguous None or truthy return without independent witness change
        if not layer_changed:
            self.a.refs.observe_stack(record.asset, invalidate=True)
            ctx.refs.remove(args["layer"])
            return Envelope(
                "outcome_unknown",
                changes_applied="unknown",
                effect_scope="unknown",
                error={
                    "code": "layer_replace_outcome_unknown",
                    "message": "Post-call observation did not prove that the requested layer replacement occurred.",
                },
                data={
                    "outcome": "outcome_unknown",
                    "native_return_kind": return_kind,
                    "witness_changed": False,
                    "original_handle_preserved": False,
                    "automatic_retry": False,
                    "recovery": "Do not auto-retry; inspect layers or reopen the saved project.",
                },
            )

        # Case 3: Layer changed, but does not conform to requested kind/blend/resource
        if not matches_request:
            self.a.refs.observe_stack(record.asset, invalidate=True)
            ctx.refs.remove(args["layer"])
            return Envelope(
                "outcome_unknown",
                changes_applied="unknown",
                effect_scope="unknown",
                error={
                    "code": "layer_replace_target_mismatch",
                    "message": "Layer changed after replace, but observed layer does not match the requested kind, resource, or blend mode.",
                },
                data={
                    "outcome": "outcome_unknown",
                    "native_return_kind": return_kind,
                    "expected_type": expected_type,
                    "observed_type": observed_type,
                    "expected_blend": expected_blend,
                    "observed_blend": observed_blend,
                    "requested_resource": requested_resource_name,
                    "observed_name": replacement.name,
                    "original_handle_preserved": False,
                    "automatic_retry": False,
                },
            )

        # Case 4: Independent post-call observation proves requested replacement occurred
        self.a.refs.observe_stack(record.asset, invalidate=True)
        ctx.refs.remove(args["layer"])
        new_record = self.a.refs.layer(record.asset, replacement)
        return {
            **self.describe(ctx, new_record),
            "replacement_verified": True,
            "native_return_kind": return_kind,
            "previous_handle_invalidated": True,
            "previous_generation": before_gen,
            "automatic_retry": False,
        }

    def preset(self, ctx, args):
        record = self.resolve(ctx, args["layer"])
        if args["action"] == "apply":
            if args.get("name") not in record.native.presets:
                raise PreconditionError("unknown_layer_preset", "Choose one of this layer's preset names.")
            result = record.native.apply_preset(args["name"])
        else:
            if "name" in args:
                raise PreconditionError("irrelevant_preset_name", "Reset does not accept a preset name.")
            result = record.native.reset_default_values()
        require_changed(result, "layer preset/reset")
        return self.describe(ctx, record)

    def channels_native(self, native, channels, namespace="layer"):
        usages = [self.a.api.Usage(name) for name in channels]
        if namespace == "blend":
            if native.type != self.a.api.LayerType.layer_material:
                raise PreconditionError("not_material_layer", "blend_applies_to is a documented no-op on non-material layers.")
            result = native.blend_applies_to(usages)
        else:
            result = native.applies_to(usages)
        require_changed(result, "layer channel targeting")
        observed = native.blend_applied_channels if namespace == "blend" else native.applied_channels
        actual = [usage.id for usage in observed]
        if set(actual) != set(channels):
            raise HostError(
                "layer_channel_readback_mismatch",
                "Sampler accepted channel targeting but its actual applied channels differ from the request.",
                {
                    "requested_channels": list(channels),
                    "observed_channels": actual,
                    "namespace": namespace,
                    "native_acceptance_is_completion": False,
                },
            )

    def channels(self, ctx, args):
        record = self.resolve(ctx, args["layer"])
        self.channels_native(record.native, args["channels"], args.get("namespace", "layer"))
        return self.describe(ctx, record)

    def image_usage(self, ctx, args):
        record = self.resolve(ctx, args["layer"])
        if record.native.type != self.a.api.LayerType.layer_image_import:
            raise PreconditionError("not_image_layer", "Image output usages apply only to image import layers.")
        if args["image_name"] not in record.native.image_names:
            raise PreconditionError("unknown_image", "Use an image_name returned by this layer.")
        native_result = record.native.update_image_output_usage(args["image_name"], args["usage"])
        if native_result is False:
            return Envelope(
                "error",
                changes_applied=False,
                effect_scope="none",
                error={
                    "code": "image_output_usage_rejected",
                    "message": "Sampler returned False for update_image_output_usage.",
                },
                data={
                    "image_name": args["image_name"],
                    "usage": args["usage"],
                    "native_return": False,
                    "verified_aggregate": False,
                    "per_image_verified": False,
                    "automatic_retry": False,
                },
            )
        actual = [u if isinstance(u, str) else u.id for u in record.native.output_usages]
        verified_aggregate = args["usage"] in actual
        per_image_getter = getattr(record.native, "get_image_output_usage", None)
        per_image_verified = False
        verification_scope = "aggregate_channel_set_only"
        if callable(per_image_getter):
            observed_usage = per_image_getter(args["image_name"])
            observed_id = observed_usage if isinstance(observed_usage, str) else getattr(observed_usage, "id", None)
            per_image_verified = observed_id == args["usage"]
            verification_scope = "per_image_sdk_getter_verified" if per_image_verified else "per_image_sdk_getter_mismatch"
        if not verified_aggregate or (callable(per_image_getter) and not per_image_verified):
            raise HostError(
                "image_output_usage_readback_mismatch",
                "Image output usage did not match post-call observation.",
                {
                    "image_name": args["image_name"],
                    "requested_usage": args["usage"],
                    "observed_output_usages": actual,
                    "verified_aggregate": verified_aggregate,
                    "per_image_verified": per_image_verified,
                },
            )
        return {
            **self.describe(ctx, record),
            "native_return": native_result,
            "verified_aggregate": verified_aggregate,
            "per_image_verified": per_image_verified,
            "verification_scope": verification_scope,
        }

    def flatten(self, ctx, args):
        if args.get("confirm_destructive") is not True:
            raise PreconditionError("destructive_confirmation_required", "Flatten permanently discards procedural layers and parameters.")
        if ("asset" in args) == ("layer" in args):
            raise PreconditionError("exclusive_target", "Specify exactly one asset or layer target.")
        layer = self.resolve(ctx, args["layer"]) if "layer" in args else None
        asset = layer.asset if layer else self.a.assets.resolve(ctx, args["asset"])
        before_layers = sorted(self.a.refs.observe_stack(asset), key=lambda item: item.position)
        if not before_layers:
            raise PreconditionError("empty_layer_stack", "Cannot flatten an asset with no layers.")
        if layer is not None:
            if [item.position for item in before_layers] != list(range(len(before_layers))):
                raise PreconditionError("flatten_stack_positions", "Layer-targeted flatten requires consecutive stack positions.")
            _require_unambiguous_target(before_layers, layer.native)
            before_above = [structural_signature(item) for item in before_layers if item.position > layer.native.position]
            scope = {"through_position": layer.native.position}
        else:
            before_above = []
            scope = {"entire_asset": True}

        self.a.invalidate_project_assets("layer_flatten")
        try:
            (layer.native if layer else asset.native).flatten()
        finally:
            after_raw = self.a.refs.observe_stack(asset, invalidate=True)
        after_layers = sorted(after_raw, key=lambda item: item.position)
        consecutive = [item.position for item in after_layers] == list(range(len(after_layers)))
        if layer is not None:
            after_above = [structural_signature(item) for item in after_layers[1:]]
            structure_ok = consecutive and len(after_layers) == len(before_above) + 1 and after_above == before_above
        else:
            structure_ok = consecutive and len(after_layers) == 1

        if not structure_ok:
            raise HostError(
                "flatten_readback_mismatch",
                "Post-flatten layer structure did not match expected collapsed stack.",
                {
                    "scope": scope,
                    "before_layer_count": len(before_layers),
                    "after_layer_count": len(after_layers),
                    "structure_readback_verified": False,
                    "pixel_bake_verified": False,
                    "automatic_retry": False,
                    "rollback_performed": False,
                },
            )
        return {
            "scope": scope,
            "undo_guaranteed": False,
            "structure_readback_verified": True,
            "pixel_bake_verified": False,
            "reopen_persistence_verified": False,
            "verification_scope": "post_flatten_layer_structure_only",
            "before_layer_count": len(before_layers),
            "after_layer_count": len(after_layers),
            "automatic_retry": False,
            "rollback_performed": False,
            "asset": self.a.assets.describe(ctx, asset),
            "layers": self.list(ctx, {"asset": self.a.refs.asset_ref(ctx, asset)}),
        }
