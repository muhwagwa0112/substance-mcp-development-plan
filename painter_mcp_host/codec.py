"""Explicit native value models; never evaluate client-supplied Python."""
import dataclasses
import enum
import importlib
import inspect
import math
import uuid
from pathlib import Path

from .errors import PainterError

MODULES = ("project", "textureset", "source", "layerstack", "baking", "resource",
           "display", "export", "ui", "properties", "colormanagement", "levels")


def texture_set_name(texture_set):
    """Read TextureSet.name without triggering the deprecated TextureSet.name() call on 12.2+."""
    raw = texture_set.name
    return str(raw) if isinstance(raw, str) else str(raw())


def native_type(path):
    module, name = path.split(".", 1)
    if module not in MODULES or not name.isidentifier() or name.startswith("_"):
        raise PainterError("invalid_type", "Use a public type from painter_types.")
    obj = getattr(importlib.import_module("substance_painter." + module), name, None)
    if not inspect.isclass(obj):
        raise PainterError("invalid_type", path + " is not a native type.")
    return obj


def enum_value(path, value):
    cls = native_type(path)
    if not isinstance(value, str) or value.startswith("_"):
        raise PainterError("invalid_enum", "Enum member must be a public name.")
    if value not in members(cls):
        raise PainterError("invalid_enum", "Unknown " + path + " member: " + value)
    return getattr(cls, value)


def members(cls):
    if issubclass(cls, enum.Enum):
        return list(cls.__members__)
    # Adobe exposes native enum classes which are not Python enum.Enum.
    return [n for n in dir(cls) if not n.startswith("_")
            and isinstance(getattr(cls, n), cls)]


def decode(value):
    if isinstance(value, list):
        return [decode(v) for v in value]
    if not isinstance(value, dict):
        return value
    if "$enum" in value:
        return enum_value(value["$enum"], value["value"])
    if "$type" in value:
        cls = native_type(value["$type"])
        if not dataclasses.is_dataclass(cls):
            raise PainterError("invalid_type", "Only documented dataclass constructors are accepted.")
        fields = value.get("fields", {})
        allowed = {f.name for f in dataclasses.fields(cls) if f.init}
        if set(fields) - allowed:
            raise PainterError("invalid_fields", "Unknown native fields: " + str(sorted(set(fields) - allowed)))
        return cls(**{k: decode(v) for k, v in fields.items()})
    return {k: decode(v) for k, v in value.items()}


def encode(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (uuid.UUID, Path)):
        return str(value)
    if isinstance(value, enum.Enum):
        return value.name
    if isinstance(value, dict):
        return {str(encode(k)): encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [encode(v) for v in value]
    cls = type(value)
    try:
        names = members(cls)
        for name in names:
            if getattr(cls, name) == value:
                return name
    except (TypeError, AttributeError):
        pass
    if dataclasses.is_dataclass(value):
        return {f.name: encode(getattr(value, f.name)) for f in dataclasses.fields(value)
                if not f.name.startswith("_")}
    raise PainterError("unserializable_native_value", "No serializer for " + cls.__name__)


def describe(module=None, name=None):
    result = {}
    for mod_name in ([module] if module else MODULES):
        if mod_name not in MODULES:
            raise PainterError("invalid_module", "Unknown native model module.")
        mod = importlib.import_module("substance_painter." + mod_name)
        for key in ([name] if name else dir(mod)):
            if not key or key.startswith("_"):
                continue
            cls = getattr(mod, key, None)
            if not inspect.isclass(cls) or not cls.__module__.startswith(("substance_painter", "_substance_painter")):
                continue
            data = {}
            names = members(cls)
            if names:
                data["members"] = names
            if dataclasses.is_dataclass(cls):
                data["fields"] = [{"name": f.name, "type": str(f.type),
                                   "required": f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING}
                                  for f in dataclasses.fields(cls) if f.init and not f.name.startswith("_")]
            if data:
                result[mod_name + "." + key] = data
    return result
