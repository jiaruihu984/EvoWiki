"""Internal owned-runtime bridge; accepts only inspect/restart, no configuration input."""
import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
import traceback
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / ".evowiki-run" / "setup.log"
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|DATABASE_URL", re.IGNORECASE)


def operate(op: str) -> dict:
    import evowiki_ctl as ctl
    from envfile import apply_system_proxy

    # A restart started from the plugin (no shell proxy variables) must reach uv/npm/models the
    # way `evowiki_run.py up` does.
    apply_system_proxy()
    with ctl.lifecycle_lock(ROOT):
        return _operate_locked(op)


def _operate_locked(op: str) -> dict:
    import evowiki_ctl as ctl
    from envfile import read_env_file
    from evowiki_args import default_vault

    root = ROOT
    if ctl.dev_db.main_checkout().resolve() != root:
        raise ctl.Refused("wrong instance")
    env = read_env_file(root / ".env")
    state = ctl.load_state(root / ".evowiki-run" / "state.json")
    pending = state.get("restart_pending") if isinstance(state.get("restart_pending"), dict) else None
    entry = state.get("backend") or pending or {}
    served = Path(entry.get("root") or root)
    vault = Path(entry.get("vault") or env.get("EVOWIKI_VAULT") or default_vault(root))
    if not vault.is_absolute():
        vault = root / vault
    paths = ctl.Paths(root, served, vault)
    port = entry.get("port", 8002)
    process = ctl.owned_backend(paths, state)
    identity = ctl.backend_identity(port)
    if identity and (process is None or not ctl.matches_identity(paths, identity)):
        raise ctl.Refused("unknown instance")
    if op == "inspect":
        if process is not None:
            return {"state": "running", "port": port}
        if pending is not None:
            return {"state": "restart_pending", "port": port}
        return {"state": "stopped", "port": port}
    # A recorded process that is gone (and no prior restart failed after down) is genuinely stopped.
    if process is None and pending is None:
        return {"state": "stopped", "port": port}
    args = argparse.Namespace(db=False, port=port, no_bot=not entry.get("bot", True),
                              from_=entry.get("from", "master"), resume=False, root=None)
    # Persist restart intent before cmd_down removes `backend` from state.json so a failed cmd_up
    # leaves an explicit pending-restart state for retry instead of masquerading as `stopped`.
    state["restart_pending"] = {
        "port": port,
        "vault": str(paths.vault.resolve()),
        "root": str(paths.root.resolve()),
        "bot": not args.no_bot,
        "from": args.from_,
    }
    ctl.save_state(paths.state, state)
    # cmd_down verifies/drains the owned process and stops its supervisor first.
    if process is not None:
        ctl.cmd_down(paths, args)
    if ctl.cmd_up(paths, args) != 0:
        raise ctl.Refused("restart failed")
    state = ctl.load_state(paths.state)
    if "restart_pending" in state:
        state.pop("restart_pending", None)
        ctl.save_state(paths.state, state)
    return {"state": "restarted", "port": state["backend"]["port"]}


def redact(text: str) -> str:
    """The text with every secret-looking .env value replaced."""
    try:
        from envfile import read_env_file
        env = read_env_file(ROOT / ".env", missing_ok=True)
    except Exception:  # noqa: BLE001 - an unreadable .env has no values to hide
        env = {}
    for name, value in env.items():
        if value and len(value) >= 4 and _SECRET_NAME.search(name):
            text = text.replace(value, f"[{name}]")
    return text


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in {"inspect", "restart"}:
        print(json.dumps({"ok": False, "code": "invalid_request"}))
        return 1
    # Lifecycle output can contain environment-derived text: it goes to .evowiki-run/setup.log
    # (secrets redacted), never over the wire.
    LOG.parent.mkdir(parents=True, exist_ok=True)
    failure = ""
    with tempfile.TemporaryFile(dir=LOG.parent) as sink:
        stdout_fd, stderr_fd = os.dup(1), os.dup(2)
        try:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            restart = operate(sys.argv[1])
            result = {"ok": True, "restart": restart}
        except Exception:  # noqa: BLE001 -- never send environment-derived exception text over the wire
            failure = traceback.format_exc()
            result = {"ok": False, "code": "runtime_ownership_or_restart_failed"}
        finally:
            with contextlib.suppress(Exception):
                sys.stdout.flush()
                sys.stderr.flush()
            os.dup2(stdout_fd, 1)
            os.dup2(stderr_fd, 2)
            os.close(stdout_fd)
            os.close(stderr_fd)
        sink.seek(0)
        output = sink.read().decode("utf-8", "replace")
    with contextlib.suppress(OSError), LOG.open("a", encoding="utf-8") as log:
        log.write(f"--- {datetime.now(UTC).isoformat()} {sys.argv[1]}: {'ok' if result['ok'] else 'failed'}\n")
        log.write(redact(output + failure))
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
