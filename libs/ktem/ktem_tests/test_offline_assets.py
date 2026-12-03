"""The front-end libraries must be servable without any public CDN."""

from pathlib import Path

import pytest
from ktem import app as ktem_app
from ktem.assets.theme import Kotaemon as KotaemonTheme
from ktem.offline_assets import OFFLINE_ASSETS, VENDOR_DIR

VENDOR_FILES = [
    "pdfjs-viewer-element/pdfjs-viewer-element.js",
    "pdfjs-viewer-element/pdf.worker.min.mjs",
    "tribute/tribute.min.js",
    "tribute/tribute.css",
    "markmap/markmap-autoloader.js",
    "markmap/markmap-lib.js",
    "markmap/markmap-view.js",
    "markmap/markmap-toolbar.js",
    "markmap/markmap-toolbar.css",
    "markmap/d3.min.js",
    "minisearch/minisearch.umd.js",
]

# The pdf.js worker is resolved by the element from its own module URL, not from head.
HEAD_REFERENCED_FILES = [
    path for path in VENDOR_FILES if not path.endswith("pdf.worker.min.mjs")
]

CDN_HOSTS = ("cdn.skypack.dev", "cdn.jsdelivr.net", "cdnjs.cloudflare.com", "unpkg.com")


@pytest.fixture
def base_app():
    return object.__new__(ktem_app.BaseApp)


def test_vendor_assets_are_bundled():
    for relative in VENDOR_FILES:
        path = VENDOR_DIR / relative
        assert path.is_file(), f"missing vendored asset: {path}"
        assert path.stat().st_size > 0


def test_offline_assets_enabled_by_default():
    assert OFFLINE_ASSETS is True


def test_offline_head_only_references_local_assets(base_app):
    head = ktem_app.BaseApp._offline_external_js(base_app)

    assert all(host not in head for host in CDN_HOSTS)
    for relative in HEAD_REFERENCED_FILES:
        url = ktem_app.BaseApp._vendor_url(*relative.split("/"))
        assert url in head


def test_cdn_head_kept_behind_switch(base_app):
    head = ktem_app.BaseApp._cdn_external_js(base_app)

    assert "cdn.skypack.dev/pdfjs-viewer-element" in head
    assert "assets/vendor" not in head


def test_offline_theme_uses_local_font_stacks():
    theme = KotaemonTheme.with_offline_fonts()

    assert [font.name for font in theme._font] == [
        "ui-sans-serif",
        "system-ui",
        "sans-serif",
    ]
    assert [font.name for font in theme._font_mono] == ["ui-monospace", "monospace"]


def test_default_theme_keeps_webfonts():
    theme = KotaemonTheme()

    assert "Quicksand" in [font.name for font in theme._font]


def test_vendor_url_is_relative_to_launcher_cwd():
    url = ktem_app.BaseApp._vendor_url("tribute", "tribute.min.js")

    assert url.endswith("/file=libs/ktem/ktem/assets/vendor/tribute/tribute.min.js")
    served = Path(url.split("file=", 1)[1])
    assert (Path.cwd() / served).is_file()
