"""Tests for CH-2444: managePatientAllergies, managePatientDrugs(substance_type="supplement"),
managePatientNotes, and managePatientRecalls silently reporting a page of results as the
patient's complete list.

All four endpoints paginate server-side via the generic ReportSelectQuery engine
(APIRequestByGet.xml's <PageContext> blocks) — allergies/supplements default to 50
rows/page, quicknotes to 20, recalls to 25 — and write page_context.has_more_page on
every response. Reuses the set_list_truncated() helper built in CH-2443
(src/common/utils.py, already unit-tested in test_ch2443_medication_list_truncation.py —
not re-tested here, only each call site's returned/fetched wiring).

Fixtures copied rather than imported — per the CH-2081 PR review (re-applied by CH-2443),
importing from another test module resolves under `python -m pytest` but raises
ModuleNotFoundError under plain `uv run pytest` (no tests/__init__.py). Always verify
with `uv run pytest`.
"""

from __future__ import annotations

import json

import pytest

from tools import clinical_data, clinical_support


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


def _patch_client(monkeypatch, module, fake_client) -> None:
    monkeypatch.setattr(module, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _payload(tool_result) -> dict:
    """All four tools are app tools — app_result() puts the JSON data in `content`
    (what cortex/NoEHR read) and the Prefab component in `structured_content`."""
    return json.loads("\n".join(b.text for b in tool_result.content if hasattr(b, "text")))


def _allergies(n: int) -> list[dict]:
    return [{"allergy_map_id": str(i), "allergen": f"Allergen {i}", "severity": "Moderate"} for i in range(n)]


def _supplements(n: int) -> list[dict]:
    return [{"patient_supplement_id": str(i), "supplement_name": f"Supplement {i}", "status": "Active"} for i in range(n)]


def _notes(n: int) -> list[dict]:
    return [{"quick_notes_id": str(i), "notes": f"Note {i}"} for i in range(n)]


def _recalls(n: int) -> list[dict]:
    return [{"patient_recall_id": str(i), "recall_type": "Annual Physical", "status": "active"} for i in range(n)]


# ---------------------------------------------------------------------------
# managePatientAllergies(action="list") — ticket Test Cases 1 and 5
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_case1_allergies_truncated_page_warns_and_page_param_fetches_next(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/allergies": {
            "allergies": _allergies(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientAllergies(action="list", patient_id="p1"))

    assert result["list_truncated"] is True
    assert "NOT the patient's complete" in result["guidance"]
    assert "documented allergies" not in result["guidance"]  # never states page count as the total

    await clinical_data.managePatientAllergies(action="list", patient_id="p1", page=2)
    endpoint, params = fake.get_calls[-1]
    assert endpoint == "/patients/p1/allergies"
    assert params == {"page": 2}


@pytest.mark.asyncio
async def test_case5_allergies_single_page_is_not_flagged_and_guidance_unchanged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/allergies": {
            "allergies": _allergies(3),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientAllergies(action="list", patient_id="p1"))

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 allergies on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_allergies_no_page_params_sends_no_page_or_per_page(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/patients/p1/allergies": {"allergies": _allergies(1)}})
    _patch_client(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientAllergies(action="list", patient_id="p1")

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/patients/p1/allergies"
    assert params == {}


# ---------------------------------------------------------------------------
# managePatientDrugs(action="list", substance_type="supplement") — ticket Test Case 2
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_case2_supplements_truncated_page_warns(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/supplements": {
            "supplements": _supplements(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="supplement",
    ))

    assert result["list_truncated"] is True
    assert "NOT the patient's complete" in result["guidance"]
    assert "total supplements" not in result["guidance"]


@pytest.mark.asyncio
async def test_supplements_single_page_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/supplements": {
            "supplements": _supplements(3),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="supplement",
    ))

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 supplements on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_supplements_per_page_is_passed_through(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/supplements": {"supplements": _supplements(1), "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="supplement", per_page=100,
    )

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/patients/p1/supplements"
    assert params == {"per_page": 100}


# ---------------------------------------------------------------------------
# managePatientNotes(action="list") — ticket Test Case 3
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_case3_notes_truncated_page_warns(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/quicknotes": {
            "quick_notes": _notes(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientNotes(action="list", patient_id="p1"))

    assert result["list_truncated"] is True
    assert "NOT the patient's complete" in result["guidance"]
    assert "Patient has" not in result["guidance"]


@pytest.mark.asyncio
async def test_notes_single_page_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/quicknotes": {
            "quick_notes": _notes(3),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientNotes(action="list", patient_id="p1"))

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 clinical notes on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_notes_client_side_limit_truncates_even_when_api_reports_complete(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/quicknotes": {
            "quick_notes": _notes(13),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientNotes(action="list", patient_id="p1", limit=10))

    assert result["list_truncated"] is True
    assert len(result["quick_notes"]) == 10


# ---------------------------------------------------------------------------
# managePatientRecalls(action="list") — ticket Test Case 4
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_case4_recalls_truncated_page_warns(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/recalls": {
            "recall": _recalls(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientRecalls(action="list", patient_id="p1"))

    assert result["list_truncated"] is True
    assert "NOT the patient's complete" in result["guidance"]
    assert "total recalls" not in result["guidance"]


@pytest.mark.asyncio
async def test_recalls_single_page_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/recalls": {
            "recall": _recalls(3),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientRecalls(action="list", patient_id="p1"))

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 recalls on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_recalls_has_more_page_literal_string_false_is_not_truthy(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/recalls": {
            "recall": _recalls(1),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientRecalls(action="list", patient_id="p1"))

    assert result["list_truncated"] is False
