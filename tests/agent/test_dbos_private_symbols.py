"""Guard: the private DBOS symbols the code reaches into still exist (a DBOS upgrade that moves
one must fail here, not at runtime), and only `agent/dbos_app.py` reaches into them."""

import importlib
import re
from pathlib import Path

import pytest

import evowiki

SYMBOLS = [                                        # all read in agent/dbos_app.py
    ("dbos._dbos", "dynamic_scheduler_loop"),      # `_launch` replaces it
    ("dbos._dbos", "_dbos_global_instance"),       # `instance`
    ("dbos._dbos", "_get_dbos_instance"),          # `workflow_status`
    ("dbos._context", "get_local_dbos_context"),   # `context`
    ("dbos._utils", "GlobalParams"),               # `app_version`
    ("dbos.error", "DBOSException"),               # public: assistant/turn_runs.py, wrapup.py
    ("dbos.error", "DBOSStreamTimeoutError"),      # public: assistant/turn_runs.py
    ("dbos.error", "DBOSNonExistentWorkflowError"),  # public: sources/runs.py
]


@pytest.mark.parametrize(("module", "name"), SYMBOLS)
def test_dbos_symbol_exists(module, name):
    owner, _, attr = module.partition(".")
    mod = (importlib.import_module(module) if attr.startswith("_")
           else getattr(importlib.import_module(owner), attr))    # `dbos.error` is an attribute
    assert hasattr(mod, name)


def test_attributes_read_off_those_symbols():
    from dbos._utils import GlobalParams
    assert hasattr(GlobalParams, "app_version")
    import inspect

    from dbos import DBOS
    from dbos._sys_db import SystemDatabase

    # `_launched` and `_sys_db` are instance attributes (dbos_app.launched / workflow_status)
    assert "self._launched" in inspect.getsource(DBOS.__init__)
    assert hasattr(SystemDatabase, "get_workflow_status")


def test_only_dbos_app_reads_dbos_internals():
    root = Path(evowiki.__file__).parent
    private = re.compile(r"\bdbos\._\w+|_dbos_global_instance|_get_dbos_instance|\._sys_db\b")
    users = sorted(p.relative_to(root).as_posix() for p in root.rglob("*.py")
                   if private.search(p.read_text(encoding="utf-8")))
    assert users == ["agent/dbos_app.py"]
