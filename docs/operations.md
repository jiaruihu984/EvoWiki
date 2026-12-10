# 运维手册：更新、排错、备份、卸载

[English](operations.en.md) · 中文

以下命令都在项目目录的 PowerShell 中运行。`.\evowiki-cli` 是 `scripts/evowiki_run.py` 的包装，它通过 uv 的独立轻量环境运行，因此启动前不会改动正在运行的项目依赖。

## 常用命令

| 命令 | 作用 |
|---|---|
| `.\evowiki-cli up` | 启动服务。首次运行会创建 `.env` 和空白笔记库，然后下载依赖；已在运行的同版本健康服务直接复用 |
| `.\evowiki-cli status` | 显示实例、提交、端口和插件构建 |
| `.\evowiki-cli down` | 等请求和持久任务结束后停止后端；无法安全排空时报错。加 `--db` 同时停止本实例独立拥有的 PostgreSQL，可能共用的 Windows 数据库服务不受影响 |
| `.\evowiki-cli doctor` | 只检查安装和配置，不调用付费模型；缺少必需项时返回非零 |
| `.\evowiki-cli backup` / `backups` | 立即备份 / 列出已有备份 |
| `.\evowiki-cli uninstall` | 预览卸载内容，加 `--apply` 才执行 |

命令提示语言跟随系统，可用 `--language zh|en` 指定。托盘程序 `EvoWiki.exe` 提供同样的启动、停止、重启、更新、状态和日志入口。

## 更新

右键托盘图标，点击「更新 EvoWiki」；或运行：

```powershell
.\evowiki-cli update
```

更新会拉取最新版本（`git pull --ff-only`），然后像「重启服务」一样停止并重新启动服务：启动器先核对归属、停止旧后端，再备份、迁移，并安装同一版本的插件。已是最新版本时不重启。完成后重启 Obsidian。任何一步失败都会说明原因，不会报告成功。

- 插件与服务必须是同一版本。从 Obsidian 社区插件市场更新插件后，也要更新 EvoWiki 服务，否则插件会显示两边的版本号和更新方法。
- 有本地改动时不会更新，也不会自动暂存或重置；先撤销或另存这些改动。
- 更新包含新的 `EvoWiki.exe` 时，重新打开托盘程序后生效。
- 数据库升级后，不能直接运行不认识新库的旧代码；回退数据请恢复到新库。

## 排错

- `doctor` 检查安装；`status` 显示运行状态。
- `<服务地址>/health/ready` 检查数据库迁移、运行时和遗忘恢复，返回 503 表示不可用；`/health/capabilities` 显示选配能力的条件。
- 后端日志：`.evowiki-run/backend.log`。下载错误先看终端输出。
- 默认端口 8002 被占用时，启动器会另选端口并更新插件地址。
- 安装或升级时 Obsidian 已打开的，需要重启 Obsidian 或重载插件。
- 提交 issue 时只附必要的脱敏错误、版本和出错阶段。不要上传 `.env`、完整日志、数据库、原始对话或资料。

### 系统运行库

