import json
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_one_version_for_the_service_and_the_plugin():
    # The plugin refuses a service of another version (api/client.ts checkServer), so a release bumps all of them.
    def read(name: str) -> dict:
        return json.loads((REPO / name).read_text(encoding="utf-8"))
    service = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    plugin = {name: read(name)["version"] for name in
              ("manifest.json", "obsidian-plugin/manifest.json", "obsidian-plugin/package.json")}
    assert set(plugin.values()) == {service}, (service, plugin)
    assert service in read("versions.json")
