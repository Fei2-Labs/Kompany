"""TypeSafe Jev adapter for the metered external-judgment tool (issue #95).

Calls ``POST /v1/systemone`` with the API key from the encrypted credential
vault (``typesafe_api_key``). The response's ``usage`` gives the billable
input/output tokens; cost is computed from that usage and the model's
published rate (output tokens are currently free). The request itself is
never logged and the key is never echoed in errors.

No live key is needed in tests: ``send_request`` is the single network
seam and fixture tests replace it with a recorded response.
"""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping

from kompany.core.external_judgment import (
    JudgmentAnswer,
    JudgmentInput,
    JudgmentTool,
    JudgmentUsage,
    MissingCredentialError,
    ProviderError,
    ProviderResult,
    build_provider_payload,
)
from kompany.plugins.contract import Integration, Tool

CREDENTIAL_NAME = "typesafe_api_key"
DEFAULT_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
REQUEST_TIMEOUT_SECONDS = 30.0

# TypeSafe's published standard input rate (USD per million input tokens),
# verified against docs.typesafe.ai/go/models.md on 2027-01-02: $0.042 for
# jev-1.16.0 / 1.14.0 / 1.13.0; output tokens are free.
PRICE_PER_MTOK_USD = 0.042
OUTPUT_PRICE_PER_MTOK_USD = 0.0

Transport = Callable[[dict[str, Any], str], dict[str, Any]]


def _error_detail(raw: bytes) -> str:
    text = raw.decode("utf-8", "ignore").strip()
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        detail = parsed.get("detail") or parsed.get("message") or parsed.get("error")
        if isinstance(detail, dict):
            detail = detail.get("message") or json.dumps(detail, ensure_ascii=True)
        if detail:
            text = str(detail)
    text = " ".join(text.split())
    return text[:300] if text else "no response body"


