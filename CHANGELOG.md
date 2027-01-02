# Changelog

All notable changes to Kompany are documented here.

## [Unreleased]

### Added
- **Plugin contract 1.6.0: Tools can queue outward actions, Integrations bind to engine services, and outward executors receive structured payloads with a `ToolContext`.** `ToolContext.outward` (an `OutwardHandle`, `None` when the host has no outward lane) exposes `enqueue(channel, text, *, payload=None, action_class, deliverable_class, side_effect, estimated_cost_usd, source, idempotency_key)` over `channels.outbox.enqueue_outward`; re-enqueueing a live `idempotency_key` returns the existing row. `Integration.bind(services)` is called once per engine load after discovery with the same `ToolContext` a Tool receives; the default is a no-op and a failure is audited as `plugin.bind_failed` without blocking boot. The outward queue gains an optional JSON `payload` column carried through to `OutwardExecutor.execute`, which receives a second `ToolContext` argument when its `execute` accepts one; existing one-argument executors and plain-text rows work unchanged. The lane still resolves auto/gated and runs pre-flight before any executor call. Plugin contract 1.5.0 to 1.6.0, additive.

## [0.1.42] - 2026-12-31

### Added
- **Reverse a ledger row in full or in part: `kompany reverse <ledger_id> [amount] --reason "<why>" [--replaced-by <receipt> ...]`.** The original row stays; a reversal row of the opposite sign, the same category and project, points at it (`reverses_id`). Several reversals of one row add up to at most the original amount, and cards still waiting for approval count. A reversal is never reversed itself. The card needs a founder approval; approving checks every limit again inside the write transaction, and one card books at most once. Receipts named with `--replaced-by` must already be booked with `paid-expense`, on any project, and must stand on their own; repeat the option for several. A founder-paid expense is reversed together with its `founder_advance` row by the same amount, and the debt never falls below 0. A reversal counts in the month of the row it reverses; the founder report and the diary list it on its own booking date. A partial amount must be in whole cents; the whole rest of a row may carry a fraction of a cent (AI costs do). The command line shows exact amounts.
- **Pay the founder back in cash: `kompany repay-founder <amount> --reference <bank transfer reference> [--occurred-at <iso time>]`.** The command files a founder approval; when approved, a negative `founder_advance` row without a project lowers both the company balance and the debt, and never touches a project envelope. A repayment is never more than the open debt; repayments still waiting for approval count. One reference is booked only once; spaces around it, letter case and a leading `repay:` are ignored. The amount must be in whole cents and `--occurred-at` more than one day ahead is refused. Repayments never count as spending or burn rate.
- **A receipt can be booked again only after its booking was reversed to zero.** `kompany paid-expense` then writes a new row that points at the reversed one (`rebooks_id`). A refund reversed to zero can likewise be booked again under the same key.
- **The ledger stores reversal and rebooking links.** New columns `reverses_id` and `rebooks_id` with unique indexes; the migration runs automatically at start, can run twice, and leaves existing rows unchanged.
- **`kompany merge` keeps ledger links on their rows.** `reverses_id` and `rebooks_id` follow their row to its new id; waiting reversal and paid-expense cards, and resolved card payloads, name the new ids. The merge refuses and changes nothing when the original of a reversal is not in the merge, when both sides together reversed or refunded more than the row, or when both sides booked the same receipt again. Ledger rows that differ only by project or external id, and identical twin rows, keep their own links.

### Changed
- **On macOS and Windows, 0.1.42 has not been run yet; the 0.1.41 limits stay.** On macOS all restores (the panel, `kompany restore` and both rescue options), all vault key rotations (`kompany vault rotate-key`) and an import into a folder that already has a database are refused; export and an import into a new folder work. The way out on a Mac is: export first, then import into a new folder. Before upgrading Kompany on the MacBook, stop Kompany and copy the whole data folder (only its owner can read it), because 0.1.42 has not been run on macOS and the limits stay.
- **`kompany paid-expense --receipt` books one receipt at most once, on any project.** Every leading `paid:` is dropped (any letter case), and a receipt already booked on another project or under an old `paid:paid:` key is refused, as is a waiting card for the same receipt. Amounts must be in whole cents; a card filed before this change with a fraction of a cent is refused in plain words and books nothing.
- **Amounts are whole cents.** `paid-expense`, `repay-founder` and partial reversals refuse a fraction of a cent. A date more than one day ahead is refused with `--occurred-at` for `revenue`, `paid-expense` and `repay-founder`.
- **An approval that books nothing ends in an error, and the card goes back to the inbox.** The reason is written in the card's thread; the card keeps its work and waits again as pending, without old snooze fields. The dashboard and API answer HTTP 409 with the reason (`Nothing was booked: ...`), and the command line exits non-zero. This covers paid expenses, ledger reversals and founder repayments.
- **The dashboard shows the engine's reason for a 409 approval** instead of a bare status line.

### Fixed
- A malformed paid-expense card with a bad amount books nothing, leaves the card pending with the reason and writes the `approval_effect.nothing_booked` audit row, instead of raising an error and staying approved.
- Two simultaneous `paid-expense` requests for one receipt, also under different spellings or projects, file one card.
- Negative income refunds and their reversals stay on the income side in spend, burn rate and project summaries; activity replay nets a partial reversal and hides a fully reversed AI-cost line.
- Old receipt keys written with another letter case or spaces after `paid:` (`paid:PAID:<id>`, `paid:paid: <id>`, tripled keys) are recognised when checking whether a receipt is already booked.

## [0.1.41] - 2026-12-31

