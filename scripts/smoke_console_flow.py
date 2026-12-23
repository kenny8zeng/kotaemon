"""End-to-end smoke test for the Grove console -> API flow.

Walks the same path a person takes in the Gradio console, but over HTTP, then
checks the result through the Grove API:

    create an index via POST /call/create_index
    restart the console app so the new index is loaded (--restart-cmd, or manual)
    upload the sample document via POST /upload
    index it via POST /queue/join + GET /queue/data (the handler has State
    inputs, so the named /call endpoint cannot run it)
    verify GET /kbs/{id} reports vectors.point_count > 0 and POST /kbs/{id}/chat
    returns an answer with citations
    delete the index via POST /call/delete_index and confirm every knowledge
    base from before the run remains while the smoke index is gone

Instance addresses and the API token are read from arguments or environment
variables (GROVE_CONSOLE_URL, GROVE_API_URL, GROVE_API_KEY); nothing is baked
into this file. Example:

    GROVE_API_KEY=... .venv/bin/python scripts/smoke_console_flow.py \\
        --console-url https://grove-console.example \\
        --api-url https://grove-api.example

Without --restart-cmd the script creates the index, prints its id and stops so
a human can restart the deployment; rerun with --kb-name/--kb-id to continue.
Pass --keep to leave the smoke index behind for inspection.

Exit codes: 0 = every check passed, 2 = stopped for a manual restart, 1 = error.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import secrets
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator, Optional, Tuple

import requests
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DOC = "scripts/sample_docs/01-return-refund-policy.md"
DEFAULT_QUERY = "退货的运费由谁承担？"
INDEX_TYPE = "ktem.index.file.semantica.SemanticaFileIndex"
SUPPORTED_TYPES = (".md", ".txt")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_MANUAL_RESTART = 2

#: How long to wait for the descriptor's point count after indexing finished.
POINT_COUNT_WAIT_SECONDS = 120
#: Short wait for GET /kbs to show a freshly created index before a restart.
CREATE_VISIBLE_WAIT_SECONDS = 10


class SmokeError(RuntimeError):
    """A check failed; ``main`` prints it and exits with EXIT_ERROR."""


def log(message: str) -> None:
    print(f"[smoke] {message}", flush=True)


# ---------------------------------------------------------------------------
# Gradio console helpers (plain HTTP; no gradio client dependency)
# ---------------------------------------------------------------------------


class _LineResponse:
    """Duck-typed response used by tests; real calls use requests.Response."""

    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    def iter_lines(self, decode_unicode: bool = True) -> Iterator[str]:
        yield from self._lines


def iter_sse_events(response: Any) -> Iterator[Tuple[str, str]]:
    """Yield ``(event, data)`` pairs from a Server-Sent-Events response.

    Gradio's ``/call/<name>/<event_id>`` stream sends named events
    (``event: complete``), while ``/queue/data`` sends unnamed ``data:`` JSON
    messages; both are yielded with event ``"message"`` in the latter case.
    """
    event: Optional[str] = None
    data_lines: list[str] = []
    for raw in response.iter_lines(decode_unicode=True):
        if raw is None:
            continue
        line = str(raw).rstrip("\r")
        if line == "":
            if data_lines or event is not None:
                yield event or "message", "\n".join(data_lines)
            event = None
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].lstrip())
    if data_lines or event is not None:
        yield event or "message", "\n".join(data_lines)


def _loads_or_raw(payload: str) -> Any:
    try:
        return json.loads(payload)
    except ValueError:
        return payload


def get_console_config(console_url: str, timeout: float = 30) -> dict:
    try:
        response = requests.get(f"{console_url}/config", timeout=timeout)
    except requests.RequestException as exc:
        raise SmokeError(f"GET /config failed: {exc}") from exc
    if not response.ok:
        raise SmokeError(
            f"GET /config -> HTTP {response.status_code}: {response.text[:200]}"
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise SmokeError(f"GET /config did not return JSON: {exc}") from exc
    if not isinstance(body, dict) or "dependencies" not in body:
        raise SmokeError("GET /config did not return a Gradio config document")
    return body


def call_named(console_url: str, api_name: str, data: list[Any], timeout: float) -> Any:
    """Call a named Gradio endpoint through ``/call/<api_name>`` + SSE."""
    try:
        response = requests.post(
            f"{console_url}/call/{api_name}",
            json={"data": data},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise SmokeError(f"POST /call/{api_name} failed: {exc}") from exc
    if not response.ok:
        raise SmokeError(
            f"POST /call/{api_name} -> HTTP {response.status_code}: "
            f"{response.text[:300]}"
        )
    try:
        event_id = response.json().get("event_id")
    except ValueError as exc:
        raise SmokeError(
            f"POST /call/{api_name} did not return an event_id: {response.text[:200]}"
        ) from exc
    if not event_id:
        raise SmokeError(f"POST /call/{api_name} returned no event_id")

    try:
        with requests.get(
            f"{console_url}/call/{api_name}/{event_id}",
            stream=True,
            timeout=(10, timeout),
        ) as stream:
            if not stream.ok:
                raise SmokeError(
                    f"GET /call/{api_name}/{event_id} -> HTTP {stream.status_code}"
                )
            for event, payload in iter_sse_events(stream):
                if event == "heartbeat":
                    continue
                if event == "complete":
                    return _loads_or_raw(payload)
                if event == "error":
                    detail = payload.strip() or "(no error detail)"
                    raise SmokeError(f"POST /call/{api_name} failed: {detail}")
    except requests.RequestException as exc:
        raise SmokeError(f"GET /call/{api_name}/{event_id} failed: {exc}") from exc
    raise SmokeError(f"POST /call/{api_name}: SSE stream ended without completion")


def parse_index_table(payload: Any) -> list[Tuple[int, str]]:
    """Extract ``(id, name)`` rows from the ``list_indices`` response.

    The handler returns a pandas DataFrame, which Gradio serialises as
    ``[{"headers": [...], "data": [[id, name, type], ...]}]``.
    """
    if not isinstance(payload, list) or not payload:
        return []
    first = payload[0]
    if not isinstance(first, dict) or "data" not in first:
        return []
    headers = first.get("headers") or []
    rows = first.get("data") or []
    if not isinstance(rows, list):
        return []
    try:
        id_col = headers.index("id")
        name_col = headers.index("name")
    except ValueError:
        id_col, name_col = 0, 1
    result: list[Tuple[int, str]] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) <= max(id_col, name_col):
            continue
        try:
            index_id = int(row[id_col])
        except (TypeError, ValueError):
            continue
        result.append((index_id, str(row[name_col])))
    return result


def list_console_indices(console_url: str, timeout: float) -> list[Tuple[int, str]]:
    payload = call_named(console_url, "list_indices", [], timeout)
    return parse_index_table(payload)


def _config_children(layout: Any) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}

    def visit(node: Any) -> None:
        if not isinstance(node, dict) or "id" not in node:
            return
        node_id = int(node["id"])
        kids = [
            int(child["id"])
            for child in node.get("children", [])
            if isinstance(child, dict) and "id" in child
        ]
        children[node_id] = kids
        for child in node.get("children", []):
            visit(child)

    visit(layout)
    return children


def _subtree_ids(children: dict[int, list[int]], root: int) -> set[int]:
    seen: set[int] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        stack.extend(children.get(node, []))
    return seen


def _is_tab(component: dict) -> bool:
    props = component.get("props") or {}
    return props.get("name") in ("tab", "tabitem") or component.get("type") in (
        "tab",
        "tabitem",
    )


def find_index_fn(config: dict, kb_name: str) -> Tuple[int, str]:
    """Return ``(fn_index, api_name)`` for ``kb_name``'s ``index_fn`` handler.

    Gradio names duplicate handlers ``index_fn``, ``index_fn_1``, ... so the
    suffix alone cannot name a newly created index. Each index tab is labelled
    with the index name; its subtree contains that index's file component,
    which is the first input of the matching ``index_fn`` dependency.
    """
    components = {
        int(component["id"]): component
        for component in config.get("components", [])
        if isinstance(component, dict) and "id" in component
    }
    children = _config_children(config.get("layout"))
    dependencies = config.get("dependencies") or []
    index_fns = [
        (position, dependency)
        for position, dependency in enumerate(dependencies)
        if str(dependency.get("api_name") or "").startswith("index_fn")
    ]
    tab_ids = [
        component_id
        for component_id, component in components.items()
        if _is_tab(component)
        and str((component.get("props") or {}).get("label") or "") == kb_name
    ]
    for tab_id in tab_ids:
        subtree = _subtree_ids(children, tab_id)
        for position, dependency in index_fns:
            inputs = dependency.get("inputs") or []
            if inputs and int(inputs[0]) in subtree:
                fn_index = dependency.get("id")
                return (int(fn_index) if isinstance(fn_index, int) else position), str(
                    dependency.get("api_name")
                )
    available_tabs = sorted(
        str((component.get("props") or {}).get("label") or "")
        for component in components.values()
        if _is_tab(component)
    )
    raise SmokeError(
        f"console config has no index_fn handler for tab {kb_name!r}; "
        f"index tabs loaded: {available_tabs}"
    )


def wait_for_index_fn(
    console_url: str, kb_name: str, timeout: float
) -> Tuple[int, str]:
    deadline = time.monotonic() + timeout
    last_error: Optional[Exception] = None
    while True:
        try:
            config = get_console_config(console_url)
            return find_index_fn(config, kb_name)
        except (requests.RequestException, SmokeError) as exc:
            last_error = exc
        if time.monotonic() >= deadline:
            raise SmokeError(
                f"console did not load index {kb_name!r} within {timeout:.0f}s; "
                f"last error: {last_error}"
            )
        time.sleep(3)


def upload_document(console_url: str, doc_path: Path, timeout: float) -> list[str]:
    mime = mimetypes.guess_type(doc_path.name)[0] or "application/octet-stream"
    try:
        with doc_path.open("rb") as handle:
            response = requests.post(
                f"{console_url}/upload",
                files={"files": (doc_path.name, handle, mime)},
                timeout=timeout,
            )
    except requests.RequestException as exc:
        raise SmokeError(f"POST /upload failed: {exc}") from exc
    if not response.ok:
        raise SmokeError(
            f"POST /upload -> HTTP {response.status_code}: {response.text[:300]}"
        )
    try:
        paths = response.json()
    except ValueError as exc:
        raise SmokeError(f"POST /upload did not return JSON: {exc}") from exc
    if not isinstance(paths, list) or not paths:
        raise SmokeError(f"POST /upload returned no file paths: {paths!r}")
    return [str(path) for path in paths]


def index_uploaded_file(
    console_url: str,
    fn_index: int,
    uploaded_paths: list[str],
    doc_path: Path,
    timeout: float,
) -> list[Any]:
    """Run ``index_fn`` through the queue and wait for ``process_completed``."""
    size = doc_path.stat().st_size
    mime = mimetypes.guess_type(doc_path.name)[0] or "application/octet-stream"
    file_payload = [
        {
            "path": path,
            "orig_name": doc_path.name,
            "size": size,
            "mime_type": mime,
        }
        for path in uploaded_paths
    ]
    session_hash = secrets.token_hex(16)
    # The last two inputs are gr.State (settings, user_id): Gradio injects them
    # from the server-side session, so null placeholders are correct here.
    body = {
        "data": [file_payload, "", False, None, None],
        "fn_index": fn_index,
        "session_hash": session_hash,
        "trigger_id": None,
    }
    try:
        joined = requests.post(f"{console_url}/queue/join", json=body, timeout=timeout)
    except requests.RequestException as exc:
        raise SmokeError(f"POST /queue/join failed: {exc}") from exc
    if not joined.ok:
        raise SmokeError(
            f"POST /queue/join -> HTTP {joined.status_code}: {joined.text[:300]}"
        )

    deadline = time.monotonic() + timeout
    try:
        with requests.get(
            f"{console_url}/queue/data",
            params={"session_hash": session_hash},
            stream=True,
            timeout=(10, 60),
        ) as stream:
            if not stream.ok:
                raise SmokeError(
                    f"GET /queue/data -> HTTP {stream.status_code}: "
                    f"{stream.text[:300]}"
                )
            for _event, payload in iter_sse_events(stream):
                if time.monotonic() > deadline:
                    raise SmokeError(f"indexing did not complete within {timeout:.0f}s")
                message = _loads_or_raw(payload)
                if not isinstance(message, dict):
                    continue
                kind = message.get("msg")
                if kind == "process_completed":
                    if not message.get("success"):
                        output = message.get("output") or {}
                        detail = (
                            output.get("error") if isinstance(output, dict) else None
                        )
                        raise SmokeError(f"indexing failed: {detail or output!r}")
                    output = message.get("output") or {}
                    data = output.get("data") if isinstance(output, dict) else None
                    return list(data) if isinstance(data, list) else [data]
                if kind == "unexpected_error":
                    raise SmokeError(f"indexing failed: {message.get('message')}")
    except requests.RequestException as exc:
        raise SmokeError(f"GET /queue/data failed: {exc}") from exc
    raise SmokeError("GET /queue/data ended before process_completed")


def validate_index_result(result: list[Any], doc_name: str) -> str:
    text = "\n".join(str(item) for item in result if isinstance(item, str))
    if "✅" not in text or "❌" in text:
        raise SmokeError(
            f"indexing did not report success for {doc_name}: {text[:500]}"
        )
    return text


# ---------------------------------------------------------------------------
# Grove API helpers
# ---------------------------------------------------------------------------


class ApiClient:
    def __init__(self, base_url: str, api_key: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        body: Optional[dict] = None,
        params: Optional[dict] = None,
    ) -> dict:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            response = requests.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                json=body,
                params=params,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise SmokeError(f"API {method} {path} failed: {exc}") from exc
        if response.status_code == 401:
            raise SmokeError(
                f"API {method} {path} -> 401: missing or wrong GROVE_API_KEY"
            )
        if response.status_code == 404:
            raise SmokeError(
                f"API {method} {path} -> 404: the token's GROVE_KB_IDS scope "
                "may exclude this knowledge base"
            )
        if not response.ok:
            raise SmokeError(
                f"API {method} {path} -> HTTP {response.status_code}: "
                f"{response.text[:300]}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise SmokeError(f"API {method} {path} did not return JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise SmokeError(f"API {method} {path} returned non-object JSON")
        return payload

    def list_kbs(self) -> list[dict]:
        items: list[dict] = []
        cursor: Optional[str] = None
        while True:
            params: dict[str, Any] = {"limit": 200}
            if cursor:
                params["cursor"] = cursor
            body = self.request("GET", "/kbs", params=params)
            items.extend(body.get("items") or [])
            cursor = body.get("next_cursor")
            if not cursor:
                break
        return items

    def descriptor(self, kb_id: str) -> dict:
        return self.request("GET", f"/kbs/{kb_id}")

    def chat(self, kb_id: str, query: str, top_k: int = 5) -> dict:
        body = {
            "query": query,
            "top_k": top_k,
            "include_context": True,
        }
        return self.request("POST", f"/kbs/{kb_id}/chat", body=body)


def find_kb_id_by_name(api: ApiClient, kb_name: str) -> Optional[str]:
    for item in api.list_kbs():
        if item.get("name") == kb_name:
            return str(item.get("kb_id"))
    return None


def wait_for_vectors(api: ApiClient, kb_id: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        descriptor = api.descriptor(kb_id)
        vectors = descriptor.get("vectors")
        point_count = vectors.get("point_count") if isinstance(vectors, dict) else None
        if isinstance(point_count, int) and point_count > 0:
            return descriptor
        if time.monotonic() >= deadline:
            raise SmokeError(
                f"GET /kbs/{kb_id}: vectors.point_count stayed {point_count!r} "
                f"for {timeout:.0f}s (state={descriptor.get('state')!r})"
            )
        time.sleep(2)


def verify_chat(api: ApiClient, kb_id: str, query: str) -> dict:
    response = api.chat(kb_id, query)
    answer = response.get("answer")
    citations = response.get("citations")
    if not isinstance(answer, str) or not answer.strip():
        raise SmokeError(f"POST /kbs/{kb_id}/chat returned an empty answer")
    if not isinstance(citations, list) or not citations:
        raise SmokeError(f"POST /kbs/{kb_id}/chat returned no citations: {response!r}")
    return response


# ---------------------------------------------------------------------------
# Flow orchestration
# ---------------------------------------------------------------------------


def build_spec() -> str:
    """The YAML config posted to ``create_index`` for the temporary index."""
    spec = {
        "supported_file_types": ", ".join(SUPPORTED_TYPES),
        "max_file_size": 1000,
        "max_number_of_files": 0,
        "private": False,
        "chunk_size": 0,
        "chunk_overlap": 0,
        "graph_retrieval_enabled": False,
        "obie_business_scenario": "",
        "obie_ontology_prompt": "",
        "obie_ontology": "",
    }
    return yaml.safe_dump(spec, sort_keys=False, allow_unicode=True)


def resolve_doc_path(raw: str) -> Path:
    path = Path(raw)
    if path.is_absolute():
        return path
    if path.exists():
        return path.resolve()
    return (REPO_ROOT / path).resolve()


def run_restart_command(command: str) -> None:
    # shlex + argv list (no shell) keeps the user-supplied command argument-safe.
    argv = shlex.split(command)
    if not argv:
        raise SmokeError("--restart-cmd is empty")
    log(f"running restart command: {argv}")
    completed = subprocess.run(argv, check=False)
    if completed.returncode != 0:
        raise SmokeError(f"restart command exited with status {completed.returncode}")


def print_manual_restart(
    console_url: str,
    api_url: str,
    kb_name: str,
    kb_id: Optional[str],
    doc_path: Path,
    query: str,
) -> None:
    id_hint = f" --kb-id {kb_id}" if kb_id else ""
    print("")
    print(
        f"[smoke] created index {kb_name!r}"
        + (f" (kb_id={kb_id})" if kb_id else " (kb_id not visible via /kbs yet)")
    )
    print(
        "[smoke] no --restart-cmd was given, so the console app has not loaded "
        "the new index yet."
    )
    print("[smoke] restart the console app (deployment redeploy), then continue:")
    print(
        "[smoke]   python scripts/smoke_console_flow.py \\\n"
        f"         --console-url {console_url} \\\n"
        f"         --api-url {api_url} \\\n"
        f"         --kb-name {kb_name!r}{id_hint} \\\n"
        f"         --doc {doc_path} --query {query!r}"
    )
    print(
        "[smoke] to abandon the created index instead, restart and call "
        "POST /call/delete_index with its id."
    )


def compute_baseline_ids(kb_ids: list[str], smoke_kb_id: Optional[str]) -> list[str]:
    """Knowledge bases that existed before this smoke run.

    A resumed run (``--kb-id``) starts after the smoke index was already
    created, so its id has to be removed from the baseline captured from
    ``GET /kbs``.
    """
    if smoke_kb_id is None:
        return list(kb_ids)
    return [kb_id for kb_id in kb_ids if kb_id != smoke_kb_id]


def verify_cleanup(
    baseline_ids: list[str], smoke_kb_id: str, after_ids: list[str]
) -> None:
    """Confirm cleanup kept every prior knowledge base and deleted the smoke one."""
    missing = [kb_id for kb_id in baseline_ids if kb_id not in after_ids]
    if missing:
        raise SmokeError(
            f"GET /kbs after cleanup is {after_ids}, missing baseline {missing}"
        )
    if smoke_kb_id in after_ids:
        raise SmokeError(
            f"GET /kbs after cleanup still lists deleted index {smoke_kb_id}: "
            f"{after_ids}"
        )


def cleanup_index(console_url: str, kb_id: str, timeout: float) -> None:
    try:
        kb_id_arg: Any = int(kb_id)
    except ValueError:
        kb_id_arg = kb_id
    result = call_named(console_url, "delete_index", [kb_id_arg], timeout)
    deleted = result[0] if isinstance(result, list) and result else result
    if deleted != -1:
        raise SmokeError(
            f"delete_index did not report success for {kb_id!r}: {result!r} "
            "(is the index loaded in the running console?)"
        )
    log(f"deleted index {kb_id}")


def print_cleanup_residuals(kb_id: str) -> None:
    log(f"residual notes for deleted index {kb_id}:")
    log(
        "- the console still shows the tab until its next restart; "
        "reload/restart if you want it gone from the UI"
    )
    log(
        f"- a server vector backend may keep an empty collection "
        f"(e.g. qdrant `kh_index_{kb_id}`); delete it separately if needed"
    )
    log(
        "- uploaded files remain in the console's GRADIO_TEMP_DIR; "
        "this script does not delete them"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Grove console -> API end-to-end smoke test",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--console-url",
        help="Gradio console base URL (default: $GROVE_CONSOLE_URL), "
        "e.g. https://grove-console.example",
    )
    parser.add_argument(
        "--api-url",
        help="Grove API base URL (default: $GROVE_API_URL), "
        "e.g. https://grove-api.example",
    )
    parser.add_argument(
        "--api-key",
        help="Grove API bearer token (default: $GROVE_API_KEY)",
    )
    parser.add_argument(
        "--doc",
        default=DEFAULT_DOC,
        help=f"document to upload and index (default: {DEFAULT_DOC})",
    )
    parser.add_argument(
        "--query",
        default=DEFAULT_QUERY,
        help="question sent to POST /kbs/{id}/chat",
    )
    parser.add_argument(
        "--kb-name",
        help="name for the temporary index (default: smoke-console-<timestamp>)",
    )
    parser.add_argument(
        "--kb-id",
        type=int,
        help="continue with an already-created index id after a manual restart",
    )
    parser.add_argument(
        "--restart-cmd",
        help="command that restarts the console app after creating the index "
        "(split with shlex and run without a shell; wrap in `sh -c` if needed)",
    )
    parser.add_argument(
        "--restart-wait",
        type=float,
        default=1800.0,
        help="seconds to wait for the console to load the index after restart "
        "(default: 1800)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=900.0,
        help="timeout in seconds for console calls and indexing (default: 900)",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="keep the index and its data instead of deleting after verification",
    )
    return parser


def _resolve_kb_id_after_restart(
    api: ApiClient,
    console_url: str,
    kb_name: str,
    timeout: float,
) -> str:
    kb_id = find_kb_id_by_name(api, kb_name)
    if kb_id:
        return kb_id
    for index_id, name in list_console_indices(console_url, timeout):
        if name == kb_name:
            return str(index_id)
    raise SmokeError(
        f"could not find kb_id for index {kb_name!r} in GET /kbs or "
        "/call/list_indices"
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    console_url = (
        (args.console_url or os.environ.get("GROVE_CONSOLE_URL") or "")
        .strip()
        .rstrip("/")
    )
    api_url = (
        (args.api_url or os.environ.get("GROVE_API_URL") or "").strip().rstrip("/")
    )
    api_key = args.api_key or os.environ.get("GROVE_API_KEY") or ""
    missing = []
    if not console_url:
        missing.append("--console-url or GROVE_CONSOLE_URL")
    if not api_url:
        missing.append("--api-url or GROVE_API_URL")
    if not api_key:
        missing.append("--api-key or GROVE_API_KEY")
    if missing:
        parser.error("missing required configuration: " + ", ".join(missing))

    doc_path = resolve_doc_path(args.doc)
    if not doc_path.is_file():
        parser.error(f"--doc is not a file: {doc_path}")
    if doc_path.suffix.lower() not in SUPPORTED_TYPES:
        parser.error(
            f"--doc must be one of {', '.join(SUPPORTED_TYPES)} (the smoke "
            f"index's supported_file_types), got {doc_path.name!r}"
        )

    kb_name = args.kb_name
    if args.kb_id is not None and not kb_name:
        for index_id, name in list_console_indices(console_url, args.timeout):
            if index_id == args.kb_id:
                kb_name = name
                break
        if not kb_name:
            raise SmokeError(
                f"--kb-id {args.kb_id} is not loaded in the console; "
                "restart the app first or pass --kb-name"
            )
    if not kb_name:
        kb_name = f"smoke-console-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"

    api = ApiClient(api_url, api_key, args.timeout)
    log(f"console: {console_url}")
    log(f"api: {api_url}")
    log(f"doc: {doc_path} ({doc_path.stat().st_size} bytes)")
    log(f"kb name: {kb_name}")

    get_console_config(console_url)
    kb_id: Optional[str] = str(args.kb_id) if args.kb_id is not None else None
    baseline_ids = compute_baseline_ids(
        [str(item.get("kb_id")) for item in api.list_kbs()], kb_id
    )
    log(f"baseline knowledge bases: {baseline_ids}")

    fn_index: Optional[int] = None
    if kb_id is None:
        existing_names = {
            name for _id, name in list_console_indices(console_url, args.timeout)
        }
        if kb_name in existing_names:
            raise SmokeError(
                f"an index named {kb_name!r} already exists; pass a different "
                "--kb-name or reuse it with --kb-id"
            )
        log("creating index via /call/create_index ...")
        call_named(
            console_url,
            "create_index",
            [kb_name, INDEX_TYPE, build_spec()],
            args.timeout,
        )
        log("create_index completed")
        create_deadline = time.monotonic() + CREATE_VISIBLE_WAIT_SECONDS
        while kb_id is None:
            kb_id = find_kb_id_by_name(api, kb_name)
            if kb_id is not None:
                break
            if time.monotonic() >= create_deadline:
                break
            time.sleep(1)
        if not args.restart_cmd:
            print_manual_restart(
                console_url, api_url, kb_name, kb_id, doc_path, args.query
            )
            return EXIT_MANUAL_RESTART
        run_restart_command(args.restart_cmd)
        fn_index, api_name = wait_for_index_fn(console_url, kb_name, args.restart_wait)
        if kb_id is None:
            kb_id = _resolve_kb_id_after_restart(
                api, console_url, kb_name, args.timeout
            )
        log(f"console loaded index {kb_name!r} as {api_name} (fn_index={fn_index})")
    else:
        config = get_console_config(console_url)
        try:
            fn_index, api_name = find_index_fn(config, kb_name)
        except SmokeError as exc:
            raise SmokeError(
                f"{exc}; restart the console app to load the created index, "
                "then rerun"
            ) from exc
        log(f"using loaded index {kb_name!r} as {api_name} (fn_index={fn_index})")

    if fn_index is None or kb_id is None:
        raise SmokeError("internal error: missing index id or fn_index")

    cleaned = False
    succeeded = False
    try:
        log("uploading document via /upload ...")
        uploaded_paths = upload_document(console_url, doc_path, args.timeout)
        log(f"uploaded: {uploaded_paths}")

        log(f"indexing via /queue/join (fn_index={fn_index}) ...")
        result = index_uploaded_file(
            console_url, fn_index, uploaded_paths, doc_path, args.timeout
        )
        outcome = validate_index_result(result, doc_path.name)
        log(f"indexing finished: {outcome}")

        log(f"waiting for GET /kbs/{kb_id} vectors.point_count > 0 ...")
        descriptor = wait_for_vectors(
            api, kb_id, min(args.timeout, POINT_COUNT_WAIT_SECONDS)
        )
        name = descriptor.get("name")
        if name is not None and name != kb_name:
            raise SmokeError(f"GET /kbs/{kb_id} is {name!r}, expected {kb_name!r}")
        vectors = descriptor.get("vectors") or {}
        log(
            f"descriptor ok: state={descriptor.get('state')!r}, "
            f"point_count={vectors.get('point_count')}, "
            f"collection={vectors.get('collection')!r}"
        )

        log(f"asking API /kbs/{kb_id}/chat: {args.query!r} ...")
        chat = verify_chat(api, kb_id, args.query)
        citation_names = [c.get("file_name") for c in chat.get("citations", [])]
        log(
            f"chat ok: answer={str(chat.get('answer'))[:120]!r} "
            f"citations={citation_names}"
        )

        if args.keep:
            log(f"--keep set: leaving index {kb_name!r} (kb_id={kb_id}) in place")
            succeeded = True
            return EXIT_OK

        log(f"cleaning up: deleting index {kb_id} via /call/delete_index ...")
        cleanup_index(console_url, kb_id, args.timeout)
        cleaned = True

        after_ids = [str(item.get("kb_id")) for item in api.list_kbs()]
        verify_cleanup(baseline_ids, kb_id, after_ids)
        log(f"GET /kbs after cleanup ok: {after_ids}")
        print_cleanup_residuals(kb_id)
        succeeded = True
        return EXIT_OK
    finally:
        if not succeeded and not args.keep and not cleaned and kb_id:
            log("cleaning up the temporary index after failure ...")
            try:
                cleanup_index(console_url, kb_id, args.timeout)
            except Exception as exc:  # noqa: BLE001 - keep the original error
                log(f"warning: cleanup failed: {exc}")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SmokeError as exc:
        print(f"[smoke] FAILED: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_ERROR)
