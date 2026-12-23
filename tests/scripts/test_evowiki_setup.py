"""Local setup uses fake keys/config roots; no service or model requests."""
import json

import evowiki_setup as setup
import pytest


@pytest.fixture
def config(tmp_path):
    root = tmp_path / "学习 checkout"
    root.mkdir()
    (root / ".env").write_text("# 用户设置\nEVOWIKI_RUNTIME_PROVIDER=auto\nCUSTOM='keep # unchanged'\n", encoding="utf-8")
    return root


def status(root):
    return setup.handle({"op": "status"}, root)


def request(root, **changes):
    return {"op": "apply", "provider": "deepseek", "api_key": "fake-test-only",
            "expected_revision": status(root)["revision"], **changes}


def stopped(root, op):
    return {"state": "stopped", "port": 8002}


def test_bootstrap_import_needs_no_database_or_service_dependencies():
    import subprocess
    import sys
    from pathlib import Path

    result = subprocess.run([sys.executable, "-c", """
import importlib.abc
import sys
sys.path.insert(0, sys.argv[1])
class BootstrapOnly(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'psycopg', 'psycopg_pool', 'psutil', 'pydantic', 'fastapi'}:
            raise ModuleNotFoundError('Runtime dependency imported by bootstrap: ' + fullname)
sys.meta_path.insert(0, BootstrapOnly())
from evowiki_setup import parse_config
assert parse_config(b'EVOWIKI_LANGUAGE=zh\\n')['EVOWIKI_LANGUAGE'] == 'zh'
""", str(Path(__file__).resolve().parents[2] / "scripts")],
        capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_keyless_status_and_check_are_free_and_secretless(config):
    initial = status(config)
    assert initial["ok"]
    assert not any(p["configured"] for p in initial["providers"])
    checked = setup.handle(request(config, op="check"), config, lambda *_: pytest.fail("no runtime calls"))
    assert checked["ok"]
    assert "fake-test-only" not in json.dumps(checked)
    assert "fake-test-only" not in (config / ".env").read_text(encoding="utf-8")


def test_apply_preserves_unrelated_settings_and_only_writes_main_env(config):
    result = setup.handle(request(config), config, stopped)
    assert result["ok"] and result["restart"]["state"] == "stopped"
    text = (config / ".env").read_text(encoding="utf-8")
    assert "# 用户设置\n" in text and "CUSTOM='keep # unchanged'\n" in text
    assert setup.parse_config(text.encode())["DEEPSEEK_API_KEY"] == "fake-test-only"
    assert "fake-test-only" not in json.dumps(status(config))
    for path in config.rglob("*"):
        if path.is_file() and path.name != ".env":
            assert b"fake-test-only" not in path.read_bytes()


def test_blank_keeps_key_and_explicit_clear_never_switches_provider(config):
    assert setup.handle(request(config), config, stopped)["ok"]
    assert setup.handle(request(config, api_key=""), config, stopped)["ok"]
    assert setup.parse_config((config / ".env").read_bytes())["DEEPSEEK_API_KEY"] == "fake-test-only"
    assert setup.handle(request(config, api_key="", clear_key=True), config, stopped)["ok"]
    result = status(config)
    assert result["selected_provider"] == "deepseek"
    assert not next(p for p in result["providers"] if p["id"] == "deepseek")["configured"]


@pytest.mark.parametrize("changes,code", [
    ({"provider": "unknown"}, "invalid_provider"),
    ({"base_url": "https://user:password@example.com"}, "invalid_url"),
    ({"base_url": "file:///D:/bad"}, "invalid_url"),
    ({"api_key": "fake\nINJECT=x"}, "invalid_value"),
    ({"models": ["new,model"]}, "invalid_value"),
    ({"clear_key": True}, "conflicting_fields"),
    ({"prices_file": "missing-prices.toml"}, "invalid_prices"),
    ({"EVOWIKI_CUSTOM": "x"}, "invalid_request"),
])
def test_invalid_configuration_never_writes_or_restarts(config, changes, code):
    before = (config / ".env").read_bytes()
    result = setup.handle(request(config, **changes), config, lambda *_: pytest.fail("no runtime"))
    assert not result["ok"] and result["code"] == code
    assert (config / ".env").read_bytes() == before
    assert "fake-test-only" not in json.dumps(result)


def test_stale_revision_and_external_edit_during_inspection(config):
    stale = request(config)
    (config / ".env").write_text("CUSTOM=external\n", encoding="utf-8")
    assert setup.handle(stale, config, stopped)["code"] == "revision_conflict"
    current = request(config)
    def edit(root, op):
        (root / ".env").write_text("CUSTOM=newer\n", encoding="utf-8")
        return stopped(root, op)
    assert setup.handle(current, config, edit)["code"] == "revision_conflict"
    assert (config / ".env").read_text() == "CUSTOM=newer\n"


def test_unknown_runtime_refuses_before_save_and_restart_failure_is_truthful(config):
    def refuse(*_):
        raise setup.SetupError("runtime_ownership_or_restart_failed", "restart")
    before = (config / ".env").read_bytes()
    assert setup.handle(request(config), config, refuse)["code"] == "runtime_ownership_or_restart_failed"
    assert (config / ".env").read_bytes() == before
    calls = []
    def failing_restart(root, op):
        calls.append(op)
        if op == "restart":
            raise setup.SetupError("restart_failed", "restart")
        return {"state": "running", "port": 8002}
    result = setup.handle(request(config), config, failing_restart)
    assert calls == ["inspect", "restart"] and not result["ok"]
    assert status(config)["revision"] == result["revision"]
    assert "fake-test-only" in (config / ".env").read_text()


def test_malformed_config_fails_closed(config):
    (config / ".env").write_text("KEY='unterminated", encoding="utf-8")
    assert status(config)["code"] == "invalid_env"


def test_unpriced_model_is_saved_and_reported_unpriced(config):
    result = setup.handle(request(config, model="model-not-in-price-table"), config, stopped)
    assert result["ok"]
    deepseek = next(p for p in result["providers"] if p["id"] == "deepseek")
    assert deepseek["model"] == "model-not-in-price-table" and deepseek["priced"] is False
    assert next(p for p in status(config)["providers"] if p["id"] == "deepseek")["priced"] is False


def test_prices_file_outside_the_checkout_prices_the_model(config, tmp_path):
    outside = tmp_path / "my-prices.toml"
    outside.write_text('[models."deepseek:my-model"]\ninput_per_mtok=0\noutput_per_mtok=0\n', encoding="utf-8")
    result = setup.handle(request(config, model="my-model", prices_file=str(outside)), config, stopped)
    assert result["ok"] and next(p for p in result["providers"] if p["id"] == "deepseek")["priced"] is True


def test_duplicate_key_names_its_line_and_saving_keeps_the_last_value(config):
    (config / ".env").write_text("OPENAI_API_KEY=\nCUSTOM=keep\nOPENAI_API_KEY=late-key\n", encoding="utf-8")
    with pytest.raises(setup.SetupError, match="line 3 sets OPENAI_API_KEY again"):
        setup.parse_config((config / ".env").read_bytes())
    assert setup.handle(request(config), config, stopped)["ok"]
    text = (config / ".env").read_text(encoding="utf-8")
    assert text.count("OPENAI_API_KEY") == 1
    env = setup.parse_config(text.encode())
    assert env["OPENAI_API_KEY"] == "late-key" and env["CUSTOM"] == "keep"


def test_exclusive_setup_lock_prevents_overlapping_write_and_recovers_after_kill(config):
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-u", "-c", """
import sys
from pathlib import Path
from evowiki.file_lock import file_lock
with file_lock(Path(sys.argv[1])):
    print('locked', flush=True)
    sys.stdin.read()
""", str(config / ".evowiki-run" / "setup.lock")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked"
        assert setup.handle(request(config), config, stopped)["code"] == "setup_busy"
    finally:
        child.kill()
        child.communicate(timeout=10)
    for _ in range(2):
        assert setup.handle(request(config), config, stopped)["ok"]


def test_dotenv_quotes_and_backslashes_round_trip(config):
    value = r"fake\\quoted'key"
    assert setup.handle(request(config, api_key=value), config, stopped)["ok"]
    assert setup.parse_config((config / ".env").read_bytes())["DEEPSEEK_API_KEY"] == value


def test_native_helper_command_has_fixed_arguments_and_rejects_root():
    from evowiki_args import parse_launcher_args
    assert parse_launcher_args(["setup"], wrapper=True).cmd == "setup"
    with pytest.raises(SystemExit):
        parse_launcher_args(["--root", "D:/other", "setup"], wrapper=True)


def test_global_options_use_existing_env_gates_without_model_selection(config):
    req = {"op": "apply", "expected_revision": status(config)["revision"],
           "forge_enabled": True, "backup_directory": "D:/fake-backups", "backup_keep": 7}
    result = setup.handle(req, config, stopped)
    assert result["ok"]
    env = setup.parse_config((config / ".env").read_bytes())
    assert env["EVOWIKI_FORGE"] == "on" and env["EVOWIKI_BACKUP_KEEP"] == "7"
    assert result["local_options"] == {"forge_enabled": True, "backup_directory": "D:/fake-backups", "backup_keep": 7}
    assert env["EVOWIKI_RUNTIME_PROVIDER"] == "auto"


def test_editing_a_setting_preserves_inline_comment(config):
    (config / ".env").write_text("EVOWIKI_RUNTIME_PROVIDER=auto # 用户说明\n", encoding="utf-8")
    assert setup.handle(request(config), config, stopped)["ok"]
    assert "# 用户说明" in (config / ".env").read_text(encoding="utf-8")


def test_failed_status_still_projects_safe_repair_metadata(config):
    (config / ".env").write_text("OPENAI_API_KEY='qa-secret'\nOPENAI_BASE_URL='broken\nCUSTOM=keep\n", encoding="utf-8")
    result = status(config)
    assert not result["ok"] and result["code"] == "invalid_env"
    assert result["revision"] == setup.revision((config / ".env").read_bytes())
    assert len(result["providers"]) == 7
    assert "qa-secret" not in json.dumps(result)


def test_form_can_repair_a_malformed_owned_assignment_without_discarding_other_lines(config):
    raw = b"# preserve\nOPENAI_API_KEY='qa-secret'\nOPENAI_BASE_URL='broken\nCUSTOM=keep\n"
    (config / ".env").write_bytes(raw)
    body = {"op": "apply", "expected_revision": status(config)["revision"], "provider": "openai",
            "base_url": "http://127.0.0.1:19091/v1", "model": "gpt-5.2", "api_key": ""}
    result = setup.handle(body, config, stopped)
    assert result["ok"]
    parsed = setup.parse_config((config / ".env").read_bytes())
    assert parsed["CUSTOM"] == "keep" and parsed["OPENAI_API_KEY"] == "qa-secret"
    assert "# preserve" in (config / ".env").read_text()


def test_unknown_malformed_assignment_requires_file_repair(config):
    raw = b"CUSTOM='unterminated"
    (config / ".env").write_bytes(raw)
    assert setup.handle(request(config), config, stopped)["code"] == "invalid_env"
    assert (config / ".env").read_bytes() == raw


def test_status_redacts_credentials_embedded_in_nonsecret_configuration(config):
    (config / ".env").write_text("OPENAI_API_KEY=qa-secret\nOPENAI_BASE_URL=https://example.test/qa-secret\n", encoding="utf-8")
    assert "qa-secret" not in json.dumps(status(config))


def test_backup_destination_cannot_write_inside_an_obsidian_vault(tmp_path):
    vault = tmp_path / "notes"
    (vault / ".obsidian").mkdir(parents=True)
    for directory in (vault, vault / "backups"):
        with pytest.raises(setup.SetupError) as exc:
            setup.proposed({"backup_directory": str(directory)}, {}, tmp_path)
        assert exc.value.code == "protected_directory"
    assert setup.proposed({"backup_directory": "backups"}, {}, tmp_path) == {
        "EVOWIKI_BACKUP_DIR": "backups"}

class ModelResponse:
    def __init__(self, page):
        self.payload = json.dumps(page).encode() if not isinstance(page, bytes) else page

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read1(self, size):
        chunk, self.payload = self.payload[:size], self.payload[size:]
        return chunk


def model_server(monkeypatch, pages):
    calls = []

    class Opener:
        def open(self, req, timeout):
            calls.append((req.full_url, dict(req.header_items()), timeout))
            page = pages.pop(0)
            if isinstance(page, Exception):
                raise page
            return ModelResponse(page)

    monkeypatch.setattr(setup, "build_opener", lambda *_: Opener())
    return calls


def test_models_anthropic_reads_all_pages_without_writes_or_runtime(tmp_path, monkeypatch):
    calls = model_server(monkeypatch, [
        {"data": [{"id": "claude-new"}, {"id": "gpt-other"}], "has_more": True, "last_id": "gpt-other"},
        {"data": [{"id": "claude-opus-5-5"}], "has_more": False},
    ])
    result = setup.handle({"op": "models", "provider": "anthropic", "api_key": "fake-only"},
                          tmp_path, lambda *_: pytest.fail("metadata cannot restart"))
    assert result["ok"] and result["model_catalog"] == {
        "provider": "anthropic", "models": ["claude-new", "claude-opus-5-5"],
        "levels": {"claude-opus-5-5": setup.reasoning_levels("anthropic", "claude-opus-5-5")}}
    assert calls[0][0] == "https://api.anthropic.com/v1/models?limit=1000"
    assert calls[1][0].endswith("after_id=gpt-other")
    assert calls[0][1]["X-api-key"] == "fake-only"
    assert calls[0][1]["Anthropic-version"] == "2023-06-01"
    assert list(tmp_path.iterdir()) == []
    assert "fake-only" not in json.dumps(result)


@pytest.mark.parametrize("provider,endpoint,model", [
    ("deepseek", "https://api.deepseek.com/models", "deepseek-new"),
    ("openai", "https://api.openai.com/v1/models", "gpt-new"),
    ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/models", "gemini-new"),
    ("kimi", "https://api.moonshot.ai/v1/models", "kimi-new"),
    ("glm", "https://api.z.ai/api/paas/v4/models", "glm-new"),
])
def test_models_openai_protocol_uses_only_selected_provider_saved_key(config, monkeypatch, provider, endpoint, model):
    spec = setup.PROVIDERS[provider]
    (config / ".env").write_text(f"{spec.key_env}=saved-own-key\nANTHROPIC_API_KEY=other-key\n", encoding="utf-8")
    calls = model_server(monkeypatch, [{"data": [{"id": model}, {"id": "unrelated-model"}]}])
    result = setup.handle({"op": "models", "provider": provider, "api_key": ""}, config)
    assert result["ok"] and calls[0][0] == endpoint
    assert result["model_catalog"]["models"] == [model]
    assert calls[0][1]["Authorization"] == "Bearer saved-own-key"
    assert "other-key" not in str(calls)


def test_gemini_catalog_returns_chat_models_without_resource_prefix(monkeypatch):
    model_server(monkeypatch, [{"object": "list", "data": [
        {"id": "models/gemini-3-flash-preview"},
        {"id": "models/gemini-2.5-flash-preview-tts"},
        {"id": "models/gemini-embedding-001"},
        {"id": "models/gemini-2.5-flash-native-audio-preview"},
        {"id": "models/gemini-2.5-flash-image"},
        {"id": "models/gemma-3-27b-it"},
        {"id": "models/gemini-2.5-flash"},
    ]}])
    catalog = setup.discover_models({"op": "models", "provider": "gemini"},
                                    {"GEMINI_API_KEY": "fake-only"})
    assert catalog["models"] == ["gemini-3-flash-preview", "gemini-2.5-flash"]


def test_custom_models_need_no_selected_model_or_prices(config, monkeypatch):
    calls = model_server(monkeypatch, [{"data": [{"id": "models/new-model"}]}])
    result = setup.handle({"op": "models", "provider": "openai_compatible", "api_key": "draft-key",
                           "base_url": "http://localhost:1234/v1/"}, config)
    assert result["ok"] and calls[0][0] == "http://localhost:1234/v1/models"
    assert result["model_catalog"]["models"] == ["models/new-model"]


@pytest.mark.parametrize("page", [
    {"data": []}, {"error": "draft-key"}, {"data": [{"id": "draft-key"}]},
    {"data": [{"id": "bad model"}]}, {"data": [{"id": "gpt-m"}], "has_more": True},
    {"data": [{"id": "gpt-m"}], "next_page_token": "cursor"}, b"bad JSON", b"x" * (setup.MAX_MODELS_RESPONSE + 1),
], ids=["empty", "upstream-error", "secret", "invalid-id", "unsupported-pagination", "next-page", "bad-json", "oversize"])
def test_invalid_or_unsupported_model_lists_fail_explicitly(config, monkeypatch, page):
    model_server(monkeypatch, [page])
    result = setup.handle({"op": "models", "provider": "openai", "api_key": "draft-key"}, config)
    assert not result["ok"] and "model_catalog" not in result
    assert result["code"] in {"models_invalid_response", "models_unsupported"}
    assert "draft-key" not in json.dumps(result)


def test_models_network_errors_are_safe(config, monkeypatch):
    from urllib.error import HTTPError
    for status, code in [(401, "models_unauthorized"), (404, "models_unsupported"), (500, "models_unavailable")]:
        model_server(monkeypatch, [HTTPError("https://example.com", status, "draft-key", {}, None)])
        result = setup.handle({"op": "models", "provider": "openai", "api_key": "draft-key"}, config)
        assert result["code"] == code and "draft-key" not in json.dumps(result)
    model_server(monkeypatch, [TimeoutError("draft-key")])
    assert setup.handle({"op": "models", "provider": "openai", "api_key": "draft-key"}, config)["code"] == "models_timeout"


def test_models_redirects_never_forward_keys(config):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    paths = []

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/leak")
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = setup.handle({"op": "models", "provider": "openai", "api_key": "fake-only",
                               "base_url": f"http://127.0.0.1:{server.server_port}"}, config)
        assert result["code"] == "models_unavailable" and paths == ["/models"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

@pytest.mark.parametrize("base_url", ["https://user:pass@example.com", "file:///D:/bad", "https://example.com?q=key", "https://example.com/#fragment"])
def test_models_invalid_url_never_opens_network(config, monkeypatch, base_url):
    monkeypatch.setattr(setup, "build_opener", lambda *_: pytest.fail("invalid URL must not reach HTTP"))
    result = setup.handle({"op": "models", "provider": "openai", "api_key": "fake", "base_url": base_url}, config)
    assert result["code"] == "invalid_url"


def test_anthropic_broken_pagination_never_returns_partial_list(config, monkeypatch):
    page = {"data": [{"id": "claude-new"}], "has_more": True, "last_id": "claude-new"}
    model_server(monkeypatch, [page, page])
    result = setup.handle({"op": "models", "provider": "anthropic", "api_key": "fake"}, config)
    assert result["code"] == "models_invalid_response" and "model_catalog" not in result


def test_models_ignore_existing_model_and_prices_errors(config, monkeypatch):
    (config / ".env").write_text("OPENAI_API_KEY=fake\nEVOWIKI_OPENAI_MODEL=unpriced\nEVOWIKI_PRICES_FILE=missing.toml\n", encoding="utf-8")
    model_server(monkeypatch, [{"data": [{"id": "gpt-new"}, {"id": "gpt-image-1"}, {"id": "text-embedding-new"}]}])
    result = setup.handle({"op": "models", "provider": "openai"}, config)
    assert result["ok"] and result["model_catalog"]["models"] == ["gpt-new"]


def test_process_exit_during_configuration_write_leaves_the_old_file_and_retry_works(config):
    import subprocess
    import sys

    before = (config / ".env").read_bytes()
    child = subprocess.run([sys.executable, "-c", """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
import evowiki_setup as setup
root = Path(sys.argv[1])
def interrupt(fd):
    os._exit(23)
setup.os.fsync = interrupt
request = dict(op='apply', provider='deepseek', api_key='fake-test-only',
               expected_revision=setup.revision((root / '.env').read_bytes()))
setup.handle(request, root, lambda *_: dict(state='stopped', port=8002))
""", str(config), str(setup.ROOT / "scripts")], capture_output=True, text=True, timeout=10, check=False)
    assert child.returncode == 23, child.stderr
    assert (config / ".env").read_bytes() == before
    assert status(config)["ok"]
    assert setup.handle(request(config), config, stopped)["ok"]
    assert setup.parse_config((config / ".env").read_bytes())["DEEPSEEK_API_KEY"] == "fake-test-only"
    assert not list(config.glob(".env.*.part"))


def test_models_skip_unusable_ids_and_accept_anthropic_base_with_v1(config, monkeypatch):
    calls = model_server(monkeypatch, [{"data": [{"id": "claude-ok"}, {"id": "bad id"}], "has_more": False}])
    result = setup.handle({"op": "models", "provider": "anthropic", "api_key": "fake",
                           "base_url": "https://relay.example.com/v1"}, config)
    assert result["ok"] and result["model_catalog"]["models"] == ["claude-ok"]
    assert calls[0][0] == "https://relay.example.com/v1/models?limit=1000"
    assert calls[0][1]["User-agent"] == "EvoWiki"


def test_t10_58_failed_up_after_down_requires_restart_on_retry_and_never_accepts_stopped(config):
    """Audit #58 (evowiki_setup): after attempt 1 fails during restart (down succeeded, up failed),
    attempt 2 must NOT treat 'stopped' from inspect as success; it must invoke restart and fail if still stopped."""
    ops = []
    phase = {"step": 1}

    def flaky_control(root, op):
        ops.append((phase["step"], op))
        if phase["step"] == 1:
            if op == "inspect":
                return {"state": "running", "port": 8002}
            # down succeeded, up failed
            raise setup.SetupError("restart_failed", "restart")
        if phase["step"] == 2:
            # service is now stopped from attempt 1's down; simulate control still returning stopped on restart
            if op == "inspect":
                return {"state": "stopped", "port": 8002}
            return {"state": "stopped", "port": 8002}
        # restart actually starts the service
        if op == "inspect":
            return {"state": "stopped", "port": 8002}
        return {"state": "restarted", "port": 8002}

    first = setup.handle(request(config), config, flaky_control)
    assert not first["ok"] and first["restart"]["state"] == "failed"

    # Attempt 2: control reports stopped -> MUST NOT succeed!
    phase["step"] = 2
    second = setup.handle(request(config, api_key=""), config, flaky_control)
    assert not second["ok"], "applying again after down+failed-up must NOT treat stopped as success"
    assert (2, "restart") in ops

    # Attempt 3: restart succeeds -> now ok and state is restarted
    phase["step"] = 3
    third = setup.handle(request(config, api_key=""), config, flaky_control)
    assert third["ok"] and third["restart"] == {"state": "restarted", "port": 8002}


def test_t10_58_setup_runtime_restarts_service_after_down_succeeded_and_up_failed(tmp_path, monkeypatch):
    """Audit #58 (evowiki_setup_runtime): when down pops backend from state.json and up fails,
    subsequent inspect reports restart_pending and subsequent restart runs cmd_up preserving intent."""
    import evowiki_ctl as ctl
    import evowiki_setup_runtime as rt

    root = tmp_path / "inst"
    vault = tmp_path / "vault"
    (root / ".evowiki-run").mkdir(parents=True)
    (vault / ".obsidian").mkdir(parents=True)
    (root / ".env").write_text("DEEPSEEK_API_KEY=fake\n", encoding="utf-8")

    state_file = root / ".evowiki-run" / "state.json"
    ctl.save_state(state_file, {
        "backend": {
            "pid": 4242,
            "create_time": 123.0,
            "port": 8005,
            "vault": str(vault),
            "root": str(root),
            "bot": False,
            "from": "master",
        },
    })

    running = {"alive": True}
    up_attempts = []

    monkeypatch.setattr(rt, "ROOT", root)
    monkeypatch.setattr(ctl.dev_db, "main_checkout", lambda: root)
    monkeypatch.setattr(ctl, "owned_backend", lambda paths, st: object() if (running["alive"] and st.get("backend")) else None)
    monkeypatch.setattr(ctl, "backend_identity", lambda port: None)

    def fake_down(paths, args):
        running["alive"] = False
        st = ctl.load_state(paths.state)
        st.pop("backend", None)
        ctl.save_state(paths.state, st)
        return 0

    def fake_up(paths, args):
        up_attempts.append({"port": args.port, "no_bot": args.no_bot, "vault": paths.vault.resolve()})
        if len(up_attempts) == 1:
            return 1  # first up fails after down succeeded
        running["alive"] = True
        st = ctl.load_state(paths.state)
        st["backend"] = {"pid": 5252, "create_time": 456.0, "port": args.port, "vault": str(paths.vault.resolve()), "bot": not args.no_bot}
        ctl.save_state(paths.state, st)
        return 0

    monkeypatch.setattr(ctl, "cmd_down", fake_down)
    monkeypatch.setattr(ctl, "cmd_up", fake_up)

    # Attempt 1: down succeeds, up fails
    with pytest.raises(ctl.Refused, match="restart failed"):
        rt._operate_locked("restart")
    assert len(up_attempts) == 1

    # Inspect must NOT report plain 'stopped' — restart is still pending!
    inspected = rt._operate_locked("inspect")
    assert inspected["state"] == "restart_pending"
    assert inspected["port"] == 8005

    # Attempt 2: restart actually invokes cmd_up with preserved port/no_bot/vault and succeeds
    restarted = rt._operate_locked("restart")
    assert restarted == {"state": "restarted", "port": 8005}
    assert len(up_attempts) == 2
    assert up_attempts[1] == {"port": 8005, "no_bot": True, "vault": vault.resolve()}
    assert "restart_pending" not in ctl.load_state(state_file)