### Changed
- **From 0.1.41 the SDK can no longer restore a backup; use `kompany restore` on the command line.** `Kompany().restore_backup` raises at once and touches no file: no copy, no mark, no lock. The error names the command and says to stop every Kompany program first. This replaces the 0.1.40 note that a restore needs the dashboard login, the command line or the SDK: it now needs the dashboard login or the command line. The logged-in dashboard still restores a healthy database on Linux. Only the command line works for a damaged live database and for the two rescues, `--after-failed-restore` and `--keep-current`. On macOS and Windows every restore is refused for now, the command line included, until it has been tested there.
- **On macOS, 0.1.41 refuses all restores (the panel, `kompany restore` and both rescue options), all vault key rotations and an import into a folder that already has a database** until these have been verified there; export and an import into a new folder are not blocked. The way out on a Mac is: export first, then import into a new folder. Before upgrading Kompany on the MacBook, stop Kompany and copy the whole data folder (only its owner can read it), because 0.1.41 on Mac cannot restore backups.
- **Restoring a backup: `kompany restore <backup id>` with Kompany stopped, or the logged-in dashboard.** The command first copies the database files as they are into `backups/raw-<time>/` (with a SHA-256 list; these copies are not removed automatically and do not appear among the backups), then holds the database alone, makes and checks the automatic backup, writes the mark `.kompany-restore-pending.json`, checks from another process that its lock holds, writes the backup into the same database file in one transaction, checks it and only then releases the lock. The dashboard restore (`POST /backups/{id}/restore`, Linux) puts the engine into a maintenance state first (new requests get 503 until the restart) and does the same without the raw copy. It waits up to 30 seconds for running agent work and requests together; after that it is refused with the reason, the work goes on and is not started a second time, and the refused restore never runs later. The Python SDK (`Kompany().restore_backup`) and MCP refuse and name the command; 0.1.40 allowed the SDK. If a restore is cut off, every start checks the mark first: when no restore of the chain reached the database, the data is unchanged; when the restore was written but the database changed since, Kompany does not start by itself and names `kompany restore <automatic backup> --after-failed-restore`, which first keeps a checked backup of the database as it is now, or `kompany restore --keep-current`, which keeps the database as it is after a typed confirmation. Stored credentials that do not open with the current key do not stop a start, a rescue or `--keep-current` as long as at least one opens: they are named in the answer and in `kompany doctor`, only the features that use them report an error, and `kompany credential-set <name>` sets them again. A failed automatic backup is a plain refusal; a confirmation sentence typed at a terminal is needed to restore over a live database that fails SQLite's check (a wrong key whose stored credentials do not open is a plain refusal before anything is written; a rescue keeps its raw files in `backups/corrupt-<time>/` instead), when a rescue's mark cannot be read, and for `--keep-current`; a missing or empty live database and a broken file header are refused and left as they are. Do not go back to 0.1.40 while the mark exists. On macOS and Windows restoring is refused until it has been verified there.
- **After a restore, the running Kompany approves nothing, changes no protected setting and sends nothing** until it is restarted: nothing leaves the machine until it is restarted: model providers, Telegram, e-mail (sending and fetching), webhooks, the agents' web, browser and shell tools, agent MCP servers, agent programs, extensions, remote backup, self-update and the update check. Checks on the same computer (127.0.0.1) go on; the dashboard, `kompany doctor` and the status show it.
- **New data folders are created readable only by their owner (0700), new databases 0600.** Existing ones are not changed; `kompany doctor` shows the commands.
- **After a restore, restart Kompany before you rely on any restored setting.** The running engine no longer takes settings from the restored vault, not even into settings that were empty: the dashboard token, the Telegram bot and chat ids, the mobile token and also the provider keys count only after the restart. Example: restoring a backup into a fresh install leaves the provider key empty until Kompany is restarted, so LLM calls fail until then. The restore answer says so.
- **A Kompany object made before `fork()` cannot be used in the child process**; open the engine again in the child.
- **A new or switched workspace needs a login before anything is approved in it.** Creating or switching to a workspace writes a note into its folder and into the folder its `config.yaml` redirects to (`data_dir`); the approval check looks at the registered folder and the folder really used, so a redirect added later opens no way. Until a dashboard login is set up there, a browser on this machine without a login can approve nothing in that workspace, and the card says how to set up the login. This also applies after switching back to the first workspace.
- **A login on this computer counts for every workspace.** If any registered workspace has a login set, or a note that one was seen, or the start settings contain a dashboard token, every registered workspace needs a login for approvals, new ones too. Kompany checks this at every start and whenever a login is set, remembers it in a small file next to the workspace list (`.kompany-login-seen.json`, readable only by your user, without any token), and writes one audit row. A workspace that cannot be checked (folder missing or not mounted, database unreadable) counts as unknown, never as "no login": approvals without a login are refused until it is clear, and the text names the folder and the ways out (mount it, set a login, or remove it from the list). A workspace list that exists but cannot be read, has a wrong shape or names an active workspace that is not in it also refuses approvals without a login, with the reason; logging in and setting up the login in the terminal still work. A computer where no login was ever set keeps local approval as before, and doctor reminds you to set one. A 0.1.40 program running in another workspace does not know these notes. Windows was only simulated in the tests (no Windows machine or CI runs them; on Linux the simulation uses the `O_EXCL` fallback lock, not the Windows `msvcrt` path).
- Creating a workspace either works completely or registers nothing. A failed Telegram `getMe` no longer shows the exception text (it could contain the token).
- **The Telegram bot token is a protected setting.** `telegram_bot_token` changes only through the dashboard login, the command line or the SDK, like the chat ids; `POST /integrations/telegram/connect` needs the dashboard login when it changes the bot. Connecting again with the same bot and the same chat list needs no login and writes no setting. Restores and key rotations follow the same rule as before.

