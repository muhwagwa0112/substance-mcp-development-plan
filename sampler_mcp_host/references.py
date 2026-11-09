"""Session handles backed by native objects and conservative stack generations."""
from dataclasses import dataclass, field
import uuid
from substance_mcp_common.errors import PreconditionError
from .native import enum_name
from . import phases


def same(left, right):
    return left is right or left == right


@dataclass
class AssetRecord:
    native: object
    token: str = field(default_factory=lambda: str(uuid.uuid4()))
    stack: tuple = ()
    generation: int = 0
    observed_layers: tuple = ()


@dataclass
class LayerRecord:
    native: object
    asset: AssetRecord
    generation: int
    token: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass
class ResourceRecord:
    native: object
    category: str


class References:
    def __init__(self, adapter):
        self.adapter = adapter
        self.assets = []
        self.layers = {}

    def clear(self):
        self.assets.clear()
        self.layers.clear()

    def asset(self, native):
        for record in self.assets:
            if same(record.native, native):
                return record
        # Sampler 6.0.4 returns value wrappers without native __eq__, even
        # while the first wrapper remains retained. Never replace that native
        # target with an object fetched by index. A unique current name is the
        # strongest installed public membership witness, not a persistent ID.
        matches = [record for record in self.assets if record.native.name == native.name]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise PreconditionError("ambiguous_asset_identity", "Multiple retained assets share a name; no public UUID can disambiguate them.")
        record = AssetRecord(native)
        self.assets.append(record)
        return record

    def observe_stack(self, asset, invalidate=False):
        with phases.native_call("asset_get_layers"):
            layers = list(asset.native.get_layers())
        with phases.native_call("layer_stack_properties"):
            signature = tuple((layer.name, layer.position, enum_name(layer.type), tuple(layer.image_names)) for layer in layers)
        if signature != asset.stack or invalidate:
            asset.generation += 1
            asset.stack = signature
        # Keep wrappers alive. Otherwise pybind can rewrap the same native layer
        # on each read, producing spurious identity/generation changes.
        asset.observed_layers = tuple(layers)
        return layers

    def layer(self, asset, native):
        self.observe_stack(asset)
        key = (asset.token, asset.generation, native.position)
        record = self.layers.get(key)
        if record is None:
            record = LayerRecord(native, asset, asset.generation)
            self.layers[key] = record
        return record

    def validate(self, record, kind):
        if kind == "sampler_asset":
            current = self.adapter.project_assets()
            matches = [native for native in current if native.name == record.native.name]
            if len(matches) != 1:
                raise PreconditionError("asset_removed", "The referenced asset is no longer in this project.")
        elif kind == "sampler_layer":
            self.validate(record.asset, "sampler_asset")
            current = self.observe_stack(record.asset)
            if record.generation != record.asset.generation or not any(
                    native.position == record.native.position and native.name == record.native.name
                    and native.type == record.native.type for native in current):
                raise PreconditionError("stale_layer", "The layer stack changed. List layers again; an index must not retarget another layer.")

    def asset_ref(self, ctx, record):
        return ctx.refs.put(record, "sampler_asset", key=record.token)

    def layer_ref(self, ctx, record):
        return ctx.refs.put(record, "sampler_layer", key=record.token)

    def resource(self, ctx, native, category):
        record = ResourceRecord(native, category)
        return {"ref": ctx.refs.put(record, "sampler_resource"), "name": native.name, "category": category}

    def resolve_resource(self, ctx, reference, category=None):
        record = ctx.refs.resolve(reference, "sampler_resource")
        if category is not None and record.category not in (category, "imported"):
            raise PreconditionError("resource_kind_mismatch", "Expected " + category + " resource, got " + record.category)
        return record.native
