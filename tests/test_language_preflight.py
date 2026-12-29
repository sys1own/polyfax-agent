"""A request that names a language this host cannot build is refused before any model is asked."""

from __future__ import annotations

import pytest
from support import ScriptedTransport
from test_planner_airgap import planner_replies
from test_web_api_and_sse import make, new_project

from polyfax_agent.cli import main
from polyfax_agent.planner.language_preflight import requested_languages
from polyfax_agent.toolchain import discovery

MISSING = {"typescript": "Node >= 22.6 required", "go": "go missing"}
TYPESCRIPT = "Build a TypeScript function clamp(x: number) -> number that keeps x between 0 and 10."
GOLANG = "Write a golang parser for key=value lines."
ROUTER = "Build a Python router deciding which requests can go through."


@pytest.fixture
def missing(monkeypatch):
    real = discovery.inventory
    monkeypatch.setattr(discovery, "inventory", lambda: {**real(), "unavailable_languages": MISSING})


@pytest.mark.parametrize(("request_text", "languages"), [
    (TYPESCRIPT, ["typescript"]),
    (GOLANG, ["go"]),
    ("Write the CLI in Go.", ["go"]),
    ("Do it with go, please.", ["go"]),
    ("I need a Go function that sums a list.", ["go"]),
    (ROUTER, ["python"]),
    ("Track go/no-go decisions and their go-live dates.", []),
    ("Once approved, the pipeline is in go ahead mode.", []),
    ("Port this helper from TypeScript to Python.", ["python"]),
    ("A Python function, not TypeScript.", ["python"]),
    ("A Python linter that reads TypeScript files.", ["python"]),
    ("No dependencies, in TypeScript please.", ["typescript"]),
    ("A C++20 ring buffer.", ["cpp20"]),
])
def test_only_an_explicit_target_language_is_read_from_a_request(request_text, languages):
    assert sorted(requested_languages(request_text)) == languages


@pytest.mark.parametrize("flow", ["direct", "chat"])
@pytest.mark.parametrize(("message", "hint"), [(TYPESCRIPT, "Node >= 22.6 required"), (GOLANG, "go missing")])
def test_the_api_refuses_with_422_and_no_model_call(tmp_path, missing, flow, message, hint):
    transport = ScriptedTransport(planner=planner_replies())
    _, client = make(tmp_path, transport)
    project = new_project(client)
    response = client.post(f"/api/v1/plan/{flow}", json={"project_id": project, "message": message})
    assert response.status_code == 422, response.text
    assert "LANGUAGE_UNAVAILABLE" in response.text and hint in response.text
    assert transport.seen == []


@pytest.mark.parametrize("command", ["run", "plan"])
@pytest.mark.parametrize("message", [TYPESCRIPT, GOLANG])
def test_the_cli_exits_7_with_no_model_call(tmp_path, capsys, missing, command, message):
    transport = ScriptedTransport(planner=planner_replies())
    with pytest.raises(SystemExit) as found:
        main(["--project", str(tmp_path), command, message], transport)
    assert found.value.code == 7 and transport.seen == []
    assert "LANGUAGE_UNAVAILABLE" in "".join(capsys.readouterr())


def test_the_english_verb_go_is_not_a_language(tmp_path, missing):
    transport = ScriptedTransport(planner=planner_replies())
    _, client = make(tmp_path, transport)
    project = new_project(client)
    response = client.post("/api/v1/plan/direct", json={"project_id": project, "message": ROUTER})
    assert response.status_code == 200, response.text
    assert transport.seen
