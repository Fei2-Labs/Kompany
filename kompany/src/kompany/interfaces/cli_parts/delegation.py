"""Command line identity: plain ``cli``, or a named role acting for the founder.

``--as <role> --owner-words-file <file>`` records that this role acts on the
founder's spoken word, quoted from the file. It is a record, not a check:
nothing is signed, and the engine decides what the identity may do.
"""

from __future__ import annotations

from pathlib import Path

import typer

AS_HELP = "Role that acts for the founder, e.g. cfo (needs --owner-words-file)."
WORDS_HELP = "File with the founder's own words that allow this action (needs --as)."


def cli_actor(as_role: str | None = None, owner_words_file: str | None = None):
    """Build the command line Actor; exit with a clear message on bad input."""
    from kompany.core.approval_identity import CLI, Actor

    from kompany.interfaces.cli_parts.common import console

    if as_role is None and owner_words_file is None:
        return Actor(CLI)
    if as_role is None or owner_words_file is None:
        console.print("[red]--as and --owner-words-file go together.[/red]")
        raise typer.Exit(2)
    try:
        words = Path(owner_words_file).read_text(encoding="utf-8")
    except OSError as exc:
        console.print(f"[red]Cannot read --owner-words-file: {exc.strerror or exc}[/red]")
        raise typer.Exit(2) from exc
    try:
        return Actor(CLI, delegate=as_role, owner_words=words)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2) from exc
