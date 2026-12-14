"""Tests for CH-2315: manageTasks(action="list") already accepts page/per_page
and applies a client-side `limit`, but never reported whether a result was
complete — the ticket's own named example for this case (Test Case 3,
customfield_10186): "Tasks spanning more than one page ... total_count is not
described as the total in the guidance."

Same two truncation causes as manageAppointments (API pagination + the
client-side `limit` slice via filter_items), so both set_list_truncated()
args are exercised here, unlike manageEncounter which has no `limit`.

Fixture copied rather than imported from tests.test_ch2443_medication_list_truncation
— per the CH-2081 PR review, importing it there resolves under `python -m
pytest` (adds cwd to sys.path) but raises ModuleNotFoundError under plain
`uv run pytest` (no tests/__init__.py). Always verify with `uv run pytest`.
"""

from __future__ import annotations

import json

import pytest
from fastmcp.exceptions import ToolError

from tools import task_management


class _FakeAPIClient:
    def __init__(self, get_responses=None):
        self._get = get_responses or {}
        self.get_calls: list[tuple[str, dict | None]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, endpoint, params=None):
        self.get_calls.append((endpoint, params))
        return self._get.get(endpoint, {})


def _patch_client(monkeypatch, fake_client) -> None:
    monkeypatch.setattr(task_management, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _tasks(n: int) -> list[dict]:
    return [{"task_id": str(i), "task": f"Task {i}", "status": "Pending"} for i in range(n)]


def _payload(tool_result) -> dict:
    return json.loads("\n".join(b.text for b in tool_result.content if hasattr(b, "text")))


async def _list(monkeypatch, fake, **kwargs):
    _patch_client(monkeypatch, fake)
    return _payload(await task_management.manageTasks(action="list", **kwargs))


@pytest.mark.asyncio
async def test_case3_truncated_page_warns_and_total_count_is_not_called_the_total(monkeypatch) -> None:
    """Ticket's Test Case 3 (customfield_10186), verbatim."""
    fake = _FakeAPIClient(get_responses={
        "/tasks": {
            "tasks": _tasks(2),
            "page_context": {"has_more_page": "true"},
        },
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is True
    assert "total tasks" not in result["guidance"]
    assert "page=2" in result["guidance"]

    await _list(monkeypatch, fake, page=2)
    endpoint, params = fake.get_calls[-1]
    assert endpoint == "/tasks"
    assert params["page"] == 2


@pytest.mark.asyncio
async def test_single_page_is_not_flagged_and_guidance_is_unchanged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/tasks": {
            "tasks": _tasks(3),
            "page_context": {"has_more_page": "false"},
        },
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 of 3 tasks on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_has_more_page_literal_string_false_is_not_truthy(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/tasks": {"tasks": _tasks(1), "page_context": {"has_more_page": "false"}},
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_client_side_limit_truncates_even_when_api_reports_complete(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/tasks": {"tasks": _tasks(13), "page_context": {"has_more_page": "false"}},
    })

    result = await _list(monkeypatch, fake, limit=10)

    assert result["list_truncated"] is True
    assert len(result["tasks"]) == 10
    assert "page=" not in result["guidance"]
    assert "limit filter" in result["guidance"]
    # Vibhu's second review on PR #51: the "Showing N" count was taken before
    # limit was applied — limit=10 on a page of 13 said "Showing 13 tasks" when
    # only 10 were returned, the same count bug fixed for medications in #46.
    assert "Showing 10 of 13 tasks" in result["guidance"]


@pytest.mark.asyncio
async def test_empty_result_matching_filters_is_worded_distinctly(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/tasks": {"tasks": [], "page_context": {"has_more_page": "false"}},
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is False
    assert result["guidance"] == "No tasks found matching the provided filters."


@pytest.mark.asyncio
async def test_page_and_per_page_still_pass_through_to_the_api(monkeypatch) -> None:
    """Pre-existing behavior (not new in CH-2315) — pinned so the guidance
    rewrite above didn't accidentally change the param wiring."""
    fake = _FakeAPIClient(get_responses={
        "/tasks": {"tasks": _tasks(1), "page_context": {"has_more_page": "false"}},
    })

    await _list(monkeypatch, fake, page=2, per_page=50)

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/tasks"
    assert params["page"] == 2
    assert params["per_page"] == 50


@pytest.mark.asyncio
async def test_failed_read_surfaces_the_error_not_zero_tasks(monkeypatch) -> None:
    """Claude's review on PR #51: client.get() returns {"error": ...} rather
    than raising — `.get("tasks", [])` would read that as zero tasks, and
    set_list_truncated() would then report a failed read as complete."""
    fake = _FakeAPIClient(get_responses={"/tasks": {"error": "HTTP 503: Service Unavailable"}})

    with pytest.raises(ToolError) as exc_info:
        await _list(monkeypatch, fake)

    payload = json.loads(str(exc_info.value))
    assert "503" in payload["error"]
    assert "list_truncated" not in payload