### Fixed
- **The vault key is rotated only on the command line, with Kompany stopped: `kompany vault rotate-key`.** The data decides which key is used: the database records the fingerprint of its key, and every key that was ever live stays in the key ring `.vault-keyring.json` (0600). `kompany credential-rotate-key`, the dashboard, the API, the SDK and MCP no longer rotate and name the command. `kompany vault status` and `kompany vault repair` work when the engine cannot start. A new key is made only for a truly new installation. (Details in the guide; the rest of the key work follows.)
- **A key from `KOMPANY_VAULT_KEY` is not rotated.** Kompany cannot change the environment, so the rotation is refused in plain words and nothing changes; the guide describes how to rotate such a key.
- A database write whose final commit fails is rolled back instead of staying open.
- **A restore succeeds completely or leaves your data as it was.** The snapshot is copied into `.kompany-restore/` in the data folder (readable only by your user), checked and brought to the current schema, and then written into the live database in one SQLite transaction while the restore holds the database alone; a failure or a crash before that leaves the data as it was. Refusals before the automatic backup change nothing at all; a failure after it says that your data is unchanged and that an additional backup was made. Once the swap is committed the answer is "restored", and a step that fails after it is reported separately ("restored; restart Kompany; this step failed: ..."). The note that a dashboard token was set and the `backup.restored` audit row are part of the restored content from the first moment; the live `backup.restored` event is sent only after the swap. A snapshot with a non-empty `-wal` file next to it is refused. Leftover copies of a cut-off restore are removed at the next start.
- **A backup or bundle whose stored credentials would not open is refused before it is written.** This covers `kompany restore`, the dashboard restore, `kompany import` and the remote restore. New backups record a fingerprint of the vault key (an HMAC, never the key) in their `.json` file. Every stored credential is decrypted with the key that will be used afterwards; the answer says which case it is: made under another key (none opens), damaged or mixed (some do not open; named, never their values), or an empty vault with the fingerprint of another key. A refused restore changes your data in no way and notes the refusal in the audit log; a refused import changes nothing. An import that brings another key than the folder's own is refused when the folder has stored credentials or backups; into an empty folder the bundle's key is taken. Leftovers of an earlier, cut-off restore are no longer removed by the next restore but at the next start.
- **A restore holds the data folder and the database alone.** Every Kompany process (engine, desktop app, commands, MCP servers, `load_effective_settings`, and the remote MCP service `kompany-mcp-http`) holds a shared lock on `.kompany.lock` from its start until it ends. A restore is refused, naming the programs it can find, while another one holds it: so a restore from the dashboard is refused while `kompany-mcp-http` runs, stop it first. Programs that do not know the lock file (an older Kompany, the `sqlite3` shell) are found by SQLite itself (the restore takes SQLite's exclusive lock and keeps it until the swap is committed) and by the list of processes (`/proc`); where some processes cannot be read, the restore goes on, because SQLite's lock keeps other writers out, and says that other programs could not be checked. All of this is Linux: on macOS and Windows every restore is refused for now. A program that starts during a restore waits up to 60 seconds and then reads everything anew. In the same process, a restore waits for writes half way (up to 30 seconds, without blocking them) and then holds every connection; a write is never cut in two. A busy database is a plain refusal (409 in the API). Where file locks do not work, the log, `kompany doctor` and the restore answer say so.

## [0.1.40] - 2026-12-29

### Changed
- **The first dashboard login is set up in the terminal.** Login, chat and vault settings (`web_dashboard_token`, `mobile_remote_token`, `telegram_chat_id`, `telegram_allowed_chat_ids` and the vault key) change only through the dashboard login, the command line (`kompany credential-set`, `credential-delete`, `credential-rotate-key`) or the Python SDK. While no login is configured, `POST /credentials`, `DELETE /credentials/{name}` and `POST /credentials/rotate-key` refuse them, also for a browser on the same machine and also when a token was set before and is missing now; set the first token with `kompany credential-set web_dashboard_token` or `web_dashboard_token` in `config.yaml`, as before. Token callers (`Authorization: Bearer` or `?token=`) can no longer change these settings; use the dashboard login or the terminal. Other credentials work as before.
- **Changing the Telegram chat list needs the dashboard login.** This applies to the Telegram card in Settings (`POST /integrations/telegram/connect`); connecting the bot with an unchanged chat list does not need it.
- **Restoring a backup needs the dashboard login, `kompany restore` or the SDK.** Token callers, a browser without login, MCP and Telegram are refused for every backup. After a restore the engine or the app must be restarted: settings already loaded, such as the dashboard token and the Telegram chat ids, keep their old values until then. The answer of the restore says so (`restart_required`). A restore keeps the note that a dashboard token was set.
- **Every change and refusal of these settings is audited** with the setting's name and the entrance, never a value. When the database cannot be written at that moment (for example during a failed restore), the refusal still stands and only the log records it. The check runs where the value is written; a change that fails inside its write transaction is rolled back, also in the running settings. Within one process and one data folder, changes of these settings and restores run one after the other, also through different engine objects; an engine object opened before a restore refuses them afterwards and must be opened again, and in the thread that runs a restore they are refused at once. One data folder means one directory, also under another spelling (a link, or a different case on a case-insensitive file system).
- **Refusals are shown in plain words** in the board's settings and when deleting a credential on the settings page, instead of "403 Forbidden".

### Upgrade notes
- **Set a dashboard token** if you have not: create a token of at least 32 characters, run `kompany credential-set web_dashboard_token` for the engine's data folder (or put `web_dashboard_token: <token>` in `config.yaml`, readable only by your user), restart the engine or the app, and log in once.
- **Scripts that changed the dashboard token, the mobile token, the Telegram chat ids or the vault key, or restored backups, through the API with a token or through MCP stop working.** Use the dashboard login or the command line.
- **Stop the engine before `kompany restore`.** Only changes of login, chat and vault settings and restores within one process and one data folder are ordered; ordinary writes and other programs on the same data folder are not.
- **Rotating the vault key does not update `KOMPANY_VAULT_KEY` or the key file `.vault-master.key`.** Put the new key there yourself before the next start, or the engine cannot read the vault.
- Installations with a login keep working as before: the token, the login sessions and the command line stay valid. No table or column changed; going back to 0.1.39 needs no database step.

## [0.1.39] - 2026-12-28

### Changed
- **Approvals record the real approver.** Every approval, rejection, packet execution, delivery release, tool policy change and remote command carries the entrance it came through (`dashboard`, `cli`, `api`, `mcp`, `sdk`, `telegram`, or an automatic approver), stored in `resolved_by` and the audit log; nothing falls back to the founder, and the storage layer needs the name too. The engine decides what each entrance may do (`core/approval_identity.py`); refusals write an `approval.refused` audit row and leave the card as it was. The ledger keeps its founder marker unchanged.
- **Where cards are approved.** The dashboard and the desktop app with the login cookie approve as before. REST calls with a Bearer header or `?token=`, MCP (stdio, `/mcp/tool` and remote commands) and the Python SDK can no longer approve cards, continue a waiting session or loosen a tool policy; MCP can also no longer change the Telegram chat ids, the dashboard or mobile tokens or the vault key. Rejecting, tightening and reading stay open. Telegram continues waiting sessions from an allowed chat as before. The auto-approve policy approves only tool actions, the system resolves only system alerts.
- **Command line approval names who acts for the founder.** `kompany approve <id>`, `kompany approval approve <id>`, loosening with `kompany set-tool-policy` and GO for a waiting session with `kompany directive` need `--as <role> --owner-words-file <file>`; the action is recorded as that role for the founder, verbal and unsigned, and pages show it that way. This is a record of what someone states, not a check. Loosening a policy this way notifies the founder; `kompany tool-policy-loosened` and `kompany tool-policy-undo <role> <tool>` (also `GET /tools/policies/loosened`, `POST /tools/policies/undo-loosening`) list and undo such loosenings. One role and one tool at a time; wildcards are refused.
- **New users and desktop users set up a login before they approve most cards.** Without a dashboard token, a browser on the same machine may approve only `system_alert`, `glossary_review`, `directive_execution`, `delivery_approval`, `override`, and `project_create` with a budget of 0; it is recorded as "approved locally without login". Other cards, executing an approved packet, releasing a delivery, GO for a waiting session and loosening a policy wait for a login, and the card says how to set one up: create a token of at least 32 characters, put `web_dashboard_token: <token>` in `config.yaml` in the engine's data folder (readable only by your user) or run `kompany credential-set web_dashboard_token` for that folder, restart the engine or the app, and log in once. Direct directives and project execution start work without an approval card, with or without a login.
- **Without a dashboard token the API answers only local host names** (`127.0.0.1`, `localhost`, `[::1]`) and names listed in `KOMPANY_ALLOWED_HOSTS`; other requests get 421.
- **`kompany-mcp-http` offers only read tools and never opens the database.** It serves a fixed list of read tools; any other tool, also one added to the engine later, stays closed until it is added on purpose. Calls go to the running engine; when the engine cannot be reached the call fails.

- **Starting an approved packet and releasing a delivery need the dashboard login.** The board lists approved packets and deliveries that wait, with a "Start packet" and a "Release delivery" button. On the command line, `kompany execute-packet` and `kompany release-delivery` need `--as <role> --owner-words-file <file>`, and the founder's words must name the card; words given for the approval do not count. Token callers (also with a cookie), the SDK, MCP, Telegram, the automatic approvers and a local browser without login are refused. This is a record of what someone states on the command line, not a check of it.
- **Remote read tools write nothing.** `kompany-mcp-http` calls the doctor, the observability snapshot and the persona state without saving anything; the local commands still save their reports.
- **Approval details show what happened to a run** in plain words: started and no result yet, finished, failed, unknown, or started or executed before the upgrade (`kompany approval show`, the board).

- **Login sessions can be ended everywhere.** The login cookie is signed with the token and a random secret kept on the server, so it cannot be computed from the token alone. The "Log out everywhere" button in Settings (dashboard login) and `kompany dashboard-logout-everywhere --as <role> --owner-words-file <file>` replace that secret and end every session; other entrances are refused. If the secret cannot be read, no cookie is valid and the login says so; a damaged secret is replaced, which ends all sessions. After restoring an old backup, log out everywhere again. A token holder can still log in through the form; passkeys are a later step.

### Fixed
- **An approval, its identity and its audit row are stored together.** A card is never approved without the record of who approved it; a second approval of an approved card adds no second approver. A tool policy change is judged against the policy it actually replaces. Payload updates merge in the database, so no writer drops another's keys.
- **A dashboard token kept in the vault counts** at start, when it is set and in the start check for outside host names.
- **A request that carries a token is recorded as a token caller** also when no dashboard token is configured. Acknowledging a system alert over HTTP records who asked.
- **An approved decision packet runs once.** A second execution, in a row or at the same moment, is refused; a run that failed or stopped keeps its claim, and the card says that a new card is needed. A delivery is released once.

### Upgrade notes
- **Some installations refuse to start after the upgrade.** `KOMPANY_ALLOWED_HOSTS` with a wildcard, an entry starting with a dot or an empty entry stops the server: list exact host names separated by commas. Without a dashboard token, a `KOMPANY_ALLOWED_HOSTS` entry that names another host also stops it: set `WEB_DASHBOARD_TOKEN` (or `web_dashboard_token` in `config.yaml`); a token is needed behind any proxy. Set `KOMPANY_ALLOW_OPEN_BIND=1` only if the proxy in front itself checks who calls.
- **`kompany-mcp-http` refuses to start** when its version differs from the engine's or the engine cannot be reached, and files a system alert. Upgrade it together with the engine and restart only this service.
- **Scripts that approved through the API with a token, through MCP, the SDK or plain `kompany approve` stop working.** Approve in the dashboard, or use the command line form with `--as` and `--owner-words-file`.
- **A `web_dashboard_token` entry in `config.yaml` is read now**, but only when neither `WEB_DASHBOARD_TOKEN` nor the vault holds a token. An old entry left in the file does not replace the token in use; the start says that the entry is ignored and should be removed.
- **Packets approved before this version:** at start, a packet whose audit log or project shows that it already ran is marked "started or executed before the upgrade, look at the project first" and does not run again. A packet whose history cannot tell, or whose project names only the packet and not the card, is marked unknown and needs a new approval. Do not start a packet a second time after a timeout or an error; look at its project first.
- **Scripts that started packets or released deliveries with a token, the SDK or plain commands stop working.** Use the board buttons, or the command line form with `--as` and words that name the card.
- **Stop or upgrade every other program that opens the same data folder** before starting this version: older engines, an older `kompany-mcp-http`, or older `kompany`/`kompany-mcp` installs in other virtual environments do not know the run-once claim or the approval rules. Then check that no process of an older version is left.
- **Everybody logs in once after the upgrade**: cookies from before carry no server secret and are refused. The desktop app logs in again by itself.
- Going back to the previous version needs no database step: no table or column changed. Cards approved meanwhile keep the new `resolved_by` values, which the previous version shows as plain text. **Before going back, stop the engine, run `kompany approval executed` (read-only; `--json` for a file) and keep the list:** older versions do not know the run-once claim, so do not execute those decision packets or release those deliveries again there.

## [0.1.38] - 2026-12-26

### Added
- **A workflow step can end the run when there is nothing to work on** (#199). A `python_callable` step raises `kompany.plugins.NoData` with a reason; the run stops at that step, so no later step runs and no model is called without input. The run returns `status: no_data`, `ok: false`, `no_data_at` and `reason`, is audited as `workflow.no_data` (never `workflow.completed`), the scheduled-run row stores `no_data` with the reason, and `kompany workflows run` prints it. A failed read stays an ordinary exception and is reported as `failed`. New read-only `ExecutorContext.read_episode(project_id)` lets a step load a project's stored episode and pass real records to the next prompt. Plugin contract 1.4.0 to 1.5.0, additive (#203).

## [0.1.37] - 2026-12-25

### Added
- **An expense that is already paid can always be booked.** `kompany paid-expense` files a founder approval that may take the project envelope and the company balance below zero, because the money is already gone. With `--by-founder` it also records what the company owes the founder (`founder_advance`), which is never income or revenue; `kompany budgets` shows the total. One receipt is booked once per project. MCP callers and automatic approval cannot approve it, and `kompany spend` keeps the envelope limit (#183).

### Changed
- **Agent shell commands run without network by default.** `run_shell` closes networking for the command and everything it starts, local ports included (seccomp on Linux, `sandbox-exec` on macOS). Where neither exists, such as Windows, it refuses to run. A command that needs the network goes through the new `shell.run_online` tool, with one founder approval per command (#200).

### Fixed
- **Soul cycle limits hold in code, on every run of the task** (#141). The limits and the cycle prompt now survive every status change, so an automatic retry keeps them. A cycle task that has lost its limits, or limits that arrive without a task, is refused (`cycle_controls_missing`, `cycle_task_missing`). `max_comments_per_cycle` was only an instruction in the prompt; the proposal gate now enforces it (`comment_budget_exhausted`, default 5, likes not counted). A role listed in `soul_cycle_overrides` that proposes an action outside a cycle now waits for a human, even when its tool policy allows auto-approval.
- **A refused budget request now stops the work.** (#186) Refusing a task's budget increase left the task `pending`, so the next tick ran it again, spent up to its cap once more and asked the same question, about every five minutes. The task now becomes `blocked` with a `budget_declined` reason; `kompany task-retry` still runs it at its current cap, and other tasks of the project go on. A refused envelope top-up keeps the project paused until it gets more funding, instead of asking again on every tick. Cancelling either request has the same effect, and a snoozed request keeps the project paused until it is answered.
- **Missed cycle slots no longer wait in NEEDS YOU after a later slot has run.** On every tick the engine closes blocked soul-cycle slots that failed on a provider outage (429, 5xx, timeout, connection) when a later slot of the same cycle in the same project has completed. They become `cancelled` with the reason `superseded by <task id>` and get one audit row each. This also clears slots that were blocked before the outage handling existed. Slots that failed for another reason, slots without a later completed run and one-off tasks stay where they are.
- **Only named routes skip the dashboard token.** The exceptions are now a list of exact paths instead of path prefixes. When a dashboard token is set, `/remote/telegram`, `/remote/replays/cleanup` and `/remote/command` with `source: telegram` need it (a webhook can pass it as `?token=`); `source: mobile` still checks its own token. The built-in Telegram channel polls and is not affected (#201).
- **The oldest project runs first again.** (#189) A loaded project carried the time of loading instead of its creation time, so with several active projects the scheduler advanced the newest one first and an older project could wait behind it. Projects now keep their stored creation time.
- **Watchdog alarms close when the model works again.** A successful call resolves older `silent_run` and `retry_exhausted` events of the same model that have no task, and those of any model after a week. `kompany doctor` counts every open event (it stopped at 50) and shows the newest date per kind. `kompany health resolve --kind <kind> --before <date> [--dry-run]` closes many at once with one audit entry (#193).
- **A long tick no longer blocks the server.** The tick ran on the event loop, so while it executed a task the dashboard and API did not answer and `kompany daemon status` said "not running". Ticks now run in a worker thread; ticks never overlap, shutdown waits for the one in progress, and a task that is already running in the process is never started twice or treated as stranded. A live server that does not answer in time is reported as `busy, not answering`, and `kompany daemon run` refuses to start a second engine beside it.

## [0.1.36] - 2026-12-25

### Added
- **Scheduled workflows: the daemon runs workflows on a cron schedule** (#164). A top-level `scheduled_workflows` list in `config.yaml` (`workflow_id`, `cron`, `timezone`, optional `id`, `project_id`, `inputs`, `occurrence_inputs`, `catch_up_minutes`, `enabled`) is checked every tick; due runs start in the background, so a slow or failing workflow never delays task execution or other schedules. Each due time is claimed in a new `scheduled_workflow_runs` table before it starts, so it never runs twice — not after a restart, not with two processes on one data directory, and not after `kompany merge` (the claims are merged). After downtime only the latest missed time runs, and only within `catch_up_minutes` (default one day); older ones are recorded as skipped. Daylight-saving changes are handled (a time in the skipped spring hour runs at 03:00; a time in the repeated autumn hour runs once). A run still going, or paused on an unanswered approval card, makes the next due time a recorded skip. Scheduled runs go through the same `run_workflow` path as `kompany workflows run` (approval cards, ledger, permission gates) and stop with `daemon_auto_execute: false` or `kompany suspend`. Bad entries are reported (`scheduled_workflow_invalid:<schedule>:<reason>` tick action, a log warning) without stopping the tick. `workflow.*` audit rows, the run result and approval cards carry a `trigger` naming the schedule and due time. `occurrence_inputs` fills inputs that change per run from the due time, with a closed list of kinds; the only kind is `date`, the due time's local date (`YYYY-MM-DD`) in the schedule's time zone. It is what `x-ops-self-update` needs for `today`, and it keeps the due date for a run that starts after midnight or is resumed from an approval card. New read-only `kompany workflows schedules [--json]` shows each schedule's validity, next run and recent runs. Running scheduled runs, including a run resuming after its approval card, count in the drain registry as the new `workflow_run` category (`active_operations` gains that key), so `ready_for_restart` waits for them.
- **Webhooks on task assignment** (#156, #157). When a task is assigned to a role, the engine can POST the task (`event`, `project_id`, `project_name`, `task_id`, `task_title`, `assigned_role`, `priority`) to a configured URL, signed with HMAC-SHA256, optionally filtered by role. `auth_mode: kirocrew` sends it as a Kiro Crew inbound-webhook message with a Bearer token and Kiro Crew signature headers. Secrets accept `$ENV_VAR`. Off unless `webhooks.task_assigned` is set in `config.yaml`; a failed POST is logged and never blocks the task.

### Changed
- **Kompany now depends on `fei2-agent-core`** (ADR-0012, phase 3 step 1). Agents expose `role_spec`, their role as the shared core's `RoleSpec`; nothing any agent does changes. Source installs need `pip install ./agent-core` before `pip install -e ./kompany` (see CONTRIBUTING).
- **The Claude Code, Codex and opencode runners moved into `fei2-agent-core` 0.2.0** (ADR-0012, phase 3 step 2), together with their protocol types, budget meter, workspace guard and git-evidence helpers. Behavior is unchanged; every `kompany.core.harness.*` import path still works as a shim, and cost is booked exactly as before. Kompany now requires `fei2-agent-core>=0.2,<0.3`. `HarnessResult` is immutable — copy it with `dataclasses.replace` instead of assigning to its fields.
- **The model API provider layer moved into `fei2-agent-core` 0.3.0** (ADR-0012, phase 3 step 3): the Anthropic, OpenAI / OpenAI-compatible, ChatGPT-subscription and CLI-backed (`claude`, `codex`, `opencode`) transports, the model catalog and pricing table, the CLI child-environment builder and a fake `EchoProvider`. `LLMClient`, structured output, the watchdog, the cost tracker and ledger, and OAuth credential storage stay in Kompany. Behavior is unchanged — errors, retries, timeouts, rate-limit handling and every cost booking are identical, and every `kompany.llm.*` import path (including `from kompany.llm.client import anthropic`) still works as a shim. Kompany now requires `fei2-agent-core[anthropic,openai]>=0.3,<0.4`; the core's base install still has no dependencies — the model SDKs are optional extras it imports lazily.
- **The approval-tier rule moved into `fei2-agent-core` 0.4.0, and the plugin `ToolContext` now satisfies the core's generic one** (ADR-0012, phase 3 step 4). `AutonomyGate` keeps its methods, signatures and results (`check`, `check_tool` — including the no-auto-pay gate — and `check_rules`, which stays in Kompany with the founder config) and delegates the tier/cost decision to the core's `decide_approval`; a table-driven test runs every tier, cost, tool category and threshold setting through the old and new code. Plugin contract **1.4.0** (additive): `kompany.plugins.core_context.as_core_context(ctx)` returns the core's generic `ToolContext` for a plugin `ToolContext`; the plugin `ToolContext` class itself is not touched (same namespace, fields, defaults, constructor, `isinstance`, subclassing and attribute assignment), so no plugin needs to change. Kompany now requires `fei2-agent-core[anthropic,openai]>=0.4,<0.5`.
- **The Kiro ACP provider moved into `fei2-agent-core` 0.5.0** (ADR-0012, phase 4 leftover): Keel's `kiro-cli acp` transport, ported after three security review rounds with its lockdown intact — launched without `--trust-all-tools`, with an explicitly empty trust set and a tool-less `keel-locked` agent defined in a private temp cwd (so global and workspace agent settings do not apply), every `session/request_permission` rejected, any other agent request refused, and any tool-call notification killing the process and aborting the call. Two kernel adaptations: the kiro-cli child gets the scrubbed CLI environment (its login is file-based; no host secret reaches the subprocess), and `ProviderRequest.timeout_seconds` bounds a call. Stdlib JSON-RPC only — the base install still has no dependencies.
- **Kompany now requires `fei2-agent-core[anthropic,openai]>=0.5,<0.6`** (was `>=0.4,<0.5`), so the release installs the core that is in this tree and that CI tests. 0.5.0 only adds the Kiro ACP provider, which Kompany does not use; Kompany behaves the same as on 0.4.0.

### Fixed
- **A directive that asks to save something to memory now writes it** (#151). On the non-agentic directive path, a request such as “save to memory” or “记入记忆” only produced an acknowledgement. The engine now detects these requests after the call and writes the role-specific content to `agent_memories`, unless the agentic path already did. The agentic instructions now tell the CEO to call its `remember` tool for such requests.

## [0.1.16] – [0.1.35]

Entries recorded while the changelog was not cut per release; each shipped in one of these versions.

### Fixed
- **The CLI no longer reports a running ticker as stopped.** With a dashboard token set, `kompany daemon status` got 401 from the server's `/status` and printed `"ticker": null`, and `kompany status` showed the ticker of its own short-lived engine, which never starts one — so a daemon ticking every five minutes looked dead. `GET /health` (outside the guard) now carries the ticker block (running, last tick, tick count, interval; no company data), both commands read it from the running server, and `kompany status` marks it `"source": "server"`. `kompany projects` adds per-project `task_counts` (JSON) and a Tasks column; the list carried no task data before, which read as "every project has 0 tasks".
- **An approval can be found by its ID.** Every approval card in NEEDS YOU (rail and pane) shows its ID (`#a1c6513b`); click it to copy. ⌘K finds approvals by ID prefix (6+ characters; every collision is listed) or by summary text and opens the card. `/needs-you?approval=<id>` opens, scrolls to and highlights that card; an approval that is no longer pending shows its final status, who resolved it and why, and links to its replacement after "request revision". The Studio session feed shows the pending-approvals notification as a sentence with linked IDs instead of raw JSON. A login `next=` pointing at a board pane (`/needs-you`, `/talk`, …) now lands on that pane's hash route instead of the API path. The ⌘K list no longer leaves a stale "Go to Live" row while filtering (two nav items shared one key).
- **A Pro-only release can now actually be installed.** `update check` counted a newer Pro release as an available update, but `update apply` decided "is there an update?" on Core alone and returned a no-op — so Pro could never move without a Core release beside it. Apply now resolves Pro before that test and treats either side being behind as an update. A Pro-only update installs into `releases/<core>+pro<pro>` rather than rebuilding the release venv the running process lives in.

### Added
- **Autopilot: the company reports to you, and learns, without being asked.** Three new ticker steps: a daily and a weekly (Monday) founder report — numbers from the database, one economy-tier call for the wording, plain fact list if that call fails — stored in `founder_reports` and pushed to Telegram when configured; automatic distillation (>= 10 new episodes, or any after 7 days); automatic soul-evolution proposals when one role fails >= 2 tasks or one health-event kind recurs >= 3 times in 7 days (one per cause per 7 days, artifact lane only — code changes stay approval-gated); and a **probation gate** on every applied soul proposal — the role's next 5 finished tasks against its 14-day failure baseline, worse with >= 2 failures auto-reverts, no verdict after 30 days is recorded as inconclusive (`artifact_probations` table, `evolution_probation_*` settings). The doctor proved an evolved soul loads; probation is the first check that it performs. The 5-minute heartbeat now pushes to Telegram only when the pending-approval set or runtime state changes. New surfaces: `kompany report`, `GET /reports`, `POST /reports/generate`, MCP `kompany_reports`, remote command `report`, Telegram `/report`, and a board **Reports** pane. Config: `founder_report_cadence`, `founder_report_delivery`, `heartbeat_push_on_change`, `distill_auto_enabled`, `distill_min_new_episodes`, `distill_max_gap_days`, `auto_evolution_enabled`, `auto_evolution_failure_threshold`, `auto_evolution_health_threshold`. `external_judgment_enabled` is now also read from YAML.
- **The Pro release token is checked for being an entitlement token.** `update check` reads the scopes and expiry GitHub reports for `github_release_token` and warns when it carries classic write scopes, never expires, or is valid for more than 90 days. The wanted shape is a fine-grained token scoped to `Fei2-Labs/kompany-pro` with Contents: Read-only and an expiry. Advisory only — a broad token still works, it just says so.

## [0.1.15] - 2026-09-11

### Changed
- **A dead run is the runtime's problem, not the founder's.** The watchdog now puts a stranded task (process died, LLM unavailable after retries, orphaned at boot) back in the queue up to `task_max_stranded_retries` times (default 2) and closes its own alarm; only when the budget is spent does the task become `blocked` with a `retry_exhausted` reason and reach NEEDS YOU as a decision. Rows an older watchdog left blocked with no outcome and no reason are recovered once at boot. Tasks carry `block_reason` and `retry_count` (schema migration, additive).

### Added
- `kompany task-retry <id>` / `POST /tasks/{id}/retry` / MCP `kompany_task_retry` / `k.task_retry()`: requeue a blocked or failed task with a fresh retry budget. NEEDS YOU decision cards for blocked tasks show the reason and a Retry button next to Ask the CEO.

## [0.1.14] - 2026-09-10

### Added
- **Studio stage 2 — NEEDS YOU.** `/#/needs-you` is a real pane and the Studio right rail carries the same cards: three kinds only — money (spend approvals), connect (a blocked task naming an unconnected integration, one click to Settings), decision (every other gate, plus blocked-task escalations handed to the CEO through the shared channel). Approve / reject / revise / snooze / comment reuse the board's `ApprovalActions` (same endpoints and payloads). Delivered tasks waiting for a human are never listed — founder labor is not a founder job.

## [0.1.13] - 2026-09-10

### Added
- **Desktop remote mode signs in by itself.** Settings → Desktop Connection now stores the remote engine's dashboard token (`~/.kompany/remote_token`, 0600). At launch the shell opens `GET /dashboard/session?token=…&next=…`, which sets the login cookie and redirects without the token, so the login form never appears.

### Changed
- Login cookie lifetime default raised from 12 hours to 30 days (`DASHBOARD_SESSION_TTL_SECONDS`).

## [0.1.12] - 2026-09-10

### Fixed
- **Update gate ignores watchdog alarms.** The first button press on the production server rolled 0.1.11 back because the doctor's `health_events` node was red from pre-existing open alarms. Release gates (updater verify, artifact evolution, incubation) and the `doctor_failed` event now use `gate_failures()`, which excludes `health_events`/`health.*` and `llm` — company state, not broken code. A rollback is now the terminal outcome of an update (no misleading "still running old version" after the rollback restart). Closes #71.

## [0.1.11] - 2026-09-10

Ships Studio stage 1 (see Unreleased → Added: Studio) and:

### Fixed
- **Thread-safe query results.** `Database.execute` now fetches rows inside the connection lock and returns a cursor-compatible `Result`; a caller's `fetchone()` after the lock was released could race another thread's statement (`InterfaceError: bad parameter or other API misuse` — the CI flake and the wedged remote settings page).

## [0.1.10] - 2026-09-08

### Fixed
- **Update no longer fails when the private Pro feed is unreachable.** Without `github_release_token` (or on a feed error) Core still updates and the installed Pro is carried over into the new release venv unchanged; the run records `pro_feed_unavailable` + `pro_carried_over` steps. Seen on the first button press on the production server.

## [0.1.9] - 2026-09-08

### Fixed
- **Login lands where you were going.** The token gate now carries the requested path (`/dashboard/login?next=…`) and a successful login returns to it; a landing request (`/`, `/ui/`, `/dashboard`) goes to the founder's **start page** instead of the legacy `/dashboard` view. Only same-origin relative paths are honoured.

## [0.1.8] - 2026-09-08

### Fixed
- **Release wheel still had no operations board**: hatch drops VCS-ignored files (the root `.gitignore` ignores every `dist/`) even when `include` matches them. `[tool.hatch.build.targets.wheel] artifacts` now re-admits `board_ui/dist`; the Release workflow asserts the wheel contains the board and `release.json` before publishing.

## [0.1.7] - 2026-09-08

### Fixed
- **Updater layout detection** used `sys.executable` resolved through the venv symlink and therefore never recognised a release venv; now uses the interpreter prefix (`can_apply` was always false on real installs).
- **Release wheel shipped without the operations board** — the Release workflow now builds board-ui before packaging, so `/start` no longer degrades every board page to the terminal.
- `ops/bootstrap_release.sh` keeps an existing unit's `--host/--port` and env (only repoints ExecStart) instead of rewriting the unit.

## [0.1.6] - 2026-09-08

Everything listed under Unreleased since 0.1.5 — security audit fixes (token gate, bind refusal, SSRF guard, env scrub), doctor, merge, build identity + drift, installation role, customer extensions, self-evolution lane, skill scopes, start page, one-button update, workflow inputs / dry run.

### Added
- **One-button update** — `kompany update` / Settings → Update: verified wheels from GitHub Releases into `<data_dir>/releases/<v>/venv`, database backup, `releases/current` switch, supervisor restart, doctor-gated automatic rollback; `manual` / `automatic_when_idle`; `ops/bootstrap_release.sh` migrates a checkout install once; systemd unit now points at `releases/current` and sets `KOMPANY_SUPERVISED`.
- **Start page setting** — `start_page` UI preference (board / terminal / talk / needs-you / live / activity / projects) settable from both Settings UIs; the desktop shell reads `GET /start` at launch instead of hard-coding `/`.
- **Self-evolution lane (08-29)** — `<data_dir>/artifacts/` workspace (git-backed souls / workflows / plugin scaffolds) merged last by the plugin loader; `kompany doctor` as the persisted self-test gate (souls, workflows, plugins, ledger, workspace; `doctor/last.json`, `doctor_failed` health event, auto-run on boot and after extension install); skill scopes (`agent` / `company` / `builtin`, per-step `skills:` injection, `kompany skills`); `kompany evolve propose|list|show|revert|status` — one LLM call proposes a soul/workflow YAML, validated, committed, doctor-checked, auto-reverted on failure, privilege changes flagged, daily budget cap; `kompany evolve propose plugin <id>` incubates an extension package (manifest + sandboxed `main.py`) that waits for the `extension_activate` approval. Plugin contract 1.2.0.
- **Workflow inputs contract** — workflow YAML gains an optional top-level `inputs:` list (`name`, `description`, `required`, `source`, `default`, `example`). `WorkflowRunner` validates it; `workflows_list` rows carry `inputs`; a run whose required inputs are missing raises `WorkflowInputsMissing` before any audit row or LLM call.
- **Auto-fill from company state** — `source: company.*` resolves inputs from the ledger (`budget_remaining_usd`, `spend_last_7d_usd`, `revenue_last_7d_usd`), company targets (`revenue_target_usd`, `customer_target`, `deadline`) and company config (`name`, `goal`). `weekly-exec-review` now runs with no inputs on a fresh company. New `Ledger.spent_in_window(days)` / `Ledger.revenue_in_window(days)`.
- **Dry run** — `run_workflow(..., dry_run=True)` returns the resolved inputs and every rendered prompt with zero spend, no audit and no inbox card. Exposed as CLI `kompany workflows run --dry-run`, REST `WorkflowRunRequest.dry_run`, MCP `kompany_workflow_run.dry_run`, SDK `run_workflow(dry_run=True)`.
- **`kompany workflows show <id>`** — display name, description, inputs table, steps table, total estimate and a copy-pasteable example run command (`--json` emits the catalog row).
- Docs: "Running Workflows" section in the usage guide (ten-minute path for the three reference workflows), REST / MCP / SDK tables, README quickstart step 6, `inputs:` block + `source:` table in the plugin contract.

## [2.0.0] - 2026-02-27

### Added
- **Kompany Engine** — Autonomous business operating system with directive-driven architecture
- **16 AI Agents** — 11 C-suite executives + 5 execution subagents (Analyst, Builder, Procurement, Researcher, Writer)
- **Four Interfaces** — CLI (Typer), REST API (FastAPI), MCP Server, Python SDK — all calling the same engine
- **Directive Classification** — CEO auto-classifies into ACQUISITION, STRATEGIC, OPERATIONAL, INFORMATIONAL
- **Mission Integrity** — Budget shortfall creates revenue projects instead of downgrading the mission
- **AI Cost Tracking** — Every LLM call is a real expense in the company ledger
- **Autonomy Tiers** — Auto-execute (€5), CEO-approved (€50), Master-approved (unlimited)
- **Revenue Project Execution** — Subagents autonomously decompose and execute project tasks
- **SQLite Persistence** — Ledger, projects, tasks, decisions, agent memory
- **Agent Soul System** — 11 personality YAML files with per-agent learning across directives
- **Claude Code Skill** — `/kompany` skill for direct invocation
- Comprehensive README with detailed usage guide for all four interfaces
- Star history chart and Buy Me a Coffee support link

### Fixed
- Replaced deprecated `datetime.utcnow()` with `datetime.now(UTC)` across all models

## [1.2.0] - 2026-02-25

### Added
- Squad Architecture (Spotify model) — Strategy, Product, and Growth squads
- Three-File Identity System (SOUL.md / USER.md / MEMORY.md per agent)
- Agent-to-Agent direct communication (intra-squad direct, cross-squad mediated)
- Time-Phased Execution (data agents first, then debate, then CEO review)
- Data Layer pre-round step (CV + CFO gather evidence before debate)
- OpenClaw native deployment support
- Claude Code skill (`.claude/skills/ai-csuite/SKILL.md`)
- Publication docs: README, Usage Guide, OpenClaw Integration Guide

### Changed
- Agent roster now organized by Squad membership, not flat list
- Round 2 rules updated for intra-squad direct communication

## [1.1.0] - 2026-02-24

### Added
- Guardrails and safety system (input/output/tripwire validation)
- Cost management with per-debate hard ceiling ($2 max)
- Solo mode for bootstrapped founders
- Error handling with retry and model fallback chain
- Context window management with summarization strategy
- Three-tier memory system (short-term, entity, long-term)
- Decision journal with outcome tracking
- Human-in-the-loop intervention points
- Observability and tracing (structured spans per agent call)
- Evaluation and testing framework (self-scoring rubric, regression scenarios)
- Structured output validation via Pydantic models

### Changed
- Models updated: Sonnet 4.6 (primary), Opus 4.6 (CEO), Haiku 4 (fallback)
- Primary user refined to "Solo founders and micro-teams (1-5 people)"
- Success metrics expanded with cost per decision, decision quality score

## [1.0.0] - 2026-02-23

### Added
- Initial PRD with 9 C-suite agents + CoS + CV
- Multi-round debate protocol (independent → rebuttal → convergence)
- CEO decision layer with extended thinking
- Stage-based agent selection (solo, pre-seed, seed, series-a)
- JSON debate logging
