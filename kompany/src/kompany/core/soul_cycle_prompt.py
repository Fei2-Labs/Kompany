"""Instruction body for one recurring soul growth cycle."""

from __future__ import annotations

from typing import Any

from kompany.core.soul_cycle_controls import DEFAULT_MAX_COMMENTS_PER_CYCLE


def cycle_task_prompt(role: str, cadence: dict[str, Any]) -> str:
    """Build the cycle instruction body for the task.

    ``role`` is the soul's role (e.g. ``linkedin_growth``). Tool names are
    ``{integration_id}.{action}`` (e.g. ``linkedin.feed``), NOT
    ``{role}.{action}`` — the integration_id is read from the soul YAML
    and threaded in via ``cadence["integration_id"]`` by the caller. Falls
    back to ``role`` as the integration_id for backwards compatibility.

    Issue #141: a feed index names a position on one page load, not a post
    or a person. Anti-repeat and engage targets use the stable keys the feed
    returns, and one engage call carries fallback candidates so a post that
    cannot take a comment does not end the cycle with no action. The
    proposal gate counts that call once against ``max_comments_per_cycle``.
    """
    integration_id = cadence.get("integration_id") or role
    max_comments = cadence.get("max_comments_per_cycle", DEFAULT_MAX_COMMENTS_PER_CYCLE)
    max_posts = cadence.get("max_original_posts_per_day", 2)
    anti_repeat = cadence.get("anti_repeat_days", 7)
    history_tool = str(cadence.get("engagement_history_tool", "")).strip()
    history_instruction = (
        f"2. Call {history_tool} and skip authors engaged in the last "
        f"{anti_repeat} days and posts already commented on. Its "
        "recent_author_keys, recent_post_keys and "
        "replied_thread_fingerprints are the only completed-action "
        "anti-repeat source; compare them with each feed post's author_key "
        "and post_key, never with its idx. Never read its private ledger as "
        "a workspace file, and never substitute engaged.jsonl, old journals, "
        "or candidate files for this tool result.\n"
        if history_tool
        else (
            "2. Skip authors already engaged within the configured "
            f"{anti_repeat}-day anti-repeat window. Identify authors and "
            "posts by author_key and post_key, never by feed idx.\n"
        )
    )
    scheduler_mode = str(cadence.get("scheduler_mode", "native")).strip().lower()
    dry_run_instruction = (
        "DRY-RUN ONLY: read tools may run, but do not propose or execute any "
        "external action. Produce candidate envelopes for verification.\n"
        if scheduler_mode == "dry_run"
        else ""
    )
    return (
        f"Run one {role} growth cycle now:\n"
        f"{dry_run_instruction}"
        f"1. Call {integration_id}.feed to discover on-theme posts (use a content-search query, not the home feed). "
        "Only posts whose text is the post body count as candidates; skip items that carry only the author header, "
        "have can_comment false, or have recently_engaged true.\n"
        f"{history_instruction}"
        f"3. Choose at most one policy-compliant external action for this cycle: "
        f"call {integration_id}.engage to comment (up to {max_comments}) or like, "
        f"call {integration_id}.follow using a feed-provided profile URL, or call "
        f"{integration_id}.reply for one substantive reply. Never send a direct message.\n"
        f"   Target a post by its stable key (post:<post_key>, else the author_key), never by idx. "
        f"When commenting, also pass up to two more eligible candidates as fallbacks, best first, each with its "
        f"own comment text. If a post cannot take the comment (NO_COMMENT_BTN, NO_MATCH, author engaged recently), "
        f"the tool moves to the next candidate and still posts at most one comment per call.\n"
        f"4. Alternatively, if a clearly on-topic, non-pitch, zero-fabrication "
        f"original post is ready, call {integration_id}.post (max {max_posts}/day).\n"
        f"5. Call {integration_id}.notifications; classify substantive replies for one bounded response and record low-signal skips.\n"
        f"6. Call {integration_id}.metrics and record the snapshot in the journal.\n"
        f"7. If any tool returns NOT_LOGGED_IN, stop and surface a system alert — do not retry.\n"
        f"Every external action is policy-gated and audited. Never retry a refused or failed action; "
        f"the fallbacks inside one engage call are not a retry.\n"
    )
