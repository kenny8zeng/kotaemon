"""Switch and paths for front-end assets that would otherwise come from a CDN."""

from pathlib import Path

from decouple import config

#: Private deployments must not reach the public internet, so the front-end
#: libraries and webfonts are bundled/served locally unless explicitly disabled.
OFFLINE_ASSETS: bool = config("KH_GROVE_OFFLINE_ASSETS", default=True, cast=bool)

#: Static directory holding the vendored libraries, served by Gradio `allowed_paths`.
VENDOR_DIR: Path = Path(__file__).parent / "assets" / "vendor"
