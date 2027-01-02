"""Models, estimator and tool for metered external judgment (issue #95).

Kept separate from :mod:`kompany.core.external_judgment` (cap + call paths)
so each module stays under the ADR-0003 500-line cap. The vendor rate lives
in the adapter; this generic module names no vendor price.
"""

from __future__ import annotations

import json
import math
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from kompany.plugins.contract import (
    AutonomyTier,
    CostEstimate,
    SideEffect,
    Tool,
    ToolContext,
)

JUDGMENT_TOOL_NAME = "judgment.judge"
PROVIDER_TYPESAFE = "typesafe"
DEFAULT_MODEL = "jev-latest"

QuestionType = Literal["choice", "score", "noul"]


class ExternalJudgmentError(RuntimeError):
    """Base error for the metered judgment path."""


class MissingCredentialError(ExternalJudgmentError):
    """The provider credential is absent from the credential vault."""


class ProviderError(ExternalJudgmentError):
    """The provider failed or returned an invalid response."""


class JudgmentQuestion(BaseModel):
    """One typed question. ``criteria`` follows the TypeSafe shape:
    choice → ``{option: description}``, score → ordered list of levels,
    noul → optional ``{"true": ..., "false": ...}``."""

    model_config = ConfigDict(extra="forbid")

    type: QuestionType
    instructions: str
    criteria: Any = None

    @model_validator(mode="after")
    def _valid_criteria(self) -> "JudgmentQuestion":
        if not str(self.instructions or "").strip():
            raise ValueError("instructions must not be empty")
        if self.type == "choice":
            if not isinstance(self.criteria, dict) or not self.criteria:
                raise ValueError("choice requires a non-empty criteria mapping")
        elif self.type == "score":
            if not isinstance(self.criteria, list) or not self.criteria:
                raise ValueError("score requires a non-empty criteria list")
        elif self.type == "noul":
            if self.criteria is not None and not isinstance(self.criteria, dict):
                raise ValueError("noul criteria must be an object when given")
        return self


class JudgmentInput(BaseModel):
    """Inputs accepted by the generic ``judgment.judge`` tool."""

    model_config = ConfigDict(extra="forbid")

    provider: str = PROVIDER_TYPESAFE
    model: str = DEFAULT_MODEL
    state: Any
    questions: dict[str, JudgmentQuestion] = Field(min_length=1)
    task_id: str | None = None

    @field_validator("provider", "model")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        value = str(value or "").strip()
        if not value:
            raise ValueError("must not be empty")
        return value

    @field_validator("state")
    @classmethod
    def _json_state(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("state is required")
        try:
            json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"state must be JSON-serializable: {exc}") from exc
        return value

    @field_validator("questions")
    @classmethod
    def _question_keys(
        cls, value: dict[str, JudgmentQuestion]
    ) -> dict[str, JudgmentQuestion]:
        for key in value:
            if not str(key).strip():
                raise ValueError("question ids must not be empty")
        return value


class JudgmentAnswer(BaseModel):
    """One typed answer with its probabilities."""

    model_config = ConfigDict(extra="forbid")

    type: QuestionType
    value: Any
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None
    legend: dict[str, Any] | None = None


class JudgmentUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_tokens: int = 0
    output_tokens: int = 0


class ProviderResult(BaseModel):
    """What a provider adapter returns before the tool wraps it."""

    model_config = ConfigDict(extra="forbid")

    model: str
    answers: dict[str, JudgmentAnswer]
    usage: JudgmentUsage
    cost_usd: float | None = None


class JudgmentOutput(BaseModel):
    """Output of ``judgment.judge`` — also the tool-action result shape.

    ``spent_usd`` is the name ``core/tool_actions.py`` books as
    ``tool_cost`` on an approved action; it equals the actual
    ``cost_usd`` computed from the provider response.
    """

    model_config = ConfigDict(extra="forbid")

    ok: bool = True
    detail: str = ""
    provider: str = ""
    model: str = ""
    answers: dict[str, JudgmentAnswer] = Field(default_factory=dict)
    usage: JudgmentUsage = Field(default_factory=JudgmentUsage)
    cost_usd: float = 0.0
    spent_usd: float = 0.0
    currency: str = "USD"


# ---------------------------------------------------------------------------
# Provider pricing + request estimation
# ---------------------------------------------------------------------------


