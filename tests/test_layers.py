"""The package layers in pyproject.toml ([tool.importlinter]): a package imports only packages
below it, directly or through others. A broken contract prints each offending import chain.
Runs in a subprocess: import-linter's CLI reconfigures logging (dictConfig), which would disable
the loggers later tests capture."""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


LINT = "from importlinter.cli import lint_imports_command; lint_imports_command()"


def test_packages_import_only_downward():
    r = subprocess.run([sys.executable, "-c", LINT, "--no-cache"], cwd=REPO,
                       capture_output=True, text=True, encoding="utf-8", check=False)
    assert r.returncode == 0, r.stdout + r.stderr
