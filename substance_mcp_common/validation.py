"""Small JSON Schema subset used by the shipped domain contracts."""
import json
import math
import re
from .errors import PreconditionError


def validate(schema, value, path="args"):
    if schema is True:
        return
    if schema is False:
        raise PreconditionError("invalid_arguments", path + " is not allowed.")
    def fail(message):
        raise PreconditionError("invalid_arguments", path + " " + message)
    if "const" in schema and (type(value) is not type(schema["const"]) or value != schema["const"]):
        fail("must match its declared constant.")
    if "enum" in schema and not any(value == item and not (isinstance(value, bool) != isinstance(item, bool)) for item in schema["enum"]):
        fail("has an unknown enum member.")
    for keyword in ("oneOf", "anyOf", "allOf"):
        if keyword not in schema:
            continue
        matches = 0
        for alternative in schema[keyword]:
            try:
                validate(alternative, value, path)
                matches += 1
            except PreconditionError:
                pass
        if ((keyword == "oneOf" and matches != 1) or (keyword == "anyOf" and not matches)
                or (keyword == "allOf" and matches != len(schema[keyword]))):
            fail("does not match " + keyword + ".")
    kinds = schema.get("type", [])
    kinds = [kinds] if isinstance(kinds, str) else kinds
    types = {"object": isinstance(value, dict), "array": isinstance(value, list),
             "string": isinstance(value, str), "integer": isinstance(value, int) and not isinstance(value, bool),
             "number": isinstance(value, (int, float)) and not isinstance(value, bool),
             "boolean": isinstance(value, bool), "null": value is None}
    if kinds and not any(types.get(kind, False) for kind in kinds):
        fail("must have type " + "/".join(kinds) + ".")
    if isinstance(value, dict):
        if set(schema.get("required", [])) - value.keys():
            fail("is missing required fields: " + ", ".join(sorted(set(schema["required"]) - value.keys())))
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        if not schema.get("minProperties", 0) <= len(value) <= schema.get("maxProperties", 100000):
            fail("has an invalid property count.")
        for name, item in value.items():
            if not isinstance(name, str):
                fail("must use string keys.")
            validate(properties[name] if name in properties else extra, item, path + "." + name)
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 100000):
            fail("has an invalid array length.")
        if schema.get("uniqueItems") and len({json.dumps(item, sort_keys=True) for item in value}) != len(value):
            fail("has duplicate items.")
        for index, item in enumerate(value):
            validate(schema.get("items", True), item, path + "[" + str(index) + "]")
    elif isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 1_000_000):
            fail("has an invalid string length.")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            fail("does not match the required pattern.")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value) or not schema.get("minimum", float("-inf")) <= value <= schema.get("maximum", float("inf")):
            fail("is outside its finite numeric range.")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            fail("must exceed its lower bound.")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            fail("must be below its upper bound.")
