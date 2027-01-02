# Infrastructure

## LLM routing
CTO owns LLM routing strategy, selecting provider and model based on task type and cost. CFO monitors LLM cost as part of operating expenses.

**Meaning:** Simple tasks (classification, formatting) use cheap models; complex tasks (strategy, code generation) use high-capability models. Routing rules are system configuration maintained by CTO + CSA, not per-call user decisions.

**Implication:** Keep routing logic in the core engine, not in individual agents.

## LLM cost model
Each provider is configured with a pricing mode: pay-per-token or subscription.

**Meaning:** Pay-per-token uses the PRICING table in code and records actual spend to the ledger. Subscription mode (including sub2api setups) records shadow cost (API-equivalent price for team decision-making) and actual cost ($0 or amortized monthly fee) separately. The user declares the real cost structure when configuring a provider; the system does not auto-detect.

**Implication:** CFO sees real cash outflow. CTO uses shadow cost for routing decisions so the team maintains cost awareness even on subscription plans. When subscription quota is exhausted, CTO's routing degrades to another available provider. Model prices are hardcoded and updated periodically as a CTO maintenance task.

## harness execution
Agent tasks run as external CLI sessions derived from the founder's model source; the execution loop is never a founder-facing choice.

**Meaning:** The founder picks a model source (custom API key, Claude subscription, OpenAI subscription); the engine derives which CLI carries the work (claude / codex / opencode), runs each task in a per-project git workspace under `<data_dir>/workspaces/<project_id>`, streams normalized session events to the EventHub, and persists the session id on the task row so an engine restart resumes rather than restarts. Session cost reaches the ledger only through `CostTracker.record_external`, which branches on billing mode: api books a real per-token expense; subscription books shadow value only, with the monthly fee booked once per calendar month by the heartbeat.

**Implication:** A missing CLI binary degrades gracefully — one `harness_vehicle_missing` health event with an install hint, then tasks fall back to the legacy single-shot path. No crash, no silent failure.

**Role MCP tools (#154):** when `mcp_servers` / `role_mcp_servers` are configured, the task's assigned role receives its external MCP servers as in-loop tools (native runner) or Claude CLI MCP config; a broken or unreachable server is skipped with an `mcp.health` audit note and never blocks the task.

## data persistence
Use SQLite as the sole persistence layer. All state must be durable across restarts.

**Meaning:** No in-memory-only state. Company config, ledger, projects, tasks, decisions, agent memories, and episodes must all survive a process restart.

**Implication:** Migrate to PostgreSQL only if multi-user or distributed deployment becomes necessary.

## audit log
The engine maintains a unified audit log recording all key system operations.

**Meaning:** Recorded: agent state changes, tool invocations, external API requests/responses, user interactions, AutonomyGate approval results, checkpoint save/restore events. Not recorded: full LLM prompts/responses (too large, potentially sensitive) — only model name, token counts, latency, and purpose summary. Stored in a dedicated `audit_log` table in the same SQLite database. Retention follows the knowledge lifecycle: recent entries kept in full, older entries summarized.

**Implication:** The audit log serves four purposes: debugging, compliance, self-learning data source, and future RPG interface replay functionality.

## resource exhaustion
Token quota exhaustion is handled entirely by engine code, not by agents.

**Meaning:** Once LLM quota is exhausted, no agent can run — all shutdown and recovery logic must be pure Python, no LLM calls. The engine implements: (1) Continuous checkpointing — COO saves progress snapshots (current step, results so far, next step) to the database after every subtask completion, as code-level callbacks. (2) Graceful shutdown — engine catches quota errors, writes the last checkpoint, sets system state to `suspended`, and queues a user notification. (3) Recovery — on next startup or heartbeat, engine code (not agents) checks provider availability; if quota is restored or another provider has capacity, CTO's routing switches and COO resumes from the last checkpoint. (4) No cold restart — work continues from where it stopped, never from scratch.

**Implication:** Checkpoint-and-resume is a code-level infrastructure concern, not an agent-level decision. The engine must be designed so that every interruptible operation can be paused and resumed without data loss.

## error handling
Task failures follow a three-tier escalation: retry → degrade → escalate.

**Meaning:** Auto-retry up to 2 times for transient errors (network, rate limits). If retries fail, COO decides whether to reassign to another subagent or simplify the approach. If degradation also fails, COO escalates to CEO who decides to skip, adjust, or pause. Major impacts go through AutonomyGate to the user.

**Implication:** Every failure is recorded in the self-learning system to avoid repeating the same mistakes.

## heartbeat
The engine runs a configurable heartbeat loop so the system operates autonomously between user interactions.

**Meaning:** At each heartbeat interval (default hourly, user-configurable), COO checks and advances task progress, CFO runs financial health checks, CRO scans for new opportunities. Actions produced by heartbeat follow autonomy tiers: auto-execute for low-risk, queue for approval on high-risk. While the user is offline, only low-risk operations proceed; high-risk actions wait in a queue for the user's next session.

**Implication:** The user can disable heartbeat entirely for passive mode. Heartbeat is what makes Kompany a living company rather than a command-response tool.

## daemon process
One server process per data directory runs the engine 24/7; the discovery file is the lock and launchd keeps it alive.

**Meaning:** The ticker lives inside the engine's background workers (started by `engine.start()`, Watchdog-style), so any host that boots the server — the Tauri sidecar or `kompany daemon run` — ticks for free. `<data_dir>/server.json` (port, pid, source) is the single-server lock: `kompany daemon run` refuses to start when a healthy server already owns it, and the desktop app attaches its WebView to a discovered healthy server instead of spawning a second sidecar (and never kills a server it didn't spawn). `kompany daemon install` writes `~/Library/LaunchAgents/com.kompany.daemon.plist` (KeepAlive, RunAtLoad, `KOMPANY_DATA_DIR` pinned at install time, logs to `<data_dir>/logs/daemon.{out,err}.log`), preferring the server binary bundled in the desktop app and falling back to the current interpreter; `uninstall` boots it out and removes the plist. macOS-only for now; other platforms run `kompany daemon run` under their own supervisor.

