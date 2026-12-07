"""Grove's own ontology serialiser (Turtle / RDF/XML / JSON-LD).

Why not Semantica's ``to_owl()``: it resolves a class IRI from the *label* first
and falls back to a Pascal-case transformation of an ASCII-only regex, so a
Chinese-labelled ontology collapses every class onto one IRI (``:Entity``), and
it drops properties whose objects carry no explicit ``type``. Verified against
3 classes / 2 properties: 1 class IRI out, no ``rdfs:domain``/``rdfs:range``,
``base_uri`` ignored (see 知识库即服务-契约设计与验证.md §4.3). A caller that
consumes the ontology as triples therefore needs this module, not that one.

What this module guarantees, by construction:

    - the IRI of a class comes from ``classes[].name``; ``label`` is only ever
      an ``rdfs:label`` literal, never part of an IRI;
    - a property IRI comes from ``properties[].name`` and every property writes
      its ``rdfs:domain`` and ``rdfs:range`` triples explicitly;
    - the document's ``base_uri`` is the ontology's ``uri`` (its own ``:``
      prefix), so IRIs are stable across serialisations of the same document;
    - distinct ``name`` values always produce distinct IRIs: a name with no
      usable ASCII spelling (e.g. pure Chinese) is hashed instead of being
      collapsed onto a shared placeholder.

``turtle`` is written by hand so the API can serve it without rdflib being
importable. ``rdfxml`` and ``json-ld`` are produced by rdflib, which lives in
the Semantica sidecar venv, and are therefore only advertised when rdflib
actually imports (see :func:`available_formats`).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Optional

from .config import DEFAULT_ONTOLOGY_BASE_URI

__all__ = [
    "OntologyDocument",
    "OntologyProperty",
    "OntologySerializationError",
    "normalize_ontology",
    "ontology_digest",
    "write_turtle",
    "write_rdfxml",
    "write_jsonld",
    "serialize",
    "available_formats",
    "verify_round_trip",
    "CLASS_IRI_PREFIX",
]

#: Every class/property IRI is minted below the document's base URI, in the
#: document's own namespace, so the Turtle ``:`` prefix is this base.
CLASS_IRI_PREFIX = ""

OWL_CLASS = "http://www.w3.org/2002/07/owl#Class"
OWL_ONTOLOGY = "http://www.w3.org/2002/07/owl#Ontology"
OWL_OBJECT_PROPERTY = "http://www.w3.org/2002/07/owl#ObjectProperty"
OWL_DATATYPE_PROPERTY = "http://www.w3.org/2002/07/owl#DatatypeProperty"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
RDFS_COMMENT = "http://www.w3.org/2000/01/rdf-schema#comment"
RDFS_DOMAIN = "http://www.w3.org/2000/01/rdf-schema#domain"
RDFS_RANGE = "http://www.w3.org/2000/01/rdf-schema#range"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"

XSD_PREFIX = "http://www.w3.org/2001/XMLSchema#"

#: ``xsd:`` local names the OBIE prompt produces as a property range.
XSD_LOCAL_NAMES = {
    "string",
    "integer",
    "int",
    "decimal",
    "float",
    "double",
    "boolean",
    "date",
    "dateTime",
    "time",
    "anyURI",
}

_TURTLE_PREFIXES = (
    ("owl", "http://www.w3.org/2002/07/owl#"),
    ("rdf", "http://www.w3.org/1999/02/22-rdf-syntax-ns#"),
    ("rdfs", "http://www.w3.org/2000/01/rdf-schema#"),
    ("xsd", XSD_PREFIX),
)

_ASCII_LOCAL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


class OntologySerializationError(RuntimeError):
    """The requested serialisation is not available for this document."""


@dataclass(frozen=True)
class OntologyProperty:
    """One property definition with its resolved domain/range IRIs."""

    name: str
    local_name: str
    label: str
    comment: str
    domains: tuple[str, ...] = ()
    ranges: tuple[str, ...] = ()
    is_object_property: bool = False


@dataclass(frozen=True)
class OntologyDocument:
    """A normalised ontology: IRIs already resolved, nothing left to guess."""

    name: str
    base_uri: str
    version: Optional[str] = None
    classes: tuple[tuple[str, str, str, str], ...] = ()
    properties: tuple[OntologyProperty, ...] = ()
    competency_questions: tuple[str, ...] = ()

    @property
    def class_count(self) -> int:
        return len(self.classes)

    @property
    def property_count(self) -> int:
        return len(self.properties)

    def class_iris(self) -> list[str]:
        return [f"{self.base_uri}{entry[1]}" for entry in self.classes]

    def property_iris(self) -> list[str]:
        return [f"{self.base_uri}{prop.local_name}" for prop in self.properties]


def _text(value: Any) -> str:
    """A stripped string; ``None`` and non-strings become ``""``."""
    if value is None:
        return ""
    return str(value).strip()


def _local_name(name: str, kind: str) -> str:
    """The IRI local name for a class/property ``name``.

    An ASCII identifier is used verbatim (that is what the OBIE prompt asks
    for). Anything else -- notably a Chinese name -- is replaced by a
    deterministic hash of the original name: collapsing such names onto one
    shared placeholder is exactly the Semantica defect this module exists to
    avoid, so uniqueness is preserved instead.
    """
    candidate = _text(name)
    if _ASCII_LOCAL_NAME.match(candidate):
        return candidate
    digest = hashlib.sha1(candidate.encode("utf-8")).hexdigest()[:10]
    return f"{kind}_{digest}"


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _collect_names(items: Any, key: str) -> list[str]:
    """Names from a list that may hold strings or ``{key: ...}`` objects."""
    names: list[str] = []
    for item in items or []:
        if isinstance(item, dict):
            names.append(_text(item.get(key)))
        else:
            names.append(_text(item))
    return [name for name in names if name]


def normalize_ontology(raw: dict[str, Any]) -> OntologyDocument:
    """Turn a stored ontology document into :class:`OntologyDocument`.

    ``raw`` is the document the extraction pipeline consumes (the ``json``
    format of the contract), so every field is optional except ``name`` and the
    two definition lists; missing pieces normalise to empty, never to a guess.
    """
    if not isinstance(raw, dict):
        raise OntologySerializationError("ontology document must be a JSON object")

    name = _text(raw.get("name")) or "GroveOntology"
    base_uri = _text(raw.get("base_uri")) or DEFAULT_ONTOLOGY_BASE_URI
    if not base_uri.endswith(("/", "#")):
        base_uri += "/"

    # Class local names first: property domain/range refer to them, and a name
    # that needed hashing must be hashed identically in both places.
    class_local: dict[str, str] = {}
    classes: list[tuple[str, str, str, str]] = []
    used: dict[str, str] = {}
    for entry in raw.get("classes") or []:
        if isinstance(entry, dict):
            class_name = _text(entry.get("name"))
            label = _text(entry.get("label"))
            comment = _text(entry.get("comment"))
        else:
            class_name, label, comment = _text(entry), "", ""
        if not class_name:
            continue
        local = _local_name(class_name, "Class")
        # Two distinct names hashing to the same local name is not reachable in
        # practice; guard anyway so a class can never silently overwrite another.
        if local in used and used[local] != class_name:
            local = f"{local}_{len(used)}"
        used[local] = class_name
        class_local[class_name] = local
        classes.append((class_name, local, label, comment))

    properties: list[OntologyProperty] = []
    seen_local: dict[str, str] = {}
    for entry in raw.get("properties") or []:
        if not isinstance(entry, dict):
            continue
        prop_name = _text(entry.get("name"))
        if not prop_name:
            continue
        local = _local_name(prop_name, "Property")
        if local in seen_local and seen_local[local] != prop_name:
            local = f"{local}_{len(seen_local)}"
        seen_local[local] = prop_name

        domains = tuple(
            local_name
            for local_name in (
                class_local.get(item) or _local_name(item, "Class")
                for item in _collect_names(entry.get("domain"), "name")
            )
        )
        range_names = _collect_names(entry.get("range"), "name")
        is_object = any(name in class_local for name in range_names)
        ranges: list[str] = []
        for range_name in range_names:
            if range_name in class_local:
                ranges.append(class_local[range_name])
            elif range_name.startswith("xsd:") and range_name[4:] in XSD_LOCAL_NAMES:
                ranges.append(range_name)
            elif range_name in XSD_LOCAL_NAMES:
                ranges.append(f"xsd:{range_name}")
            elif range_name:
                # A range naming a class this document does not define stays an
                # IRI below the base URI: inventing an xsd type would be worse.
                ranges.append(_local_name(range_name, "Class"))
        properties.append(
            OntologyProperty(
                name=prop_name,
                local_name=local,
                label=_text(entry.get("label")),
                comment=_text(entry.get("comment")),
                domains=tuple(_dedupe(list(domains))),
                ranges=tuple(_dedupe(ranges)),
                is_object_property=is_object,
            )
        )

    questions = tuple(
        _text(question)
        for question in raw.get("competency_questions") or []
        if _text(question)
    )

    return OntologyDocument(
        name=name,
        base_uri=base_uri,
        version=_text(raw.get("version")) or None,
        classes=tuple(classes),
        properties=tuple(properties),
        competency_questions=questions,
    )


def ontology_digest(raw: dict[str, Any]) -> str:
    """Content-addressed version id: the same definition always gets the same id.

    That is the property the contract leans on when it tells a caller to pin an
    ontology version for reproducible graph analysis.
    """
    import json

    canonical = json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
    return "ov_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]


# --- Turtle ---------------------------------------------------------------


def _turtle_literal(value: str) -> str:
    """A quoted Turtle literal with the reserved characters escaped."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _turtle_prefixed(local: str) -> str:
    """``xsd:string`` stays prefixed; everything else is in the ``:`` namespace."""
    return local if ":" in local else f":{local}"


