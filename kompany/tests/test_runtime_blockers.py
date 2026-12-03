import json

from kompany.core.harness.runtime_blockers import RuntimeBlockers


def _observation(status, detail=""):
    return json.dumps({"ok": True, "result": {"status": status, "detail": detail}})


def test_missing_dependency_is_reported_without_stack_trace():
    reason = RuntimeBlockers().observe(
        "linkedin_feed",
        _observation("error", "Error: Cannot find module 'playwright-core'\nRequire stack: /private"),
    )
    assert reason == (
        "The server is missing a dependency (playwright-core) needed by linkedin_feed. "
        "Have the team restore it before retrying."
    )


def test_browser_timeout_after_success_gets_another_chance():
    tracker = RuntimeBlockers()
    timeout = _observation("error", "browserType.connectOverCDP: Timeout")
    assert tracker.observe("feed", timeout) is None
    assert tracker.observe("feed", _observation("ok")) is None
    assert tracker.observe("feed", timeout) is None
    assert tracker.observe("metrics", timeout) is None
    assert tracker.observe("feed", timeout) is not None


def test_unstructured_and_unrelated_errors_are_not_blockers():
    tracker = RuntimeBlockers()
    assert tracker.observe("feed", "NOT_LOGGED_IN") is None
    assert tracker.observe("feed", _observation("EMPTY")) is None
    assert tracker.observe("feed", _observation("error", "generic timeout")) is None