**Implication:** Exactly one engine ever ticks — MCP proxy, panel SSE, and daemon always talk to the same process, with no second lock mechanism. Daemon process management is deliberately CLI-only; tick observability joins the existing status/observability operations on all interfaces.

## deployment
Initially runs as a local long-running process; containerized cloud deployment deferred to multi-tenant phase.

**Meaning:** `kompany heartbeat-loop` starts a background heartbeat scheduler; `kompany serve` boots the FastAPI server + cyberpunk web UI (see `web_ui/`). Users interact via CLI / API / SDK / MCP / Web locally. Process crash triggers automatic restart and checkpoint recovery. No Docker needed at single-user stage — it adds complexity without benefit. Supports systemd/launchd registration for auto-start and crash recovery. Containerization and PostgreSQL migration happen together when multi-tenancy is needed.

**Implication:** Keep deployment simple. The system must be resilient to restarts through checkpoint-and-resume, not through infrastructure complexity.

Production receives only GitHub-built releases (Stage C, 2026-09-05): `main` is branch-protected; the manual `Release` workflow never pushes to `main`, stamps `kompany/release.json` into the wheel, publishes a sha256 manifest with a `release_digest` and signed build provenance. `core/release_info.py` reads the stamp (`release.source` on `/version`, `status`, `doctor`) and records the first release run per data dir; a later boot from a source checkout or local build on that data dir files one `deployment_drift` health event and fails the doctor Build node. Updates are one action (`core/updater/`): verified wheels → fresh venv under `<data_dir>/releases/<v>` → backup → `releases/current` flip → supervisor restart → doctor-gated automatic rollback; `manual` or `automatic_when_idle`; `ops/bootstrap_release.sh` migrates a checkout install once. The generated systemd unit is hardened (`ProtectSystem=strict` + `ReadWritePaths` = data dir and home, no new privileges, empty capabilities, `UMask=0077`), so a root-owned release under `/opt` is not writable by the daemon.

## ownership layers
Four layers, four writers: Immutable Core (GitHub release, read-only to the daemon), Vendor Pro (entry-point plugins pinned by the release manifest), Customer evolution (`<data_dir>/extensions/` + tables `extensions` / `extension_runs`, written only by the founder), Proposal workspaces (`self_update/repo`, never imported).

**Meaning:** A vendor release replaces layers 1–2 and never touches layer 3; a customer's extension is blocked (not deleted) when its `core_api` range excludes the new Core, and unblocks itself when compatible again. Extensions run out of process (`core/extensions/worker.py`) with manifest-declared capabilities only; activation needs founder approval. See [plugin-contract.md](plugin-contract.md#customer-extensions--the-four-layer-model-2026-09-05).

**Implication:** "Update Core" and "the customer's own work" are independent operations; neither can undo the other.

## multi-tenancy
Multi-user support is deferred but architecturally unblocked.

**Meaning:** Current design is single-user, single-company. Each company already uses its own SQLite database file, which is natural tenant isolation. No global singletons or hardcoded paths — KompanyEngine accepts configuration at instantiation. Real multi-tenancy (user registration, authentication, billing) is deferred to a later phase.

