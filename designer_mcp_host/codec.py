"""Explicit SD native values. No evaluation or arbitrary imports from requests."""
import importlib
import math
import functools
from enum import Enum

from sd.api.apiexception import APIException

from substance_mcp_common.errors import PreconditionError, HostError
from .diagnostics import own_trace


SCALARS = {"bool": "Bool", "int": "Int", "float": "Float", "double": "Double", "string": "String"}
VECTORS = {base + str(n): suffix + str(n) for base, suffix in
           (("bool", "Bool"), ("int", "Int"), ("float", "Float"), ("double", "Double")) for n in (2, 3, 4)}
KINDS = {**SCALARS, **VECTORS, "color_rgb": "ColorRGB", "color_rgba": "ColorRGBA",
         "texture": "Texture", "usage": "Usage"}


def value_boundary(function):
    @functools.wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except APIException as exc:
            error = getattr(exc, "mErrorCode", None)
            raise PreconditionError("native_value_rejected", str(exc),
                                    {"native_code": error.name if error else None, "trace": own_trace(exc)}) from exc
    return call


def sdk(module, name):
    # module/name originate only in this implementation's fixed tables.
    return getattr(importlib.import_module("sd.api." + module), name)


def cls_name(obj):
    return obj.getClassName() if obj is not None else None


def number(value, kind):
    if kind == "bool":
        if type(value) is not bool:
            raise PreconditionError("invalid_value", "A bool requires a JSON boolean.")
    elif kind == "int":
        if type(value) is not int or not -(2 ** 31) <= value < 2 ** 31:
            raise PreconditionError("invalid_value", "An int requires a signed 32-bit JSON integer.")
    elif kind == "string":
        if not isinstance(value, str):
            raise PreconditionError("invalid_value", "A string requires a JSON string.")
    elif (type(value) not in (int, float) or not math.isfinite(value)
          or (kind == "float" and abs(value) > 3.4028234663852886e38)):
        raise PreconditionError("invalid_value", "Expected a finite native " + kind + ".")
    return value


def vector(value, name):
    native = sdk("sdbasetypes", name)
    fields = [f[0] for f in native._fields_]
    if isinstance(value, dict):
        if set(value) != set(fields):
            raise PreconditionError("invalid_vector", "Expected exact fields " + str(fields))
        values = [value[f] for f in fields]
    elif isinstance(value, list) and len(value) == len(fields):
        values = value
    else:
        raise PreconditionError("invalid_vector", "Expected " + str(len(fields)) + " components.")
    base = "float" if name.startswith("Color") else name.rstrip("234")
    return native(*(number(v, base) for v in values))


def plain_vector(value):
    return {name: getattr(value, name) for name, _ in value._fields_}