def write_turtle(document: OntologyDocument) -> str:
    """Serialise ``document`` to Turtle, in the document's own namespace."""
    lines: list[str] = []
    for prefix, iri in _TURTLE_PREFIXES:
        lines.append(f"@prefix {prefix}: <{iri}> .")
    lines.append(f"@prefix : <{document.base_uri}> .")
    lines.append("")

    ontology_iri = f"<{document.base_uri}>"
    lines.append(f"{ontology_iri} a owl:Ontology ;")
    ontology_triples = [f"    rdfs:label {_turtle_literal(document.name)}"]
    if document.version:
        ontology_triples.append(
            f"    owl:versionInfo {_turtle_literal(document.version)}"
        )
    lines.append(" ;\n".join(ontology_triples) + " .")
    lines.append("")

    for _name, local, label, comment in document.classes:
        parts = [f":{local} a owl:Class"]
        if label:
            parts.append(f"    rdfs:label {_turtle_literal(label)}")
        if comment:
            parts.append(f"    rdfs:comment {_turtle_literal(comment)}")
        lines.append(" ;\n".join(parts) + " .")

    for prop in document.properties:
        kind = OWL_OBJECT_PROPERTY if prop.is_object_property else OWL_DATATYPE_PROPERTY
        parts = [f":{prop.local_name} a owl:{kind.rsplit('#', 1)[1]}"]
        if prop.label:
            parts.append(f"    rdfs:label {_turtle_literal(prop.label)}")
        if prop.comment:
            parts.append(f"    rdfs:comment {_turtle_literal(prop.comment)}")
        for domain in prop.domains:
            parts.append(f"    rdfs:domain :{domain}")
        for range_iri in prop.ranges:
            parts.append(f"    rdfs:range {_turtle_prefixed(range_iri)}")
        lines.append(" ;\n".join(parts) + " .")

    return "\n".join(lines) + "\n"