**Implication:** Priority is making the single-user experience exceptional. Do not introduce multi-tenant complexity prematurely, but avoid design decisions that would block it later.

## backup
Automatic two-layer backup: local snapshots and optional remote storage.

**Meaning:** Local: engine copies the SQLite file as a timestamped snapshot on each heartbeat, retaining the most recent N copies (default 7 days), auto-cleaning older ones. Remote: user-configurable remote storage (S3, Google Drive, Dropbox) via adapter pattern, uploaded periodically by heartbeat. Backup scope: entire SQLite database (ledger, projects, memories, audit log, checkpoints) + soul files + user configuration. LLM provider credentials are excluded — user manages those separately. Restore via `kompany restore <backup id>` (flags `--after-failed-restore`, `--keep-current`, `--config`, `--json`), writing the backup into the same database file in one transaction (not replacing the file) and resuming from checkpoint on restart. All backup logic is pure code, no LLM dependency.

**Implication:** Backup is infrastructure-level, same tier as checkpoint-and-resume. Must work even when LLM quota is exhausted.

## security posture
The REST API is loopback-first with a mandatory token gate anywhere else.

**Meaning:** (1) `interfaces/api_guard.py` wraps every request: browser cross-origin requests (mismatched `Origin`) are refused, and when `web_dashboard_token` is set every route requires the token except the exact paths in `TOKEN_EXEMPT_PATHS`: `/health`, `/onboarding/ping`, the `/dashboard` login flow, `/remote/command` (own bearer) and `/intake` (own token). The token is accepted via Bearer header, `?token=`, or the `/dashboard/login` session cookie (30-day default; `GET /dashboard/session?token=` exchanges a token for the cookie in one hop for the desktop shell). (2) `run_server` / `kompany serve` refuse a non-loopback bind without a token unless `KOMPANY_ALLOW_OPEN_BIND=1`; `KOMPANY_ALLOWED_HOSTS` optionally allowlists Host headers (exact names; a broken list refuses to start). Without a token, only local host names and the listed names are answered, a listed non-local name refuses to start unless `KOMPANY_ALLOW_OPEN_BIND=1`, and any of these turns local approval without login off; a token is needed behind any proxy. (3) LLM-controlled fetches (`web_fetch`, `browser_navigate`) pass an SSRF guard (`core/agent_tools/net_guard.py`): public hosts only, redirects re-checked hop by hop. (4) LLM-controlled subprocesses (`run_shell`, browser node scripts) get a scrubbed environment (`core/harness/env_scrub.py`) — no API keys, vault key or tokens inherited. (5) Remote bearer tokens compare in constant time; remote-backup bundles are staged as 0600 files inside the data dir, never `/tmp`. (6) CLI-provider children (`claude`, `opencode`) run with `llm/cli_env.py`: only their own auth variables, no nested-harness markers, own process session, 120 s default timeout with the child's last output in the error; `kompany-mcp` exits when its launching session dies (orphan watchdog). (7) Host allowlist defaults to the concrete bind address when one is given. (8) Deployment identity: a GitHub-built release stamps itself into the wheel and into the data dir on first run; any later boot from non-release code on that data dir raises a `deployment_drift` health event and a failing doctor node (`core/release_info.py`), and the systemd unit keeps the installed release read-only to the daemon. (10) Stranded-task recovery (`core/watchdog_parts/scanning.py::recover_stranded`): a dead run is requeued up to `task_max_stranded_retries` times before the task is `blocked` with a `retry_exhausted` reason; `engine.task_retry` is the founder/CEO override on all four surfaces. (9) Installation role (`core/installation_role.py`): a root-owned file the daemon cannot write decides whether approving a self-update pushes a branch + opens a PR (trusted `maintainer`) or only exports a patch (everyone else); pushes go only to allowlisted Core/Pro origins on `self-update/*` branches with a GitHub App installation token (PATs refused), and every decision is audited (`core/self_update/promotion.py`). (11) Login, chat and vault settings (`PROTECTED_CREDENTIALS`, which includes `telegram_bot_token`, and the vault key) change only through the dashboard login, the CLI or the in-process SDK; `api` and `dashboard-local` are refused (`core/approval_identity.refusal`), so the first dashboard token is set in the terminal or in `config.yaml`. The check runs inside the write transaction (`engine_parts/surfaces.py::_protected_change`); a failure inside that transaction also puts the running settings back. The Telegram connect route goes through it. Backup restore needs the same right for every snapshot, and the SDK never restores (`core/restore_cli.refusal_for_entrance("sdk")` raises before any file is touched; use `kompany restore`). `core/data_folder.py` keeps one lock and one restore counter per data folder (identified by device and inode, else the resolved path) for the whole process: protected changes, restores and the opening of an engine's database share the lock, and an engine object opened before a restore refuses protected changes and restores (`EngineOutdated`); in the thread that runs a restore, opening an engine for the folder, protected changes and a second restore are refused at once (`RestoreRunning`). A refusal whose audit row cannot be written stands and is only logged. `config/workspaces.py::set_active` and `create` write `.local-approval-needs-login` into the workspace's folder (refusing the switch when they cannot); `_local_mode_refusal` refuses `dashboard-local` approvals while it exists. A restore keeps `dashboard_token_seen` and answers `restart_required`: loaded settings are not re-read. Restore (`core/restore_cli.py`: `restore_from_command_line`, and `restore_in_running_engine` for the dashboard; `state/backup.py::prepare_restore` makes the copy in `.kompany-restore/`) is all or nothing; `KompanyEngine.restore_backup` always refuses. Its key check is one function (`key_check`): it fails only when there are stored credentials and none opens. The dashboard route waits once, up to `MAINTENANCE_WAIT` = 30 s, for the running tick (`Ticker.drain`) and the requests; a refused attempt is dead (`maintenance.begin_copy`), and only the workers that stopped are started again, without the start-up reconciliation. Every process holds a shared `flock` on `.kompany.lock` from its first touch of the folder (`Database(...)`, `load_effective_settings`, `kompany-mcp-http`) until it ends (`DataFolder.hold`; waits up to `HOLD_WAIT` = 60 s while another process holds it alone; the first holder removes leftover `kompany.db.restore-*` copies). A restore converts it to exclusive (`DataFolder.exclusive`, `FolderInUse` naming the processes), waits until no registered `Database` of the process has an open transaction without holding their locks (`DataFolder.quiet`, `QUIET_WAIT` = 30 s, then `FolderBusy`), holds all of them and closes their connections, then `state/exclusive_check.py::hold_exclusive` takes SQLite's exclusive lock (`locking_mode=EXCLUSIVE` + `BEGIN EXCLUSIVE`; fails while any other connection is open in WAL mode) and checks the process list (`/proc/*/fd` + `/proc/locks`, `lsof` on macOS; `found`/`none`/`unknown`, a restore goes on with `unknown`). Under that held connection: prepare the 0600 copy, key check, automatic backup and its audit row (through the held connection), seen note and `backup.restored` row into the copy (no live event), online backup into the held connection. After the commit the answer is `restored: true`; later failures go into `after_restore_error`; the restore counter and the live event come only then. The rebind takes no setting from the restored vault into the running engine. Stores that write several statements use `Database.write_transaction()` (never `with db.conn`). A `Database` made before `fork()` raises `ForkedDatabaseError` in the child: open a new one there. `Database(..., shared=False)` is for private files. Before the automatic backup, the copy's vault must open with the live key (`state/vault_check.py::vault_opens_with`: all rows decrypt; without rows the sidecar's `vault_key_fingerprint` decides); otherwise `BackupUnderOtherKey`, audit row `backup.restore_refused`, nothing else changes. (12) Vault key rotation (`engine_parts/surfaces.py::rotate_credential_key`, `state/vault_rotation.py`) changes the stored key with the vault: under the folder lock and an `flock` on `.vault-master.key.lock` it writes `.old` and `.new` beside the key file, updates the keychain entry when it holds the current key (read back), re-encrypts the rows and stores the key's fingerprint (`company_config.vault_key_fingerprint`, an HMAC, never the key) and the audit row in one transaction, then replaces the key file; failures before the commit are undone, a failed replace re-encrypts back. Every engine start finishes or undoes a cut-off rotation before it reads the key (`finish_unfinished_rotation`) and reads the key under the same `flock`. Vault writes check the fingerprint in their transaction, so a process still holding the old key cannot write values nobody can read. A key from `KOMPANY_VAULT_KEY` (source `given`) is refused.

**Implication:** "localhost-trust" no longer means "any local website can drive the engine". Deployments beyond loopback are authenticated by construction; opting out is an explicit, auditable env flag. Security audit 2026-09-04.

**Shell network:** `run_shell` runs without network (`core/harness/offline.py`: seccomp on Linux, `sandbox-exec` on macOS; refused where neither exists). Loopback is closed too, because the engine's own API and the signed-in browser listen there. A command that needs the network goes through `shell.run_online`, one founder approval per command. The disk is not sandboxed.
