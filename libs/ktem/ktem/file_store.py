"""Storage of uploaded document originals (``GROVE_FILE_STORE``).

Grove keeps exactly one copy of every uploaded document original: the
canonical content-addressed object ``{prefix}{kb_id}/files/{sha256}``. The
upload's transient bytes live under ``{prefix}{kb_id}/uploads/{file_id}/
{file_name}`` until indexing finishes (a failed index keeps them for
inspection). Everything else -- LanceDB docstore, SQLite ledger, chunk and
markdown caches, model caches -- stays local; only the originals are pluggable.

``GROVE_FILE_STORE`` selects the implementation for the whole deployment:

* ``local`` (default, backwards compatible): ``KH_FILESTORAGE_PATH`` with the
  historical layout ``index_{kb_id}/{sha256}`` and
  ``index_{kb_id}/uploads/{file_id}/{file_name}``.
* ``s3``: any S3-compatible object store (RustFS, Cloudflare R2, AWS S3).

Both implementations expose the same interface and key helpers, so callers
never branch on the mode except where the lifecycle differs (local mode keeps
the historical "leave canonical bytes on file delete" behaviour).

Connection settings come from the environment first and ``flowsettings``
second, matching ``GROVE_VECTOR_BACKEND``. ``validate_file_store`` /
:func:`get_file_store` fail fast on a missing or unknown value instead of
silently falling back to local storage the operator did not ask for.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

__all__ = [
    "FILE_STORE_ENV_VAR",
    "FILE_STORE_MODES",
    "DEFAULT_FILE_STORE",
    "DEFAULT_S3_REGION",
    "DEFAULT_S3_PREFIX",
    "S3_ENDPOINT_ENV_VAR",
    "S3_BUCKET_ENV_VAR",
    "S3_ACCESS_KEY_ENV_VAR",
    "S3_SECRET_KEY_ENV_VAR",
    "S3_REGION_ENV_VAR",
    "S3_PREFIX_ENV_VAR",
    "S3_PATH_STYLE_ENV_VAR",
    "S3_REQUIRED_ENV_VARS",
    "FILE_TMP_DIR_ENV_VAR",
    "FileStore",
    "LocalFileStore",
    "S3FileStore",
    "safe_upload_name",
    "normalize_prefix",
    "sha256_bytes",
    "sha256_file",
    "kb_id_from_fspath",
    "tmp_dir",
    "file_store_mode",
    "file_store_problems",
    "validate_file_store",
    "get_file_store",
    "reset_file_store_cache",
]

FILE_STORE_ENV_VAR = "GROVE_FILE_STORE"
FILE_STORE_MODES: tuple[str, ...] = ("local", "s3")
DEFAULT_FILE_STORE = "local"

S3_ENDPOINT_ENV_VAR = "GROVE_S3_ENDPOINT"
S3_BUCKET_ENV_VAR = "GROVE_S3_BUCKET"
S3_ACCESS_KEY_ENV_VAR = "GROVE_S3_ACCESS_KEY_ID"
S3_SECRET_KEY_ENV_VAR = "GROVE_S3_SECRET_ACCESS_KEY"  # noqa: S105
S3_REGION_ENV_VAR = "GROVE_S3_REGION"
S3_PREFIX_ENV_VAR = "GROVE_S3_PREFIX"
S3_PATH_STYLE_ENV_VAR = "GROVE_S3_PATH_STYLE"
FILE_TMP_DIR_ENV_VAR = "GROVE_FILE_TMP_DIR"

S3_REQUIRED_ENV_VARS: tuple[str, ...] = (
    S3_ENDPOINT_ENV_VAR,
    S3_BUCKET_ENV_VAR,
    S3_ACCESS_KEY_ENV_VAR,
    S3_SECRET_KEY_ENV_VAR,
)
DEFAULT_S3_REGION = "us-east-1"
DEFAULT_S3_PREFIX = "grove/"

#: Temporary working directory for indexing/upload staging. Defaults to the
#: system temp dir; no original bytes are ever kept there (``finally`` deletes).
_DEFAULT_TMP_SUBDIR = "grove-file-tmp"


def _setting(name: str) -> str:
    """Environment first, then the app settings (``.env`` via flowsettings)."""
    raw = os.environ.get(name)
    if raw is not None and raw.strip():
        return raw.strip()
    try:
        from theflow.settings import settings as flowsettings
    except Exception:  # noqa: BLE001 - theflow is unavailable outside the app
        return ""
    value = getattr(flowsettings, name, None)
    if value is None:
        return ""
    return str(value).strip()


def _setting_bool(name: str, default: bool) -> bool:
    raw = _setting(name).lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


def safe_upload_name(file_name: str) -> str:
    """One URL-safe key segment for an uploaded filename.

    Non-ASCII letters (Chinese included) are kept as-is: S3 and RustFS accept
    UTF-8 keys, and keeping them makes the key readable. Characters that would
    disturb a URL or a key path (spaces, ``?``, ``%``, control characters ...)
    are percent-encoded, which is reversible and keeps the original name.
    """
    raw = str(file_name).replace("\\", "/").split("/")[-1]
    if not raw or raw in (".", "..") or "\x00" in raw:
        raise ValueError(f"unusable upload filename: {file_name!r}")
    out: list[str] = []
    for ch in raw:
        if ch.isalnum() or ch in "-._~":
            out.append(ch)
        else:
            out.extend(f"%{byte:02X}" for byte in ch.encode("utf-8"))
    return "".join(out)


def normalize_prefix(prefix: str | None) -> str:
    """``grove`` / ``/grove/`` -> ``grove/``; empty stays empty."""
    text = (prefix or "").strip().strip("/")
    return f"{text}/" if text else ""


def _safe_kb_id(kb_id: str) -> str:
    text = str(kb_id)
    if not text or not text.isalnum():
        raise ValueError(f"refusing storage key for kb_id {kb_id!r}")
    return text


def _safe_file_id(file_id: str) -> str:
    text = str(file_id)
    if not text or not all(ch.isalnum() or ch in "-_" for ch in text):
        raise ValueError(f"refusing storage key for file_id {file_id!r}")
    return text


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def kb_id_from_fspath(fspath: Any) -> str:
    """The kb id encoded in a pipeline's ``FSPath`` (``.../index_{id}``)."""
    name = Path(str(fspath)).name
    prefix = "index_"
    if name.startswith(prefix):
        kb_id = name[len(prefix) :]
        if kb_id.isalnum():
            return kb_id
    raise ValueError(f"cannot derive kb id from file storage path {fspath!r}")


