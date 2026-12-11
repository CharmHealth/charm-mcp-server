"""Tests for CH-2315: manageReferrals(action="list") already accepts page/
per_page (both directions) but never reported whether a result was complete.

/referrals/out and /referrals/in both run on the generic ReportSelectQuery
engine with a <PageContext> block (APIRequestByGet.xml:4031-4058, default
per_page=25) — same engine as allergies/supplements/notes/recalls, so
page_context.has_more_page is a real signal here, unlike billing's
invoices/receipts. No client-side `limit` exists for this action, so
set_list_truncated() is called with no `fetched` arg.

response is sometimes a bare list rather than the {"referralout": [...]}/
{"referralin": [...]} wrapper (see test_referrals.py) — page_context can't be
read off a bare list, so that case must fall back to "no signal" rather than
crashing.

Fixture copied rather than imported from tests.test_referrals — per the
CH-2081 PR review, importing fixtures across test files resolves under
`python -m pytest` (adds cwd to sys.path) but raises ModuleNotFoundError
under plain `uv run pytest` (no tests/__init__.py). Always verify with
`uv run pytest`.
"""

from __future__ import annotations

import pytest

from tools import referrals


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
    monkeypatch.setattr(referrals, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _referrals_out(n: int) -> list[dict]:
    return [{"ref_id": str(i)} for i in range(n)]


@pytest.mark.asyncio
async def test_truncated_page_warns_and_page_param_fetches_next(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/referrals/out": {
            "referralout": _referrals_out(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = await referrals.manageReferrals(action="list", direction="out")

    assert result["list_truncated"] is True
    assert "page=2" in result["guidance"]

    await referrals.manageReferrals(action="list", direction="out", page=2)
    endpoint, params = fake.get_calls[-1]
    assert endpoint == "/referrals/out"
    assert params["page"] == 2


@pytest.mark.asyncio
async def test_single_page_is_not_flagged_and_guidance_is_unchanged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/referrals/out": {
            "referralout": _referrals_out(3),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = await referrals.manageReferrals(action="list", direction="out")

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 referral(s) on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_has_more_page_literal_string_false_is_not_truthy(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/referrals/in": {
            "referralin": _referrals_out(1),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = await referrals.manageReferrals(action="list", direction="in")

    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_bare_list_response_does_not_crash_and_has_no_signal(monkeypatch) -> None:
    """response is occasionally a bare list, not the wrapped dict — page_context
    can't exist on that shape. Must fall back to list_truncated=False, not raise."""
    fake = _FakeAPIClient(get_responses={
        "/referrals/out": [{"ref_id": "1"}, {"ref_id": "2"}],
    })
    _patch_client(monkeypatch, fake)

    result = await referrals.manageReferrals(action="list", direction="out")

    assert result["list_truncated"] is False
    assert result["total_count"] == 2


@pytest.mark.asyncio
async def test_empty_result_keeps_the_original_message(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/referrals/out": {"referralout": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    result = await referrals.manageReferrals(action="list", direction="out")

    assert result["list_truncated"] is False
    assert result["guidance"] == "No referrals found matching the filters."


@pytest.mark.asyncio
async def test_page_and_per_page_still_pass_through_to_the_api(monkeypatch) -> None:
    """Pre-existing behavior (not new in CH-2315) — pinned so the guidance
    rewrite above didn't accidentally change the param wiring."""
    fake = _FakeAPIClient(get_responses={
        "/referrals/out": {"referralout": _referrals_out(1), "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    await referrals.manageReferrals(action="list", direction="out", page=2, per_page=50)

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/referrals/out"
    assert params["page"] == 2
    assert params["per_page"] == 50
