"""Session handles backed by native objects, ambiguity detection, and conservative stack generations."""
from dataclasses import dataclass, field
import uuid
from substance_mcp_common.errors import PreconditionError
from .native import enum_name
from . import phases


def same(left, right):
    return left is right or left == right


def _native_uid(obj):
    for attr in ("uid", "uuid", "_native_uid"):
        val = getattr(obj, attr, None)
        if val is not None:
            return val
    return None


def _asset_model_name(obj):
    model = getattr(obj, "material_model", None)
    return None if model is None else enum_name(model)


def _asset_type_name(obj):
    atype = getattr(obj, "type", None)
    return None if atype is None else enum_name(atype)


def _native_is_invalid(obj):
    if getattr(obj, "_deleted", False):
        return True
    checker = getattr(obj, "is_valid", None)
    if callable(checker):
        try:
            return not bool(checker())
        except Exception:
            return True
    return False


def _stack_sig(native_asset):
    getter = getattr(native_asset, "get_layers", None)
    if not callable(getter):
        return None
    try:
        layers = list(getter())
        return tuple((layer.name, layer.position, enum_name(layer.type), tuple(layer.image_names)) for layer in layers)
    except Exception:
        return None


@dataclass
class AssetRecord:
    native: object
    token: str = field(default_factory=lambda: str(uuid.uuid4()))
    stack: tuple = ()
    generation: int = 0
    observed_layers: tuple = ()
    observed_name: str = ""
    observed_model: str | None = None
    observed_type: str | None = None
    native_uid: object = None
    deleted: bool = False


@dataclass
class LayerRecord:
    native: object
    asset: AssetRecord
    generation: int
    token: str = field(default_factory=lambda: str(uuid.uuid4()))
    signature: tuple = ()


@dataclass
class ResourceRecord:
    native: object
    category: str


