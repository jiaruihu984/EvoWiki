"""Installed version, with a fallback for an unpackaged checkout."""

import tomllib
from importlib import metadata
from pathlib import Path


def _version() -> str:
    try:
        return metadata.version("evowiki")
    except metadata.PackageNotFoundError:
        project = Path(__file__).resolve().parents[2] / "pyproject.toml"
        if project.is_file():
            return tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
        return "0.0.0"


VERSION = _version()
