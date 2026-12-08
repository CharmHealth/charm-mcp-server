"""Tests for CH-2315: managePatientBilling's list_invoices/get_receipts.

Both already accepted page/per_page as tool params, but those were sent to
the API under their own names — the EHR routes don't declare page/per_page
at all (confirmed against APIRequestByGet.xml + InvoicesAPI.java/
ReceiptsAPI.java). The real paging params are start_index (1-based row
offset) and, for invoices only, count (page size, server-capped at 100).
page=2 was previously a silent no-op. This file pins the translation fix
alongside the new list_truncated signal.

Unlike every other CH-2315 call site, these two endpoints return a bare
JSON array with no page_context at all — there is no EHR-reported "more
pages exist" signal. list_truncated here is INFERRED from a full page, not
reported, so set_list_truncated()/page_has_more() are not used (they assume
a page_context this endpoint never sends). Documented in billing.py; pinned
here so the inference logic doesn't silently drift.

Fixture copied rather than imported from tests.test_billing — per the
CH-2081 PR review, importing fixtures across test files resolves under
`python -m pytest` (adds cwd to sys.path) but raises ModuleNotFoundError
under plain `uv run pytest` (no tests/__init__.py). Always verify with
`uv run pytest`.
"""

from __future__ import annotations

import datetime

import pytest

from tools import billing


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
        return self._get.get(endpoint, [])


def _patch_client(monkeypatch, fake_client) -> None:
    monkeypatch.setattr(billing, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _invoices(n: int) -> list[dict]:
    return [{"invoice_id": str(i)} for i in range(n)]


def _receipts(n: int) -> list[dict]:
    return [{"receipt_id": str(i)} for i in range(n)]


# ---------------------------------------------------------------------------
# list_invoices
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_invoices_page_translates_to_start_index_not_a_silent_noop(monkeypatch) -> None:
    """Pins the bug fix: page/per_page previously weren't declared by the
    route at all, so page=2 silently returned page 1 again."""
    fake = _FakeAPIClient(get_responses={"/invoices": _invoices(1)})
    _patch_client(monkeypatch, fake)

    await billing.managePatientBilling(
        action="list_invoices", patient_id="p1",
        start_date=datetime.date(2026, 1, 1), end_date=datetime.date(2026, 7, 1),
        per_page=10, page=3,
    )

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/invoices"
    assert "page" not in params and "per_page" not in params
    assert params["count"] == 10
    assert params["start_index"] == 21  # (page 3 - 1) * per_page 10 + 1


@pytest.mark.asyncio
async def test_invoices_page_without_per_page_still_sends_count(monkeypatch) -> None:
    """Claude's review on PR #51: count was only sent when per_page was passed
    explicitly, but start_index always assumed effective_per_page (100) as the
    stride regardless — page=2 with no per_page used to compute start_index=101
    while the EHR fell back to its own (unknown, not necessarily 100) default
    page size, silently skipping or repeating rows between the two."""
    fake = _FakeAPIClient(get_responses={"/invoices": _invoices(1)})
    _patch_client(monkeypatch, fake)

    await billing.managePatientBilling(action="list_invoices", patient_id="p1", page=2)

    _, params = fake.get_calls[0]
    assert params["count"] == 100
    assert params["start_index"] == 101


@pytest.mark.asyncio
async def test_invoices_truncation_wording_is_hedged_not_definitive(monkeypatch) -> None:
    """Claude's review on PR #51: list_truncated here is inferred from a full
    page, not reported by the EHR (no page_context at all) — the guidance must
    not state "more invoices exist" as settled fact, since a patient whose
    invoice count lands exactly on a page boundary would be told that wrongly."""
    fake = _FakeAPIClient(get_responses={"/invoices": _invoices(10)})
    _patch_client(monkeypatch, fake)

    result = await billing.managePatientBilling(
        action="list_invoices", patient_id="p1", per_page=10,
    )

    assert "may exist" in result["guidance"]
    assert "WARNING" not in result["guidance"]
    assert "more invoices exist than are shown here" not in result["guidance"]


@pytest.mark.asyncio
async def test_invoices_per_page_capped_at_100(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/invoices": _invoices(1)})
    _patch_client(monkeypatch, fake)

    await billing.managePatientBilling(action="list_invoices", patient_id="p1", per_page=500)

    _, params = fake.get_calls[0]
    assert params["count"] == 100


@pytest.mark.asyncio
async def test_invoices_full_page_infers_more_may_exist(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/invoices": _invoices(10)})
    _patch_client(monkeypatch, fake)

    result = await billing.managePatientBilling(
        action="list_invoices", patient_id="p1", per_page=10,
    )

    assert result["list_truncated"] is True
    assert "page=2" in result["guidance"]


@pytest.mark.asyncio
async def test_invoices_partial_page_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/invoices": _invoices(3)})
    _patch_client(monkeypatch, fake)

    result = await billing.managePatientBilling(
        action="list_invoices", patient_id="p1", per_page=10,
    )

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 invoice(s) on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_invoices_empty_result_uses_the_original_message(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/invoices": []})
    _patch_client(monkeypatch, fake)

    result = await billing.managePatientBilling(action="list_invoices", patient_id="p1")

    assert result["list_truncated"] is False
    assert result["guidance"] == "No invoices found matching the filters."


# ---------------------------------------------------------------------------
# get_receipts
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_receipts_page_translates_to_start_index(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/receipts": _receipts(1)})
    _patch_client(monkeypatch, fake)

    await billing.managePatientBilling(action="get_receipts", patient_id="p1", page=2)

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/receipts"
    assert "page" not in params
    assert params["start_index"] == 101  # (page 2 - 1) * hardcoded 100 + 1


@pytest.mark.asyncio
async def test_receipts_per_page_has_no_effect_and_is_never_sent(monkeypatch) -> None:
    """The EHR hardcodes 100 rows/page for receipts — per_page is accepted
    for signature consistency with list_invoices but must never reach the
    API, since the route doesn't declare it."""
    fake = _FakeAPIClient(get_responses={"/receipts": _receipts(1)})
    _patch_client(monkeypatch, fake)

    await billing.managePatientBilling(action="get_receipts", patient_id="p1", per_page=10)

    _, params = fake.get_calls[0]
    assert "per_page" not in params
    assert "count" not in params


@pytest.mark.asyncio
async def test_receipts_full_hardcoded_page_infers_more_may_exist(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/receipts": _receipts(100)})
    _patch_client(monkeypatch, fake)

    result = await billing.managePatientBilling(action="get_receipts", patient_id="p1")

    assert result["list_truncated"] is True
    assert "page=2" in result["guidance"]


@pytest.mark.asyncio
async def test_receipts_truncation_wording_is_hedged_not_definitive(monkeypatch) -> None:
    """Same hedging as invoices — see test_invoices_truncation_wording_is_hedged_not_definitive."""
    fake = _FakeAPIClient(get_responses={"/receipts": _receipts(100)})
    _patch_client(monkeypatch, fake)

    result = await billing.managePatientBilling(action="get_receipts", patient_id="p1")

    assert "may exist" in result["guidance"]
    assert "WARNING" not in result["guidance"]


@pytest.mark.asyncio
async def test_receipts_partial_page_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/receipts": _receipts(2)})
    _patch_client(monkeypatch, fake)

    result = await billing.managePatientBilling(action="get_receipts", patient_id="p1")

    assert result["list_truncated"] is False
    assert "Showing 2 receipt(s) on this page" in result["guidance"]