class References:
    def __init__(self, adapter):
        self.adapter = adapter
        self.assets = []
        self.layers = {}
        self.deleted_tokens = set()

    def clear(self):
        self.assets.clear()
        self.layers.clear()
        self.deleted_tokens.clear()

    def mark_asset_deleted(self, record):
        """Tombstone a deleted asset so a same-named recreated asset can never inherit its handle (SAM-A06)."""
        record.deleted = True
        self.deleted_tokens.add(record.token)
        self.assets = [item for item in self.assets if item is not record]
        self.layers = {key: value for key, value in self.layers.items() if key[0] != record.token}

    def _check_asset_identity_conflict(self, record, candidate):
        if _native_is_invalid(record.native):
            raise PreconditionError(
                "reference_ambiguous",
                "Retained native asset handle became invalid under the same name (possible delete-recreate); refresh references.",
                {"name": record.observed_name or getattr(candidate, "name", None), "token": record.token},
            )
        cand_uid = _native_uid(candidate)
        if record.native_uid is not None and cand_uid is not None and cand_uid != record.native_uid:
            raise PreconditionError(
                "reference_ambiguous",
                "Same-named asset has a different native identity (delete-recreate detected); reference held.",
                {"name": candidate.name, "token": record.token},
            )
        with self.adapter._asset_snapshot.readonly_native_read():
            cand_model = _asset_model_name(candidate)
            if record.observed_model is not None and cand_model is not None and cand_model != record.observed_model:
                raise PreconditionError(
                    "reference_ambiguous",
                    "Same-named asset changed material model unexpectedly (possible delete-recreate); refresh references.",
                    {"name": candidate.name, "expected_model": record.observed_model, "observed_model": cand_model},
                )
            cand_type = _asset_type_name(candidate)
            if record.observed_type is not None and cand_type is not None and cand_type != record.observed_type:
                raise PreconditionError(
                    "reference_ambiguous",
                    "Same-named asset changed asset type unexpectedly (possible delete-recreate); refresh references.",
                    {"name": candidate.name, "expected_type": record.observed_type, "observed_type": cand_type},
                )
            if not same(record.native, candidate):
                old_sig = _stack_sig(record.native)
                new_sig = _stack_sig(candidate)
                if old_sig is not None and new_sig is not None and old_sig != new_sig:
                    raise PreconditionError(
                        "reference_ambiguous",
                        "Same-named asset wrapper diverges in layer stack from retained native handle (possible delete-recreate); reference held.",
                        {"name": candidate.name, "token": record.token},
                    )

    def asset(self, native):
        for record in self.assets:
            if same(record.native, native):
                return record
        # Sampler 6.0.4 returns value wrappers without native __eq__, even
        # while the first wrapper remains retained. Never silently bind a
        # replaced or ambiguous same-named asset to an old handle.
        matches = [record for record in self.assets if record.native.name == native.name]
        if len(matches) == 1:
            self._check_asset_identity_conflict(matches[0], native)
            return matches[0]
        if matches:
            raise PreconditionError(
                "reference_ambiguous",
                "Multiple retained assets share a name; no public UUID can disambiguate them.",
                {"name": native.name, "matches": len(matches)},
            )
        with self.adapter._asset_snapshot.readonly_native_read():
            record = AssetRecord(
                native,
                observed_name=native.name,
                observed_model=_asset_model_name(native),
                observed_type=_asset_type_name(native),
                native_uid=_native_uid(native),
            )
        self.assets.append(record)
        return record

    def observe_stack(self, asset, invalidate=False):
        with self.adapter._asset_snapshot.readonly_native_read():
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
        from .layers import structural_signature
        self.observe_stack(asset)
        key = (asset.token, asset.generation, native.position)
        record = self.layers.get(key)
        if record is None:
            with self.adapter._asset_snapshot.readonly_native_read():
                sig = structural_signature(native)
            record = LayerRecord(native, asset, asset.generation, signature=sig)
            self.layers[key] = record
        return record

    def validate(self, record, kind):
        if kind == "sampler_asset":
            if record.deleted or record.token in self.deleted_tokens:
                raise PreconditionError(
                    "asset_removed",
                    "The referenced asset was deleted; a recreated asset with the same name cannot inherit this handle.",
                )
            if _native_is_invalid(record.native):
                raise PreconditionError(
                    "reference_ambiguous",
                    "The retained native asset handle is no longer valid (possible delete-recreate); refresh references.",
                )
            current = self.adapter.project_assets()
            matches = [native for native in current if native.name == record.native.name]
            if len(matches) == 0:
                raise PreconditionError("asset_removed", "The referenced asset is no longer in this project.")
            if len(matches) > 1:
                raise PreconditionError(
                    "reference_ambiguous",
                    "Multiple project assets share this name; reference held to prevent retargeting.",
                    {"name": record.native.name, "matches": len(matches)},
                )
            self._check_asset_identity_conflict(record, matches[0])
        elif kind == "sampler_layer":
            from .layers import structural_signature
            self.validate(record.asset, "sampler_asset")
            current = self.observe_stack(record.asset)
            if record.generation != record.asset.generation or not any(
                native.position == record.native.position
                and native.name == record.native.name
                and native.type == record.native.type
                for native in current
            ):
                raise PreconditionError("stale_layer", "The layer stack changed. List layers again; an index must not retarget another layer.")
            # If native wrapper identity was not preserved and multiple layers share
            # the exact same structural signature, refuse ambiguous binding (SAM-A06).
            if not any(same(native, record.native) for native in current):
                with self.adapter._asset_snapshot.readonly_native_read():
                    target_sig = record.signature or structural_signature(record.native)
                    sig_matches = [native for native in current if structural_signature(native) == target_sig]
                if len(sig_matches) > 1:
                    raise PreconditionError(
                        "reference_ambiguous",
                        "Multiple layers share an identical structural signature and native wrapper identity could not be confirmed; list layers again.",
                        {"name": record.native.name, "position": record.native.position, "matches": len(sig_matches)},
                    )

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
