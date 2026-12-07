"""Compare the API's field tables with ``grove-openapi.yaml``.

The API validates its responses against ``ktem/api/schema.py``, which is a
transcription of the specification's ``components.schemas``. A transcription can
drift, so this script diffs the two and exits non-zero on any difference a client
could observe:

    - a schema in the spec missing from the code, or vice versa;
    - a required field in one and not the other;
    - a property in one and not the other;
    - a different type, nullability, enum or numeric bound;
    - ``additionalProperties`` disagreeing.

The specification is not part of this repository (it lives with the design docs),
so the path is a parameter. Without it the script still runs its internal checks
and reports that the comparison was skipped, rather than claiming a pass.

Usage:
    .venv/bin/python scripts/check_grove_api_schema.py \\
        --spec /root/workspace/业务说明/品牌-HayekAI/基础研发/Grove/接口规范/grove-openapi.yaml
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

#: Spec ``type: [X, "null"]`` spells nullable; the code stores it as a flag.
_TYPE_ALIASES = {
    "int": "integer",
    "bool": "boolean",
    "str": "string",
    "float": "number",
}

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
            f"{expected['schema']!r} in the spec"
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
                f"{expected_items['schema']!r} in the spec"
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
    served = {
        ("get", "/health"),
        ("get", "/kbs"),
        ("get", "/kbs/{kb_id}"),
        ("post", "/kbs/{kb_id}/search"),
        ("post", "/kbs/{kb_id}/chat"),
        ("get", "/kbs/{kb_id}/ontology/versions"),
        ("get", "/kbs/{kb_id}/ontology/versions/{version_id}"),
    }
    declared: set[tuple[str, str]] = set()
    for path, operations in (spec.get("paths") or {}).items():
        for method in operations:
            if method.lower() in {"get", "post", "put", "patch", "delete"}:
                declared.add((method.lower(), path))
    for missing in sorted(served - declared):
        differences.add(f"{missing[0].upper()} {missing[1]}: served, not in the spec")
    for extra in sorted(declared - served):
        differences.add(f"{extra[0].upper()} {extra[1]}: in the spec, not served")
    return differences


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--spec",
        type=Path,
        default=None,
        help="path to grove-openapi.yaml (the authority this service implements)",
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
        "differences": [],
        "notes": [],
    }

    spec_path: Optional[Path] = args.spec
    if spec_path is None:
        candidate = Path(
            "/root/workspace/业务说明/品牌-HayekAI/基础研发/Grove/接口规范/"
            "grove-openapi.yaml"
        )
        spec_path = candidate if candidate.is_file() else None

    if spec_path is None or not spec_path.is_file():
        report["notes"].append(
            "grove-openapi.yaml not found; only the internal consistency of "
            "schema.py was checked. Pass --spec to compare against the contract."
        )
        print("SKIPPED: specification not found (pass --spec)", file=sys.stderr)
    else:
        spec = load_spec(spec_path)
        structural = compare(spec)
        operations = check_operations(spec)
        report["spec_compared"] = True
        report["schemas_in_spec"] = len(
            (spec.get("components") or {}).get("schemas") or {}
        )
        report["operations_in_spec"] = len(spec.get("paths") or {})
        differences = structural.items + operations.items
        report["differences"] = differences
        report["ok"] = not differences
        for difference in differences:
            print(f"DIFF {difference}", file=sys.stderr)
        print(
            f"compared {report['schemas_in_spec']} spec schemas and "
            f"{report['operations_in_spec']} paths against "
            f"{report['schemas_in_code']} code schemas: "
            f"{'PASS' if report['ok'] else 'FAIL'}",
            file=sys.stderr,
        )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
