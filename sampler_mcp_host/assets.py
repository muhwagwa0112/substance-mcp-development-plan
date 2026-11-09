from pathlib import Path
from substance_mcp_common.errors import HostError, PreconditionError
from .native import creation, dimensions, enum, enum_name, file_path, physical_size, resolution_options


class AssetService:
    def __init__(self, adapter):
        self.a = adapter

    def resolve(self, ctx, reference):
        return ctx.refs.resolve(reference, "sampler_asset")

    def metadata(self, native):
        value = native.metadata
        return {"name": value.name, "author": value.author, "category": value.category,
                "description": value.description, "tags": list(value.tags),
                "custom_metadata": self.a.encode(value.custom_metadata),
                "physical_size": {"values": list(value.physical_size), "unit": "cm"}}

    def active_name(self):
        try:
            witness = self.a.ui.asset_witness("")
        except PreconditionError as exc:
            if exc.code == "main_window_unconfirmed":
                return ""
            raise
        return (witness["displayed_name"] or "") if not witness["partial"] and not witness["truncated"] else ""

    def resolution(self, native, active_name=None):
        # Sampler 6.0.4 returned changing 0/256/2048 dimensions for inactive
        # assets across read-only calls. Never expose those values as authored
        # state or let them invalidate every otherwise unchanged reference.
        if native.name != (self.active_name() if active_name is None else active_name):
            return None
        value = list(native.document_resolution)
        return value if len(value) == 2 and all(type(x) is int and x > 0 for x in value) else None

    def describe(self, ctx, record, active_name=None):
        native = record.native
        resolution = self.resolution(native, active_name)
        return {"ref": self.a.refs.asset_ref(ctx, record), "name": native.name,
                "type": enum_name(native.type), "material_model": enum_name(native.material_model),
                "document_resolution": resolution,
                "resolution_state": "selected_asset_sdk_readback" if resolution is not None else "unconfirmed_requires_selected_asset",
                "metadata": self.metadata(native)}

    def list(self, ctx, args):
        current = self.a.project_assets()
        names = [native.name for native in current]
        if len(set(names)) != len(names):
            raise PreconditionError("ambiguous_asset_identity", "Duplicate project asset names cannot be safely referenced without a public native UUID.")
        active_name = self.active_name()
        return [self.describe(ctx, self.a.refs.asset(item), active_name) for item in current]

    def selected(self, ctx, args):
        native = self.a.api.get_selected_asset()
        return None if native is None else self.describe(ctx, self.a.refs.asset(native))

    def get(self, ctx, args):
        return self.describe(ctx, self.resolve(ctx, args["asset"]))

    def create_native(self, name, options, select=True):
        if not isinstance(name, str) or not name.strip():
            raise PreconditionError("invalid_asset_name", "Asset name must be nonempty.")
        kwargs = creation(self.a.api, options)
        if any(native.name == name for native in self.a.project_assets()):
            raise PreconditionError("asset_name_exists", "Use a unique asset name to preserve public-API reference identity.")
        from . import phases
        self.a.invalidate_project_assets("asset_create")
        with phases.native_call("create_asset"):
            native = self.a.api.create_asset(name=name, select_asset=select, **kwargs)
        if native is None:
            raise HostError("asset_creation_failed", "Sampler did not return a material asset.")
        return self.a.refs.asset(native)

    def create(self, ctx, args):
        record = self.create_native(args["name"], args["creation"], args.get("select", True))
        return self.describe(ctx, record)

    def select(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        self.a.api.select_asset(record.native)
        return self.selected(ctx, {})

    def delete(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        name = record.native.name
        self.a.invalidate_project_assets("asset_delete")
        self.a.api.delete_asset(record.native)
        if any(native.name == name for native in self.a.project_assets(refresh=True)):
            raise HostError("asset_delete_failed", "The asset remains in the project after delete_asset.")
        ctx.refs.remove(args["asset"])
        return {"deleted": True, "name": name}

    def update(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        if "name" not in args and "resolution" not in args:
            raise PreconditionError("empty_update", "Supply name or resolution.")
        resolution = dimensions(args["resolution"]) if "resolution" in args else None
        if "name" in args and not args["name"].strip():
            raise PreconditionError("invalid_asset_name", "Asset name must be nonempty.")
        if "name" in args and args["name"] != record.native.name and any(native.name == args["name"] for native in self.a.project_assets()):
            raise PreconditionError("asset_name_exists", "Use a unique asset name.")
        if resolution is not None:
            record.native.document_resolution = resolution
        if "name" in args:
            self.a.invalidate_project_assets("asset_rename")
            record.native.name = args["name"]
        return self.describe(ctx, record)

    def metadata_get(self, ctx, args):
        return self.metadata(self.resolve(ctx, args["asset"]).native)

    def validate_metadata(self, values):
        if "physical_size" in values:
            physical_size(values["physical_size"])
        custom = values.get("custom_metadata", {})
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in custom.items()):
            raise PreconditionError("invalid_metadata", "Custom metadata must map string keys to string values.")

    def set_metadata(self, native, values):
        self.validate_metadata(values)
        if "name" in values:
            self.a.invalidate_project_assets("metadata_name")
        metadata = native.metadata
        # Fixed documented properties only. Asset.metadata itself is getter-only.
        for key in ("name", "author", "category", "description", "tags", "custom_metadata"):
            if key in values:
                setattr(metadata, key, values[key])
        if "physical_size" in values:
            metadata.physical_size = physical_size(values["physical_size"])

    def metadata_set(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        self.set_metadata(record.native, args["metadata"])
        return self.metadata(record.native)

    def channel_lists(self, values):
        activate, deactivate = values.get("activate", []), values.get("deactivate", [])
        if set(activate) & set(deactivate):
            raise PreconditionError("conflicting_channels", "A channel cannot be activated and deactivated in one request.")
        if not activate and not deactivate:
            raise PreconditionError("empty_channels", "Supply at least one channel.")
        return activate, deactivate

    def channels(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        activate, deactivate = self.channel_lists(args)
        if activate:
            record.native.activate_channels(activate)
        if deactivate:
            record.native.deactivate_channels(deactivate)
        return {"requested_activate": activate, "requested_deactivate": deactivate,
                "readback": "Public API does not expose an authoritative active-channel list."}

    def prepare_import(self, args, textures=False):
        if args.get("automatic_physical_size") and "physical_size" in args:
            raise PreconditionError("conflicting_physical_size", "Choose automatic or manual physical size, not both.")
        if textures:
            images = args["textures"]
            if not images or not all(isinstance(k, str) and k for k in images):
                raise PreconditionError("empty_textures", "Supply at least one named usage.")
            files = {key: str(file_path(value)) for key, value in images.items()}
            self.texture_image_names(files)
        else:
            if not args["images"]:
                raise PreconditionError("empty_images", "Supply at least one image.")
            files = [str(file_path(value)) for value in args["images"]]
        kwargs = {"position": args.get("position", 0), "insert_above": args.get("insert_above", True),
                  "use_automatic_physical_size": args.get("automatic_physical_size", False),
                  "resolution_options": resolution_options(self.a.api, args.get("resolution_options"))}
        if "physical_size" in args:
            kwargs["physical_size"] = physical_size(args["physical_size"])
        if not textures:
            mode = args["import_mode"]
            if mode in ("HDR_merge", "use_as_environment"):
                raise PreconditionError("legacy_unprobed", "HDR/environment import enum exists but current environment authoring is deprecated.")
            kwargs["import_option"] = enum(self.a.api, "ImageImportOption", mode)
        return files, kwargs

    @staticmethod
    def texture_image_names(files):
        names = {usage: Path(path).stem for usage, path in files.items()}
        # Even reusing one file for two usages is ambiguous in image_names.
        folded = [name.casefold() for name in names.values()]
        if len(set(folded)) != len(folded):
            raise PreconditionError("ambiguous_texture_image_names",
                "Texture files must have distinct filename stems, including across usages and directories.")
        return names

    @staticmethod
    def image_signature(layer):
        # Copy values before import: retained SDK wrappers can change in place.
        # Positions are deliberately excluded because insertion shifts old layers.
        return (layer.name, enum_name(layer.type), tuple(layer.image_names))

    def bind_texture_usages(self, returned, current, before, names, facts):
        image_type = enum_name(self.a.api.LayerType.layer_image_import)
        snapshots = [(native, self.image_signature(native)) for native in current]
        returned_signature = self.image_signature(returned)
        groups = {}
        for usage, image_name in names.items():
            if returned_signature[1] == image_type and returned_signature[2].count(image_name) == 1:
                native, signature = returned, returned_signature
                identity = "returned_native"
            else:
                candidates = [(native, signature) for native, signature in snapshots
                              if signature[1] == image_type and signature not in before
                              and signature[2].count(image_name) == 1]
                if len(candidates) != 1:
                    raise HostError("texture_usage_target_ambiguous",
                        "Cannot identify exactly one newly imported image layer for the requested texture.",
                        {"image_name": image_name, "usage": usage, "candidate_count": len(candidates)})
                native, signature = candidates[0]
                if sum(other == signature for _, other in snapshots) != 1:
                    raise HostError("texture_usage_target_ambiguous",
                        "The new image layer signature is not unique.", {"image_name": image_name})
                identity = "fresh_unique_signature"
            # Group by the same immutable signature, retaining the exact returned
            # native when it is available. Resolve every target before any setter.
            group = groups.setdefault(signature, {"native": native, "assignments": [], "identity": identity})
            group["assignments"].append({"image_name": image_name, "usage": usage})

        for signature, group in groups.items():
            entry = {"layer_name": signature[0], "layer_type": signature[1],
                     "image_names": list(signature[2]), "target_identity": group["identity"],
                     "assignments": [], "verification_scope": "layer_output_usages_aggregate",
                     "verified": False}
            facts["layers"].append(entry)
            for assignment in group["assignments"]:
                group["native"].update_image_output_usage(assignment["image_name"], assignment["usage"])
                entry["assignments"].append(dict(assignment))

        # Read only after all named assignments. A layer exposing several images
        # has one aggregate getter, not an independent per-image usage getter.
        for group, entry in zip(groups.values(), facts["layers"]):
            actual = [usage if isinstance(usage, str) else usage.id
                      for usage in group["native"].output_usages]
            requested = [assignment["usage"] for assignment in group["assignments"]]
            entry.update(requested_usages=requested, observed_output_usages=actual)
            if not set(requested).issubset(actual):
                raise HostError("texture_usage_readback_mismatch",
                    "The imported image layer does not expose all requested output usages after binding.")
            entry["verified"] = True
        facts["verified"] = True

    def import_native(self, record, args, textures=False, prepared=None, binding_facts=None):
        files, kwargs = prepared or self.prepare_import(args, textures)
        names = self.texture_image_names(files) if textures else None
        layers = self.a.refs.observe_stack(record)
        if not textures and layers:
            raise PreconditionError("import_mode_would_be_ignored", "Sampler ignores image import modes on nonempty assets. Create an empty asset or use texture import.")
        if kwargs["position"] > max(0, len(layers) - 1):
            raise PreconditionError("invalid_layer_position", "Import position is outside the current stack.")
        before = {self.image_signature(layer) for layer in layers} if textures else None
        facts = {"method": "update_image_output_usage", "verified": False, "layers": [],
                 "verification_scope": "layer_output_usages_aggregate",
                 "per_image_readback_available": False}
        self.a.invalidate_project_assets("textures_import" if textures else "images_import")
        try:
            from . import phases
            try:
                with phases.native_call("import_textures" if textures else "import_images"):
                    layer = record.native.import_textures(files, **kwargs) if textures else record.native.import_images(files, **kwargs)
            finally:
                current = self.a.refs.observe_stack(record, invalidate=True)
            if layer is None:
                raise HostError("image_import_failed", "Sampler did not return an imported layer.")
            if textures:
                self.bind_texture_usages(layer, current, before, names, facts)
            # Keep the SDK's original return layer, including an automatic Upscale.
            return self.a.refs.layer(record, layer)
        except Exception as exc:
            if not textures:
                raise
            raise HostError("texture_usage_binding_partial_failure",
                "Native texture import was attempted, but import/binding could not be completed. "
                "Imported layers and any applied assignments are retained; no rollback or retry was performed.",
                {"partial": True, "native_import_attempted": True, "rollback_performed": False,
                 "automatic_retry_performed": False, "texture_usage_binding": facts,
                 "cause": {"code": getattr(exc, "code", type(exc).__name__),
                           "message": str(exc), "data": getattr(exc, "data", None)}}) from exc
        finally:
            if textures and binding_facts is not None:
                binding_facts.update(facts)

    def images_import(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        return self.a.layers.describe(ctx, self.import_native(record, args))

    def textures_import(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        binding = {}
        imported = self.import_native(record, args, textures=True, binding_facts=binding)
        result = self.a.layers.describe(ctx, imported)
        result["texture_usage_binding"] = binding
        return result