def tmp_dir() -> Path:
    """Writable staging directory for temporary upload/index files."""
    configured = _setting(FILE_TMP_DIR_ENV_VAR)
    if configured:
        base = Path(configured)
    else:
        base = Path(tempfile.gettempdir()) / _DEFAULT_TMP_SUBDIR
    base.mkdir(parents=True, exist_ok=True)
    return base


def file_store_mode() -> str:
    """The configured ``GROVE_FILE_STORE`` mode (``local`` or ``s3``)."""
    raw = _setting(FILE_STORE_ENV_VAR).lower() or DEFAULT_FILE_STORE
    if raw not in FILE_STORE_MODES:
        raise ValueError(
            f"{FILE_STORE_ENV_VAR}={raw!r} is not supported; supported values "
            f"are: {', '.join(FILE_STORE_MODES)}"
        )
    return raw


def file_store_problems() -> list[str]:
    """Configuration problems that must stop a process from starting."""
    problems: list[str] = []
    mode = _setting(FILE_STORE_ENV_VAR).lower() or DEFAULT_FILE_STORE
    if mode not in FILE_STORE_MODES:
        problems.append(
            f"{FILE_STORE_ENV_VAR}={mode!r} is not supported; supported values "
            f"are: {', '.join(FILE_STORE_MODES)}"
        )
        return problems
    if mode == "s3":
        for name in S3_REQUIRED_ENV_VARS:
            if not _setting(name):
                problems.append(
                    f"{name} is empty but {FILE_STORE_ENV_VAR}=s3 "
                    "(Set it, or switch back to GROVE_FILE_STORE=local)"
                )
    return problems


def validate_file_store() -> str:
    """Raise :class:`ValueError` when the file store configuration is unusable."""
    problems = file_store_problems()
    if problems:
        raise ValueError(
            "Grove file storage cannot start: " + "; ".join(problems)
        )
    return file_store_mode()