# --- rdflib-backed serialisations -----------------------------------------


def _import_from_sidecar(module_name: str):
    """Import ``module_name``, adding the Semantica sidecar venv to ``sys.path``.

    ``rdflib`` is a dependency of semantica, not of the app venv, so a plain
    ``import`` here would fail or pick up whatever happens to be installed. The
    lookup goes through ``importlib`` because the module genuinely may not be
    available: the caller decides what an absent optional dependency means.
    """
    import importlib

    try:
        return importlib.import_module(module_name)
    except ImportError:
        pass
    try:
        from ktem.index.file.semantica.syspath import ensure_semantica_importable
    except Exception:  # noqa: BLE001 - the sidecar hook is optional here
        return None
    if not ensure_semantica_importable():
        return None
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None


def _rdflib_module():
    """rdflib from wherever it is importable, or ``None``."""
    return _import_from_sidecar("rdflib")


def available_formats() -> list[str]:
    """Serialisations this deployment can serve for a stored ontology.

    ``json`` is Grove's stored form and ``turtle`` is written here, so both are
    always available. ``rdfxml`` and ``json-ld`` need rdflib; when it is absent
    they are not advertised, and asking for one answers ``406`` instead of
    returning a broken document.
    """
    formats = ["json", "turtle"]
    if _rdflib_module() is not None:
        formats.extend(["rdfxml", "json-ld"])
    return formats


