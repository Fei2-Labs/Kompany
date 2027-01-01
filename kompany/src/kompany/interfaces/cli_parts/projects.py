"""Project, funding, budget, debate and ledger commands.

Split out of cli.py per ADR-0003 (06-12-adr3-splits). Command bodies are
verbatim moves; they register on the shared ``app`` from ``common``.
"""

from __future__ import annotations

import time  # noqa: F401

import typer
from rich.console import Console  # noqa: F401
from rich.panel import Panel  # noqa: F401
from rich.table import Table  # noqa: F401

from kompany.core.debate import DebateEngine  # noqa: F401

from kompany.interfaces.cli_parts.common import (  # noqa: F401
    app,
    console,
    _get_engine,
    _emit_json,
)

def _task_counts(engine) -> dict[str, dict[str, int]]:
    """``{project_id: {status: n}}`` in one query; empty on engine fakes."""
    db = getattr(engine, "db", None)
    if db is None:
        return {}
    out: dict[str, dict[str, int]] = {}
    for row in db.execute(
        "SELECT project_id, status, COUNT(*) AS n FROM tasks GROUP BY project_id, status"
    ).fetchall():
        out.setdefault(row["project_id"], {})[row["status"]] = int(row["n"])
    return out


@app.command()
def projects(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """List active projects."""
    engine = _get_engine(config)
    active = engine.projects.list_active()
    counts = _task_counts(engine)
    from kompany.core.status_ops import project_target_fields

    payload = []
    for p in active:
        row = {
            "id": p.id,
            "name": p.name,
            "type": p.type.value,
            "status": p.status.value,
            "target_amount": p.target_amount,
            "funded_amount": p.funded_amount,
            # Additive (#148): the list carried no task data at all, and an
            # absent ``tasks`` key read as "every project has 0 tasks".
            "task_counts": counts.get(p.id, {}),
        }
        # Revenue target is separate from the funding envelope; explicit
        # ``no_project_target`` state when none is configured.
        row.update(project_target_fields(engine, p.id))
        payload.append(row)
    if as_json:
        _emit_json(payload)
        return

    if not active:
        console.print("[dim]No active projects.[/dim]")
        return

    table = Table(title="Active Projects")
    table.add_column("ID", style="cyan")
    table.add_column("Name")
    table.add_column("Type", style="yellow")
    table.add_column("Revenue Target", style="green", no_wrap=True)
    table.add_column("Envelope", style="dim", no_wrap=True)
    table.add_column("Tasks", justify="right")

    for row in payload:
        rt = row["revenue_target"]
        if rt:
            rev_cell = (
                f"{rt['current_revenue']:.2f} / {rt['amount']:.2f} "
                f"{rt['currency']} ({rt['progress_pct']:.1f}%)"
            )
        else:
            rev_cell = "no per-project target"
        envelope = f"€{row['funded_amount']:.2f}"
        if row["target_amount"]:
            envelope += f" / €{row['target_amount']:.2f}"
        table.add_row(
            row["id"], row["name"], row["type"], rev_cell, envelope,
            str(sum(row["task_counts"].values())),
        )

    console.print(table)


@app.command()
def fund(
    project_id: str = typer.Argument(..., help="Project to fund"),
    amount: float = typer.Argument(..., help="Amount (EUR) to earmark from treasury"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Earmark treasury into a project's budget envelope."""
    engine = _get_engine(config)
    try:
        budget = engine.fund_project(project_id, amount)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(budget)
        return
    console.print(Panel(
        f"Funded €{amount:.2f} → {budget['name']}\n"
        f"Envelope: €{budget['spent']:.2f} spent / €{budget['funded']:.2f} funded "
        f"(€{budget['remaining']:.2f} remaining)",
        title="Project funding",
    ))


@app.command()
def abandon(
    project_id: str = typer.Argument(..., help="Project (plan) to abandon"),
    reason: str = typer.Option("", "--reason", "-r", help="Why the plan is abandoned"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Abandon a plan (#10): cancel the project, stop its unfinished
    tasks, withdraw its open inbox cards, release the unspent envelope."""
    engine = _get_engine(config)
    try:
        payload = engine.abandon_project(project_id, reason=reason)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(payload)
        return
    if not payload["cancelled"]:
        console.print(f"[dim]Project {project_id} is already terminal "
                      f"({payload['status']}) — nothing to abandon.[/dim]")
        return
    console.print(Panel(
        f"Plan abandoned ({payload['previous_status']} → cancelled)\n"
        f"Tasks stopped: {payload['tasks_stopped']} · "
        f"Inbox cards withdrawn: {payload['approvals_withdrawn']}\n"
        f"Envelope released to treasury: €{payload['envelope_released']:.2f}",
        title=f"Project {project_id}",
    ))


@app.command()
def spend(
    project_id: str = typer.Argument(..., help="Project charged for this expense"),
    amount: float = typer.Argument(..., help="Expense amount (EUR)"),
    description: str = typer.Argument(..., help="What the money bought"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Record a real expense against a project's envelope (gated)."""
    engine = _get_engine(config)
    try:
        budget = engine.record_project_expense(project_id, amount, description)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(budget)
        return
    console.print(Panel(
        f"Spent €{amount:.2f} — {description}\n"
        f"Envelope: €{budget['spent']:.2f} spent / €{budget['funded']:.2f} funded "
        f"(€{budget['remaining']:.2f} remaining)",
        title="Project expense",
    ))


@app.command("paid-expense")
def paid_expense(
    project_id: str = typer.Argument(..., help="Project charged for this expense"),
    amount: float = typer.Argument(..., help="Amount already paid (EUR)"),
    description: str = typer.Argument(..., help="What the money bought"),
    receipt: str = typer.Option(
        ..., "--receipt", help="Receipt or invoice id; one receipt is booked only once"
    ),
    by_founder: bool = typer.Option(
        False, "--by-founder",
        help="The founder paid privately; the company owes the amount back",
    ),
    occurred_at: str = typer.Option(None, "--occurred-at", help="ISO 8601 time of the payment"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Ask to book an expense that is ALREADY paid (founder approval).

    May pass the envelope and take the balance below zero. Use `spend` for
    money that is not spent yet."""
    engine = _get_engine(config)
    try:
        result = engine.request_paid_expense(
            project_id, amount, description, receipt,
            paid_by_founder=by_founder, occurred_at=occurred_at,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(result)
        return
    console.print(Panel(
        f"Approval {result['approval_id']} filed: €{amount:.2f} — {description}\n"
        f"After approval: envelope €{result['envelope_after']:.2f}, "
        f"balance €{result['balance_after']:.2f}"
        + ("; the company owes the founder this amount" if by_founder else "")
        + f"\nApprove with: kompany approve {result['approval_id']}",
        title="Paid expense",
    ))


@app.command("reverse")
def reverse(
    ledger_id: str = typer.Argument(..., help="Ledger row to reverse"),
    amount: float = typer.Argument(
        None, help="Part to reverse; default: everything not reversed yet"
    ),
    reason: str = typer.Option(..., "--reason", help="Why the row is reversed"),
    replaced_by: list[str] = typer.Option(
        None, "--replaced-by",
        help="Receipt that replaces the row; repeat for several. Book it with paid-expense first",
    ),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Ask to reverse a ledger row, in full or in part (founder approval).

    The row stays as it is; a new row of the opposite sign points at it.
    Several reversals may split one row; together they never exceed it. An
    expense the founder paid is reversed together with the debt for it."""
    from kompany.core.ledger_reversal import _exact, request_ledger_reversal

    engine = _get_engine(config)
    try:
        result = request_ledger_reversal(
            engine, ledger_id, amount, reason, list(replaced_by or [])
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(result)
        return
    console.print(Panel(
        f"Approval {result['approval_id']} filed: reverse {_exact(result['amount'])} "
        f"of ledger row {' and '.join(str(r['id']) for r in result['rows'])}\n"
        f"After approval: balance {_exact(result['balance_after'])}, "
        f"owed to the founder {_exact(result['owed_after'])}, "
        f"{_exact(result['left_after'])} of the row left to reverse\n"
        + "\n".join(result["notes"])
        + f"\nApprove with: kompany approve {result['approval_id']}",
        title="Ledger reversal",
    ))


@app.command("repay-founder")
def repay_founder(
    amount: float = typer.Argument(..., help="Cash paid back to the founder"),
    reference: str = typer.Option(
        ..., "--reference", help="Bank transfer reference; one reference is booked only once"
    ),
    occurred_at: str = typer.Option(None, "--occurred-at", help="ISO 8601 time of the payment"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Ask to book a cash repayment to the founder (founder approval).

    Never more than the open debt; repayments still waiting for approval
    count."""
    from kompany.core.founder_repayment import request_founder_repayment

    engine = _get_engine(config)
    try:
        result = request_founder_repayment(
            engine, amount, reference, occurred_at=occurred_at
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(result)
        return
    console.print(Panel(
        f"Approval {result['approval_id']} filed: pay the founder back €{amount:.2f}\n"
        f"After approval: owed to the founder €{result['owed_after']:.2f}, "
        f"balance €{result['balance_after']:.2f}"
        + f"\nApprove with: kompany approve {result['approval_id']}",
        title="Founder repayment",
    ))


@app.command("project-create")
def project_create(
    name: str = typer.Option(..., "--name", help="Project name (must be unique)"),
    project_type: str = typer.Option(
        "revenue", "--type", help="revenue | operational | strategic"
    ),
    budget: float = typer.Option(0.0, "--budget", help="EUR to earmark on approval"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Ask to create a ledger-only project (gated). No tasks, no agent work."""
    engine = _get_engine(config)
    try:
        result = engine.request_project_create(name, project_type, budget)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(result)
        return
    console.print(Panel(
        f"Approval {result['approval_id']} filed for {result['type']} project "
        f"{result['name']!r} (budget €{result['budget']:.2f}).\n"
        f"Approve with: kompany approve {result['approval_id']}\n"
        "The project is ledger-only: no tasks are planned and no agents run.",
        title="Project create",
    ))


@app.command()
def revenue(
    project_id: str = typer.Argument(..., help="Project that earned the revenue"),
    amount: float = typer.Argument(..., help="Amount received (EUR)"),
    description: str = typer.Argument(..., help="What was sold"),
    external_id: str = typer.Option(
        ..., "--external-id", help="Order id; booking the same id twice is a no-op"
    ),
    source: str = typer.Option("manual", "--source", help="Where the sale came from"),
    currency: str = typer.Option("EUR", "--currency", help="Currency the customer paid in"),
    original_amount: float = typer.Option(
        None, "--original-amount", help="Amount in --currency when it is not EUR"
    ),
    occurred_at: str = typer.Option(None, "--occurred-at", help="ISO 8601 time of the sale"),
    refund: bool = typer.Option(
        False, "--refund",
        help="Book a refund of the order --external-id (amount optional via 0 = full)",
    ),
    refund_id: str = typer.Option(None, "--refund-id", help="Distinguish partial refunds"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Book received sales revenue (or a refund) against a project. Not gated; audit-logged."""
    engine = _get_engine(config)
    try:
        if refund:
            result = engine.refund_revenue(
                project_id, external_id, amount=amount or None,
                description=description, source=source, refund_id=refund_id,
                currency=currency, original_amount=original_amount,
                occurred_at=occurred_at,
            )
        else:
            result = engine.book_revenue(
                project_id, amount, description, external_id, source=source,
                currency=currency, original_amount=original_amount,
                occurred_at=occurred_at,
            )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(result)
        return
    b = result["budget"]
    verb = "Refunded" if refund else "Booked"
    note = "" if result["created"] else " (already booked, no change)"
    console.print(Panel(
        f"{verb} €{abs(result['entry']['amount']):.2f} — order {external_id}{note}\n"
        f"Project revenue: €{b['revenue_net']:.2f} net "
        f"(€{b['revenue']:.2f} gross, €{b['refunded']:.2f} refunded)  |  "
        f"spent €{b['spent']:.2f}  |  net €{b['net']:.2f}",
        title="Project revenue",
    ))


@app.command()
def budgets(
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Per-project envelopes plus consolidated company treasury."""
    engine = _get_engine(config)
    active = engine.projects.list_active()
    rows = [engine.project_budget(p.id) for p in active]
    balance = engine.ledger.get_balance()
    free = engine.unallocated_treasury()
    owed = engine.ledger.owed_to_founder()
    if as_json:
        _emit_json({
            "balance": balance,
            "unallocated": free,
            "owed_to_founder": owed,
            "projects": rows,
        })
        return
    table = Table(title="Project Budgets")
    table.add_column("ID", style="cyan")
    table.add_column("Name")
    table.add_column("Funded", justify="right")
    table.add_column("Spent", justify="right")
    table.add_column("Remaining", justify="right", style="green")
    table.add_column("Revenue", justify="right")
    table.add_column("Net", justify="right", style="green")
    for b in rows:
        table.add_row(
            b["project_id"], b["name"],
            f"€{b['funded']:.2f}", f"€{b['spent']:.2f}", f"€{b['remaining']:.2f}",
            f"€{b['revenue_net']:.2f}", f"€{b['net']:.2f}",
        )
    console.print(table)
    console.print(
        f"Company balance: €{balance:.2f}  |  "
        f"unallocated: €{free:.2f}  |  "
        f"earmarked: €{balance - free:.2f}"
        + (f"  |  owed to the founder: €{owed:.2f}" if owed else "")
    )


@app.command()
def debate(
    question: str = typer.Argument(..., help="Strategic question to debate"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Run a full multi-agent debate on a strategic question."""
    engine = _get_engine(config)

    stage = engine.settings.company_stage or "solo"
    with console.status(f"[bold]Running {stage}-stage debate..."):
        debate_engine = DebateEngine(engine.registry, stage=stage)
        result = debate_engine.run(
            question=question,
            company_state=engine.get_company_state(),
        )

    payload = {
        "question": result.question,
        "rounds": [[pos.model_dump() for pos in rnd] for rnd in result.rounds],
        "synthesis": result.synthesis.model_dump() if result.synthesis else None,
        "decision": result.decision.model_dump() if result.decision else None,
    }
    if as_json:
        _emit_json(payload)
        return

    for i, rnd in enumerate(result.rounds, 1):
        console.print(f"\n[bold cyan]--- Round {i} ---[/bold cyan]")
        for pos in rnd:
            console.print(Panel(
                f"[bold]{pos.recommendation}[/bold]\n\n"
                f"{pos.analysis}\n\n"
                f"Confidence: {pos.confidence}",
                title=f"{pos.agent_name} ({pos.squad})",
            ))

    if result.synthesis:
        s = result.synthesis
        console.print(Panel(
            f"Consensus: {s.consensus_position}\n\n"
            f"Recommended: {s.recommended_option}\n\n"
            f"Tensions: {', '.join(s.key_tensions)}\n"
            f"Risks: {', '.join(s.risk_flags)}\n\n"
            f"Decision required: {s.decision_required}",
            title="[bold]CoS Synthesis[/bold]",
        ))

    if result.decision:
        d = result.decision
        steps = "\n".join(f"  - {s}" for s in d.next_steps)
        console.print(Panel(
            f"[bold green]{d.decision}[/bold green]\n\n"
            f"Rationale: {d.rationale}\n\n"
            f"Confidence: {d.confidence_score:.0%} | "
            f"Reversibility: {d.reversibility}\n\n"
            f"Next steps:\n{steps}",
            title="[bold]CEO Decision[/bold]",
        ))


@app.command()
def ledger(
    limit: int = typer.Option(10, "--limit", "-n"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Show recent ledger entries."""
    engine = _get_engine(config)
    entries = engine.ledger.get_recent(limit=limit)
    if as_json:
        _emit_json(entries)
        return

    if not entries:
        console.print("[dim]No ledger entries.[/dim]")
        return

    table = Table(title="Recent Ledger Entries")
    table.add_column("Time", style="dim")
    table.add_column("Amount", style="green")
    table.add_column("Balance", style="cyan")
    table.add_column("Category", style="yellow")
    table.add_column("Description")

    for e in entries:
        amt = e["amount"]
        color = "green" if amt >= 0 else "red"
        table.add_row(
            e["timestamp"][:16],
            f"[{color}]€{amt:+.4f}[/{color}]",
            f"€{e['balance_after']:.4f}",
            e["category"],
            e["description"][:50],
        )

    console.print(table)


@app.command()
def project(
    project_id: str = typer.Argument(..., help="Project ID to inspect"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Show details for a specific project."""
    engine = _get_engine(config)
    p = engine.projects.get(project_id)

    if not p:
        console.print(f"[red]Project '{project_id}' not found.[/red]")
        raise typer.Exit(1)

    tasks = engine.projects.list_tasks(p.id)
    from kompany.core.status_ops import project_target_fields

    payload = {
        "id": p.id,
        "name": p.name,
        "type": p.type.value,
        "status": p.status.value,
        "target_amount": p.target_amount,
        "funded_amount": p.funded_amount,
        "revenue": engine.project_budget(p.id),
        "plan": p.plan,
        "assigned_agents": p.assigned_agents,
        "tasks": [
            {
                "id": t.id,
                "title": t.title,
                "agent": t.assigned_agent,
                "status": t.status.value,
            }
            for t in tasks
        ],
    }
    payload.update(project_target_fields(engine, p.id))
    if as_json:
        _emit_json(payload)
        return

    rev = payload["revenue"]
    rt = payload["revenue_target"]
    if rt:
        rules = rt["revenue_scope"]["sources"]
        include = "all" if rules["include"] is None else ",".join(rules["include"])
        exclude = ",".join(rules["exclude"]) or "none"
        target_lines = (
            f"Progress: {rt['current_revenue']:.2f} / {rt['amount']:.2f} "
            f"{rt['currency']} ({rt['progress_pct']:.1f}%) — per-project target\n"
            f"Revenue target: {rt['name']} · Owner: {rt['owner']} · "
            f"{rt['starts_at']} .. {rt['deadline']} ({rt['period_state']})\n"
            f"  Revenue scope: {rt['revenue_scope']['kind']} · "
            f"include={include} · exclude={exclude}\n"
        )
    else:
        target_lines = "Progress: no per-project target\n"
    envelope = f"Budget envelope: €{p.funded_amount:.2f} funded"
    if p.target_amount:
        envelope += f" / €{p.target_amount:.2f}"
    envelope += f" · spent €{rev['spent']:.2f} · remaining €{rev['remaining']:.2f}"

    console.print(Panel(
        f"Name: {p.name}\n"
        f"Type: {p.type.value}\n"
        f"Status: {p.status.value}\n"
        f"{target_lines}"
        f"{envelope}\n"
        f"Revenue: €{rev['revenue_net']:.2f} net (€{rev['revenue']:.2f} gross, "
        f"€{rev['refunded']:.2f} refunded)  Net: €{rev['net']:.2f}\n"
        f"Agents: {', '.join(p.assigned_agents)}",
        title=f"Project {p.id}",
    ))

    if tasks:
        table = Table(title="Tasks")
        table.add_column("ID", style="cyan")
        table.add_column("Title")
        table.add_column("Agent", style="yellow")
        table.add_column("Status", style="green")
        for t in tasks:
            table.add_row(t.id, t.title, t.assigned_agent, t.status.value)
        console.print(table)

    if p.plan:
        paths = p.plan.get("paths", [])
        if paths:
            ptable = Table(title="Revenue Paths")
            ptable.add_column("Path")
            ptable.add_column("Revenue", style="green")
            ptable.add_column("Timeframe")
            ptable.add_column("Risk", style="yellow")
            for path in paths:
                ptable.add_row(
                    path.get("name", ""),
                    f"€{path.get('estimated_revenue_eur', 0):.0f}",
                    path.get("timeframe", ""),
                    path.get("risk_level", ""),
                )
            console.print(ptable)




@app.command("task-retry")
def task_retry(
    task_id: str = typer.Argument(..., help="Task ID (see `kompany project <id>`)"),
    reason: str = typer.Option("", "--reason", help="Why it is being retried"),
    max_turns: int = typer.Option(None, "--max-turns", help="Turn cap for the next run (for a task that ran out of turns)"),
    config: str = typer.Option(None, "--config", "-c"),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON"),
):
    """Put a blocked, failed or turn-capped task back in the queue.

    The next run continues the task's saved session when it has one.
    """
    try:
        out = _get_engine(config).task_retry(task_id, reason=reason, max_turns=max_turns)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if as_json:
        _emit_json(out)
        return
    how = "continues its saved session" if out.get("resumes_session") else "starts a new session"
    turns = f", turn cap {out['max_turns']}" if out.get("max_turns") else ""
    console.print(
        f"[green]✓[/green] task {task_id} → pending (was {out['previous_status']}{turns}); "
        f"the daemon runs it on its next tick and {how}"
    )
