"""Per-turn bookkeeping for the native loop: why a run hit its turn cap.

Issue #208. A capped run used to say only ``turn cap N reached`` (plus a
suffix when one tool returned the same error text twice), so a missing
suffix read as "the tools worked". :class:`TurnTracker` counts, for every
turn, whether a tool failed (any shape, keyed by tool + error class with
the URL removed), whether no tool was called, and which calls repeated an
earlier call with the same result. It also notices two loops while they
happen, so they end with a reason instead of burning the cap:

* the same call (tool + normalized arguments) failing again and again;
* the same call succeeding with an unchanged result again and again
  (compared by a hash of the result). Tools meant to be polled are left
  out of this check.

Both loops of :class:`~kompany.core.harness.native_runner.NativeRunner`
(native tool_use and the JSON protocol) feed the same tracker, so the
counts and the cap text are the same on both.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable

__all__ = [
    "CallVerdict",
    "REPEAT_HINT_AT",
    "TURNS_LEFT_NOTICE_AT",
    "PROGRESS_MARKER",
    "TurnTracker",
    "call_key",
    "classify_failure",
    "last_turn_notice",
    "turns_left_notice",
]

# A call failing (or returning the same result) this many times in a row
# gets a hint in its observation; one more time and the run stops.
REPEAT_HINT_AT = 3
# The model is told how many turns are left when this many remain.
TURNS_LEFT_NOTICE_AT = 3
# The native tool_use loop has no done flag: a reply without tool calls is
# the final answer. On the last turn the model starts its reply with this
# marker when the task is not finished, so a progress summary is not
# mistaken for a finished task.
PROGRESS_MARKER = "PROGRESS:"

_URL = re.compile(r"https?://\S+")
_HTTP_STATUS = re.compile(r"^GET \S+ -> (\d{3})\b")
_ERROR_CLASS = re.compile(
    r"\b([A-Z][A-Za-z0-9]*(?:Error|Timeout|Exception|Exceeded))\b"
)
_MISSING_MODULE = re.compile(r"Cannot find module '[^']+'")
# Statuses in a structured ``{"result": {"status": ...}}`` plugin envelope
# that mean "the call did not do what was asked". Anything containing
# error/fail/timeout counts too.
_FAILED_STATUSES = frozenset({
    "NOT_LOGGED_IN", "EMPTY", "NO_MATCH", "NO_COMPOSER", "NOT_FOUND",
    "refused", "blocked", "rejected", "invalid_payload", "declined",
})
_FAILED_STATUS_WORDS = ("error", "fail", "timeout")


def _squash(text: str, limit: int = 60) -> str:
    text = _URL.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" :.-")
    return text[:limit]


def _envelope_status(observation: str) -> str | None:
    """Failure status from a structured plugin observation, if any."""
    stripped = observation.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        envelope = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(envelope, dict):
        return None
    result = envelope.get("result", envelope)
    if not isinstance(result, dict):
        return None
    status = result.get("status")
    if not isinstance(status, str) or not status:
        return None
    lowered = status.lower()
    if status in _FAILED_STATUSES or any(w in lowered for w in _FAILED_STATUS_WORDS):
        detail = result.get("detail")
        if status == "error" and isinstance(detail, str):
            match = _ERROR_CLASS.search(detail)
            if match:
                return match.group(1)
            if "timeout" in detail.lower():
                return "timeout"
        return status
    return None


def classify_failure(observation: Any) -> str | None:
    """Error class of a failed tool observation, or None if it succeeded.

    The class never carries the URL or the arguments, so the same failure
    on different URLs counts as one kind: ``HTTP 403``, ``ConnectTimeout``,
    ``GATED``, ``NO_MATCH``, ``Cannot find module``...
    """
    text = str(observation or "").strip()
    if not text:
        return None
    status = _HTTP_STATUS.match(text)
    if status:
        code = int(status.group(1))
        return f"HTTP {code}" if code >= 400 else None
    if text.startswith("GATED:"):
        return "GATED"
    envelope = _envelope_status(text)
    if envelope:
        return envelope
    head = text.split("\n", 1)[0]
    if _MISSING_MODULE.search(head):
        return "Cannot find module"
    if head.startswith("ERROR:"):
        match = _ERROR_CLASS.search(head)
        if match:
            return match.group(1)
        return "ERROR " + _squash(head[len("ERROR:"):], 40)
    match = re.match(r"^([A-Z][A-Za-z0-9]*(?:Error|Exception)):", head)
    if match:
        return match.group(1)
    return None


def call_key(tool: str, args: Any) -> str:
    """Tool + normalized arguments: the identity of "the same call"."""

    def _norm(value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, dict):
            return {str(k): _norm(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_norm(v) for v in value]
        return value

    try:
        rendered = json.dumps(
            _norm(args or {}), sort_keys=True, ensure_ascii=False,
            separators=(",", ":"), default=str,
        )
    except (TypeError, ValueError):
        rendered = repr(args)
    return f"{tool}({rendered})"


def _digest(observation: Any) -> str:
    return hashlib.sha256(
        str(observation or "").encode("utf-8", "surrogatepass")
    ).hexdigest()


def turns_left_notice(turns_left: int) -> str:
    return (
        f"[runtime] {turns_left} turns left, including this one. Plan to "
        "finish: use them for what matters most. On the last turn you must "
        "reply with a progress summary instead of calling tools."
    )


def last_turn_notice(native_tools: bool) -> str:
    if native_tools:
        how = (
            "If the task is complete, reply with your final answer. If it is "
            f"not, reply without tool calls, start with {PROGRESS_MARKER} and "
            "summarize what is done, what is left, and what to do next."
        )
    else:
        how = (
            "If the task is complete, set done=true with your final_text. If "
            "it is not, set done=false, call no tool, and put a progress "
            "summary in final_text: what is done, what is left, and what to "
            "do next."
        )
    return f"[runtime] This is your last turn. Do not call tools. {how}"


@dataclass
class CallVerdict:
    """What the runner should do with one dispatched call."""

    failure: str | None = None
    # Text to append to the observation the model sees.
    hint: str | None = None
    # Set when the run must stop now (``runtime_blocked``) with this reason.
    stop: str | None = None


@dataclass
class _CallState:
    fail_streak: int = 0
    last_failure: str | None = None
    same_streak: int = 0
    last_digest: str | None = None


@dataclass
class TurnTracker:
    """Counts per turn and per call for one run (see module docstring)."""

    polled_tools: frozenset[str] = frozenset()
    turns: int = 0
    turns_failed: int = 0
    turns_without_tool: int = 0
    calls: int = 0
    calls_failed: int = 0
    calls_repeated: int = 0
    failures: Counter = field(default_factory=Counter)
    _distinct: set[str] = field(default_factory=set)
    _seen_results: set[tuple[str, str]] = field(default_factory=set)
    _state: dict[str, _CallState] = field(default_factory=dict)
    _turn_calls: int = 0
    _turn_failed: bool = False

    # -- per call ------------------------------------------------------
    def record_call(self, tool: str, args: Any, observation: Any) -> CallVerdict:
        key = call_key(tool, args)
        digest = _digest(observation)
        failure = classify_failure(observation)
        state = self._state.setdefault(key, _CallState())

        self.calls += 1
        self._turn_calls += 1
        self._distinct.add(key)
        verdict = CallVerdict(failure=failure)

        if failure is not None:
            self.calls_failed += 1
            self._turn_failed = True
            self.failures[(tool, failure)] += 1
            if state.last_failure == failure:
                state.fail_streak += 1
            else:
                state.fail_streak = 1
                state.last_failure = failure
            state.same_streak = 0
            state.last_digest = None
            if state.fail_streak > REPEAT_HINT_AT:
                verdict.stop = (
                    f"{tool} failed {state.fail_streak} times in a row with "
                    f"the same arguments ({failure}); stopped instead of "
                    "retrying it again"
                )
            elif state.fail_streak == REPEAT_HINT_AT:
                verdict.hint = (
                    f"[runtime] This exact {tool} call has now failed "
                    f"{state.fail_streak} times in a row ({failure}). Stop "
                    "retrying it: try something different, or finish with "
                    "what you have. One more identical failure ends the run."
                )
            return verdict

        state.fail_streak = 0
        state.last_failure = None
        if (key, digest) in self._seen_results:
            self.calls_repeated += 1
        self._seen_results.add((key, digest))
        if tool in self.polled_tools:
            return verdict
        if state.last_digest == digest:
            state.same_streak += 1
        else:
            state.same_streak = 1
            state.last_digest = digest
        if state.same_streak > REPEAT_HINT_AT:
            verdict.stop = (
                f"{tool} was called {state.same_streak} times with the same "
                "arguments and returned the same result each time; stopped "
                "instead of reading it again"
            )
        elif state.same_streak == REPEAT_HINT_AT:
            verdict.hint = (
                f"[runtime] You have made this exact {tool} call "
                f"{state.same_streak} times and the result has not changed. "
                "Do not call it again: go on with what you have, or finish. "
                "Calling it again unchanged ends the run."
            )
        return verdict

    # -- per turn ------------------------------------------------------
    def end_turn(self) -> None:
        self.turns += 1
        if self._turn_calls == 0:
            self.turns_without_tool += 1
        elif self._turn_failed:
            self.turns_failed += 1
        self._turn_calls = 0
        self._turn_failed = False

    # -- reporting -----------------------------------------------------
    def failure_breakdown(self, limit: int = 4) -> str:
        parts = [
            f"{tool} {kind} \u00d7{n}"
            for (tool, kind), n in self.failures.most_common(limit)
        ]
        rest = len(self.failures) - limit
        if rest > 0:
            parts.append(f"{rest} more")
        return ", ".join(parts)

    def summary(self) -> str:
        """Counts as one line (the part of the cap text after the colon)."""
        turns = self.turns
        parts: list[str] = []
        if self.turns_failed:
            parts.append(
                f"{self.turns_failed}/{turns} turns had a failing tool call "
                f"({self.failure_breakdown()})"
            )
        else:
            working = turns - self.turns_without_tool
            parts.append(f"{working}/{turns} turns made progress (0 tool errors)")
        if self.turns_without_tool:
            parts.append(f"{self.turns_without_tool} turns called no tool")
        calls = (
            f"{self.calls} tool calls ({len(self._distinct)} distinct), "
            f"{self.calls_repeated} repeated an earlier call with the same "
            f"result, {self.calls_failed} failed"
        )
        parts.append(calls)
        return "; ".join(parts)

    def cap_error(self, max_turns: int) -> str:
        return f"turn cap {max_turns} reached: {self.summary()}"


def polled_tool_names(registry: Any, extra: Iterable[str] = ()) -> frozenset[str]:
    """Names of tools marked ``polled = True`` plus any named explicitly."""
    names = set(extra)
    for name in getattr(registry, "names", lambda: [])():
        tool = registry.get(name) if hasattr(registry, "get") else None
        if getattr(tool, "polled", False) is True:
            names.add(name)
    return frozenset(names)
