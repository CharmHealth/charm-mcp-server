"""Tests for CH-2315: manageEncounter(action="list") already accepts page/
per_page but never reported whether a result was complete.

Unlike manageAppointments, this action applies no client-side `limit` — the
only truncation cause here is the EHR's own pagination (page_context.
has_more_page), so set_list_truncated() is called with no `fetched` arg and
build_truncation_warning() is always called with limit_dropped=False.

Fixture copied rather than imported from tests.test_ch2443_medication_list_truncation
— per the CH-2081 PR review, importing it there resolves under `python -m
pytest` (adds cwd to sys.path) but raises ModuleNotFoundError under plain
`uv run pytest` (no tests/__init__.py). Always verify with `uv run pytest`.
"""

from __future__ import annotations

import json

import pytest
from fastmcp.exceptions import ToolError

from tools import encounter_management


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
    monkeypatch.setattr(encounter_management, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _encounters(n: int) -> list[dict]:
    return [{"encounter_id": str(i), "patient_name": f"Patient {i}"} for i in range(n)]


def _payload(tool_result) -> dict:
    return json.loads("\n".join(b.text for b in tool_result.content if hasattr(b, "text")))


async def _list(monkeypatch, fake, **kwargs):
    _patch_client(monkeypatch, fake)
    return _payload(await encounter_management.manageEncounter(action="list", **kwargs))


@pytest.mark.asyncio
async def test_case1_truncated_page_warns_and_page_param_fetches_next(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/encounters": {
            "encounters": _encounters(2),
            "page_context": {"has_more_page": "true"},
        },
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is True
    assert "page=2" in result["guidance"]

    await _list(monkeypatch, fake, page=2)
    endpoint, params = fake.get_calls[-1]
    assert endpoint == "/encounters"
    assert params["page"] == 2


@pytest.mark.asyncio
async def test_case2_single_page_is_not_flagged_and_guidance_is_unchanged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/encounters": {
            "encounters": _encounters(3),
            "page_context": {"has_more_page": "false"},
        },
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 encounters on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_has_more_page_literal_string_false_is_not_truthy(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/encounters": {
            "encounters": _encounters(1),
            "page_context": {"has_more_page": "false"},
        },
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_no_limit_param_exists_so_truncation_is_api_pagination_only(monkeypatch) -> None:
    """manageEncounter has no client-side `limit` — unlike manageAppointments,
    a truncation warning here should never mention a limit filter."""
    fake = _FakeAPIClient(get_responses={
        "/encounters": {
            "encounters": _encounters(2),
            "page_context": {"has_more_page": "true"},
        },
    })

    result = await _list(monkeypatch, fake)

    assert "limit filter" not in result["guidance"]


@pytest.mark.asyncio
async def test_empty_page_past_the_last_page_does_not_read_as_no_encounters(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/encounters": {"encounters": [], "page_context": {"has_more_page": "false"}},
    })

    result = await _list(monkeypatch, fake, page=3)

    assert "page 3" in result["guidance"]
    assert "end of" in result["guidance"].lower()


@pytest.mark.asyncio
async def test_genuinely_empty_result_keeps_the_original_message(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/encounters": {"encounters": []},
    })

    result = await _list(monkeypatch, fake)

    assert result["guidance"] == "No encounters found matching the filters."


@pytest.mark.asyncio
async def test_page_and_per_page_still_pass_through_to_the_api(monkeypatch) -> None:
    """Pre-existing behavior (not new in CH-2315) — pinned so the guidance
    rewrite above didn't accidentally change the param wiring."""
    fake = _FakeAPIClient(get_responses={
        "/encounters": {"encounters": _encounters(1), "page_context": {"has_more_page": "false"}},
    })

    await _list(monkeypatch, fake, page=2, per_page=50)

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/encounters"
    assert params["page"] == 2
    assert params["per_page"] == 50


@pytest.mark.asyncio
async def test_failed_read_surfaces_the_error_not_zero_encounters(monkeypatch) -> None:
    """Claude's review on PR #51: client.get() returns {"error": ...} rather
    than raising — `.get("encounters", [])` would read that as zero
    encounters, and set_list_truncated() would then report a failed read
    as complete."""
    fake = _FakeAPIClient(get_responses={"/encounters": {"error": "HTTP 503: Service Unavailable"}})

    with pytest.raises(ToolError) as exc_info:
        await _list(monkeypatch, fake)

    payload = json.loads(str(exc_info.value))
    assert "503" in payload["error"]
    assert "list_truncated" not in payload
