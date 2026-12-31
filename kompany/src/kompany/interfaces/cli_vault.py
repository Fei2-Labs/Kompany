"""``kompany vault`` sub-app: the vault key without an engine (core/vault_admin.py)."""

from __future__ import annotations

import sys
from pathlib import Path

import typer
from rich.console import Console

vault_app = typer.Typer(name="vault", help="The vault key: status, repair, rotation.", no_args_is_help=True)
console = Console()


def _data_dir(config: str | None):
    from kompany.config.settings import KompanySettings

    return KompanySettings.load(config).data_dir


@vault_app.command("status")
def vault_status(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
):
    """Every key's id, status and backups, and any unfinished step. Works when the engine cannot start."""
    from kompany.core.data_folder import FolderBusy, data_folder
    from kompany.core.vault_admin import status

    data_dir = _data_dir(config)
    try:
        if data_dir.exists():
            data_folder(data_dir).hold()  # every Kompany command holds the shared lock until it ends
    except FolderBusy as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    result = status(data_dir)
    if as_json:
        console.print_json(data=result)
        return
    console.print(f"Database uses key: {result['database_key'] or 'none recorded'}")
    for k in result["keys"]:
        console.print(f"  {k['id']}  {k['status']:<9} {k.get('created_at') or ''} {k['source'] or ''}  "
                      f"local backups: {k['local_backups']}")
    console.print(f"Key file: {result['key_file'] or 'none'}")
    if result.get("environment_key"):
        console.print(f"KOMPANY_VAULT_KEY: {result['environment_key']}")
    if result.get("unopened"):
        console.print(f"[yellow]Stored credentials no known key opens: {', '.join(result['unopened'])} "
                      "(set them again with `kompany credential-set <name>`)[/yellow]")
    if result.get("waiting"):
        console.print(f"[yellow]Stored credentials still under an older key (changed at a start with every Kompany "
                      f"program stopped): {', '.join(result['waiting'])}[/yellow]")
    keychain = result.get("keychain") or {}
    if keychain.get("answer") == "found":
        console.print(f"Keychain: {'holds the current key' if keychain.get('holds') == 'current' else 'holds an older key (left as it is)'}")
    elif keychain.get("answer") == "unknown":
        console.print(f"Keychain: not looked at ({keychain.get('why')})")
    elif keychain:
        console.print(f"Keychain: none ({keychain.get('why') or 'no entry'})")
    for problem in result["problems"]:
        console.print(f"[red]{problem}[/red]")
    if result.get("unfinished"):
        console.print(f"[yellow]Unfinished: {result['unfinished']}[/yellow]")
        if result["unfinished"] == "compromised":
            console.print("[yellow]Continue with: kompany vault rotate-key --compromised --resume[/yellow]")
        elif result["unfinished"] == "unreadable":
            console.print("[yellow]Progress file unreadable: run `kompany vault repair` (it keeps the file aside and "
                          "connects the keys again)[/yellow]")


@vault_app.command("repair")
def vault_repair(
    config: str = typer.Option(None, "--config", "-c"),
    from_stdin: bool = typer.Option(False, "--from-stdin", help="Read a key from standard input"),
    from_file: str = typer.Option(None, "--from-file", help="Read a key from a file that is 0600 and yours"),
):
    """Connect the key ring, the key file and the database again. Kompany must be stopped."""
    from kompany.core.data_folder import FolderBusy, FolderInUse
    from kompany.core.vault_admin import VaultCommandRefused, repair
    from kompany.state.db_guard import DescriptorCheckFailed, GuardedFileOpened
    from kompany.state.vault_keyring import KeyringError

    confirm = None
    if sys.stdin.isatty() and not from_stdin:
        def confirm(sentence: str) -> str:
            console.print("[yellow]Type this sentence exactly to go on:[/yellow]")
            console.print(sentence)
            return input("> ")
    try:
        result = repair(_data_dir(config), from_stdin=from_stdin, from_file=from_file, confirm=confirm)
    except (VaultCommandRefused, FolderInUse, FolderBusy, KeyringError, DescriptorCheckFailed,
            GuardedFileOpened) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    console.print(f"Repaired: current key {result['current']} (from the {result['source']}); "
                  f"older keys kept: {', '.join(result['previous']) or 'none'}")


def _terminal_ask(text: str) -> str:
    """A person at a terminal answers; without a terminal the answer is empty (nothing is chosen)."""
    if not sys.stdin.isatty():
        return ""
    console.print(text, end=" ", markup=False)  # "[r]" is text here, not a colour
    try:
        return input()
    except EOFError:
        return ""


