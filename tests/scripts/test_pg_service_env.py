"""Exercise only the installer's isolated .env path. Never register or stop a service."""
import shutil
import subprocess
from pathlib import Path

import pytest

PS = shutil.which("powershell") or shutil.which("pwsh")
SCRIPT = Path(__file__).resolve().parents[2] / "scripts/install_pg_service.ps1"
pytestmark = pytest.mark.skipif(not PS, reason="PowerShell required")
APP = "EVOWIKI_DATABASE_URL=postgresql://app:private123@localhost:5432/wiki"
ADMIN = "export EVOWIKI_ADMIN_DATABASE_URL='postgresql://postgres:@127.0.0.1:5432/wiki'"


def invoke(path):
    result = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-File", str(SCRIPT), "-EnvOnly", "-EnvFile", str(path), "-Port", "15432"],
                            capture_output=True, timeout=20, check=False)
    assert b"private123" not in result.stdout + result.stderr
    return result.returncode


@pytest.mark.parametrize("config", [APP + "\n" + APP, APP + " trailing", APP.replace("localhost", "remote"),
                                    APP + "\n" + ADMIN.replace("wiki'", "other'"), APP + "?host=remote",
                                    APP + "\n\x27EVOWIKI_DATABASE_URL\x27=other", APP + "\n" + ADMIN.replace("5432", "5433")])
def test_invalid_target_untouched(tmp_path, config):
    path = tmp_path / ".env"
    path.write_bytes(config.encode())
    assert invoke(path) != 0
    assert path.read_bytes() == config.encode()


def test_installer_preserves_comments_and_bom(tmp_path):
    path = tmp_path / ".env"
    config = f"{APP} # local:5432\r\n{ADMIN} # admin\r\nOTHER=5432\r\n"
    path.write_bytes(config.encode("utf-8-sig"))
    assert invoke(path) == 0
    assert path.read_bytes() == config.replace(":5432/wiki", ":15432/wiki").encode("utf-8-sig")


def test_preflight_extracts_db_without_comment(tmp_path):
    # Run only the installer's functions, with no main block or service commands.
    script = SCRIPT.read_text("utf-8-sig")
    prefix, main = script.split("# ---------- main ----------")
    assert main.index("Update-EnvPort $EnvPath $Port -CheckOnly") < main.index("\nCopy-PgBinaries")
    probe = tmp_path / "probe.ps1"
    probe.write_text(prefix + '''
$urls = Update-EnvPort $EnvFile $Port -CheckOnly
foreach ($key in $urls.Keys) {
    $user, $pass, $db = Split-DbUrl $urls[$key]
    if ($db -cne "wiki") { exit 2 }
}
if ($urls.Count -ne 2) { exit 3 }
if ($urls['EVOWIKI_DATABASE_URL'] -match '#' -or $urls['EVOWIKI_ADMIN_DATABASE_URL'] -match '#') { exit 4 }
''', encoding="utf-8-sig")
    path = tmp_path / ".env"
    payload = f"{APP} # local\n{ADMIN} # admin\n".encode()
    path.write_bytes(payload)
    result = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-File", str(probe), "-EnvFile", str(path)], capture_output=True, timeout=20, check=False)
    assert result.returncode == 0
    assert path.read_bytes() == payload


@pytest.mark.skipif(PS is None or not PS.lower().endswith(".exe"), reason="Windows paths")
def test_service_guard_never_accepts_another_instance(tmp_path):
    probe = tmp_path / "probe.ps1"
    probe.write_text(r"""
param($Guard)
$ErrorActionPreference = 'Stop'
. $Guard
function Fail($msg) { throw "refused" }
function Get-CimInstance { return $script:row }
function Check-Owner { Get-OwnedPgService 'Custom' 'C:\sample wiki\data' 'C:\sample wiki\binroot' 'NT AUTHORITY\NetworkService' }
function Expect-Refusal($action) {
    try { & $action } catch { if ($_.Exception.Message -eq 'refused') { return }; throw }
    throw 'expected refusal'
}
$row = $null
if (Check-Owner) { throw 'unexpected service' }
$row = [pscustomobject]@{Name='Custom'; StartName='NT AUTHORITY\NetworkService';
    PathName='"C:/sample wiki/binroot/bin/pg_ctl.exe" runservice -N Custom -D "C:/sample wiki/data" -w'}
if ((Check-Owner).Name -ne 'Custom') { throw 'missing owner' }
$saved = $row.PathName
$row.PathName += ' -D "C:/elsewhere"'
Expect-Refusal { Check-Owner }
$row.PathName = $saved
$row.Name = 'Other'
Expect-Refusal { Check-Owner }
$row.Name = 'Custom'
$row.PathName = $row.PathName.Replace('/data', '/other')
Expect-Refusal { Check-Owner }
$row.PathName = 'C:\another.exe'
Expect-Refusal { Check-Owner }
Expect-Refusal { Assert-PgBinaryRoot $PSScriptRoot }
$root = Join-Path $PSScriptRoot 'binary'
Assert-PgBinaryRoot $root
New-Item -ItemType Directory (Join-Path $root 'bin') | Out-Null
[IO.File]::WriteAllText((Join-Path $root 'bin\pg_ctl.exe'), 'fake')
[IO.File]::WriteAllText((Join-Path $root '.evowiki-source'), ((@(('a'*64))*3) -join ','))
Assert-PgBinaryRoot $root
New-Item -ItemType Directory (Join-Path $root 'notes\.obsidian') | Out-Null
Expect-Refusal { Assert-PgBinaryRoot $root }
function Get-CimInstance { throw 'offline' }
try { Check-Owner; throw 'query error ignored' } catch { if ($_.Exception.Message -ne 'offline') { throw } }
""", encoding="utf-8-sig")
    subprocess.run([PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(probe), str(SCRIPT.with_name("pg_service_guard.ps1"))], timeout=20, check=True)


def test_changed_database_is_not_overwritten_after_preflight(tmp_path):
    prefix, _ = SCRIPT.read_text("utf-8-sig").split("# ---------- main ----------")
    probe = tmp_path / "probe.ps1"
    probe.write_text(prefix + """
$urls = Update-EnvPort $EnvFile $Port -CheckOnly
[IO.File]::WriteAllText($EnvFile, [IO.File]::ReadAllText($EnvFile).Replace('/wiki', '/other'))
Update-EnvPort $EnvFile $Port -Expected $urls
""", encoding="utf-8-sig")
    path = tmp_path / ".env"
    path.write_bytes(APP.encode())
    result = subprocess.run([PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-File", str(probe), "-EnvFile", str(path)], capture_output=True, timeout=20, check=False)
    assert result.returncode == 1
    assert b"private123" not in result.stdout + result.stderr
    assert path.read_bytes() == APP.replace("/wiki", "/other").encode()
