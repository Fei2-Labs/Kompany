"""Webhooks — HTTP POST notifications on engine events.

Issue #155: when the ticker assigns a task to an agent role, fire an
HTTP POST to a configured endpoint so external systems (e.g. Kiro Crew
bots) learn about new work instantly instead of polling.

Design decisions
----------------
* **Best-effort, never blocking.** A webhook failure must not stall a
  task or crash the ticker. Errors are logged and audited, never raised.
* **HMAC-SHA256 signing.** The ``X-Kompany-Signature`` header carries
  ``sha256=<hex>`` so the receiver can verify authenticity. The secret
  is read from config (``webhooks.task_assigned.secret``), which
  supports ``$ENV_VAR`` expansion for vault-stored values.
* **Role filtering.** ``roles: [cto, cmo]`` limits which agent roles
  trigger the webhook; ``roles: ["all"]`` or omission means every role.
* **Synchronous HTTP.** The ticker runs in an async loop but the
  advance step is sync (``run_one_pending``). We use ``urllib.request``
  (stdlib) to avoid adding a dependency. A 5-second timeout keeps the
  tick bounded.
* **Kiro Crew auth mode.** ``auth_mode: kirocrew`` sends the payload
  wrapped as a Kiro Crew inbound webhook message with Bearer token,
  timestamp, and HMAC-SHA256 request signing per the Kiro Crew spec.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any

log = logging.getLogger(__name__)

# Hard timeout for the HTTP POST (seconds).
WEBHOOK_TIMEOUT_SECONDS = 5


def _resolve_env(value: str) -> str:
    """Expand ``$VAR`` or ``${VAR}`` references in a config string."""
    if not value:
        return value
    if value.startswith("$"):
        var_name = value.lstrip("$").strip("{}")
        return os.environ.get(var_name, "")
    return value


def _sign_payload(payload_bytes: bytes, secret: str) -> str:
    """HMAC-SHA256 signature as ``sha256=<hex>``."""
    mac = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


def _build_task_assigned_payload(
    *,
    project_id: str,
    project_name: str,
    task_id: str,
    task_title: str,
    assigned_role: str,
    priority: str = "normal",
) -> dict[str, Any]:
    """Build the ``task.assigned`` webhook payload."""
    return {
        "event": "task.assigned",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "project_id": project_id,
        "project_name": project_name,
        "task_id": task_id,
        "task_title": task_title,
        "assigned_role": assigned_role,
        "priority": priority,
    }


def _role_matches(assigned_role: str, configured_roles: list[str] | None) -> bool:
    """True when ``assigned_role`` passes the role filter."""
    if not configured_roles:
        return True  # no filter = all roles
    return "all" in configured_roles or assigned_role in configured_roles


def _send_webhook(url: str, payload: dict, secret: str) -> bool:
    """POST ``payload`` as JSON. Returns True on 2xx, False otherwise."""
    from kompany.core.text import clean_text, clean_value

    url = clean_text(url, where="webhooks.url")
    payload = clean_value(payload, where="webhooks.payload")
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Kompany-Webhook/1.0",
    }
    if secret:
        headers["X-Kompany-Signature"] = _sign_payload(body, secret)

    from kompany.core.restart_needed import refuse_outbound

    refuse_outbound("webhook")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT_SECONDS) as resp:
            status = resp.status
            if 200 <= status < 300:
                return True
            log.warning("webhook POST to %s returned HTTP %d", url, status)
            return False
    except urllib.error.HTTPError as exc:
        log.warning("webhook POST to %s failed: HTTP %d", url, exc.code)
        return False
    except Exception as exc:  # noqa: BLE001 — network is best-effort
        log.warning("webhook POST to %s failed: %s", url, exc)
        return False


def _send_webhook_kirocrew(
    url: str,
    payload: dict,
    *,
    bearer_token: str,
    signing_secret: str = "",
    session_key: str = "",
    name: str = "Kompany",
) -> bool:
    """POST ``payload`` wrapped as a Kiro Crew inbound webhook message.

    Sends ``Authorization: Bearer`` plus, when ``signing_secret`` is set,
    ``X-KiroCrew-Timestamp`` and ``X-KiroCrew-Signature`` per the Kiro
    Crew inbound-webhooks spec. Returns True on 2xx, False otherwise.
    """
    if not bearer_token:
        log.warning("webhook kirocrew auth: bearer_token is empty, skipping")
        return False

    from kompany.core.text import clean_text, clean_value

    payload = clean_value(payload, where="webhooks.kirocrew.payload")
    url = clean_text(url, where="webhooks.kirocrew.url")
    # Wrap the Kompany payload as a Kiro Crew message.
    envelope: dict[str, Any] = {
        "message": json.dumps(payload),
        "name": clean_text(name, where="webhooks.kirocrew.name"),
    }
    if session_key:
        envelope["sessionKey"] = session_key

    body = json.dumps(envelope, separators=(",", ":")).encode("utf-8")

    # Extract origin from URL for CSRF check.
    from urllib.parse import urlparse
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Kompany-Webhook/1.0",
        "Origin": origin,
        "Authorization": f"Bearer {bearer_token}",
    }

    if signing_secret:
        ts = str(int(time.time()))
        signed_string = f"{ts}.".encode("utf-8") + body
        mac = hmac.new(
            signing_secret.encode("utf-8"), signed_string, hashlib.sha256
        )
        headers["X-KiroCrew-Timestamp"] = ts
        headers["X-KiroCrew-Signature"] = f"sha256={mac.hexdigest()}"

    from kompany.core.restart_needed import refuse_outbound

    refuse_outbound("webhook")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT_SECONDS) as resp:
            status = resp.status
            if 200 <= status < 300:
                return True
            log.warning("webhook POST (kirocrew) to %s returned HTTP %d", url, status)
            return False
    except urllib.error.HTTPError as exc:
        log.warning("webhook POST (kirocrew) to %s failed: HTTP %d", url, exc.code)
        return False
    except Exception as exc:  # noqa: BLE001 — network is best-effort
        log.warning("webhook POST (kirocrew) to %s failed: %s", url, exc)
        return False


def fire_task_assigned(
    settings: Any,
    *,
    project_id: str,
    project_name: str,
    task_id: str,
    task_title: str,
    assigned_role: str,
    priority: str = "normal",
    audit: Any | None = None,
) -> bool:
    """Fire a ``task.assigned`` webhook if configured. Returns True on success.

    ``settings`` is a ``KompanySettings`` instance. The webhook config is
    read from ``settings.webhooks["task_assigned"]``.

    ``audit`` is an optional ``AuditLog`` instance for recording the
    attempt (best-effort).
    """
    webhooks = getattr(settings, "webhooks", None)
    if not webhooks or not isinstance(webhooks, dict):
        return False

    hook_cfg = webhooks.get("task_assigned")
    if not hook_cfg or not isinstance(hook_cfg, dict):
        return False

    url = hook_cfg.get("url", "").strip()
    if not url:
        return False

    # Role filter
    roles = hook_cfg.get("roles")
    if isinstance(roles, list):
        roles = [str(r).strip().lower() for r in roles]
    else:
        roles = None
    if not _role_matches(assigned_role.lower(), roles):
        return False

    secret = _resolve_env(hook_cfg.get("secret", ""))
    payload = _build_task_assigned_payload(
        project_id=project_id,
        project_name=project_name,
        task_id=task_id,
        task_title=task_title,
        assigned_role=assigned_role,
        priority=priority,
    )

    auth_mode = hook_cfg.get("auth_mode", "kompany")
    if auth_mode == "kirocrew":
        ok = _send_webhook_kirocrew(
            url,
            payload,
            bearer_token=_resolve_env(hook_cfg.get("bearer_token", "")),
            signing_secret=_resolve_env(hook_cfg.get("signing_secret", "")),
            session_key=hook_cfg.get("session_key", ""),
            name=hook_cfg.get("name", "Kompany"),
        )
    else:
        ok = _send_webhook(url, payload, secret)

    # Best-effort audit trail.
    if audit is not None:
        try:
            detail = {
                "url": url,
                "task_id": task_id,
                "assigned_role": assigned_role,
                "success": ok,
            }
            audit.record(
                "webhook.task_assigned",
                f"Webhook {'sent' if ok else 'failed'} for task {task_id}",
                detail=detail,
                project_id=project_id,
            )
        except Exception:  # noqa: BLE001 — audit is advisory
            pass

    return ok
