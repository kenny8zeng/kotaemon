"""Check ``grove-openapi.yaml`` against the API's field tables.

The repository's ``grove-openapi.yaml`` is the single source of truth for the
contract. The service transcribes its ``components.schemas`` into
``ktem/api/schema.py`` and validates responses against that transcription, so a
transcription can drift. This script runs two checks:

1. **Spec structure** — the YAML parses, is OpenAPI 3.1, every internal ``$ref``
   resolves, every operation has a unique ``operationId``, a declared tag, a
   summary, a description and document-level responses, every path template
   parameter is declared, every component schema and property is documented,
   and every example validates against the schema it is attached to.
2. **Schema parity** — a diff of the spec's ``components.schemas`` against
   ``ktem/api/schema.py`` (missing/extra schemas, required fields, properties,
   types, nullability, enums, bounds, ``additionalProperties``) and a diff of
   the spec's operations against the operations the API actually serves.

A spec that is structurally valid while the implementation still lags behind it
is **not** a pass: the parity diff is reported (with the schemas and operations
not yet implemented listed separately) and the script exits non-zero. That is
deliberate — "spec valid, code pending" must be visible, never silently green.
Pass ``--structure-only`` to gate the YAML alone while an implementation lands.

Optional dependency: the example check uses ``jsonschema`` (Draft 2020-12) when
it is importable and reports that it was skipped otherwise.

Usage:
    .venv/bin/python scripts/check_grove_api_schema.py
    .venv/bin/python scripts/check_grove_api_schema.py --structure-only
    .venv/bin/python scripts/check_grove_api_schema.py --spec path/to/grove-openapi.yaml
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterator, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

#: Spec ``type: [X, "null"]`` spells nullable; the code stores it as a flag.
_TYPE_ALIASES = {
    "int": "integer",
    "bool": "boolean",
    "str": "string",
    "float": "number",
}

_HTTP_METHODS = ("get", "post", "put", "patch", "delete")

#: Operations the service in ``libs/ktem/ktem/api/server.py`` serves today. This
#: is the v1 read-only surface, the two public contract/docs routes (served with
#: ``include_in_schema=False``), and the v2 auth/token surface; the remaining v2
#: write endpoints are declared in the spec and listed as pending implementation
#: until they land.
IMPLEMENTED_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("get", "/health"),
        ("get", "/openapi.json"),
        ("get", "/docs"),
        ("get", "/auth/whoami"),
        ("post", "/auth/tokens"),
        ("get", "/auth/tokens"),
        ("delete", "/auth/tokens/{token_id}"),
        ("get", "/kbs"),
        ("post", "/kbs"),
        ("get", "/kbs/{kb_id}"),
        ("patch", "/kbs/{kb_id}"),
        ("delete", "/kbs/{kb_id}"),
        ("get", "/kbs/{kb_id}/files"),
        ("post", "/kbs/{kb_id}/files"),
        ("get", "/kbs/{kb_id}/files/{file_id}"),
        ("delete", "/kbs/{kb_id}/files/{file_id}"),
        ("post", "/kbs/{kb_id}/search"),
        ("post", "/kbs/{kb_id}/chat"),
        ("get", "/kbs/{kb_id}/ontology/versions"),
        ("get", "/kbs/{kb_id}/ontology/versions/{version_id}"),
        ("put", "/kbs/{kb_id}/ontology"),
    }
)

#: Schemas the spec defines that the API deliberately does not model. Each entry
#: states why, so "not implemented" is a decision instead of an oversight.
_IGNORED_SCHEMAS: dict[str, str] = {}


class Differences:
    """Accumulates human-readable differences, one per line."""

    def __init__(self) -> None:
        self.items: list[str] = []

    def add(self, message: str) -> None:
        self.items.append(message)

    def __bool__(self) -> bool:
        return bool(self.items)


def load_spec(path: Path) -> dict[str, Any]:
    import yaml

    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


# --- spec structure -------------------------------------------------------


def _resolve_pointer(spec: dict[str, Any], ref: str) -> Any:
    """Resolve one internal JSON pointer (``#/a/b/c``) against ``spec``."""
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    cursor: Any = spec
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if isinstance(cursor, dict) and part in cursor:
            cursor = cursor[part]
        elif isinstance(cursor, list) and part.isdigit():
            index = int(part)
            if index >= len(cursor):
                return None
            cursor = cursor[index]
        else:
            return None
    return cursor


def _walk_refs(node: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            yield path or "/", ref
        for key, value in node.items():
            if key == "$ref":
                continue
            yield from _walk_refs(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _walk_refs(item, f"{path}/{index}")


def _follow(spec: dict[str, Any], node: Any) -> Any:
    """Follow one ``$ref`` (keeping siblings like ``description`` aside)."""
    if isinstance(node, dict) and isinstance(node.get("$ref"), str):
        resolved = _resolve_pointer(spec, node["$ref"])
        return resolved if resolved is not None else node
    return node


def _check_refs(spec: dict[str, Any]) -> Differences:
    differences = Differences()
    for path, ref in _walk_refs(spec):
        if not ref.startswith("#/"):
            differences.add(f"{path}: external $ref is not allowed ({ref})")
            continue
        if _resolve_pointer(spec, ref) is None:
            differences.add(f"{path}: unresolved $ref {ref}")
    return differences


def _check_operations(spec: dict[str, Any]) -> Differences:
    differences = Differences()
    declared_tags = {
        tag.get("name") for tag in spec.get("tags") or [] if isinstance(tag, dict)
    }
    seen_ids: dict[str, str] = {}
    paths = spec.get("paths") or {}
    if not paths:
        differences.add("the specification declares no paths")
        return differences
    for path, operations in paths.items():
        if not isinstance(operations, dict):
            continue
        placeholders = set(re.findall(r"\{([^{}]+)\}", path))
        for method, operation in operations.items():
            if method not in _HTTP_METHODS:
                continue
            label = f"{method.upper()} {path}"
            for field in ("operationId", "summary", "description"):
                if not operation.get(field):
                    differences.add(f"{label}: missing {field}")
            operation_id = operation.get("operationId")
            if operation_id:
                if operation_id in seen_ids:
                    differences.add(
                        f"{label}: operationId {operation_id!r} also used by "
                        f"{seen_ids[operation_id]}"
                    )
                seen_ids[operation_id] = label
            tags = operation.get("tags") or []
            if not tags:
                differences.add(f"{label}: no tags")
            for tag in tags:
                if tag not in declared_tags:
                    differences.add(f"{label}: tag {tag!r} is not declared")
            declared_path_params = set()
            for parameter in operation.get("parameters") or []:
                resolved = _follow(spec, parameter)
                if not isinstance(resolved, dict):
                    continue
                if resolved.get("in") == "path" and resolved.get("name"):
                    declared_path_params.add(resolved["name"])
                    if resolved.get("required") is not True:
                        differences.add(
                            f"{label}: path parameter {resolved['name']!r} must "
                            "be required"
                        )
            for name in sorted(placeholders - declared_path_params):
                differences.add(f"{label}: path parameter {name!r} is not declared")
            responses = operation.get("responses") or {}
            if not responses:
                differences.add(f"{label}: no responses")
            for code, response in responses.items():
                if not isinstance(response, dict):
                    differences.add(f"{label}: response {code} is not an object")
                    continue
                resolved = _follow(spec, response)
                if not resolved.get("description"):
                    differences.add(f"{label}: response {code} has no description")
    return differences


def _check_schema_docs(spec: dict[str, Any]) -> Differences:
    """Every component schema and every property must be documented."""
    differences = Differences()
    schemas = (spec.get("components") or {}).get("schemas") or {}
    doc_cache: dict[str, bool] = {}

    def has_description(node: Any) -> bool:
        if not isinstance(node, dict):
            return False
        if node.get("description"):
            return True
        ref = node.get("$ref")
        if isinstance(ref, str):
            if ref in doc_cache:
                return doc_cache[ref]
            target = _resolve_pointer(spec, ref)
            documented = bool(isinstance(target, dict) and target.get("description"))
            doc_cache[ref] = documented
            return documented
        return False

    def walk(node: Any, label: str) -> None:
        if not isinstance(node, dict):
            return
        if node.get("$ref") and len(node) == 1:
            return
        for name, prop in (node.get("properties") or {}).items():
            if isinstance(prop, dict):
                if not has_description(prop):
                    differences.add(f"{label}.{name}: property has no description")
                walk(prop, f"{label}.{name}")
        items = node.get("items")
        if isinstance(items, dict):
            walk(items, f"{label}[]")
        for combinator in ("oneOf", "anyOf", "allOf"):
            for index, branch in enumerate(node.get(combinator) or []):
                walk(branch, f"{label}.{combinator}[{index}]")

    for name, schema in sorted(schemas.items()):
        if not isinstance(schema, dict):
            differences.add(f"{name}: schema is not an object")
            continue
        if not schema.get("description"):
            differences.add(f"{name}: schema has no description")
        walk(schema, name)
    return differences


def _iter_examples(
    spec: dict[str, Any],
) -> Iterator[tuple[str, Any, Any]]:
    """Yield ``(label, schema, value)`` for every example attached to a request."""
    for path, operations in (spec.get("paths") or {}).items():
        if not isinstance(operations, dict):
            continue
        for method, operation in operations.items():
            if method not in _HTTP_METHODS:
                continue
            label = f"{method.upper()} {path}"
            request_body = _follow(spec, operation.get("requestBody"))
            if isinstance(request_body, dict):
                for media, content in (request_body.get("content") or {}).items():
                    schema = (content or {}).get("schema")
                    examples = (content or {}).get("examples") or {}
                    for name, example in examples.items():
                        value = _example_value(spec, example)
                        if value is not _MISSING:
                            yield f"{label} request {media} {name}", schema, value
            for code, response in (operation.get("responses") or {}).items():
                resolved = _follow(spec, response)
                if not isinstance(resolved, dict):
                    continue
                for media, content in (resolved.get("content") or {}).items():
                    schema = (content or {}).get("schema")
                    examples = (content or {}).get("examples") or {}
                    for name, example in examples.items():
                        value = _example_value(spec, example)
                        if value is not _MISSING:
                            yield f"{label} {code} {media} {name}", schema, value


_MISSING = object()


def _example_value(spec: dict[str, Any], example: Any) -> Any:
    if isinstance(example, dict) and isinstance(example.get("$ref"), str):
        example = _resolve_pointer(spec, example["$ref"])
    if isinstance(example, dict) and "value" in example:
        return example["value"]
    return _MISSING


def _check_examples(spec: dict[str, Any]) -> tuple[Differences, bool]:
    """Validate every example against the schema it is attached to.

    Returns ``(differences, ran)``; ``ran`` is false when jsonschema is not
    installed, so the report can say the check was skipped instead of clean.
    """
    differences = Differences()
    try:
        from jsonschema import Draft202012Validator
    except ImportError:  # pragma: no cover - depends on the environment
        return differences, False

    root = {
        **spec,
        "$schema": "https://json-schema.org/draft/2020-12/schema",
    }
    for label, schema, value in _iter_examples(spec):
        if not isinstance(schema, dict):
            differences.add(f"{label}: example has no schema to validate against")
            continue
        validator = Draft202012Validator({**root, "allOf": [schema]})
        problems = sorted(
            validator.iter_errors(value), key=lambda err: list(err.absolute_path)
        )
        for problem in problems:
            location = "/".join(str(part) for part in problem.absolute_path)
            where = f" at {location or '<root>'}"
            differences.add(f"{label}: {problem.message}{where}")
    return differences, True


def check_spec_structure(spec: dict[str, Any]) -> tuple[Differences, list[str]]:
    """Structural checks that do not depend on the implementation at all."""
    differences = Differences()
    notes: list[str] = []
    if not isinstance(spec, dict):
        differences.add("the specification is not a mapping")
        return differences, notes
    openapi = str(spec.get("openapi") or "")
    if not openapi.startswith("3.1"):
        differences.add(f"openapi must be 3.1.x, got {openapi!r}")
    info = spec.get("info") or {}
    for field in ("title", "version", "description"):
        if not info.get(field):
            differences.add(f"info.{field}: missing")
    schemas = (spec.get("components") or {}).get("schemas") or {}
    if not schemas:
        differences.add("the specification has no components.schemas")
    differences.items.extend(_check_refs(spec).items)
    differences.items.extend(_check_operations(spec).items)
    differences.items.extend(_check_schema_docs(spec).items)
    example_differences, examples_ran = _check_examples(spec)
    differences.items.extend(example_differences.items)
    if examples_ran:
        notes.append("examples validated against their schemas (Draft 2020-12)")
    else:
        notes.append("example validation skipped: jsonschema is not installed")
    return differences, notes


# --- schema parity with schema.py -----------------------------------------


def _resolve(schemas: dict[str, Any], node: Any) -> tuple[Any, Optional[str]]:
    """Follow one ``$ref`` (the spec nests at most one level for our purposes)."""
    if isinstance(node, dict) and "$ref" in node:
        name = str(node["$ref"]).rsplit("/", 1)[-1]
        return schemas.get(name, {}), name
    return node, None


def _normalise_type(node: dict[str, Any]) -> tuple[Optional[str], bool]:
    """``(type, nullable)`` from either the ``type: X`` or ``type: [X, null]`` form."""
    raw = node.get("type")
    if raw is None:
        for combinator in ("oneOf", "anyOf"):
            options = node.get(combinator)
            if not options:
                continue
            types: list[str] = []
            nullable = False
            for option in options:
                if isinstance(option, dict) and option.get("type") == "null":
                    nullable = True
                    continue
                if isinstance(option, dict) and option.get("$ref"):
                    # Keep scanning: a later branch may be `{"type": "null"}`, and
                    # returning here would drop the nullable flag already found
                    # (or found after). oneOf: [{$ref}, {type: null}] is the spec's
                    # idiom for "this object or null".
                    types.append("object")
                    continue
                if isinstance(option, dict) and option.get("type"):
                    option_type = str(option["type"])
                    types.append(_TYPE_ALIASES.get(option_type, option_type))
            if len(types) == 1:
                return types[0], nullable
            return None, nullable
        return None, False
    if isinstance(raw, list):
        nullable = "null" in raw
        others = [item for item in raw if item != "null"]
        kind = _TYPE_ALIASES.get(others[0], others[0]) if others else None
        return kind, nullable
    return _TYPE_ALIASES.get(raw, raw), False


def _describe_spec_field(schemas: dict[str, Any], node: Any) -> dict[str, Any]:
    resolved, ref_name = _resolve(schemas, node)
    resolved = resolved or {}
    kind, nullable = _normalise_type(resolved)
    described: dict[str, Any] = {"kind": kind or "unknown", "nullable": nullable}
    if ref_name:
        # A $ref is not automatically an object: KbState is a named scalar
        # (string + enum). Forcing "object" here made every `state` field look
        # like a type mismatch against a correct implementation.
        described["schema"] = ref_name
        if kind is None:
            described["kind"] = "object"
    if resolved.get("enum"):
        described["enum"] = [value for value in resolved["enum"] if value is not None]
        if None in resolved["enum"]:
            described["nullable"] = True
    if resolved.get("format"):
        described["format"] = resolved["format"]
    if "minimum" in resolved:
        described["minimum"] = resolved["minimum"]
    if "maximum" in resolved:
        described["maximum"] = resolved["maximum"]
    if resolved.get("items"):
        described["items"] = _describe_spec_field(schemas, resolved["items"])
    if resolved.get("additionalProperties") not in (None, False):
        described["map_of"] = "declared"
    return described


def compare(spec: dict[str, Any]) -> Differences:
    from importlib import import_module

    # Resolved at call time: this script runs from a checkout where `ktem` is an
    # editable install, so nothing here may be bound at import time.
    schema_module = import_module("ktem.api.schema")
    SCHEMAS = schema_module.SCHEMAS

    differences = Differences()
    spec_schemas = (spec.get("components") or {}).get("schemas") or {}
    if not spec_schemas:
        differences.add("the specification has no components.schemas")
        return differences

    for name, node in sorted(spec_schemas.items()):
        if name in _IGNORED_SCHEMAS:
            continue
        if name not in SCHEMAS:
            differences.add(f"{name}: defined in the spec, missing in schema.py")
            continue
        ours = schema_module.describe_schema(name)
        if "scalar" in ours:
            differences.items.extend(
                _compare_field(
                    name,
                    "<value>",
                    _describe_spec_field(spec_schemas, node),
                    ours["scalar"],
                )
            )
            continue
        spec_required = set(node.get("required") or [])
        our_required = set(ours["required"])
        for missing in sorted(spec_required - our_required):
            differences.add(f"{name}.{missing}: required in the spec, not in schema.py")
        for extra in sorted(our_required - spec_required):
            differences.add(f"{name}.{extra}: required in schema.py, not in the spec")

        spec_fields = node.get("properties") or {}
        our_fields = ours["fields"]
        for missing in sorted(set(spec_fields) - set(our_fields)):
            differences.add(f"{name}.{missing}: in the spec, missing in schema.py")
        for extra in sorted(set(our_fields) - set(spec_fields)):
            differences.add(f"{name}.{extra}: in schema.py, not in the spec")

        spec_additional = node.get("additionalProperties", False)
        if bool(spec_additional) != bool(ours["additional"]):
            differences.add(
                f"{name}: additionalProperties is {spec_additional!r} in the spec "
                f"but {ours['additional']!r} in schema.py"
            )

        for field_name in sorted(set(spec_fields) & set(our_fields)):
            expected = _describe_spec_field(spec_schemas, spec_fields[field_name])
            actual = our_fields[field_name]
            differences.items.extend(_compare_field(name, field_name, expected, actual))
    return differences


def _compare_field(
    schema_name: str,
    field_name: str,
    expected: dict[str, Any],
    actual: dict[str, Any],
) -> list[str]:
    label = f"{schema_name}.{field_name}"
    found: list[str] = []

    if expected["kind"] not in (None, "unknown") and expected["kind"] != actual.get(
        "kind"
    ):
        found.append(
            f"{label}: type {actual.get('kind')!r} in schema.py vs "
            f"{expected['kind']!r} in the spec"
        )
    if bool(expected["nullable"]) != bool(actual.get("nullable")):
        found.append(
            f"{label}: nullable={actual.get('nullable')} in schema.py vs "
            f"{expected['nullable']} in the spec"
        )
    expected_enum = expected.get("enum")
    actual_enum = actual.get("enum")
    if expected_enum is not None and actual_enum is not None:
        if set(expected_enum) != set(actual_enum):
            found.append(
                f"{label}: enum differs (schema.py {sorted(actual_enum, key=str)} "
                f"vs spec {sorted(expected_enum, key=str)})"
            )
    elif bool(expected_enum) != bool(actual_enum) and expected_enum:
        found.append(f"{label}: enum declared in the spec but not in schema.py")

    for bound in ("minimum", "maximum"):
        if expected.get(bound) is not None and actual.get(bound) is None:
            found.append(f"{label}: {bound} {expected[bound]} in the spec, unset here")
        elif (
            expected.get(bound) is not None
            and actual.get(bound) is not None
            and expected[bound] != actual[bound]
        ):
            found.append(
                f"{label}: {bound} {actual[bound]} here "
                f"vs {expected[bound]} in the spec"
            )

    if expected.get("schema") and actual.get("schema") != expected["schema"]:
        found.append(
            f"{label}: refers to {actual.get('schema')!r} here vs "
            f"{expected.get('schema')!r} in the spec"
        )

    expected_items = expected.get("items") or {}
    actual_items = actual.get("items") or {}
    if expected_items and actual_items:
        expected_kind = expected_items.get("kind")
        actual_kind = actual_items.get("kind")
        if expected_items.get("schema"):
            expected_kind = "object"
        if expected_kind not in (None, "unknown") and expected_kind != actual_kind:
            found.append(
                f"{label}[]: item type {actual_kind!r} here vs {expected_kind!r} "
                f"in the spec"
            )
        if (
            expected_items.get("schema")
            and actual_items.get("schema") != expected_items["schema"]
        ):
            found.append(
                f"{label}[]: item schema {actual_items.get('schema')!r} here vs "
                f"{expected_items.get('schema')!r} in the spec"
            )
        expected_item_enum = expected_items.get("enum")
        actual_item_enum = actual_items.get("enum")
        if expected_item_enum and actual_item_enum:
            if set(expected_item_enum) != set(actual_item_enum):
                found.append(f"{label}[]: item enum differs from the spec")
        elif expected_item_enum and not actual_item_enum:
            found.append(f"{label}[]: item enum declared in the spec, unset here")
    return found


def check_operations(spec: dict[str, Any]) -> Differences:
    """Every operation in the spec must be one this service actually serves."""
    differences = Differences()
    declared: set[tuple[str, str]] = set()
    for path, operations in (spec.get("paths") or {}).items():
        for method in operations:
            if method.lower() in _HTTP_METHODS:
                declared.add((method.lower(), path))
    for missing in sorted(IMPLEMENTED_OPERATIONS - declared):
        differences.add(f"{missing[0].upper()} {missing[1]}: served, not in the spec")
    for extra in sorted(declared - IMPLEMENTED_OPERATIONS):
        differences.add(f"{extra[0].upper()} {extra[1]}: in the spec, not served yet")
    return differences


def pending_implementation(spec: dict[str, Any]) -> dict[str, Any]:
    """What the spec declares that the implementation has not caught up with."""
    from importlib import import_module

    schema_module = import_module("ktem.api.schema")
    spec_schemas = set((spec.get("components") or {}).get("schemas") or {})
    code_schemas = set(schema_module.SCHEMAS)
    declared: set[tuple[str, str]] = set()
    for path, operations in (spec.get("paths") or {}).items():
        for method in operations:
            if method.lower() in _HTTP_METHODS:
                declared.add((method.lower(), path))
    return {
        "schemas_not_in_schema_py": sorted(spec_schemas - code_schemas),
        "schemas_not_in_spec": sorted(code_schemas - spec_schemas),
        "operations_not_served": [
            f"{method.upper()} {path}"
            for method, path in sorted(declared - IMPLEMENTED_OPERATIONS)
        ],
        "operations_served_not_in_spec": [
            f"{method.upper()} {path}"
            for method, path in sorted(IMPLEMENTED_OPERATIONS - declared)
        ],
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--spec",
        type=Path,
        default=None,
        help="path to grove-openapi.yaml (the authority this service implements)",
    )
    parser.add_argument(
        "--structure-only",
        action="store_true",
        help=(
            "validate only the YAML/OpenAPI structure and examples; skip the "
            "comparison with schema.py and the served-operation list"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the result as JSON",
    )
    args = parser.parse_args(argv)

    from importlib import import_module

    # Resolved at call time for the same reason as in :func:`compare`.
    SCHEMAS = import_module("ktem.api.schema").SCHEMAS

    report: dict[str, Any] = {
        "ok": True,
        "schemas_in_code": len(SCHEMAS),
        "spec_compared": False,
        "spec_version": None,
        "structure": {"ok": None, "differences": []},
        "differences": [],
        "pending_implementation": None,
        "notes": [],
    }

    spec_path: Optional[Path] = args.spec
    if spec_path is None:
        candidate = REPO_ROOT / "grove-openapi.yaml"
        spec_path = candidate if candidate.is_file() else None

    if spec_path is None or not spec_path.is_file():
        report["ok"] = False
        report["notes"].append(
            "grove-openapi.yaml not found; nothing to check. Pass --spec to "
            "point at the contract."
        )
        print("FAILED: specification not found (pass --spec)", file=sys.stderr)
    else:
        spec = load_spec(spec_path)
        structure_differences, structure_notes = check_spec_structure(spec)
        report["spec_compared"] = True
        report["spec_version"] = (spec.get("info") or {}).get("version")
        report["schemas_in_spec"] = len(
            (spec.get("components") or {}).get("schemas") or {}
        )
        report["operations_in_spec"] = sum(
            1
            for operations in (spec.get("paths") or {}).values()
            for method in operations
            if method in _HTTP_METHODS
        )
        report["structure"] = {
            "ok": not structure_differences,
            "differences": structure_differences.items,
        }
        report["notes"].extend(structure_notes)
        for difference in structure_differences.items:
            print(f"STRUCTURE {difference}", file=sys.stderr)
        structure_label = "PASS" if not structure_differences else "FAIL"
        print(
            f"spec structure ({report['spec_version']}): {structure_label} — "
            f"{report['schemas_in_spec']} schemas, "
            f"{report['operations_in_spec']} operations",
            file=sys.stderr,
        )

        if args.structure_only:
            report["ok"] = not structure_differences
            report["notes"].append(
                "--structure-only: schema.py parity was not compared"
            )
        else:
            parity = compare(spec)
            operations = check_operations(spec)
            pending = pending_implementation(spec)
            differences = parity.items + operations.items
            report["differences"] = differences
            report["pending_implementation"] = pending
            report["ok"] = (not structure_differences) and (not differences)
            for difference in differences:
                print(f"DIFF {difference}", file=sys.stderr)
            pending_total = len(pending["operations_not_served"]) + len(
                pending["schemas_not_in_schema_py"]
            )
            if differences:
                print(
                    f"schema parity: PENDING/FAIL — {len(differences)} differences "
                    f"({pending_total} schemas/operations not implemented yet: "
                    f"{len(pending['schemas_not_in_schema_py'])} schemas, "
                    f"{len(pending['operations_not_served'])} operations); "
                    "this is NOT a pass until the implementation catches up",
                    file=sys.stderr,
                )
            else:
                print(
                    f"schema parity: PASS — {report['schemas_in_spec']} spec schemas "
                    f"and {report['operations_in_spec']} operations match "
                    f"{report['schemas_in_code']} code schemas",
                    file=sys.stderr,
                )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