def send_request(
    payload: dict[str, Any],
    api_key: str,
    *,
    endpoint: str = DEFAULT_ENDPOINT,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """POST one System One request. Raises :class:`ProviderError` on failure."""
    from kompany.core.restart_needed import refuse_outbound

    refuse_outbound("TypeSafe judgment")
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Kompany/0.1 (+https://kompany.dev)",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise ProviderError(
            f"TypeSafe API error (HTTP {exc.code}): {_error_detail(exc.read())}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ProviderError(
            f"TypeSafe request failed: {type(exc).__name__}: {reason}"
        ) from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderError("TypeSafe returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise ProviderError("TypeSafe returned a non-object response")
    return data


def _number(value: Any, *, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError(f"TypeSafe returned an invalid {what}")
    number = float(value)
    if not math.isfinite(number):
        raise ProviderError(f"TypeSafe returned an invalid {what}")
    return number


def _probability_map(value: Any, *, what: str) -> dict[str, float]:
    if not isinstance(value, dict):
        raise ProviderError(f"TypeSafe returned invalid {what}")
    out: dict[str, float] = {}
    for key, raw in value.items():
        out[str(key)] = _number(raw, what=f"{what} entry")
    return out


def _int_tokens(value: Any, *, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProviderError(f"TypeSafe response missing {what}")
    return value


def _parse_usage_and_cost(
    response: Mapping[str, Any], usage_raw: Any
) -> tuple[JudgmentUsage, float]:
    if not isinstance(usage_raw, dict):
        raise ProviderError("TypeSafe response missing usage")
    input_tokens = _int_tokens(usage_raw.get("input_tokens"), what="usage.input_tokens")
    output_tokens = _int_tokens(
        usage_raw.get("output_tokens"), what="usage.output_tokens"
    )
    usage = JudgmentUsage(input_tokens=input_tokens, output_tokens=output_tokens)
    explicit = response.get("cost_usd")
    if explicit is None:
        explicit = usage_raw.get("cost_usd")
    if explicit is not None:
        cost = _number(explicit, what="cost_usd")
        if cost < 0:
            raise ProviderError("TypeSafe returned an invalid cost_usd")
    else:
        cost = (
            input_tokens * PRICE_PER_MTOK_USD
            + output_tokens * OUTPUT_PRICE_PER_MTOK_USD
        ) / 1_000_000.0
    return usage, cost


def _parse_answer(
    key: str, question: Any, raw: Any
) -> JudgmentAnswer:
    if not isinstance(raw, dict):
        raise ProviderError(f"TypeSafe response missing answer for question {key!r}")
    answer_type = raw.get("type")
    if answer_type != question.type:
        raise ProviderError(
            f"TypeSafe answered {answer_type!r} for {question.type!r} question {key!r}"
        )
    if question.type == "noul":
        probability = _number(raw.get("noul"), what=f"noul answer for {key!r}")
        if not 0.0 <= probability <= 1.0:
            raise ProviderError(f"TypeSafe returned an out-of-range noul for {key!r}")
        return JudgmentAnswer(
            type="noul",
            value=probability,
            probabilities={"true": probability, "false": 1.0 - probability},
            confidence=None,
        )
    if question.type == "choice":
        choice = raw.get("choice")
        if not isinstance(choice, str) or not choice:
            raise ProviderError(f"TypeSafe returned an invalid choice for {key!r}")
        criteria = question.criteria if isinstance(question.criteria, dict) else {}
        if criteria and choice not in criteria:
            raise ProviderError(
                f"TypeSafe chose {choice!r}, not in the criteria for {key!r}"
            )
        confidence = _number(raw.get("confidence"), what=f"confidence for {key!r}")
        probabilities = _probability_map(
            raw.get("probabilities"), what=f"probabilities for {key!r}"
        )
        return JudgmentAnswer(
            type="choice",
            value=choice,
            probabilities=probabilities,
            confidence=confidence,
        )
    # score
    score = _number(raw.get("score"), what=f"score for {key!r}")
    confidence = _number(raw.get("confidence"), what=f"confidence for {key!r}")
    probabilities = _probability_map(
        raw.get("probabilities"), what=f"probabilities for {key!r}"
    )
    legend = raw.get("legend")
    if legend is not None and not isinstance(legend, dict):
        raise ProviderError(f"TypeSafe returned an invalid legend for {key!r}")
    return JudgmentAnswer(
        type="score",
        value=score,
        probabilities=probabilities,
        confidence=confidence,
        legend=legend,
    )


def run_typesafe(
    inputs: JudgmentInput,
    credentials: Any,
    *,
    transport: Transport | None = None,
    endpoint: str = DEFAULT_ENDPOINT,
) -> ProviderResult:
    """Call TypeSafe for ``inputs`` and return typed answers + actual cost."""
    if credentials is None:
        raise MissingCredentialError(
            f"missing credential: {CREDENTIAL_NAME} (credential vault unavailable)"
        )
    try:
        api_key = credentials.get(CREDENTIAL_NAME)
    except Exception as exc:  # noqa: BLE001 — surface, never echo a secret
        raise MissingCredentialError(
            f"could not read {CREDENTIAL_NAME} from the credential vault: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(api_key, str) or not api_key.strip():
        raise MissingCredentialError(
            f"missing credential: {CREDENTIAL_NAME} "
            f"(set it with `kompany credential-set {CREDENTIAL_NAME}`)"
        )

    payload = build_provider_payload(inputs)
    if transport is not None:
        response = transport(payload, api_key)
    else:
        response = send_request(payload, api_key, endpoint=endpoint)
    if not isinstance(response, dict):
        raise ProviderError("TypeSafe returned a non-object response")

    model = response.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ProviderError("TypeSafe response missing model")
    answers_raw = response.get("answers")
    if not isinstance(answers_raw, dict):
        raise ProviderError("TypeSafe response missing answers")
    usage, cost = _parse_usage_and_cost(response, response.get("usage"))
    answers = {
        key: _parse_answer(key, question, answers_raw.get(key))
        for key, question in inputs.questions.items()
    }
    return ProviderResult(
        model=model.strip(),
        answers=answers,
        usage=usage,
        cost_usd=cost,
    )


class TypeSafeJudgmentIntegration(Integration):
    """TypeSafe Jev: metered external judgment provider."""

    integration_id = "typesafe_judgment"
    display_name = "TypeSafe Jev"
    required_credentials = (CREDENTIAL_NAME,)

    def tools(self) -> list[Tool]:
        return [JudgmentTool()]


__all__ = [
    "CREDENTIAL_NAME",
    "DEFAULT_ENDPOINT",
    "OUTPUT_PRICE_PER_MTOK_USD",
    "PRICE_PER_MTOK_USD",
    "REQUEST_TIMEOUT_SECONDS",
    "TypeSafeJudgmentIntegration",
    "run_typesafe",
    "send_request",
]