def _local_filestorage_base() -> Path:
    configured = _setting("KH_FILESTORAGE_PATH")
    if configured:
        return Path(configured)
    user_data = _setting("KH_USER_DATA_DIR")
    if user_data:
        return Path(user_data) / "files"
    return Path("ktem_app_data") / "user_data" / "files"


def _s3_settings_from_env() -> dict[str, Any]:
    problems = [
        f"{name} is empty" for name in S3_REQUIRED_ENV_VARS if not _setting(name)
    ]
    if problems:
        raise ValueError(
            f"{FILE_STORE_ENV_VAR}=s3 requires: " + "; ".join(problems)
        )
    prefix = _setting(S3_PREFIX_ENV_VAR) or DEFAULT_S3_PREFIX
    return {
        "endpoint": _setting(S3_ENDPOINT_ENV_VAR),
        "bucket": _setting(S3_BUCKET_ENV_VAR),
        "access_key_id": _setting(S3_ACCESS_KEY_ENV_VAR),
        "secret_access_key": _setting(S3_SECRET_KEY_ENV_VAR),
        "region": _setting(S3_REGION_ENV_VAR) or DEFAULT_S3_REGION,
        "prefix": normalize_prefix(prefix),
        "path_style": _setting_bool(S3_PATH_STYLE_ENV_VAR, True),
    }


class FileStore(ABC):
    """Document-original storage shared by the API and the console."""

    mode: str = ""

    @property
    def is_remote(self) -> bool:
        return self.mode == "s3"

    @abstractmethod
    def put_file(self, key: str, path: Path | str) -> None:
        """Store the bytes of a local file under ``key``."""

    @abstractmethod
    def put_bytes(self, key: str, data: bytes) -> None:
        """Store raw bytes under ``key``."""

    @abstractmethod
    def get_file(self, key: str, dest: Path | str) -> None:
        """Copy the object at ``key`` to ``dest`` (parent directories created)."""

    @abstractmethod
    def get_bytes(self, key: str) -> bytes:
        """Read the object at ``key`` into memory."""

    @abstractmethod
    def exists(self, key: str) -> bool:
        """Whether an object exists under exactly ``key``."""

    @abstractmethod
    def delete(self, key: str) -> bool:
        """Delete one object; ``False`` when it was already absent."""

    @abstractmethod
    def delete_prefix(self, prefix: str) -> int:
        """Delete every object under ``prefix``; returns how many were removed."""

    @abstractmethod
    def list_keys(self, prefix: str = "") -> list[str]:
        """Every stored key under ``prefix``, sorted."""

    @abstractmethod
    def canonical_key(self, kb_id: str, sha256: str) -> str:
        """Key of a kb's canonical content-addressed document original."""

    @abstractmethod
    def upload_key(self, kb_id: str, file_id: str, file_name: str) -> str:
        """Key of one upload's transient bytes (until indexing succeeds)."""

    @abstractmethod
    def upload_prefix(self, kb_id: str, file_id: str) -> str:
        """Prefix holding every object of one upload."""

    @abstractmethod
    def kb_prefix(self, kb_id: str) -> str:
        """Prefix holding every object of one knowledge base."""

    def describe(self) -> str:
        return self.mode


