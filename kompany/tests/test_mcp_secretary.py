"""Contract tests at the actual Streamable HTTP entry point."""

import json
import sqlite3
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from kompany.interfaces.mcp_http import build_app
from kompany.state.database_parts.schema import _SCHEMA

ADMIN = "a" * 40
SECRETARY = "s" * 40
OBSERVER = "/mcp/secretary"


def call(client, method="tools/list", params=None, *, credential=SECRETARY, path=OBSERVER):
    headers = {"Accept": "application/json, text/event-stream"}
    if credential is not None:
        headers["Authorization"] = f"Bearer {credential}"
    return client.post(path, headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
    })


def read_tool(client, name, arguments=None):
    response = call(client, "tools/call", {"name": name, "arguments": arguments or {}})
    assert response.status_code == 200
    result = response.json()["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "live fixture.sqlite3"
    with closing(sqlite3.connect(path)) as writable:
        writable.execute("PRAGMA journal_mode=WAL")
        writable.executescript(_SCHEMA)
        writable.execute("INSERT INTO projects(id,name,type) VALUES('project-1','Pilot','operations')")
        writable.execute("INSERT INTO projects(id,name,type) VALUES('project-2','Other','operations')")
        writable.execute(
            "INSERT INTO tasks(id,project_id,title,assigned_agent) VALUES('task-2','project-2','Other task','cmo')"
        )
        writable.execute(
            "INSERT INTO tasks(id,project_id,title,assigned_agent,status,block_reason,result) "
            "VALUES('task-1','project-1','Existing task','ceo','blocked','provider_unavailable','private result')"
        )
        writable.execute(
            "INSERT INTO approval_requests(id,project_id,action_type,summary,payload) "
            "VALUES('approval-1','project-1','spend','Owner decision needed','private payload')"
        )
        writable.execute(
            "INSERT INTO approval_requests(id,status,action_type,summary) "
            "VALUES('approval-2','approved','spend','Closed approval')"
        )
        writable.commit()
        yield path, writable


@pytest.fixture
def client(database):
    path, _ = database
    with TestClient(build_app(ADMIN, secretary_token=SECRETARY, secretary_db_path=path),
                    base_url="http://127.0.0.1:18736") as session:
        yield session


def test_separate_credentials_and_exact_allowlist(client):
    assert call(client, credential=None).status_code == 401
    assert call(client, credential=ADMIN).status_code == 401
    assert call(client, credential=SECRETARY, path="/mcp").status_code == 401
    admin = call(client, credential=ADMIN, path="/mcp").json()["result"]["tools"]
    assert "kompany_status" in {tool["name"] for tool in admin}
    tools = call(client).json()["result"]["tools"]
    assert {tool["name"] for tool in tools} == {
        "secretary_projects", "secretary_project_tasks", "secretary_pending_approvals"
    }
    assert all(tool["annotations"]["readOnlyHint"] for tool in tools)


@pytest.mark.parametrize("name", ["kompany_approve", "kompany_directive", "kompany_backup_restore", "kompany_task_retry"])
def test_writes_are_not_dispatchable(client, name):
    payload = call(client, "tools/call", {"name": name, "arguments": {}}).json()
    assert "error" in payload or payload["result"]["isError"]


def test_same_live_rows_and_filtered_payloads(client, database):
    path, writable = database
    before = path.read_bytes()
    page = read_tool(client, "secretary_projects", {"limit": 1})
    assert [item["id"] for item in page["items"]] == ["project-1"] and page["next_offset"] == 1
    assert [item["id"] for item in read_tool(client, "secretary_projects", {"offset": 1})["items"]] == ["project-2"]
    result = read_tool(client, "secretary_project_tasks", {"project_id": "project-1"})
    (task,) = result["items"]
    assert (task["id"], task["status"], task["assigned_agent"], task["block_reason"]) == (
        "task-1", "blocked", "ceo", "provider_unavailable"
    )
    assert task["has_result"] is True and "result" not in task
    (approval,) = read_tool(client, "secretary_pending_approvals")["items"]
    assert approval["id"] == "approval-1" and "payload" not in approval
    assert path.read_bytes() == before

    # A separately committed WAL transaction becomes visible; this is not a
    # startup snapshot, a second database, or an in-process engine.
    writable.execute("UPDATE tasks SET status='completed' WHERE id='task-1'")
    writable.commit()
    assert read_tool(client, "secretary_project_tasks", {"project_id": "project-1"})["items"][0]["status"] == "completed"


def test_invalid_project_and_pagination(client):
    for arguments in ({"project_id": "not-a-project"}, {"project_id": "project-1", "limit": 1_000}):
        payload = call(client, "tools/call", {"name": "secretary_project_tasks", "arguments": arguments}).json()
        assert "error" in payload or payload["result"]["isError"]


def test_no_endpoint_without_explicit_opt_in():
    with TestClient(build_app(ADMIN)) as session:
        assert call(session, credential=ADMIN).status_code == 404


def test_bad_configuration_fails_closed(database, tmp_path):
    path, _ = database
    with pytest.raises(ValueError, match="distinct"):
        build_app(ADMIN, secretary_token=ADMIN, secretary_db_path=path)
    with pytest.raises(ValueError, match="configured together"):
        build_app(ADMIN, secretary_token=SECRETARY)
    with pytest.raises(ValueError, match="existing absolute"):
        build_app(ADMIN, secretary_token=SECRETARY, secretary_db_path=tmp_path / "missing")
    with pytest.raises(ValueError, match="ALLOWED_HOSTS"):
        build_app(ADMIN, host="0.0.0.0", secretary_token=SECRETARY, secretary_db_path=path)

def test_secretary_host_policy_does_not_change_admin(database):
    path, _ = database
    app = build_app(
        ADMIN, host="0.0.0.0", secretary_token=SECRETARY, secretary_db_path=path,
        secretary_allowed_hosts=["observer.internal"],
    )
    with TestClient(app, base_url="http://observer.internal") as observer:
        assert call(observer).status_code == 200
        assert call(observer, path="http://legacy.internal/mcp/secretary").status_code == 421
        assert call(observer, credential=ADMIN, path="http://legacy.internal/mcp").status_code == 200
