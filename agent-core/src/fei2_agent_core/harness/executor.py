"""ExecutorAdapter that runs a claimed work item through a CLI harness runner."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..roles import SeatKind
from ..work import Claim, Receipt, ReceiptOutcome, WorkItem
from .protocol import EventCallback, HarnessCaps, HarnessResult, HarnessRunner


class CliHarnessExecutor:
    """Runs a CLI harness (`ClaudeCodeRunner`, `CodexRunner`, `OpencodeRunner`, or any
    `HarnessRunner`) for a work item the caller already claimed, and returns the Receipt.

    A run that finishes with ``exit_status == "success"`` is a SUCCEEDED receipt whose
    detail is the final text; every other exit status, and a runner that raises, is a
    FAILED receipt (so the item can be claimed again) whose detail names the status and
    error. The receipt is keyed by the claim, so one claim never yields two keys.

    ``kind`` defaults to NATIVE: the product launches the CLI itself under its own
    rules. Use EXTERNAL when the CLI stands in for a third-party agent. ``workspace``
    and ``prompt`` may be a fixed value or a function of the item. ``on_result`` sees
    every `HarnessResult` (cost, tokens, files changed) before the receipt is returned,
    so the product books cost through its own path; the receipt itself carries none.
    """

    def __init__(
        self,
        runner: HarnessRunner,
        *,
        workspace: Path | Callable[[WorkItem], Path],
        prompt: str | Callable[[WorkItem], str] | None = None,
        caps: HarnessCaps | None = None,
        kind: SeatKind = SeatKind.NATIVE,
        on_event: EventCallback | None = None,
        on_result: Callable[[WorkItem, Claim, HarnessResult], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if kind is SeatKind.HUMAN:
            raise ValueError("a CLI harness cannot fill a HUMAN seat")
        self.kind = kind
        self._runner = runner
        self._workspace = workspace
        self._prompt = prompt
        self._caps = caps or HarnessCaps()
        self._on_event = on_event
        self._on_result = on_result
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def execute(self, item: WorkItem, claim: Claim) -> Receipt:
        try:
            result = self._runner.start(
                self._prompt_for(item), self._workspace_for(item), self._caps, self._on_event
            )
        except Exception as exc:  # the failure is the receipt, not a crash
            outcome, detail = ReceiptOutcome.FAILED, f"{type(exc).__name__}: {exc}"
        else:
            if self._on_result is not None:
                self._on_result(item, claim, result)  # a booking failure must surface, not be masked
            outcome, detail = _classify(result)
        return Receipt(
            id=f"receipt-{claim.id}",
            work_item_id=item.id,
            claim_id=claim.id,
            holder_seat_id=claim.holder.id,
            outcome=outcome,
            finished_at=self._clock(),
            idempotency_key=f"receipt:{claim.id}",
            detail=detail,
        )

    def _prompt_for(self, item: WorkItem) -> str:
        if self._prompt is None:
            return item.title
        return self._prompt(item) if callable(self._prompt) else self._prompt

    def _workspace_for(self, item: WorkItem) -> Path:
        return Path(self._workspace(item) if callable(self._workspace) else self._workspace)


def _classify(result: HarnessResult) -> tuple[ReceiptOutcome, str]:
    if result.exit_status == "success":
        return ReceiptOutcome.SUCCEEDED, result.final_text
    detail = result.exit_status if not result.error else f"{result.exit_status}: {result.error}"
    return ReceiptOutcome.FAILED, detail
