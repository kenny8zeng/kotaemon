"""Static guards for the deployment-level vector backend (docs/VECTOR_BACKEND.md).

These are the regression net for the incident described in §6:

- production code must not import a backend client (``qdrant_client``); vector
  I/O goes through semantica's ``VectorStore`` only (§3);
- no call site may pin the vector backend with a literal (``backend="faiss"`` /
  ``backend="qdrant"``); the backend is deployment configuration (§1).

Both guards parse the AST of every production module, so a docstring that
mentions a backend is not mistaken for code, and a violation reports the exact
file and line. The scanner is exercised on synthetic files too, so a bug in the
guard cannot make it pass vacuously.
"""

from __future__ import annotations

import ast
from pathlib import Path

import ktem
from ktem.api.config import VECTOR_BACKENDS

#: Root of the production package (``libs/ktem/ktem``). ``ktem_tests`` lives
#: beside it, but is excluded explicitly in case a test file is ever moved in.
PRODUCTION_ROOT = Path(ktem.__file__).resolve().parent

#: Import prefixes of backend client libraries the production code must never
#: import directly; the only vector adapter is semantica's ``VectorStore``.
FORBIDDEN_IMPORT_PREFIXES = ("qdrant_client", "qdrant")

#: The one call allowed to take a vector backend name as a literal: the
#: descriptor's measured-facts record (``VectorLegFacts(backend="qdrant", ...)``).
#: It records which backend was probed, it does not construct a store. Keyed by
#: (path relative to the ``ktem`` package, call name) so a copy pasted anywhere
#: else still fails the guard.
ALLOWED_LITERAL_BACKEND_CALLS = {
    ("api/index_store.py", "VectorLegFacts"),
}

#: Calls that construct a vector store. A literal backend argument to one of
#: these is a hardcoded backend even if the call name were allowlisted above.
VECTOR_STORE_CONSTRUCTORS = {"VectorStore"}


def _production_files(root: Path) -> list[Path]:
    files = sorted(
        path for path in root.rglob("*.py") if "ktem_tests" not in path.parts
    )
    assert files, f"no production modules found under {root}"
    return files


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _string_constant(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _forbidden_module(name: str) -> bool:
    return any(
        name == prefix or name.startswith(f"{prefix}.")
        for prefix in FORBIDDEN_IMPORT_PREFIXES
    )


def _scan_backend_imports(root: Path) -> list[str]:
    violations: list[str] = []
    for path in _production_files(root):
        relative = path.relative_to(root)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _forbidden_module(alias.name):
                        violations.append(
                            f"{relative}:{node.lineno}: import {alias.name}"
                        )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if _forbidden_module(module):
                    violations.append(
                        f"{relative}:{node.lineno}: from {module} import ..."
                    )
            elif isinstance(node, ast.Call) and _call_name(node) in {
                "import_module",
                "__import__",
            }:
                argument = _string_constant(node.args[0] if node.args else None)
                if argument is not None and _forbidden_module(argument):
                    violations.append(
                        f"{relative}:{node.lineno}: "
                        f"{_call_name(node)}({argument!r})"
                    )
    return violations


def _scan_literal_backends(root: Path) -> tuple[list[str], list[str]]:
    """Return ``(violations, allowed_hits)`` for literal vector backends."""
    violations: list[str] = []
    allowed_hits: list[str] = []
    for path in _production_files(root):
        relative = str(path.relative_to(root))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            backend_keyword = next(
                (
                    keyword.value
                    for keyword in node.keywords
                    if keyword.arg == "backend"
                ),
                None,
            )
            literal = _string_constant(backend_keyword)
            if literal in VECTOR_BACKENDS:
                location = f"{relative}:{node.lineno}: {name}(backend={literal!r})"
                if (relative, name) in ALLOWED_LITERAL_BACKEND_CALLS:
                    allowed_hits.append(location)
                else:
                    violations.append(location)
            if name in VECTOR_STORE_CONSTRUCTORS:
                for argument in node.args:
                    positional = _string_constant(argument)
                    if positional in VECTOR_BACKENDS:
                        violations.append(
                            f"{relative}:{node.lineno}: "
                            f"{name}({positional!r}) positional backend"
                        )
    return violations, allowed_hits


def test_production_modules_do_not_import_a_vector_backend_client():
    violations = _scan_backend_imports(PRODUCTION_ROOT)

    assert not violations, (
        "production code must reach vectors through semantica's VectorStore, "
        "not import a backend client:\n" + "\n".join(violations)
    )


def test_production_modules_do_not_pin_a_vector_backend_literal():
    violations, allowed_hits = _scan_literal_backends(PRODUCTION_ROOT)

    assert not violations, (
        "the vector backend is deployment configuration (GROVE_VECTOR_BACKEND), "
        "so no call site may pin a backend literal:\n" + "\n".join(violations)
    )
    assert all(
        location.startswith("api/index_store.py:") for location in allowed_hits
    ), f"literal backends are only allowed in measured-facts records: {allowed_hits}"


def test_guard_catches_a_direct_or_dynamic_backend_client_import(tmp_path):
    (tmp_path / "bad.py").write_text(
        "import qdrant_client\n"
        "from qdrant_client.models import PointStruct\n"
        "import importlib\n"
        "importlib.import_module('qdrant_client')\n",
        encoding="utf-8",
    )

    violations = _scan_backend_imports(tmp_path)

    assert any("bad.py:1: import qdrant_client" in item for item in violations)
    assert any("bad.py:2: from qdrant_client.models" in item for item in violations)
    assert any(
        "bad.py:4: import_module('qdrant_client')" in item for item in violations
    )


def test_guard_catches_a_pinned_vector_backend_constructor(tmp_path):
    (tmp_path / "bad.py").write_text(
        "store = VectorStore(backend='faiss', config={})\n"
        "other = VectorStore('qdrant')\n",
        encoding="utf-8",
    )

    violations, _allowed = _scan_literal_backends(tmp_path)

    assert any("bad.py:1: VectorStore(backend='faiss')" in item for item in violations)
    assert any(
        "bad.py:2: VectorStore('qdrant') positional backend" in item
        for item in violations
    )


def test_guard_allows_dynamic_backends_and_the_measured_facts_record(tmp_path):
    facts = tmp_path / "api" / "index_store.py"
    facts.parent.mkdir()
    facts.write_text(
        "store = VectorStore(backend=backend, config=config)\n"
        "graph = GraphStore(backend='falkordb')\n"
        "facts = VectorLegFacts(backend='qdrant', point_count=1)\n",
        encoding="utf-8",
    )

    violations, allowed_hits = _scan_literal_backends(tmp_path)

    assert violations == []
    assert allowed_hits == ["api/index_store.py:3: VectorLegFacts(backend='qdrant')"]
