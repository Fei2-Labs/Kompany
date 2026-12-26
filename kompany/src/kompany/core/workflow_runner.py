"""Workflow YAML interpreter — the runtime side of ``Workflow`` plugins.

A Pro / community Workflow plugin (see :mod:`kompany.plugins.contract`)
declares its top-level orchestration as a YAML step list so the engine
can compute cost preview, AutonomyGate routing, and audit metadata
BEFORE running. Individual steps that need imperative logic point at a
Python callable via the workflow's ``python_callables`` mapping.

MVP scope: parsing, validation, cost summation, ordered step iteration.
Real LLM / Tool invocation is delegated to a pluggable ``StepExecutor``
so this module can ship in isolation; the production executor lands in
the Pro reference-workflows slice (A2).
"""

from __future__ import annotations

import string
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

from kompany.plugins.contract import AutonomyTier, CostEstimate, NoData


class WorkflowYAMLInvalid(ValueError):
    """Raised when a workflow YAML is malformed or fails contract validation."""


_TOP_REQUIRED = ("workflow_id", "display_name", "steps")
_STEP_REQUIRED = ("id", "agent_role")
_VALID_AUTONOMY = {t.value for t in AutonomyTier}
# Optional top-level ``inputs:`` block — declares the placeholders a
# workflow's prompt templates expect from the founder (or from company
# state via ``source``). Additive to the 1.1.x contract; a missing block
# means "no declared inputs" so older plugin YAMLs keep loading.
_INPUT_ALLOWED_KEYS = {"name", "description", "required", "source", "default", "example"}


@dataclass
class StepResult:
    step_id: str
    output: Any = None
    cost_usd: float = 0.0
    skipped: bool = False
    error: str | None = None
    no_data: str | None = None
    """Why the step had nothing to work on; set, it ends the run early."""


def no_data_result(step_id: str, exc: NoData) -> StepResult:
    return StepResult(step_id=step_id, no_data=str(exc) or "no data")


@dataclass
class WorkflowRunResult:
    workflow_id: str
    steps: list[StepResult] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    """All step outputs so far (seeded + produced) — the resume checkpoint."""

    @property
    def total_cost_usd(self) -> float:
        return sum(s.cost_usd for s in self.steps)

    @property
    def ok(self) -> bool:
        return all(s.error is None and s.no_data is None for s in self.steps)

    @property
    def no_data_step(self) -> StepResult | None:
        """The step that ended the run because it had nothing to work on."""
        return next((s for s in self.steps if s.no_data is not None), None)


# A StepExecutor takes the step dict + accumulated prior outputs + a free-form
# context object, and returns a StepResult. The engine wires its production
# executor (LLM + Tool dispatch + AutonomyGate) when constructing a runner.
StepExecutor = Callable[
    [Mapping[str, Any], Mapping[str, Any], Any],
    StepResult,
]