class LocalFileStore(FileStore):
    """The historical ``KH_FILESTORAGE_PATH`` layout.

    Keys are relative paths under ``base``: ``index_{kb_id}/{sha256}`` for a
    canonical original and ``index_{kb_id}/uploads/{file_id}/{file_name}`` for
    an upload. No key encoding is applied to local upload names, so existing
    files keep working unchanged.
    """

    mode = "local"

    def __init__(self, base: Path | str | None = None):
        self._base = Path(base) if base is not None else None
        self._fixed_base = base is not None

    @property
    def base(self) -> Path:
        if self._fixed_base and self._base is not None:
            return self._base
        return _local_filestorage_base()

    def _path_for(self, key: str) -> Path:
        text = str(key).replace("\\", "/").strip("/")
        if not text or any(
            part in ("", ".", "..") for part in text.split("/")
        ):
            raise ValueError(f"invalid local storage key {key!r}")
        return self.base / text

    def put_file(self, key: str, path: Path | str) -> None:
        source = Path(path)
        target = self._path_for(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.resolve() == target.resolve():
            return
        shutil.copyfile(source, target)

    def put_bytes(self, key: str, data: bytes) -> None:
        target = self._path_for(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def get_file(self, key: str, dest: Path | str) -> None:
        source = self._path_for(key)
        if not source.is_file():
            raise FileNotFoundError(source)
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    def get_bytes(self, key: str) -> bytes:
        return self._path_for(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path_for(key).is_file()

    def delete(self, key: str) -> bool:
        target = self._path_for(key)
        if not target.is_file():
            return False
        target.unlink()
        return True

    def delete_prefix(self, prefix: str) -> int:
        target = self._path_for(prefix)
        if target.is_dir():
            removed = sum(1 for path in target.rglob("*") if path.is_file())
            shutil.rmtree(target, ignore_errors=True)
            return removed
        if target.is_file():
            target.unlink()
            return 1
        return 0

    def list_keys(self, prefix: str = "") -> list[str]:
        base = self.base
        if not base.is_dir():
            return []
        normalized = str(prefix).replace("\\", "/").strip("/")
        keys = []
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(base).as_posix()
            if normalized and not rel.startswith(normalized):
                continue
            keys.append(rel)
        return sorted(keys)

    def canonical_key(self, kb_id: str, sha256: str) -> str:
        return f"index_{_safe_kb_id(kb_id)}/{sha256}"

    def upload_key(self, kb_id: str, file_id: str, file_name: str) -> str:
        safe_name = str(file_name).replace("\\", "/").split("/")[-1]
        if not safe_name or safe_name in (".", "..") or "\x00" in safe_name:
            raise ValueError(f"unusable upload filename: {file_name!r}")
        return (
            f"index_{_safe_kb_id(kb_id)}/uploads/{_safe_file_id(file_id)}/"
            f"{safe_name}"
        )

    def upload_prefix(self, kb_id: str, file_id: str) -> str:
        return f"index_{_safe_kb_id(kb_id)}/uploads/{_safe_file_id(file_id)}"

    def kb_prefix(self, kb_id: str) -> str:
        return f"index_{_safe_kb_id(kb_id)}"

    def describe(self) -> str:
        return f"local:{self.base}"


def _create_s3_client(config: dict[str, Any]) -> Any:
    """Build the boto3 S3 client for an S3-compatible endpoint.

    Two RustFS-compatible choices are required here (verified against the test
    endpoint): ``request_checksum_calculation`` / ``response_checksum_validation``
    must be ``when_required`` (newer boto3 defaults send aws-chunked checksums
    that RustFS answers with ``IncompleteBody``), and path-style addressing is
    on by default.
    """
    import boto3  # type: ignore
    from botocore.config import Config  # type: ignore

    addressing_style = "path" if config.get("path_style", True) else "auto"
    return boto3.client(
        "s3",
        endpoint_url=config["endpoint"],
        aws_access_key_id=config["access_key_id"],
        aws_secret_access_key=config["secret_access_key"],
        region_name=config.get("region") or DEFAULT_S3_REGION,
        config=Config(
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            signature_version="s3v4",
            s3={"addressing_style": addressing_style},
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


class S3FileStore(FileStore):
    """S3-compatible document-original storage (RustFS, R2, AWS S3).

    Sizes are never read from ``head_object``: RustFS reports ``ContentLength``
    as 0 there, while ``get_object`` bytes and ``list_objects_v2`` sizes are
    correct. ``exists`` therefore uses ``list_objects_v2`` with an exact-key
    match and callers verify bytes by reading them.
    """

    mode = "s3"

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = DEFAULT_S3_REGION,
        prefix: str = DEFAULT_S3_PREFIX,
        path_style: bool = True,
        client: Any = None,
    ):
        self.endpoint = endpoint
        self.bucket = bucket
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.region = region or DEFAULT_S3_REGION
        self.prefix = normalize_prefix(prefix)
        self.path_style = bool(path_style)
        self._client = client

    @classmethod
    def from_env(cls) -> S3FileStore:
        return cls(**_s3_settings_from_env())

    def _connection_config(self) -> dict[str, Any]:
        return {
            "endpoint": self.endpoint,
            "bucket": self.bucket,
            "access_key_id": self.access_key_id,
            "secret_access_key": self.secret_access_key,
            "region": self.region,
            "prefix": self.prefix,
            "path_style": self.path_style,
        }

    def client(self) -> Any:
        if self._client is None:
            self._client = _create_s3_client(self._connection_config())
        return self._client

    def put_file(self, key: str, path: Path | str) -> None:
        with Path(path).open("rb") as handle:
            self.client().upload_fileobj(handle, self.bucket, key)

    def put_bytes(self, key: str, data: bytes) -> None:
        self.client().upload_fileobj(io.BytesIO(data), self.bucket, key)

    def get_file(self, key: str, dest: Path | str) -> None:
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as handle:
            self.client().download_fileobj(self.bucket, key, handle)

    def get_bytes(self, key: str) -> bytes:
        response = self.client().get_object(Bucket=self.bucket, Key=key)
        body = response["Body"]
        try:
            return body.read()
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()

    def exists(self, key: str) -> bool:
        response = self.client().list_objects_v2(
            Bucket=self.bucket, Prefix=key, MaxKeys=2
        )
        return any(
            item.get("Key") == key for item in response.get("Contents", []) or []
        )

    def delete(self, key: str) -> bool:
        existed = self.exists(key)
        self.client().delete_object(Bucket=self.bucket, Key=key)
        return existed

    def _list_keys_under(self, prefix: str) -> list[str]:
        keys: list[str] = []
        token: str | None = None
        client = self.client()
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            response = client.list_objects_v2(**kwargs)
            keys.extend(
                str(item["Key"]) for item in response.get("Contents", []) or []
            )
            if not response.get("IsTruncated"):
                break
            token = response.get("NextContinuationToken")
            if not token:
                break
        return keys

    def delete_prefix(self, prefix: str) -> int:
        keys = self._list_keys_under(prefix)
        client = self.client()
        for start in range(0, len(keys), 1000):
            batch = keys[start : start + 1000]
            client.delete_objects(
                Bucket=self.bucket,
                Delete={
                    "Objects": [{"Key": key} for key in batch],
                    "Quiet": True,
                },
            )
        return len(keys)

    def list_keys(self, prefix: str = "") -> list[str]:
        effective = prefix or self.prefix
        return sorted(self._list_keys_under(effective))

    def canonical_key(self, kb_id: str, sha256: str) -> str:
        return f"{self.prefix}{_safe_kb_id(kb_id)}/files/{sha256}"

    def upload_key(self, kb_id: str, file_id: str, file_name: str) -> str:
        return (
            f"{self.prefix}{_safe_kb_id(kb_id)}/uploads/"
            f"{_safe_file_id(file_id)}/{safe_upload_name(file_name)}"
        )

    def upload_prefix(self, kb_id: str, file_id: str) -> str:
        return (
            f"{self.prefix}{_safe_kb_id(kb_id)}/uploads/"
            f"{_safe_file_id(file_id)}/"
        )

    def kb_prefix(self, kb_id: str) -> str:
        return f"{self.prefix}{_safe_kb_id(kb_id)}/"

    def describe(self) -> str:
        return f"s3:{self.endpoint}/{self.bucket}/{self.prefix}"


#: One store per distinct configuration signature. Re-reading the environment
#: on every call is cheap and lets a test (or a config reload) switch stores
#: without a stale singleton; within one deployment the signature is constant.
_STORE_CACHE: dict[tuple[Any, ...], FileStore] = {}


def reset_file_store_cache() -> None:
    """Drop cached stores (used by tests that change storage configuration)."""
    _STORE_CACHE.clear()


def get_file_store() -> FileStore:
    """The deployment's file store, built once per configuration signature."""
    mode = validate_file_store()
    if mode == "local":
        base = _local_filestorage_base()
        signature: tuple[Any, ...] = ("local", str(base))
        store = _STORE_CACHE.get(signature)
        if store is None:
            store = LocalFileStore(base=base)
            _STORE_CACHE[signature] = store
        return store
    config = _s3_settings_from_env()
    signature = (
        "s3",
        config["endpoint"],
        config["bucket"],
        config["access_key_id"],
        hashlib.sha256(config["secret_access_key"].encode("utf-8")).hexdigest(),
        config["region"],
        config["prefix"],
        bool(config["path_style"]),
    )
    store = _STORE_CACHE.get(signature)
    if store is None:
        store = S3FileStore(**config)
        _STORE_CACHE[signature] = store
    return store
