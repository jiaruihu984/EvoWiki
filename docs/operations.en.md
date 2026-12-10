# Operations: updates, troubleshooting, backups, uninstalling

English · [中文](operations.md)

Run these commands in PowerShell from the project folder. `.\evowiki-cli` wraps `scripts/evowiki_run.py` and runs it in a separate lightweight uv environment, so the launcher never updates a running project's dependencies before startup.

## Common commands

| Command | Purpose |
|---|---|
| `.\evowiki-cli up` | Start the service. On the first run it creates `.env` and an empty vault, then downloads dependencies. A healthy service of the same version that is already running is reused |
| `.\evowiki-cli status` | Show the instance, commit, port and plugin build |
| `.\evowiki-cli down` | Stop the backend after requests and durable tasks finish; reports an error if it cannot drain safely. `--db` also stops this instance's independently owned PostgreSQL; possibly shared Windows database services are left running |
| `.\evowiki-cli doctor` | Check installation and configuration only, with no paid model calls; exits nonzero if something required is missing |
| `.\evowiki-cli backup` / `backups` | Back up now / list backups |
| `.\evowiki-cli uninstall` | Preview what uninstall would remove; add `--apply` to run it |

Messages follow the system locale; override with `--language zh|en`. The tray app `EvoWiki.exe` offers the same start, stop, restart, update, status and log actions.

## Updating

Right-click the tray icon and click Update EvoWiki, or run:

```powershell
.\evowiki-cli update
```

Updating pulls the latest release (`git pull --ff-only`), then stops and starts the service as Restart service does: the launcher verifies ownership, stops the old backend, backs up, migrates, and installs the plugin of the same version. If you are already up to date, nothing restarts. Afterwards, restart Obsidian. If any step fails, it says why and does not report success.

- The plugin and the service must be the same version. After updating the plugin from Obsidian's community plugins, update the EvoWiki service too; otherwise the plugin shows both versions and how to update.
- Local changes block the update; nothing is stashed or reset. Undo or save those changes elsewhere first.
- When an update includes a new `EvoWiki.exe`, open the tray app again to use it.
- After a database upgrade, do not run older code that cannot read the new database. To roll data back, restore it into a new database.

## Troubleshooting

- `doctor` checks the installation; `status` shows what is running.
- `<service-address>/health/ready` checks migrations, runtime and forgetting recovery; a 503 response means the service is unavailable. `/health/capabilities` lists the requirements for optional capabilities.
- Backend log: `.evowiki-run/backend.log`. For download errors, check the terminal output first.
- If the default port 8002 is in use, the launcher picks another port and updates the plugin's address.
- If Obsidian was open during installation or an upgrade, restart it or reload the plugin.
- In issues, include only the necessary redacted errors, versions and the stage that failed. Never upload `.env`, full logs, databases, original conversations or source material.

### System runtimes

- **Git for Windows**: the local PostgreSQL needs its `libwinpthread-1.dll`. The launcher finds that folder through `git --exec-path` and passes it only to this instance's database process. It does not change the system PATH or copy DLLs. If the DLL is missing, reinstall the complete official Git.
- **Microsoft Visual C++ v14 x64 runtime**: a [prerequisite for ONNX Runtime](https://onnxruntime.ai/docs/install/), which CPU embeddings also use. Installing it needs administrator approval; the launcher never elevates privileges.

## Backup and restore

Backups run every 24 hours and the latest 14 are kept. A backup also runs before every migration. Backups go to `.evowiki-run/backups` by default; change the location with `EVOWIKI_BACKUP_DIR`, or set it to `off` to disable backups. When backups are off, the app does not show your data as protected.

A complete backup is three files with the same name: `.dump`, `.ledger.jsonl` and `.manifest.json`. Keep them together. Backups contain private content, so store them somewhere you trust.

> **A database backup is not a full-computer backup.** Back up separately: vault notes and attachments, `.env`, and the latest `.evowiki-run/forget-ledger.jsonl` (or the file set in `EVOWIKI_FORGET_LEDGER`). Never overwrite the latest forgetting ledger with an older copy.

First run a restore check (replace the example paths with your own):

```powershell
.\evowiki-cli restore-check --backup "D:/Backups/selected-backup.dump" --database evowiki_restore_check --target-dir "D:/EvoWiki-restore-check" --ledger "D:/Backups/latest-forget-ledger.jsonl"
```

The check creates a new database and folder, validates the files, migrations and content, replays the forgetting ledger, and confirms the app can read the data. It does not switch your configuration, and the check database is kept so you can inspect it.

For the actual restore, choose a database name and folder that do not exist yet:

```powershell
.\evowiki-cli restore --backup "D:/Backups/selected-backup.dump" --database evowiki_restored --target-dir "D:/EvoWiki-restored" --ledger "D:/Backups/latest-forget-ledger.jsonl" --confirm
.\evowiki-cli up
```

The restore stops this instance first. Only after validation passes does it update `.env` to point at the new database and the merged ledger. The original database and vault are kept.

- The restore fails if the ledger is missing or corrupt, or if the version or an extension is unsupported.
- Supported backups have migration `0082` or later applied, and their migration history must be a complete prefix of the current code's history. PostgreSQL downgrades are not supported.
- The empty snapshot taken before first-install migrations has no user data and cannot be used as a restore backup.
- The target needs pgvector and an administrator connection that can create roles and databases; the local cluster created by the launcher already has both.
- Moving to another computer also requires restoring the vault and configuration separately.

## Data locations and uninstalling

| Content | Default location | Normal uninstall |
|---|---|---|
| Secret configuration | `.env` | Kept |
| Database and components | `.pgdata`, `.pg18` / download cache | Kept |
| Vault | `EvoWiki` or `EVOWIKI_VAULT` | Kept |
| Backups, forgetting ledger | `.evowiki-run/backups`, `.evowiki-run/forget-ledger.jsonl` | Kept |
| Python/npm environments | `.venv`, `obsidian-plugin/node_modules` | Removed with `--remove-runtime` |
| Plugin configuration | `vault/.obsidian/plugins/evowiki/data.json` | Kept |

Close Obsidian if it has this vault open, then preview and apply:

```powershell
.\evowiki-cli uninstall
.\evowiki-cli uninstall --apply
```

Uninstall stops this instance's backend and removes:

- plugin files owned by this instance that were not replaced by another installation;
- autostart;
- EvoWiki from the list of enabled plugins.

Other plugins are kept. If another installation replaced the plugin files, the whole plugin and its enabled state are kept.

- `--remove-runtime` also removes the project's Python/npm environments. It first stops this instance's independently owned PostgreSQL, and refuses to delete a runtime that another process is still using.
- To delete the default vault, configuration and independent database completely: back up, run `down --db`, then preview `uninstall --delete-data --confirm-delete-root "absolute-repository-path"`, and add `--apply` once the preview looks right. Databases without an ownership record, still running, or managed by a Windows service are not deleted. Vaults you chose yourself, shared caches, backups and ledgers are always kept.
- Running `up` after a normal uninstall reconnects the kept data and re-enables EvoWiki in the default vault this instance created. In a vault you chose yourself, allow and enable the plugin again manually in Obsidian.

## Autostart

```powershell
powershell -ExecutionPolicy Bypass -File scripts/evowiki_autostart.ps1 -Enable   # use -Disable to turn it off
```
