from substance_mcp_common.errors import HostError, PreconditionError
from .native import enum, enum_name, require_changed


class LayerService:
    def __init__(self, adapter):
        self.a = adapter

    def resolve(self, ctx, reference):
        return ctx.refs.resolve(reference, "sampler_layer")

    def describe(self, ctx, record):
        native = record.native
        return {"ref": self.a.refs.layer_ref(ctx, record), "asset": self.a.refs.asset_ref(ctx, record.asset),
                "stack_generation": record.generation, "name": native.name, "position": native.position,
                "type": enum_name(native.type), "blend_mode": None if native.blend_mode is None else enum_name(native.blend_mode),
                "presets": list(native.presets), "image_names": list(native.image_names),
                "output_usages": self.a.encode(native.output_usages), "applied_channels": self.a.encode(native.applied_channels),
                "blend_applied_channels": self.a.encode(native.blend_applied_channels)}

    def list(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        layers = self.a.refs.observe_stack(asset)
        indices = {item.position: index for index, item in enumerate(layers)}
        return [{**self.describe(ctx, self.a.refs.layer(asset, item)), "native_index": indices[item.position]}
                for item in sorted(layers, key=lambda item: item.position)]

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
            if QCoreApplication.instance().applicationVersion() in ("6.0.4", "6.0.4.0"):
                raise PreconditionError("native_auto_tiling_insert_unavailable",
                    "In Sampler 6.0.4 this catalog entry produced an unavailable layer and stalled the bridge. Use the native Auto Tiling UI; no insert was attempted.")
        layers = self.a.refs.observe_stack(asset)
        if position > max(0, len(layers) - 1):
            raise PreconditionError("invalid_layer_position", "Position is outside the stack.")
        self.a.invalidate_project_assets("layer_insert")
        try:
            layer = (asset.native.insert_filter(resource, position, insert_above) if kind == "filter" else
                     asset.native.insert_material(resource, position, blend, insert_above))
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
        record = self.resolve(ctx, args["layer"])
        version = QCoreApplication.instance().applicationVersion()
        if version not in ("6.0.4", "6.0.4.0"):
            raise PreconditionError("layer_remove_index_unprobed", "The native removal index direction was observed only in Sampler 6.0.4.")
        layers = sorted(self.a.refs.observe_stack(record.asset), key=lambda item: item.position)
        if [item.position for item in layers] != list(range(len(layers))):
            raise PreconditionError("layer_remove_positions", "Removal requires a consecutive native layer stack.")
        position = record.native.position
        # Live 6.0.4 remove_layer(4) removed the bottom of a five-layer
        # stack, although Layer.position and get_layers() both start there.
        # remove_layer's index follows the UI's top-to-bottom order instead.
        native_index = len(layers) - 1 - position
        def signature(item):
            return (item.name, enum_name(item.type), tuple(item.presets), tuple(item.image_names))
        expected = [signature(item) for item in layers if item.position != position]
        self.a.invalidate_project_assets("layer_remove")
        try:
            record.asset.native.remove_layer(native_index)
        finally:
            current = self.a.refs.observe_stack(record.asset, invalidate=True)
        ctx.refs.remove(args["layer"])
        actual = sorted(current, key=lambda item: item.position)
        if ([signature(item) for item in actual] != expected
                or [item.position for item in actual] != list(range(len(expected)))):
            raise HostError("layer_remove_readback_mismatch", "Native removal did not produce the expected remaining layer structure.",
                {"requested_position": position, "native_remove_index": native_index,
                 "expected": expected, "observed": [signature(item) for item in actual],
                 "automatic_retry": False, "rollback_performed": False})
        return {"removed_position": position, "native_remove_index": native_index,
                "stack_generation": record.asset.generation, "remaining_structure_verified": True,
                "verification_scope": "names_types_presets_image_names_and_order"}

    def replace(self, ctx, args):
        record = self.resolve(ctx, args["layer"])
        resource = self.a.refs.resolve_resource(ctx, args["resource"], args["kind"] + "s")
        blend = self.blend(args)
        position = record.native.position
        self.a.invalidate_project_assets("layer_replace")
        try:
            if args["kind"] == "filter":
                record.native.replace_by_filter(resource)
            else:
                record.native.replace_by_material(resource, blend)
        finally:
            current = self.a.refs.observe_stack(record.asset, invalidate=True)
        ctx.refs.remove(args["layer"])
        replacement = next((layer for layer in current if layer.position == position), None)
        if replacement is None:
            raise HostError("replacement_missing", "The replacement layer is not present at its native position.")
        return self.describe(ctx, self.a.refs.layer(record.asset, replacement))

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
        observed = (native.blend_applied_channels if namespace == "blend" else native.applied_channels)
        actual = [usage.id for usage in observed]
        if set(actual) != set(channels):
            raise HostError("layer_channel_readback_mismatch",
                "Sampler accepted channel targeting but its actual applied channels differ from the request.",
                {"requested_channels": list(channels), "observed_channels": actual,
                 "namespace": namespace, "native_acceptance_is_completion": False})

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
        record.native.update_image_output_usage(args["image_name"], args["usage"])
        return self.describe(ctx, record)

    def flatten(self, ctx, args):
        if args.get("confirm_destructive") is not True:
            raise PreconditionError("destructive_confirmation_required", "Flatten permanently discards procedural layers and parameters.")
        if ("asset" in args) == ("layer" in args):
            raise PreconditionError("exclusive_target", "Specify exactly one asset or layer target.")
        layer = self.resolve(ctx, args["layer"]) if "layer" in args else None
        asset = layer.asset if layer else self.a.assets.resolve(ctx, args["asset"])
        scope = {"through_position": layer.native.position} if layer else {"entire_asset": True}
        self.a.invalidate_project_assets("layer_flatten")
        try:
            (layer.native if layer else asset.native).flatten()
        finally:
            self.a.refs.observe_stack(asset, invalidate=True)
        return {"scope": scope, "undo_guaranteed": False,
                "asset": self.a.assets.describe(ctx, asset),
                "layers": self.list(ctx, {"asset": self.a.refs.asset_ref(ctx, asset)})}