def provider_prices(provider: str) -> tuple[float, float]:
    """``(input_usd_per_mtok, output_usd_per_mtok)`` for a provider id."""
    if provider == PROVIDER_TYPESAFE:
        from kompany.integrations import typesafe_judgment

        return (
            float(typesafe_judgment.PRICE_PER_MTOK_USD),
            float(typesafe_judgment.OUTPUT_PRICE_PER_MTOK_USD),
        )
    return 0.0, 0.0


def build_provider_payload(inputs: JudgmentInput) -> dict[str, Any]:
    """The provider-facing request body (also the estimator's input)."""
    questions: dict[str, Any] = {}
    for key, question in inputs.questions.items():
        body: dict[str, Any] = {
            "type": question.type,
            "instructions": question.instructions,
        }
        if question.criteria is not None:
            body["criteria"] = question.criteria
        questions[key] = body
    return {"model": inputs.model, "state": inputs.state, "questions": questions}


def estimate_input_tokens(payload: Mapping[str, Any]) -> int:
    """Conservative token estimate from the serialized request size.

    Used only for the pre-call budget cap, never for the booked cost — the
    ledger gets the actual cost from the response usage.
    """
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return max(1, (len(raw) + 3) // 4 + 16)


def estimate_cost_usd(inputs: JudgmentInput) -> float:
    input_price, _output_price = provider_prices(inputs.provider)
    tokens = estimate_input_tokens(build_provider_payload(inputs))
    return tokens * input_price / 1_000_000.0


# ---------------------------------------------------------------------------
# The generic tool
# ---------------------------------------------------------------------------


def _run_provider(inputs: JudgmentInput, ctx: ToolContext) -> ProviderResult:
    if inputs.provider == PROVIDER_TYPESAFE:
        from kompany.integrations.typesafe_judgment import run_typesafe

        return run_typesafe(inputs, getattr(ctx, "credentials", None))
    raise ProviderError(f"unknown judgment provider: {inputs.provider!r}")


class JudgmentTool(Tool):
    """Generic metered external-judgment tool (registered by the
    ``typesafe_judgment`` integration)."""

    name = JUDGMENT_TOOL_NAME
    description = (
        "Run a metered external judgment call: typed questions (choice, "
        "score, noul) over shared state, returning typed answers with "
        "probabilities. Costs real money and is booked as tool_cost."
    )
    input_schema = JudgmentInput
    output_schema = JudgmentOutput
    side_effect = SideEffect.SPEND
    autonomy_tier = AutonomyTier.APPROVAL

    def estimate_cost(self, inputs: BaseModel) -> CostEstimate:
        parsed = (
            inputs
            if isinstance(inputs, JudgmentInput)
            else JudgmentInput(**inputs.model_dump())
        )
        return CostEstimate(
            llm_usd=0.0,
            external_usd=estimate_cost_usd(parsed),
            confidence=0.5,
        )

    def execute(self, inputs: BaseModel, ctx: ToolContext) -> BaseModel:
        parsed = (
            inputs
            if isinstance(inputs, JudgmentInput)
            else JudgmentInput(**inputs.model_dump())
        )
        try:
            result = _run_provider(parsed, ctx)
        except (MissingCredentialError, ProviderError) as exc:
            return JudgmentOutput(
                ok=False,
                detail=str(exc),
                provider=parsed.provider,
                model=parsed.model,
            )
        except Exception as exc:  # noqa: BLE001 — report, never fabricate
            return JudgmentOutput(
                ok=False,
                detail=f"judgment provider error: {type(exc).__name__}: {exc}",
                provider=parsed.provider,
                model=parsed.model,
            )
        cost = result.cost_usd
        if cost is None:
            cost = estimate_cost_usd(parsed)
        cost = float(cost)
        if not math.isfinite(cost) or cost < 0:
            return JudgmentOutput(
                ok=False,
                detail=f"provider returned an invalid cost: {cost!r}",
                provider=parsed.provider,
                model=result.model,
            )
        return JudgmentOutput(
            ok=True,
            provider=parsed.provider,
            model=result.model,
            answers=result.answers,
            usage=result.usage,
            cost_usd=cost,
            spent_usd=cost,
        )


__all__ = [
    "DEFAULT_MODEL",
    "JUDGMENT_TOOL_NAME",
    "PROVIDER_TYPESAFE",
    "ExternalJudgmentError",
    "JudgmentAnswer",
    "JudgmentInput",
    "JudgmentOutput",
    "JudgmentQuestion",
    "JudgmentTool",
    "JudgmentUsage",
    "MissingCredentialError",
    "ProviderError",
    "ProviderResult",
    "build_provider_payload",
    "estimate_cost_usd",
    "estimate_input_tokens",
    "provider_prices",
]
