"""Typed parameter discovery and assignment, including generator subparameters."""
import math
from substance_mcp_common.errors import HostError, PreconditionError
from .native import enum_name, file_path


class ParameterService:
    def __init__(self, adapter):
        self.a = adapter

    @staticmethod
    def labels(parameter):
        value = parameter.enum_values()
        if isinstance(value, dict):
            return [{"label": str(k), "value": v} for k, v in value.items()]
        result = []
        for entry in value or []:
            if isinstance(entry, (tuple, list)) and len(entry) == 2:
                left, right = entry
                if isinstance(left, str):
                    result.append({"label": left, "value": right})
                elif isinstance(right, str):
                    result.append({"label": right, "value": left})
                else:
                    raise HostError("unknown_enum_layout", "Sampler returned an unsupported enum label layout.")
            else:
                raise HostError("unknown_enum_layout", "Sampler returned an unsupported enum label layout.")
        return result

    def parameters(self, layer, namespace):
        with self.a._asset_snapshot.readonly_native_read():
            if namespace == "blend":
                if layer.type != self.a.api.LayerType.layer_material:
                    raise PreconditionError("not_material_layer", "A non-material layer has no editable blend parameters.")
                return list(layer.blend_parameters)
            if namespace != "layer":
                raise PreconditionError("invalid_namespace", "Use layer or blend parameter namespace.")
            return list(layer.parameters)

    def resolve(self, layer, namespace, path):
        if not path or not all(isinstance(part, str) and part for part in path):
            raise PreconditionError("parameter_path_required", "Use a nonempty list of parameter identifiers.")
        values = self.parameters(layer, namespace)
        parameter = None
        for i, identifier in enumerate(path):
            matches = [p for p in values if p.identifier == identifier]
            if len(matches) != 1:
                raise PreconditionError("parameter_not_found", "Parameter path does not identify exactly one parameter.", {"path": path[:i + 1]})
            parameter = matches[0]
            if i < len(path) - 1:
                values = list(parameter.texture_generator_parameters)
        return parameter

    def encode_value(self, ctx, value):
        if isinstance(value, self.a.api.Resource):
            return {"kind": "resource", **self.a.refs.resource(ctx, value, "parameter_value")}
        return self.a.encode(value)

    def describe(self, ctx, parameter, path, depth=0):
        if depth > 24:
            raise HostError("parameter_depth_exceeded", "Nested texture generator depth exceeds 24.")
        native_type = enum_name(parameter.type)
        widget = enum_name(parameter.widget_type)
        labels = self.labels(parameter) if native_type == "integer" else []
        kind = ("color" if widget == "color" else "bool" if widget == "toggle_button" else
                "enum" if labels else "resource_or_path" if native_type == "image" else
                "vector" if native_type[-1:] in ("2", "3", "4") else
                {"float": "float", "integer": "int", "string": "string"}.get(native_type, "unsupported"))
        children = list(parameter.texture_generator_parameters)
        try:
            current_value = self.encode_value(ctx, parameter.value)
            readable = not bool(getattr(parameter, "write_only", False))
        except (AttributeError, NotImplementedError):
            current_value = None
            readable = False
        return {"identifier": parameter.identifier, "path": path, "label": parameter.label,
                "type": native_type, "kind": kind, "widget_type": widget, "visible": bool(parameter.visible),
                "readable": readable,
                "min": self.encode_value(ctx, parameter.min_value), "max": self.encode_value(ctx, parameter.max_value),
                "default": self.encode_value(ctx, parameter.default_value), "value": current_value,
                "enum_values": self.a.encode(labels),
                "enum_domain_authoritative": bool(labels),
                "value_labels": list(parameter.value_labels()) if native_type[-1:] in ("2", "3", "4") else [],
                "texture_generator_parameters": [self.describe(ctx, child, path + [child.identifier], depth + 1) for child in children]}

    def list(self, ctx, args):
        layer = self.a.layers.resolve(ctx, args["layer"])
        namespace = args.get("namespace", "layer")
        return {"namespace": namespace, "parameters": [self.describe(ctx, p, [p.identifier])
                for p in self.parameters(layer.native, namespace)]}

    @staticmethod
    def bounded(parameter, values):
        low, high = parameter.min_value, parameter.max_value
        for index, value in enumerate(values):
            lower = low[index] if isinstance(low, (tuple, list)) else low
            upper = high[index] if isinstance(high, (tuple, list)) else high
            if type(lower) in (int, float) and math.isfinite(lower) and value < lower:
                raise PreconditionError("parameter_range", "Parameter value is below the installed minimum.")
            if type(upper) in (int, float) and math.isfinite(upper) and value > upper:
                raise PreconditionError("parameter_range", "Parameter value exceeds the installed maximum.")

    def typed_value(self, ctx, parameter, model):
        kind, value = model["kind"], model.get("value")
        native_type = enum_name(parameter.type)
        if kind == "resource":
            if native_type != "image" or "resource" not in model or "value" in model:
                raise PreconditionError("parameter_type", "A resource reference is valid only for an image parameter.")
            resource = ctx.refs.resolve(model["resource"], "sampler_resource")
            if resource.category not in ("texture_generators", "imported", "parameter_value"):
                raise PreconditionError("parameter_resource_kind", "Use a texture generator or imported image resource.")
            return resource.native
        if "value" not in model or "resource" in model:
            raise PreconditionError("parameter_value_required", "Supply exactly one typed value.")
        if kind == "usage":
            if native_type not in ("string", "image") or not isinstance(value, str) or not value:
                raise PreconditionError("parameter_type", "A usage requires a string value on an appropriate parameter.")
            return self.a.api.Usage(value)
        if kind == "path":
            if native_type not in ("image", "string"):
                raise PreconditionError("parameter_type", "File paths are accepted only for image/string parameters.")
            return str(file_path(value))
        if kind == "string":
            if native_type != "string" or not isinstance(value, str):
                raise PreconditionError("parameter_type", "Expected a native string parameter.")
            return value
        widget = enum_name(parameter.widget_type)
        if kind == "bool":
            if native_type != "integer" or widget not in ("toggle_button", "enum_button", "combobox") or type(value) is not bool:
                raise PreconditionError("parameter_type", "Boolean values require an integer toggle/boolean enum parameter.")
            numeric = int(value)
            self.bounded(parameter, [numeric])
            return numeric
        if kind == "enum":
            if native_type != "integer":
                raise PreconditionError("parameter_type", "Enum assignment requires an integer parameter with installed enum values.")
            options = self.labels(parameter)
            if isinstance(value, str):
                candidates = [item["value"] for item in options if item["label"] == value]
                if len(candidates) != 1:
                    raise PreconditionError("parameter_enum", "Enum label must match one installed value.")
                value = candidates[0]
            if not any(type(value) is type(item["value"]) and value == item["value"] for item in options):
                raise PreconditionError("parameter_enum", "Value is absent from the installed enum.")
            # Enum membership is the finite native domain. Crop's Filtering
            # lists Nearest=1 while its numeric max_value is 0; applying that
            # ancillary bound rejects an explicitly supported option.
            return value
        if kind in ("int", "float"):
            expected = "integer" if kind == "int" else "float"
            valid = type(value) is int if kind == "int" else type(value) in (int, float)
            if native_type != expected or not valid or not math.isfinite(value):
                raise PreconditionError("parameter_type", "Typed scalar does not match the native parameter.")
            if kind == "int" and self.labels(parameter):
                raise PreconditionError("enum_value_required", "Use kind=enum for an enumerated integer parameter.")
            self.bounded(parameter, [value])
            return value if kind == "int" else float(value)
        if kind in ("vector", "color"):
            dimension = int(native_type[-1]) if native_type[-1:] in ("2", "3", "4") else 0
            if not dimension or not isinstance(value, (list, tuple)) or len(value) != dimension:
                raise PreconditionError("parameter_dimension", "Vector dimension must match the installed native type.")
            if kind == "color" and widget != "color":
                raise PreconditionError("parameter_type", "Color values require a native color widget.")
            integer = native_type.startswith("integer")
            if any((type(item) is not int if integer else type(item) not in (int, float)) or not math.isfinite(item) for item in value):
                raise PreconditionError("parameter_type", "Vector components must match the native numeric type and be finite.")
            self.bounded(parameter, value)
            return tuple(value if integer else [float(item) for item in value])
        raise PreconditionError("parameter_type", "Unsupported typed parameter value.")

    @staticmethod
    def _values_match(parameter, kind, expected, actual):
        native_type = enum_name(parameter.type)
        step = getattr(parameter, "step", None)
        float_tol = max(1e-5, abs(step) * 0.5) if isinstance(step, (int, float)) and not isinstance(step, bool) and math.isfinite(step) and step > 0 else 1e-5
        if kind == "bool":
            if type(actual) not in (int, bool) or actual not in (0, 1, False, True):
                return False, False
            return bool(actual) is bool(expected), False
        if kind in ("int", "enum"):
            if isinstance(actual, bool) or type(actual) is not int:
                return False, False
            return actual == expected, False
        if kind == "string":
            return isinstance(actual, str) and actual == expected, False
        if kind == "float":
            if isinstance(actual, bool) or type(actual) not in (int, float) or not math.isfinite(actual):
                return False, False
            return math.isclose(float(actual), float(expected), rel_tol=1e-5, abs_tol=float_tol), False
        if kind in ("vector", "color"):
            if not isinstance(actual, (list, tuple)) or len(actual) != len(expected):
                return False, False
            if native_type.startswith("integer"):
                return all(not isinstance(a, bool) and type(a) is int and a == b for a, b in zip(actual, expected)), False
            return all(
                not isinstance(a, bool) and type(a) in (int, float) and math.isfinite(a)
                and math.isclose(float(a), float(b), rel_tol=1e-5, abs_tol=float_tol)
                for a, b in zip(actual, expected)
            ), False
        if kind == "usage":
            obs_id = getattr(actual, "id", actual)
            exp_id = getattr(expected, "id", expected)
            return obs_id == exp_id, False
        if kind == "path":
            if actual is None:
                return False, True
            return str(actual) == str(expected), False
        if kind == "resource":
            if actual is None:
                return False, False
            if actual is expected or actual == expected:
                return True, False
            exp_name = getattr(expected, "name", None)
            obs_name = getattr(actual, "name", None)
            if exp_name and obs_name:
                return obs_name == exp_name, False
            return False, True
        return False, True

    def assign_verified(self, ctx, layer, edit):
        """Write a typed parameter and independently verify actual readback against requested value (S03)."""
        namespace = edit.get("namespace", "layer")
        path = list(edit["path"])
        parameter = self.resolve(layer, namespace, path)
        kind = edit["value"]["kind"]
        value = self.typed_value(ctx, parameter, edit["value"])
        expected_encoded = self.encode_value(ctx, value)
        parameter.value = value

        if getattr(parameter, "write_only", False):
            if edit.get("required"):
                raise HostError(
                    "parameter_applied_unverified",
                    f"Required parameter {path} is write-only and cannot be read back for verification.",
                    {"parameter": path, "namespace": namespace, "expected": expected_encoded,
                     "applied_unverified": True, "automatic_retry": False},
                )
            return {
                "parameter": parameter, "path": path, "namespace": namespace,
                "expected": expected_encoded, "actual": None,
                "value_verified": False, "applied_unverified": True,
            }

        try:
            actual = parameter.value
        except (AttributeError, NotImplementedError):
            if edit.get("required"):
                raise HostError(
                    "parameter_applied_unverified",
                    f"Required parameter {path} has no readable getter after assignment.",
                    {"parameter": path, "namespace": namespace, "expected": expected_encoded,
                     "applied_unverified": True, "automatic_retry": False},
                )
            return {
                "parameter": parameter, "path": path, "namespace": namespace,
                "expected": expected_encoded, "actual": None,
                "value_verified": False, "applied_unverified": True,
            }

        matched, unverified = self._values_match(parameter, kind, value, actual)
        actual_encoded = self.encode_value(ctx, actual)
        if unverified:
            if edit.get("required"):
                raise HostError(
                    "parameter_applied_unverified",
                    f"Required parameter {path} readback could not be verified authoritatively.",
                    {"parameter": path, "namespace": namespace, "expected": expected_encoded,
                     "actual": actual_encoded, "applied_unverified": True, "automatic_retry": False},
                )
            return {
                "parameter": parameter, "path": path, "namespace": namespace,
                "expected": expected_encoded, "actual": actual_encoded,
                "value_verified": False, "applied_unverified": True,
            }
        if not matched:
            raise HostError(
                "parameter_value_mismatch",
                f"Native parameter {path} readback differs from requested value (silent clamp or ignored write detected).",
                {
                    "parameter": path,
                    "namespace": namespace,
                    "kind": kind,
                    "expected": expected_encoded,
                    "actual": actual_encoded,
                    "applied_unverified": False,
                    "automatic_retry": False,
                },
            )
        return {
            "parameter": parameter, "path": path, "namespace": namespace,
            "expected": expected_encoded, "actual": actual_encoded,
            "value_verified": True, "applied_unverified": False,
        }

    def assign(self, ctx, layer, edit):
        return self.assign_verified(ctx, layer, edit)["parameter"]

    def set(self, ctx, args):
        layer = self.a.layers.resolve(ctx, args["layer"])
        info = self.assign_verified(ctx, layer.native, args)
        described = self.describe(ctx, info["parameter"], args["path"])
        described.update({
            "value_verified": info["value_verified"],
            "applied_unverified": info["applied_unverified"],
            "expected": info["expected"],
            "actual": info["actual"],
        })
        return described

    def action(self, ctx, args):
        layer = self.a.layers.resolve(ctx, args["layer"])
        parameter = self.resolve(layer.native, args.get("namespace", "layer"), args["path"])
        if args["action"] == "expose":
            exposed_id = parameter.expose(args.get("label", parameter.label), args.get("group", ""), args.get("for_quick_action", False))
            return {"exposed_identifier": exposed_id, "for_quick_action": args.get("for_quick_action", False)}
        if args["action"] == "unexpose":
            parameter.unexpose(args.get("for_quick_action", False))
            return {"unexpose_requested": True, "for_quick_action": args.get("for_quick_action", False)}
        changed = parameter.reset()
        return {"changed": bool(changed), "parameter": self.describe(ctx, parameter, args["path"])}