class WorkflowRunner:
    """Loads a workflow YAML and runs its steps in declared order."""

    def __init__(
        self,
        yaml_source: Path | str | dict[str, Any],
        python_callables: Mapping[str, Callable[..., Any]] | None = None,
        step_executor: StepExecutor | None = None,
    ):
        if isinstance(yaml_source, dict):
            self._data = dict(yaml_source)
        else:
            p = Path(yaml_source)
            if not p.exists():
                raise WorkflowYAMLInvalid(f"Workflow YAML not found: {p}")
            self._data = yaml.safe_load(p.read_text()) or {}
            if not isinstance(self._data, dict):
                raise WorkflowYAMLInvalid(
                    f"Workflow YAML must be a mapping: {p}"
                )

        self._validate(self._data)
        self.python_callables = dict(python_callables or {})
        self._step_executor = step_executor

    @staticmethod
    def _validate(data: dict[str, Any]) -> None:
        for field_ in _TOP_REQUIRED:
            if field_ not in data or data[field_] in (None, ""):
                raise WorkflowYAMLInvalid(
                    f"Workflow YAML missing required field '{field_}'"
                )
        steps = data["steps"]
        if not isinstance(steps, list) or len(steps) == 0:
            raise WorkflowYAMLInvalid("Workflow 'steps' must be a non-empty list")

        WorkflowRunner._validate_inputs(data.get("inputs"))

        seen_ids: set[str] = set()
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                raise WorkflowYAMLInvalid(f"Step {i} must be a mapping")
            for field_ in _STEP_REQUIRED:
                if not step.get(field_):
                    raise WorkflowYAMLInvalid(
                        f"Step {i} missing required field '{field_}'"
                    )
            sid = step["id"]
            if sid in seen_ids:
                raise WorkflowYAMLInvalid(f"Duplicate step id: {sid!r}")
            seen_ids.add(sid)
            autonomy = step.get("autonomy_tier", "auto")
            if autonomy not in _VALID_AUTONOMY:
                raise WorkflowYAMLInvalid(
                    f"Step {sid!r} has invalid autonomy_tier '{autonomy}'. "
                    f"Valid: {sorted(_VALID_AUTONOMY)}"
                )
            WorkflowRunner._validate_skills(sid, step.get("skills"))

    @staticmethod
    def _validate_skills(sid: str, raw: Any) -> None:
        """``skills:`` is absent, a bool, or a mapping with scopes/limit/query."""
        if raw is None or isinstance(raw, bool):
            return
        if not isinstance(raw, dict):
            raise WorkflowYAMLInvalid(f"Step {sid!r}: 'skills' must be true/false or a mapping")
        unknown = set(raw) - {"scopes", "limit", "query"}
        if unknown:
            raise WorkflowYAMLInvalid(f"Step {sid!r}: unknown 'skills' keys {sorted(unknown)}")
        scopes = raw.get("scopes")
        if scopes is not None:
            from kompany.state.skills import SCOPES

            if not isinstance(scopes, list) or not scopes or any(sc not in SCOPES for sc in scopes):
                raise WorkflowYAMLInvalid(f"Step {sid!r}: 'skills.scopes' must be a non-empty subset of {list(SCOPES)}")
        if "limit" in raw and (not isinstance(raw["limit"], int) or raw["limit"] < 1):
            raise WorkflowYAMLInvalid(f"Step {sid!r}: 'skills.limit' must be a positive integer")

    @staticmethod
    def _validate_inputs(inputs: Any) -> None:
        if inputs is None:
            return
        if not isinstance(inputs, list):
            raise WorkflowYAMLInvalid("Workflow 'inputs' must be a list")
        seen: set[str] = set()
        for i, spec in enumerate(inputs):
            if not isinstance(spec, dict):
                raise WorkflowYAMLInvalid(f"Input {i} must be a mapping")
            name = spec.get("name")
            if not name or not isinstance(name, str):
                raise WorkflowYAMLInvalid(f"Input {i} missing required field 'name'")
            if name in seen:
                raise WorkflowYAMLInvalid(f"Duplicate input name: {name!r}")
            seen.add(name)
            unknown = set(spec) - _INPUT_ALLOWED_KEYS
            if unknown:
                raise WorkflowYAMLInvalid(
                    f"Input {name!r} has unknown field(s) {sorted(unknown)}. "
                    f"Allowed: {sorted(_INPUT_ALLOWED_KEYS)}"
                )
            if "required" in spec and not isinstance(spec["required"], bool):
                raise WorkflowYAMLInvalid(f"Input {name!r}: 'required' must be a boolean")
            if "source" in spec and not isinstance(spec["source"], str):
                raise WorkflowYAMLInvalid(f"Input {name!r}: 'source' must be a string")

    @property
    def workflow_id(self) -> str:
        return self._data["workflow_id"]

    @property
    def description(self) -> str:
        return str(self._data.get("description") or "").strip()

    @property
    def inputs(self) -> list[dict[str, Any]]:
        """Declared inputs, normalised: ``required`` defaults to ``True``;
        ``description`` / ``source`` / ``default`` / ``example`` default to
        ``None``. Empty list when the YAML has no ``inputs:`` block."""
        out: list[dict[str, Any]] = []
        for spec in self._data.get("inputs") or []:
            out.append(
                {
                    "name": spec["name"],
                    "description": spec.get("description"),
                    "required": bool(spec.get("required", True)),
                    "source": spec.get("source"),
                    "default": spec.get("default"),
                    "example": spec.get("example"),
                }
            )
        return out

    def missing_inputs(self, scope: Mapping[str, Any]) -> list[str]:
        """Names of ``required`` inputs absent from ``scope`` (after the
        caller applied auto-fill and defaults). ``None`` counts as absent."""
        return [
            spec["name"]
            for spec in self.inputs
            if spec["required"] and scope.get(spec["name"]) is None
        ]

    def template_placeholders(self) -> set[str]:
        """Every ``{name}`` referenced by any step's ``prompt_template``.

        Used to assert that a workflow's prompts only reference declared
        inputs or prior step ids — the guarantee behind "no LLM spend on a
        prompt containing a literal ``{idea}``".
        """
        names: set[str] = set()
        fmt = string.Formatter()
        for step in self._data["steps"]:
            template = step.get("prompt_template") or ""
            for _, field_name, _, _ in fmt.parse(template):
                if field_name:
                    # ``{a.b}`` / ``{a[0]}`` → root name only.
                    names.add(field_name.split(".")[0].split("[")[0])
        return names

    @property
    def display_name(self) -> str:
        return self._data["display_name"]

    @property
    def steps(self) -> list[dict[str, Any]]:
        return list(self._data["steps"])

    def estimate_cost(self) -> CostEstimate:
        """Sum of per-step ``cost_estimate_usd`` (LLM-side).

        Steps lacking a cost estimate are assumed free; ``python_callable``
        steps are opaque to the runner so their cost field is honored if
        present but otherwise treated as zero. Confidence drops below 1.0
        when any step lacks an estimate.
        """
        llm_total = 0.0
        missing = 0
        for step in self._data["steps"]:
            est = step.get("cost_estimate_usd")
            if est is None:
                missing += 1
                continue
            try:
                llm_total += float(est)
            except (TypeError, ValueError):
                missing += 1
        steps_count = len(self._data["steps"])
        confidence = 1.0 if missing == 0 else max(0.0, 1.0 - missing / steps_count)
        return CostEstimate(llm_usd=llm_total, confidence=confidence)

    def run(
        self,
        ctx: Any = None,
        *,
        start_at: str | None = None,
        prior_outputs: Mapping[str, Any] | None = None,
        force_auto: frozenset[str] | set[str] | None = None,
    ) -> WorkflowRunResult:
        """Execute steps in declared order.

        Requires a ``step_executor`` to have been provided to the
        constructor — this module ships without a default executor by
        design (see module docstring).

        Resume support (approval gates): ``start_at`` skips every step before
        the named one, ``prior_outputs`` seeds the outputs those skipped steps
        produced, and ``force_auto`` names steps whose ``autonomy_tier`` is
        treated as ``auto`` for this run only — the engine passes the step
        the founder just approved.
        """
        if self._step_executor is None:
            raise WorkflowYAMLInvalid(
                "WorkflowRunner has no step_executor configured. "
                "Pass one to the constructor or use a higher-level runner "
                "that wires the production executor."
            )
        if start_at is not None and start_at not in {s["id"] for s in self._data["steps"]}:
            raise WorkflowYAMLInvalid(f"start_at step {start_at!r} is not in this workflow")

        result = WorkflowRunResult(workflow_id=self.workflow_id)
        outputs: dict[str, Any] = dict(prior_outputs or {})
        forced = set(force_auto or ())
        started = start_at is None

        for step in self._data["steps"]:
            if not started:
                if step["id"] != start_at:
                    continue
                started = True
            if step["id"] in forced and step.get("autonomy_tier") != "auto":
                step = {**step, "autonomy_tier": "auto"}
            try:
                step_res = self._step_executor(step, outputs, ctx)
            except NoData as exc:
                step_res = no_data_result(step["id"], exc)
            except Exception as exc:  # noqa: BLE001 — surface via StepResult.error
                step_res = StepResult(
                    step_id=step["id"], error=f"{type(exc).__name__}: {exc}"
                )
            result.steps.append(step_res)
            if step_res.error or step_res.no_data is not None:
                break
            outputs[step_res.step_id] = step_res.output

        result.outputs = outputs
        return result

    def resolve_python_callable(self, step_id: str) -> Callable[..., Any] | None:
        """Look up a Python escape-hatch callable for a step.

        Production step executors call this when they encounter a step
        with a ``python_callable`` field. Returns ``None`` if no mapping
        exists; the executor should raise to surface the misconfiguration.
        """
        for step in self._data["steps"]:
            if step["id"] != step_id:
                continue
            key = step.get("python_callable")
            if not key:
                return None
            return self.python_callables.get(key)
        return None