@vault_app.command("rotate-key")
def vault_rotate_key(
    config: str = typer.Option(None, "--config", "-c"),
    ask: bool = typer.Option(False, "--ask", help="Type the new key (hidden, twice)"),
    from_stdin: bool = typer.Option(False, "--from-stdin", help="Read the new key from standard input"),
    from_file: str = typer.Option(None, "--from-file", help="Read the new key from a 0600 file of yours"),
    save_new_key_to: str = typer.Option(None, "--save-new-key-to",
                                        help="Keep a 0600 copy of the key Kompany makes (new file)"),
    compromised: bool = typer.Option(False, "--compromised",
                                     help="The current key leaked: rotate, handle old backups, then retire it"),
    resume: bool = typer.Option(False, "--resume",
                                help="Continue a rotation after a compromised key (no key is entered again)"),
    also: list[str] = typer.Option([], "--also", help="One more folder to search for old backups (repeatable)"),
):
    """Rotate the vault key. Every Kompany program must be stopped.

    By default Kompany makes the new key and shows only its id. The key is
    never taken from the command line or the environment. After a leak use
    `--compromised`; when it was cut off, or to retire the leaked key at the
    end, `--compromised --resume`.
    """
    from kompany.core.data_folder import FolderBusy, FolderInUse
    from kompany.core.vault_admin import VaultCommandRefused
    from kompany.core.vault_rotate import RotationRefused, RotationStopped, rotate
    from kompany.state.db_guard import DescriptorCheckFailed, GuardedFileOpened
    from kompany.state.vault_keyring import KeyringError

    data_dir = _data_dir(config)
    refusals = (RotationRefused, RotationStopped, VaultCommandRefused, FolderInUse, FolderBusy, KeyringError,
                DescriptorCheckFailed, GuardedFileOpened)
    if resume and not compromised:
        console.print("[red]--resume goes with --compromised; a cut-off routine rotation is settled by the next "
                      "start of Kompany. Nothing was changed[/red]")
        raise typer.Exit(1)
    if also and not compromised:
        console.print("[red]--also goes with --compromised. Nothing was changed[/red]")
        raise typer.Exit(1)
    if compromised:
        from kompany.core.vault_compromised import CompromisedRefused, CompromisedStopped, run_compromised

        if resume and (ask or from_stdin or from_file or save_new_key_to):
            console.print("[red]--resume takes no new key: it is already in the key ring. Nothing was changed[/red]")
            raise typer.Exit(1)
        try:
            lines = run_compromised(
                data_dir, resume=resume,
                source={"ask": ask, "from_stdin": from_stdin, "from_file": from_file, "save_to": save_new_key_to},
                also=[Path(a) for a in also], ask=_terminal_ask)
        except KeyboardInterrupt:
            from kompany.core.vault_admin import status

            state = status(data_dir)
            console.print(f"[red]Stopped by the user.[/red] The database uses key {state['database_key']}; run "
                          "`kompany vault status`, then `kompany vault rotate-key --compromised --resume`.")
            raise typer.Exit(130) from None
        except (CompromisedRefused, CompromisedStopped) + refusals as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1) from exc
        for line in lines:
            console.print(line, markup=False)
        if from_file:
            console.print(f"Delete {from_file} once the key is stored safely.")
        return
    try:
        report = rotate(data_dir, ask=ask, from_stdin=from_stdin, from_file=from_file, save_to=save_new_key_to)
    except KeyboardInterrupt:
        from kompany.core.vault_admin import status

        state = status(data_dir)
        console.print(f"[red]Stopped by the user.[/red] The database uses key {state['database_key']}; run "
                      "`kompany vault status` for the rest.")
        raise typer.Exit(130) from None
    except refusals as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    console.print(f"Rotated: the vault key is now {report['to']} (was {report['from']}, kept as previous for "
                  "older backups).")
    if from_file:
        console.print(f"Delete {from_file} once the key is stored safely.")
    for note in report["notes"]:
        console.print(note)


@vault_app.command("retire-key")
def vault_retire_key(
    key_id: str = typer.Argument(..., help="The key's id (see `kompany vault status`)"),
    config: str = typer.Option(None, "--config", "-c"),
    also: list[str] = typer.Option([], "--also", help="One more folder to search for backups (repeatable)"),
):
    """Withdraw a previous key for good, when no backup uses it. Kompany must be stopped; needs a terminal."""
    from kompany.core.data_folder import FolderBusy, FolderInUse
    from kompany.core.vault_admin import VaultCommandRefused
    from kompany.core.vault_retire import retire_key
    from kompany.state.db_guard import DescriptorCheckFailed, GuardedFileOpened
    from kompany.state.vault_keyring import KeyringError

    if not sys.stdin.isatty():
        console.print("[red]retiring a key needs a person at a terminal; nothing was changed[/red]")
        raise typer.Exit(1)
    try:
        lines = retire_key(_data_dir(config), key_id, [Path(a) for a in also], _terminal_ask)
    except (VaultCommandRefused, FolderInUse, FolderBusy, KeyringError, DescriptorCheckFailed,
            GuardedFileOpened) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    for line in lines:
        console.print(line, markup=False)
