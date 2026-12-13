"""A small JSON Schema validator, the adapter template's (digiszter/adapter-template, mock/schema.py): the subset the
published schemas use (type, enum, const, required, properties, items, minItems, maxItems, minLength, maxLength, pattern,
minimum, maximum, format date and date-time, local $ref). Standard library only, so ./ci.sh runs it anywhere."""

import datetime
import re

TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _type_ok(value, name):
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, TYPES[name])


def _format_ok(value, name):
    if name == "date":
        return bool(re.match(r"^\d{4}-\d{2}-\d{2}$", value)) and _parses(value + "T00:00:00+00:00")
    if name == "date-time":
        return bool(re.match(r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})$", value)) \
            and _parses(value)
    return True


def parse_datetime(value):
    """An RFC 3339 date-time as an aware datetime (None if it is not one); any number of fraction digits."""
    text = re.sub(r"[Zz]$", "+00:00", value.replace("t", "T"))
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text)
    try:
        at = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _parses(value):
    return parse_datetime(value) is not None


def _resolve(root, ref):
    if not ref.startswith("#/"):
        raise ValueError("only local $refs: %s" % ref)
    node = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def errors(value, schema, root=None, path="$"):
    """The problems of `value` against `schema`, as "path: what" strings (empty: valid)."""
    root = root if root is not None else schema
    if "$ref" in schema:
        return errors(value, _resolve(root, schema["$ref"]), root, path)
    out = []
    kinds = schema.get("type")
    if kinds is not None:
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if not any(_type_ok(value, k) for k in kinds):
            return ["%s: not %s" % (path, " or ".join(kinds))]
    if "enum" in schema and value not in schema["enum"]:
        out.append("%s: not one of %s" % (path, schema["enum"]))
    if "const" in schema and value != schema["const"]:
        out.append("%s: not %r" % (path, schema["const"]))
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", len(value)):
            out.append("%s: length %d is out of range" % (path, len(value)))
        if "pattern" in schema and not re.search(schema["pattern"], value):
            out.append("%s: does not match %s" % (path, schema["pattern"]))
        if "format" in schema and not _format_ok(value, schema["format"]):
            out.append("%s: not a %s" % (path, schema["format"]))
    if _type_ok(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            out.append("%s: below %s" % (path, schema["minimum"]))
        if "maximum" in schema and value > schema["maximum"]:
            out.append("%s: above %s" % (path, schema["maximum"]))
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            out.append("%s: %d items is out of range" % (path, len(value)))
        if "items" in schema:
            for i, item in enumerate(value):
                out.extend(errors(item, schema["items"], root, "%s[%d]" % (path, i)))
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                out.append("%s: %s is missing" % (path, key))
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                out.extend(errors(value[key], sub, root, "%s.%s" % (path, key)))
    return out