def _graph(document: OntologyDocument):
    rdflib = _rdflib_module()
    if rdflib is None:
        raise OntologySerializationError(
            "rdflib is not importable, so this serialisation is unavailable; "
            "request format=turtle or format=json"
        )
    graph = rdflib.Graph()
    graph.parse(data=write_turtle(document), format="turtle")
    return graph


def write_rdfxml(document: OntologyDocument) -> str:
    """RDF/XML serialisation (same triples as the Turtle form)."""
    return _graph(document).serialize(format="xml")


def write_jsonld(document: OntologyDocument) -> str:
    """JSON-LD serialisation (same triples as the Turtle form)."""
    return _graph(document).serialize(format="json-ld", indent=2)


def serialize(document: OntologyDocument, format_name: str) -> tuple[str, str]:
    """Serialise to ``format_name``; returns ``(media_type, body)``."""
    if format_name == "turtle":
        return "text/turtle; charset=utf-8", write_turtle(document)
    if format_name == "rdfxml":
        return "application/rdf+xml", write_rdfxml(document)
    if format_name == "json-ld":
        return "application/ld+json", write_jsonld(document)
    raise OntologySerializationError(f"unsupported ontology format {format_name!r}")


# --- self-verification ----------------------------------------------------


def verify_round_trip(raw: dict[str, Any]) -> list[str]:
    """Parse the Turtle form back with rdflib and compare what survived.

    Returns the problems found (empty means the round trip is lossless for the
    two counts the contract publishes). Without rdflib the check cannot run and
    returns a single explanatory problem rather than pretending to pass.
    """
    rdflib = _rdflib_module()
    if rdflib is None:
        return ["rdflib is not importable, round-trip verification skipped"]
    document = normalize_ontology(raw)
    try:
        graph = rdflib.Graph()
        graph.parse(data=write_turtle(document), format="turtle")
    except Exception as exc:  # noqa: BLE001 - a parse failure is the result
        return [f"turtle did not parse: {type(exc).__name__}: {exc}"]

    problems: list[str] = []
    class_iris = {
        str(subject)
        for subject in graph.subjects(rdflib.URIRef(RDF_TYPE), rdflib.URIRef(OWL_CLASS))
    }
    expected_classes = set(document.class_iris())
    if class_iris != expected_classes:
        problems.append(
            f"class IRIs differ: parsed {len(class_iris)} of "
            f"{len(expected_classes)} expected "
            f"(missing {sorted(expected_classes - class_iris)}, "
            f"extra {sorted(class_iris - expected_classes)})"
        )
    if len(class_iris) != document.class_count:
        problems.append(
            f"class IRIs collapsed: {len(class_iris)} distinct IRI(s) for "
            f"{document.class_count} class(es)"
        )

    property_kinds = (
        rdflib.URIRef(OWL_OBJECT_PROPERTY),
        rdflib.URIRef(OWL_DATATYPE_PROPERTY),
    )
    property_iris = {
        str(subject)
        for kind in property_kinds
        for subject in graph.subjects(rdflib.URIRef(RDF_TYPE), kind)
    }
    expected_properties = set(document.property_iris())
    if property_iris != expected_properties:
        problems.append(
            f"property IRIs differ: parsed {len(property_iris)} of "
            f"{len(expected_properties)} expected"
        )

    for prop in document.properties:
        iris = rdflib.URIRef(f"{document.base_uri}{prop.local_name}")
        domains = list(graph.objects(iris, rdflib.URIRef(RDFS_DOMAIN)))
        ranges = list(graph.objects(iris, rdflib.URIRef(RDFS_RANGE)))
        if prop.domains and not domains:
            problems.append(f"property {prop.name!r} lost its rdfs:domain")
        if prop.ranges and not ranges:
            problems.append(f"property {prop.name!r} lost its rdfs:range")

    return problems