class Codec:
    def __init__(self, adapter):
        self.adapter = adapter

    def type_field(self, native, method, *, optional=False):
        context = {"type_id": native.getId(), "type_class": cls_name(native), "method": method}
        try:
            value = getattr(native, method)()
        except APIException as exc:
            code = getattr(exc, "mErrorCode", None)
            error = {**context, "native_code": code.name if code else None, "trace": own_trace(exc)}
            if optional and code is not None and code.name in ("InvalidValue", "NotSupported", "NotImplemented"):
                # The descriptor is observable, but this field is unavailable.
                # InvalidValue is deliberately not labelled NotSet or success.
                return None, {**error, "state": "unavailable"}
            raise HostError("designer_type_descriptor_error", str(exc), error) from exc
        if value is None:
            # Installed SDK accessors map NoErrorOutputParamNotSet to None.
            return None, {**context, "state": "not_set", "native_code": "NoErrorOutputParamNotSet"}
        return value, None

    def describe_type(self, native, depth=0):
        if native is None:
            return None
        name = cls_name(native)
        modifier, modifier_state = self.type_field(native, "getModifier")
        result = {"id": native.getId(), "class": name,
                  "modifier": modifier.name if modifier is not None else None}
        if modifier_state:
            result["modifier_state"] = modifier_state
        if depth > 12:
            result["recursive"] = True
            return result
        concrete_vectors = {"SDType" + suffix: (kind.rstrip("234"), suffix.lower()) for kind, suffix in VECTORS.items()}
        concrete_vectors.update(SDTypeColorRGB=("float", "ColorRGB"), SDTypeColorRGBA=("float", "ColorRGBA"))
        if name in concrete_vectors:
            scalar, structure = concrete_vectors[name]
            fields = [field for field, _ in sdk("sdbasetypes", structure)._fields_]
            scalar_suffix = SCALARS[scalar]
            item_type = sdk("sdtype" + scalar_suffix.lower(), "SDType" + scalar_suffix).sNew()
            result.update(item_type=self.describe_type(item_type, depth + 1), size=len(fields), components=fields,
                          shape_complete=True, shape_source="installed_sdbasetypes_structure")
        elif name in ("SDTypeArray", "SDTypeVector", "SDTypeMatrix"):
            item_type, item_state = self.type_field(native, "getItemType", optional=True)
            result["item_type"] = self.describe_type(item_type, depth + 1)
            if item_state:
                result["item_type_state"] = item_state
            if name == "SDTypeMatrix":
                for field, method in (("columns", "getColumnCount"), ("rows", "getRowCount")):
                    result[field], state = self.type_field(native, method, optional=True)
                    if state:
                        result[field + "_state"] = state
            else:
                result["size"], state = self.type_field(native, "getSize", optional=True)
                if state:
                    result["size_state"] = state
            result["shape_complete"] = item_type is not None and not any(key.endswith("_state") for key in result)
        elif name == "SDTypeEnum":
            # Enumerators are SDProperty descriptors, but the SDK does not
            # define their numeric constants as property default values.
            # Resolve through the dedicated enum constructor instead.
            enum_value = sdk("sdvalueenum", "SDValueEnum")
            result["enumerators"] = []
            for prop in native.getEnumerators() or []:
                try:
                    concrete = enum_value.sFromValueId(native.getId(), prop.getId())
                except APIException as exc:
                    code = getattr(exc, "mErrorCode", None)
                    if code is None or code.name != "ItemNotFound":
                        raise HostError("enum_descriptor_error", str(exc), {"type_id": native.getId(), "value_id": prop.getId(),
                                        "method": "SDValueEnum.sFromValueId", "native_code": code.name if code else None, "trace": own_trace(exc)}) from exc
                    # Some library input editors advertise a local enum hint
                    # alongside their actual integer property type. Its IDs
                    # are enumerated, but not in the global value factory.
                    result["enumerators"].append({"id": prop.getId(), "label": prop.getLabel(), "value": None,
                        "value_state": {"state": "unavailable", "method": "SDValueEnum.sFromValueId", "native_code": code.name,
                                        "type_id": native.getId(), "value_id": prop.getId()}})
                    continue
                if concrete is None:
                    raise HostError("enum_value_unavailable", "Native enum member could not be resolved.",
                                    {"type_id": native.getId(), "value_id": prop.getId()})
                result["enumerators"].append({"id": prop.getId(), "label": prop.getLabel(), "value": concrete.get()})
            result["enumerator_values_complete"] = all("value_state" not in e for e in result["enumerators"])
        elif name == "SDTypeStruct":
            result["members"] = [{"id": p.getId(), "type": self.describe_type(p.getType(), depth + 1)}
                                 for p in native.getMembers() or []]
        return result

    @value_boundary
    def type_from(self, descriptor):
        if isinstance(descriptor, str):
            if descriptor in KINDS:
                suffix = KINDS[descriptor]
                return sdk("sdtype" + suffix.lower(), "SDType" + suffix).sNew()
            native_id = descriptor
        elif isinstance(descriptor, dict):
            native_id = descriptor.get("id")
            # Primitive descriptors can be recreated even if not advertised in a module.
            for suffix in KINDS.values():
                if descriptor.get("class") == "SDType" + suffix:
                    result = sdk("sdtype" + suffix.lower(), "SDType" + suffix).sNew()
                    if native_id and result.getId() != native_id:
                        raise PreconditionError("type_mismatch", "Type class and native identifier differ.")
                    return result
        else:
            raise PreconditionError("invalid_type", "Use a scalar name or native type descriptor.")
        if not isinstance(native_id, str) or not native_id:
            raise PreconditionError("invalid_type", "Native type identifier is required.")
        for module in self.adapter.app.getModuleMgr().getModules():
            for native in module.getTypes() or []:
                if native.getId() == native_id:
                    if isinstance(descriptor, dict) and descriptor.get("class") and descriptor["class"] != cls_name(native):
                        raise PreconditionError("type_mismatch", "Native class and type identifier disagree.")
                    return native
        if isinstance(descriptor, dict) and descriptor.get("class") in ("SDTypeEnum", "SDTypeStruct"):
            suffix = descriptor["class"][6:]
            native = sdk("sdtype" + suffix.lower(), "SDType" + suffix).sNew(native_id)
            if native is not None:
                return native
        # Composite type factories are deliberately taken from native values.
        if isinstance(descriptor, dict) and descriptor.get("class") == "SDTypeArray":
            size = descriptor.get("size", 0)
            self.count(size)
            return sdk("sdvaluearray", "SDValueArray").sNew(self.type_from(descriptor["item_type"]), size).getType()
        if isinstance(descriptor, dict) and descriptor.get("class") == "SDTypeMatrix":
            columns, rows = descriptor.get("columns"), descriptor.get("rows")
            self.count(columns, nonzero=True)
            self.count(rows, nonzero=True)
            if columns * rows > 65536:
                raise PreconditionError("value_too_large", "Matrix has too many cells.")
            return sdk("sdvaluematrix", "SDValueMatrix").sNew(self.type_from(descriptor["item_type"]), columns, rows).getType()
        raise PreconditionError("unknown_type", "Type is not present in installed modules.", {"type_id": native_id})

    @staticmethod
    def count(size, nonzero=False):
        if type(size) is not int or not (1 if nonzero else 0) <= size <= 65536:
            raise PreconditionError("invalid_size", "Native collection size must be a bounded integer.")

    def encode(self, value, depth=0):
        if value is None or type(value) in (str, bool, int, float):
            return value
        if isinstance(value, dict):
            return {k: self.encode(v, depth + 1) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.encode(v, depth + 1) for v in value]
        if isinstance(value, Enum):
            return value.name
        if depth > 64:
            raise HostError("value_depth", "Native value exceeds nesting limit.")
        if hasattr(value, "_fields_"):
            return plain_vector(value)
        name = cls_name(value)
        if name == "SDTexture":
            return self.adapter.texture_info(value)
        if not name or not name.startswith("SDValue"):
            raise HostError("unserialized_result", "No Designer serializer for " + str(name))
        result = {"type": self.describe_type(value.getType())}
        suffix = name[7:]
        if suffix in SCALARS.values():
            result["value"] = value.get()
        elif suffix in VECTORS.values() or suffix in ("ColorRGB", "ColorRGBA", "SpotColor"):
            result["value"] = plain_vector(value.get())
            if suffix == "SpotColor":
                result["write_state"] = "no_public_constructor"
        elif suffix == "Enum":
            result.update(value_id=value.getValueId(), value=value.get())
        elif suffix == "Array":
            result["value"] = [self.encode(value.getItem(i), depth + 1) for i in range(value.getSize())]
        elif suffix == "Matrix":
            # Column-major shape matches getItem(column, row), never flatten/reorder.
            result["value"] = [[self.encode(value.getItem(c, r), depth + 1) for r in range(value.getRowCount())]
                               for c in range(value.getColumnCount())]
        elif suffix == "Struct":
            result["value"] = [{"id": p.getId(), "value": self.encode(value.getPropertyValue(p), depth + 1)}
                               for p in value.getType().getMembers()]
        elif suffix == "Usage":
            usage = value.get()
            result["value"] = None if usage is None else {"name": usage.getName(), "components": usage.getComponents(), "color_space": usage.getColorSpace()}
        elif suffix == "Texture":
            tex = value.get()
            result["texture"] = self.adapter.ref(tex, "texture") if tex is not None else None
            result["storage"] = "session_handle"
        elif suffix == "Custom":
            result["native_text"] = sdk("sdvalueserializer", "SDValueSerializer").sToString(value)
            result["storage"] = "native_text"
        else:
            result.update(storage="opaque", write_state="unsupported", native_class=name)
        return result

    def encode_property(self, prop, value):
        """Anchor library editor enums to their property's stable descriptor.

        Designer creates fresh value-local enum type IDs for some integer
        library inputs on every read. Those IDs are not global factory IDs.
        Preserve the actual number/member and use the advertised integer write
        route only when the property explicitly supports it.
        """
        if cls_name(value) == "SDValueEnum":
            types = list(prop.getTypes() or [])
            if any(cls_name(t) == "SDTypeInt" for t in types):
                members = [p.getId() for p in value.getType().getEnumerators() or []]
                for native in types:
                    if (cls_name(native) == "SDTypeEnum"
                            and value.getType().getId() != native.getId()
                            and members == [p.getId() for p in native.getEnumerators() or []]
                            and value.getValueId() in members):
                        return {"type": self.describe_type(native), "value": value.get(),
                                "value_id": value.getValueId(), "storage": "property_enum_integer",
                                "type_source": "property_descriptor", "native_value_type_scope": "value_local"}
        return self.encode(value)

    @staticmethod
    def property_enum_wire(wire, descriptor):
        """Validate a captured integer-backed enum without a global factory."""
        if (not isinstance(descriptor, dict) or descriptor.get("class") != "SDTypeEnum"
                or not isinstance(wire.get("type"), dict)
                or wire["type"].get("id") != descriptor.get("id")):
            raise PreconditionError("type_mismatch", "Captured property enum requires its exact property type.")
        members = {p["id"]: p for p in descriptor.get("enumerators", [])}
        member = members.get(wire.get("value_id"))
        value = number(wire.get("value"), "int")
        if member is None or member.get("value") is not None and member["value"] != value:
            raise PreconditionError("invalid_enum", "Captured enum number/member differs from the property descriptor.")
        return {"type": "int", "value": value}

    @value_boundary
    def decode(self, wire, expected=None, depth=0):
        if depth > 64 or not isinstance(wire, dict) or "type" not in wire:
            raise PreconditionError("invalid_value", "Expected a typed SDValue object.")
        descriptor = wire["type"]
        if expected is not None:
            native_type = expected
            requested = descriptor if isinstance(descriptor, str) else descriptor.get("id")
            if requested in KINDS:
                if cls_name(expected) != "SDType" + KINDS[requested]:
                    raise PreconditionError("type_mismatch", "Typed value differs from property type.")
            elif requested != expected.getId():
                raise PreconditionError("type_mismatch", "Native type IDs differ.")
        else:
            native_type = self.type_from(descriptor)
        name = cls_name(native_type)
        suffix = name[6:] if name and name.startswith("SDType") else ""
        payload = wire.get("value")
        reverse = {v: k for k, v in SCALARS.items()}
        if suffix in reverse:
            result = sdk("sdvalue" + suffix.lower(), "SDValue" + suffix).sNew(number(payload, reverse[suffix]))
        elif suffix in VECTORS.values() or suffix in ("ColorRGB", "ColorRGBA"):
            base_name = suffix if suffix.startswith("Color") else suffix.lower()
            result = sdk("sdvalue" + suffix.lower(), "SDValue" + suffix).sNew(vector(payload, base_name))
        elif suffix == "Enum":
            value_id = wire.get("value_id")
            if value_id not in [p.getId() for p in native_type.getEnumerators() or []]:
                raise PreconditionError("invalid_enum", "Use a value_id from the native enum descriptor.")
            result = sdk("sdvalueenum", "SDValueEnum").sFromValueId(native_type.getId(), value_id)
        elif suffix == "Array":
            if not isinstance(payload, list):
                raise PreconditionError("invalid_array", "Array value must be a list of typed elements.")
            self.count(len(payload))
            size = native_type.getSize()
            if size and size != len(payload):
                raise PreconditionError("array_size", "Array length differs from native fixed size.")
            elements = [self.decode(v, native_type.getItemType(), depth + 1) for v in payload]
            result = sdk("sdvaluearray", "SDValueArray").sNew(native_type.getItemType(), len(elements))
            for i, item in enumerate(elements):
                result.setItem(i, item)
        elif suffix == "Matrix":
            columns, rows = native_type.getColumnCount(), native_type.getRowCount()
            if not isinstance(payload, list) or len(payload) != columns or any(not isinstance(c, list) or len(c) != rows for c in payload):
                raise PreconditionError("matrix_size", "Matrix must preserve native column-major dimensions.")
            elements = [[self.decode(v, native_type.getItemType(), depth + 1) for v in c] for c in payload]
            result = sdk("sdvaluematrix", "SDValueMatrix").sNewFromSDTypeMatrix(native_type)
            for c in range(columns):
                for r in range(rows):
                    result.setItem(c, r, elements[c][r])
        elif suffix == "Struct":
            fields = list(native_type.getMembers())
            if not isinstance(payload, list) or [v.get("id") for v in payload if isinstance(v, dict)] != [p.getId() for p in fields]:
                raise PreconditionError("struct_fields", "Struct must preserve native field IDs and order.")
            elements = [self.decode(v["value"], p.getType(), depth + 1) for p, v in zip(fields, payload)]
            result = sdk("sdvaluestruct", "SDValueStruct").sNew(native_type)
            for prop, item in zip(fields, elements):
                result.setPropertyValue(prop, item)
        elif suffix == "Usage":
            if not isinstance(payload, dict) or set(payload) != {"name", "components", "color_space"} or any(not isinstance(v, str) for v in payload.values()):
                raise PreconditionError("invalid_usage", "Usage requires name, components and color_space strings.")
            usage = sdk("sdusage", "SDUsage").sNew(payload["name"], payload["components"], payload["color_space"])
            result = sdk("sdvalueusage", "SDValueUsage").sNew(usage)
        elif suffix == "Texture":
            tex = self.adapter.resolve(wire.get("texture"), "texture")
            result = sdk("sdvaluetexture", "SDValueTexture").sNew(tex)
        elif suffix == "Custom":
            text = wire.get("native_text")
            if not isinstance(text, str):
                raise PreconditionError("invalid_custom", "Custom values require explicit native_text, not fabricated JSON fields.")
            result = sdk("sdvaluecustom", "SDValueCustom").sNew(native_type.getId(), text)
        else:
            raise PreconditionError("unsupported_value", "No public writable codec for " + str(name))
        if result is None:
            raise PreconditionError("native_value_rejected", "The SDK did not construct this value.")
        return result

    def support(self):
        return {"read_write": list(KINDS) + ["enum", "array", "matrix", "struct", "custom_native_text"],
                "read_only": ["spot_color"], "opaque": ["void", "unknown_native_value"],
                "textures": "session handles, no JSON pixels", "double": "SDValueDouble/Double2/Double3/Double4",
                "property_enum_integer": "value-local enum IDs anchor to the matching property enum; restoration requires an explicitly advertised integer type",
                "matrix_order": "columns then rows", "resource_urls": "metadata resource binding or explicit instance resource"}