- **Git for Windows**：本地 PostgreSQL 需要它提供的 `libwinpthread-1.dll`。启动器通过 `git --exec-path` 定位该目录，只传给本实例的数据库进程，不修改系统 PATH，也不复制 DLL。缺少时请重新安装完整的官方 Git。
- **Microsoft Visual C++ v14 x64 运行库**：[ONNX Runtime 的前置要求](https://onnxruntime.ai/docs/install/)，CPU 向量模型也需要。需要管理员批准；启动器不会自动提权。

## 备份和恢复

默认每 24 小时备份一次，保留最近 14 份，每次迁移前也会备份。默认位置是 `.evowiki-run/backups`，可用 `EVOWIKI_BACKUP_DIR` 修改；设为 `off` 关闭，关闭后界面不会显示为已保护。

一份完整备份由同名的 `.dump`、`.ledger.jsonl`、`.manifest.json` 三个文件组成，需要放在一起保存。备份包含私人内容，请存放在可信位置。

> **数据库备份不是整机备份。** vault 里的笔记和附件、`.env`，以及最新的 `.evowiki-run/forget-ledger.jsonl`（或 `EVOWIKI_FORGET_LEDGER` 指定的文件）需要另外备份。不要用旧版遗忘账本覆盖最新版本。

先做恢复检查（把示例路径换成实际路径）：

```powershell
.\evowiki-cli restore-check --backup "D:/Backups/选定备份.dump" --database evowiki_restore_check --target-dir "D:/EvoWiki-restore-check" --ledger "D:/Backups/最新-forget-ledger.jsonl"
```

恢复检查会创建新库和新目录，校验文件、迁移和内容，重放遗忘账本并验证应用读取。它不切换配置，检查库会保留供核对。

正式恢复时，另选一个尚不存在的库名和目录：

```powershell
.\evowiki-cli restore --backup "D:/Backups/选定备份.dump" --database evowiki_restored --target-dir "D:/EvoWiki-restored" --ledger "D:/Backups/最新-forget-ledger.jsonl" --confirm
.\evowiki-cli up
```

正式恢复会先停止本实例，验证通过后才修改 `.env`，指向新库和合并后的账本；原数据库和 vault 保留。

- 账本缺失或损坏、版本或扩展不受支持时，恢复失败。
- 支持已应用 `0082` 及之后迁移的备份，且其迁移历史须是当前代码迁移历史的完整前缀。不支持 PostgreSQL 降级。
- 首次安装迁移前的空库快照没有用户数据，不能作为恢复用的备份。
- 目标库需要 pgvector，以及有权创建角色和数据库的管理员连接；一键创建的本地集群已经具备。
- 换机时还需要另外还原 vault 和配置。

## 数据位置与卸载

| 内容 | 默认位置 | 普通卸载 |
|---|---|---|
| 密钥配置 | `.env` | 保留 |
| 数据库和组件 | `.pgdata`、`.pg18` / 下载缓存 | 保留 |
| 笔记库 | `EvoWiki` 或 `EVOWIKI_VAULT` | 保留 |
| 备份、遗忘账本 | `.evowiki-run/backups`、`.evowiki-run/forget-ledger.jsonl` | 保留 |
| Python/npm 环境 | `.venv`、`obsidian-plugin/node_modules` | 加 `--remove-runtime` 时删除 |
| 插件配置 | `vault/.obsidian/plugins/evowiki/data.json` | 保留 |

先关闭正在使用该笔记库的 Obsidian，再预览并执行：

```powershell
.\evowiki-cli uninstall
.\evowiki-cli uninstall --apply
```

卸载会停止本实例后端，并移除：

- 本实例拥有、且未被外部替换的插件文件；
- 自启动项；
- 已启用插件列表中的 EvoWiki。

其他插件保留。如果插件文件已被其他安装替换，整套插件和启用状态都保留。

- `--remove-runtime`：同时清理项目的 Python/npm 环境，执行前会先停止本实例独立拥有的 PostgreSQL；运行环境仍被其他进程使用时拒绝删除。
- 彻底删除默认库、配置和独立数据库：先备份并执行 `down --db`，再预览 `uninstall --delete-data --confirm-delete-root "仓库绝对路径"`，核对无误后加 `--apply`。缺少所有权记录、仍在运行或由 Windows 服务管理的数据库会拒绝删除。自己指定的 vault、共享缓存、备份和账本都保留。
- 普通卸载后再次 `up`，会接回保留的数据，并在本实例创建的默认库中重新启用 EvoWiki。自己指定的已有库需要在 Obsidian 里手动重新允许并启用插件。

## 开机自启动

```powershell
powershell -ExecutionPolicy Bypass -File scripts/evowiki_autostart.ps1 -Enable   # 关闭用 -Disable
```
