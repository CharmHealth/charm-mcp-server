"""Tests for CH-2315: manageAppointments(action="list") silently reporting a
page of appointments as the complete answer for the date range.

/appointments accepts page/per_page (unlike the CH-2443/CH-2444 endpoints, the
MCP server previously never sent either), and set_list_truncated()/
page_has_more() (built in CH-2443, generalized in CH-2444's build_truncation_warning()/
build_empty_page_guidance()) are reused as-is rather than reimplemented. Covers
the ticket's own Test Cases field (customfield_10186): a truncated multi-page
result with page=2 fetching the next page, and a single-page result left
unflagged with guidance unchanged in shape.

Fixture copied rather than imported from tests.test_clinical_data /
tests.test_ch2443_medication_list_truncation — per the CH-2081 PR review,
importing it there resolves under `python -m pytest` (adds cwd to sys.path)
but raises ModuleNotFoundError under plain `uv run pytest` (no
tests/__init__.py). Always verify with `uv run pytest`.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from fastmcp.exceptions import ToolError

from tools import scheduling_tools

FACILITY_ID = "1995529000000021081"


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
    monkeypatch.setattr(scheduling_tools, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _appts(n: int) -> list[dict]:
    return [{"appointment_id": str(i), "appointment_status": "Confirmed"} for i in range(n)]


def _payload(tool_result) -> dict:
    """manageAppointments is an app tool — app_result() puts the JSON data in
    `content` (what cortex/NoEHR read) and the Prefab component in
    `structured_content` (see test_wire_contract.py). Unwrap to the data."""
    return json.loads("\n".join(b.text for b in tool_result.content if hasattr(b, "text")))


async def _list(monkeypatch, fake, **kwargs):
    _patch_client(monkeypatch, fake)
    return _payload(await scheduling_tools.manageAppointments(
        action="list",
        start_date=date(2026, 9, 10),
        end_date_range=date(2026, 9, 10),
        facility_ids=FACILITY_ID,
        **kwargs,
    ))


# ---------------------------------------------------------------------------
# manageAppointments(action="list") — ticket's own Test Cases field
# (customfield_10186), in order
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_case1_truncated_page_warns_and_page_param_fetches_next(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/appointments": {
            "appointments": _appts(2),
            "page_context": {"has_more_page": "true"},
        },
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is True
    assert "NOT the complete" in result["guidance"] or "more appointments exist" in result["guidance"].lower()
    assert "page=2" in result["guidance"]

    await _list(monkeypatch, fake, page=2)
    endpoint, params = fake.get_calls[-1]
    assert endpoint == "/appointments"
    assert params["page"] == 2


@pytest.mark.asyncio
async def test_case2_single_page_is_not_flagged_and_guidance_is_unchanged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/appointments": {
            "appointments": _appts(3),
            "page_context": {"has_more_page": "false"},
        },
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 of 3 appointments on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_has_more_page_literal_string_false_is_not_truthy(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/appointments": {
            "appointments": _appts(1),
            "page_context": {"has_more_page": "false"},
        },
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_client_side_limit_truncates_even_when_api_reports_complete(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/appointments": {
            "appointments": _appts(13),
            "page_context": {"has_more_page": "false"},
        },
    })

    result = await _list(monkeypatch, fake, limit=10)

    assert result["list_truncated"] is True
    assert len(result["appointments"]) == 10
    # Limit-drop, not an API page boundary: paging forward would not help.
    assert "page=" not in result["guidance"]
    assert "limit filter" in result["guidance"]
    # Vibhu's second review on PR #51: same "Showing N" count-before-limit bug
    # as tasks — limit=10 on a page of 13 previously said "Showing 13".
    assert "Showing 10 of 13 appointments" in result["guidance"]


@pytest.mark.asyncio
async def test_page_and_per_page_are_passed_through_to_the_api(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/appointments": {"appointments": _appts(1), "page_context": {"has_more_page": "false"}},
    })

    await _list(monkeypatch, fake, page=2, per_page=100)

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/appointments"
    assert params["page"] == 2
    assert params["per_page"] == 100


@pytest.mark.asyncio
async def test_no_page_params_sends_no_page_or_per_page(monkeypatch) -> None:
    """Default call (no page/per_page passed) must not send empty/None params —
    matches the existing convention (task_management.py's `list` action)."""
    fake = _FakeAPIClient(get_responses={
        "/appointments": {"appointments": _appts(1)},
    })

    await _list(monkeypatch, fake)

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/appointments"
    assert "page" not in params
    assert "per_page" not in params


# ---------------------------------------------------------------------------
# Empty-result wording — routed through build_empty_page_guidance() so "past
# the last page" / "filters zeroed an otherwise non-empty page" read
# correctly, not just a flat "no appointments" (mirrors CH-2444's empty-page
# review finding; see test_wire_contract.py for the facility-check branch
# this composes with).
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_empty_page_past_the_last_page_does_not_read_as_no_appointments(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/appointments": {"appointments": [], "page_context": {"has_more_page": "false"}},
    })

    result = await _list(monkeypatch, fake, page=3)

    assert "page 3" in result["guidance"]
    assert "end of" in result["guidance"].lower()


@pytest.mark.asyncio
async def test_filters_emptying_a_non_empty_page_suggests_the_next_page(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/appointments": {
            "appointments": _appts(2),
            "page_context": {"has_more_page": "true"},
        },
    })

    result = await _list(monkeypatch, fake, status_filter="Cancelled")

    assert result["filtered_count"] == 0
    assert "match the provided filters" in result["guidance"]
    assert "page=2" in result["guidance"]


# ---------------------------------------------------------------------------
# Claude's review on PR #51: client.get() returns {"error": ...} rather than
# raising on a failed request — `.get("appointments", [])` would read that as
# zero appointments, and set_list_truncated()/build_empty_page_guidance()
# would then report a failed read as a complete, empty schedule.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_failed_read_surfaces_the_error_not_an_empty_schedule(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/appointments": {"error": "HTTP 503: Service Unavailable"}})
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await scheduling_tools.manageAppointments(
            action="list",
            start_date=date(2026, 9, 10),
            end_date_range=date(2026, 9, 10),
            facility_ids=FACILITY_ID,
        )

    payload = json.loads(str(exc_info.value))
    assert "503" in payload["error"]
    assert "list_truncated" not in payload
