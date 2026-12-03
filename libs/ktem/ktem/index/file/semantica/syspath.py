"""Make the Semantica sidecar venv importable from the kotaemon process.

Why a sidecar venv: the kotaemon dependency wall (pydantic<=2.10.6, gradio 4,
fastapi<=0.112.1) conflicts with semantica 0.7.0 (pydantic>=2.13.4), so
`uv add semantica` cannot resolve. Semantica and faiss-cpu are therefore
installed into a dedicated venv at the repo root (`.semantica-venv/`, same
CPython minor version as the app venv) and imported in-process.

The sidecar site-packages are *appended* to sys.path, so packages shared with
the main environment (numpy, pandas, scikit-learn, sentence-transformers, ...)
resolve to the main environment's versions and only packages missing from it
(semantica, faiss) are loaded from the sidecar.
"""

import os
import sys
from pathlib import Path

SIDECAR_VENV_NAME = ".semantica-venv"


def _site_packages_for(venv_root: Path) -> Path:
    version_dir = f"python{sys.version_info.major}.{sys.version_info.minor}"
    return venv_root / "lib" / version_dir / "site-packages"


def semantica_sidecar_site_packages() -> Path | None:
    """Locate the sidecar site-packages directory, or None if absent.

    Resolution order:
        1. ``KH_SEMANTICA_SIDECAR`` env var (venv root or site-packages path)
        2. ``.semantica-venv/`` next to the repo root (this file lives at
           ``libs/ktem/ktem/index/file/semantica/syspath.py``)
    """
    override = os.environ.get("KH_SEMANTICA_SIDECAR", "").strip()
    candidates: list[Path] = []
    if override:
        override_path = Path(override)
        if override_path.name == "site-packages":
            candidates.append(override_path)
        else:
            candidates.append(_site_packages_for(override_path))
    repo_root = Path(__file__).resolve().parents[6]
    candidates.append(_site_packages_for(repo_root / SIDECAR_VENV_NAME))

    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def ensure_semantica_importable() -> bool:
    """Append the sidecar site-packages to sys.path. True if available."""
    site_packages = semantica_sidecar_site_packages()
    if site_packages is None:
        return False
    path = str(site_packages)
    if path not in sys.path:
        sys.path.append(path)
    return True
