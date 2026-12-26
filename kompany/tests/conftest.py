"""Shared test fixtures.

Environment isolation: ``KompanySettings.load(None)`` resolves the
founder's real ``<data_dir>/config.yaml`` (06-12 fix), so without this
guard the suite would read whatever ``~/.kompany/config.yaml`` or an
exported ``KOMPANY_DATA_DIR`` happens to contain on the developer's
machine — flaky, and a test could accidentally touch real company data.
Every test gets a throwaway data dir unless it explicitly overrides.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_kompany_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "kompany-data"))
    # Never reach a running engine or pick up real secrets from the shell:
    # these would route MCP calls to another server or change who may log in.
    for name in (
        "KOMPANY_REMOTE_URL",
        "KOMPANY_REMOTE_TOKEN",
        "WEB_DASHBOARD_TOKEN",
        "KOMPANY_MCP_TOKEN",
        "MOBILE_REMOTE_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_ALLOWED_CHAT_IDS",
    ):
        monkeypatch.delenv(name, raising=False)
