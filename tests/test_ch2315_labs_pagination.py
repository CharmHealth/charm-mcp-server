"""Tests for CH-2315: managePatientLabs(action="list") already accepts
start_index/no_of_records (the real param names — confirmed against
APIRequestByGet.xml, no translation bug here unlike billing/messages) but
never reported whether a result was complete.

/labs/results is a bean route, not the generic ReportSelectQuery engine, but
LabsAPIHandler.fetchGroupLabListResults builds its own page_context with a
REAL has_more_page boolean computed from an authoritative total-row count
(start_index + no_of_records - 1 < total_records_count) — not a fetch-one-
extra heuristic, and not a string like the medications endpoint.

This action also applies both from_date/to_date filtering and a client-side
`limit` (filter_items), so both set_list_truncated() args are exercised.
Guidance text for the api_has_more case is hand-composed (not
build_truncation_warning's default "pass page=N+1", which would be wrong —
this action has no `page` param, only start_index/no_of_records).

Fixture copied rather than imported from tests.test_labs — per the CH-2081
PR review, importing fixtures across test files resolves under
`python -m pytest` (adds cwd to sys.path) but raises ModuleNotFoundError
under plain `uv run pytest` (no tests/__init__.py). Always verify with
`uv run pytest`.
"""

from __future__ import annotations

import json

import pytest

from tools import clinical_support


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
    monkeypatch.setattr(clinical_support, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _lab_results(n: int) -> list[dict]:
    return [{"group_id": str(i), "test_name": f"Test {i}"} for i in range(n)]


def _payload(tool_result) -> dict:
    return json.loads("\n".join(b.text for b in tool_result.content if hasattr(b, "text")))


async def _list(monkeypatch, fake, **kwargs):
    _patch_client(monkeypatch, fake)
    return _payload(await clinical_support.managePatientLabs(action="list", **kwargs))


@pytest.mark.asyncio
async def test_truncated_page_warns_with_start_index_not_page(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/labs/results": {
            "lab_results": _lab_results(2),
            "page_context": {
                "no_of_records": 2, "start_index": 0,
                "has_more_page": True, "total_records_count": 10,
            },
        },
    })

    result = await _list(monkeypatch, fake, no_of_records=2)

    assert result["list_truncated"] is True
    # This action has no `page` param — must never suggest one.
    assert "page=" not in result["guidance"]
    assert "start_index=2" in result["guidance"]


@pytest.mark.asyncio
async def test_single_page_is_not_flagged_and_guidance_is_unchanged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/labs/results": {
            "lab_results": _lab_results(3),
            "page_context": {
                "no_of_records": 25, "start_index": 0,
                "has_more_page": False, "total_records_count": 3,
            },
        },
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 lab results on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_client_side_limit_truncates_even_when_api_reports_complete(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/labs/results": {
            "lab_results": _lab_results(13),
            "page_context": {"has_more_page": False},
        },
    })

    result = await _list(monkeypatch, fake, limit=10)

    assert result["list_truncated"] is True
    assert len(result["lab_results"]) == 10
    assert "start_index=" not in result["guidance"]  # paging wouldn't surface limit-dropped rows
    assert "limit filter" in result["guidance"]


@pytest.mark.asyncio
async def test_empty_result_keeps_the_original_message(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/labs/results": {"lab_results": [], "page_context": {"has_more_page": False}},
    })

    result = await _list(monkeypatch, fake)

    assert result["list_truncated"] is False
    assert result["guidance"] == (
        "No lab results found matching the criteria. Check your filter parameters or patient_id."
    )


@pytest.mark.asyncio
async def test_start_index_and_no_of_records_still_pass_through_to_the_api(monkeypatch) -> None:
    """Pre-existing behavior (not new in CH-2315) — pinned so the guidance
    rewrite above didn't accidentally change the param wiring."""
    fake = _FakeAPIClient(get_responses={
        "/labs/results": {"lab_results": _lab_results(1), "page_context": {"has_more_page": False}},
    })

    await _list(monkeypatch, fake, start_index=20, no_of_records=10)

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/labs/results"
    assert params["start_index"] == 20
    assert params["no_of_records"] == 10
