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
    def __init__(self, get_responses=None, put_responses=None):
        self._get = get_responses or {}
        self._put = put_responses or {}
        self.get_calls: list[tuple[str, dict | None]] = []
        self.put_calls: list[tuple[str, dict | None]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, endpoint, params=None):
        self.get_calls.append((endpoint, params))
        value = self._get.get(endpoint, {})
        # Supports a callable keyed by endpoint for page-dependent responses
        # (the update/discontinue page-walk tests need page 1 vs page 2 to differ).
        return value(params) if callable(value) else value

    async def put(self, endpoint, data=None):
        self.put_calls.append((endpoint, data))
        return self._put.get(endpoint, {})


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


def _meds(n: int, *, active: bool = True) -> list[dict]:
    return [{"patient_medication_id": str(i), "drug_name": f"Drug {i}", "is_active": active} for i in range(n)]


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
    assert ".." not in result["guidance"]  # Vibhu's review: "...alone.. CRITICAL" double period

    await clinical_data.managePatientAllergies(action="list", patient_id="p1", page=2)
    endpoint, params = fake.get_calls[-1]
    assert endpoint == "/patients/p1/allergies"
    assert params == {"page": 2}


@pytest.mark.asyncio
async def test_allergies_single_result_uses_singular_noun(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/allergies": {"allergies": _allergies(1), "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientAllergies(action="list", patient_id="p1"))

    assert "Showing 1 allergy on this page" in result["guidance"]
    assert "1 allergies" not in result["guidance"]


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


# ---------------------------------------------------------------------------
# PR #47 review: empty page past the end must not read as "patient has none"
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_allergies_empty_page_past_end_is_not_a_false_negative(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/allergies": {"allergies": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientAllergies(action="list", patient_id="p1", page=3))

    assert "No allergies documented" not in result["guidance"]
    assert "end of" in result["guidance"].lower()


@pytest.mark.asyncio
async def test_allergies_page1_truly_empty_still_says_none_documented(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/allergies": {"allergies": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientAllergies(action="list", patient_id="p1"))

    assert "No allergies documented" in result["guidance"]


@pytest.mark.asyncio
async def test_supplements_empty_page_past_end_is_not_a_false_negative(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/supplements": {"supplements": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="supplement", page=3,
    ))

    assert "No supplements/vitamins documented" not in result["guidance"]
    assert "end of" in result["guidance"].lower()


@pytest.mark.asyncio
async def test_notes_empty_page_past_end_is_not_a_false_negative(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/quicknotes": {"quick_notes": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientNotes(action="list", patient_id="p1", page=3))

    assert "No clinical notes documented" not in result["guidance"]
    assert "end of" in result["guidance"].lower()


@pytest.mark.asyncio
async def test_recalls_empty_page_past_end_is_not_a_false_negative(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/recalls": {"recall": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientRecalls(action="list", patient_id="p1", page=3))

    assert "No recalls scheduled" not in result["guidance"]
    assert "end of" in result["guidance"].lower()


# ---------------------------------------------------------------------------
# PR #47 review: filters emptying a non-empty page must not silently drop
# the truncation flag (notes/recalls computed it only inside the post-filter
# truthy check; allergies/supplements already computed it before filtering)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_notes_filtered_to_empty_still_sets_list_truncated(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/quicknotes": {
            "quick_notes": _notes(5),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientNotes(
        action="list", patient_id="p1", from_date="2099-01-01",  # filters every note out
    ))

    assert result["list_truncated"] is True
    assert "more pages exist" in result["guidance"].lower()


@pytest.mark.asyncio
async def test_recalls_filtered_to_empty_still_sets_list_truncated(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/recalls": {
            "recall": _recalls(5),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientRecalls(
        action="list", patient_id="p1", type_filter="Nonexistent Type",
    ))

    assert result["list_truncated"] is True
    assert "more pages exist" in result["guidance"].lower()


# ---------------------------------------------------------------------------
# PR #47 review: cause-specific guidance — don't tell a caller already past
# page 1 to "pass page=2" again, and don't tell a limit-drop caller to page
# forward (paging does nothing for rows a limit cut from the current page)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_allergies_truncation_warning_advances_from_current_page(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/allergies": {
            "allergies": _allergies(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientAllergies(action="list", patient_id="p1", page=3))

    assert "page=4" in result["guidance"]
    assert "page=2" not in result["guidance"]


@pytest.mark.asyncio
async def test_notes_limit_drop_warning_does_not_suggest_paging(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/quicknotes": {
            "quick_notes": _notes(8),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientNotes(action="list", patient_id="p1", limit=5))

    assert result["list_truncated"] is True
    assert "hidden by the limit filter" in result["guidance"]
    assert "Pass page=" not in result["guidance"]


# ---------------------------------------------------------------------------
# PR #47 review: supplement update/discontinue must find a record on page 2+
# (mirrors CH-2443's _find_medication_by_id fix for medications)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_supplement_update_finds_record_on_page_2(monkeypatch) -> None:
    page1 = {"supplements": _supplements(50), "page_context": {"has_more_page": "true"}}
    page2 = {
        "supplements": [{"patient_supplement_id": "page2-item", "supplement_name": "Vitamin D", "status": "Active"}],
        "page_context": {"has_more_page": "false"},
    }

    def paged_get(params):
        return page2 if (params or {}).get("page") == 2 else page1

    fake = _FakeAPIClient(
        get_responses={"/patients/p1/supplements": paged_get},
        put_responses={"/patients/p1/supplements/page2-item": {"supplements": [{"supplement_name": "Vitamin D"}]}},
    )
    _patch_client(monkeypatch, clinical_data, fake)

    result = await clinical_data.managePatientDrugs(
        action="update", patient_id="p1", substance_type="supplement",
        record_id="page2-item", dosage="10",
    )

    assert "not found" not in json.dumps(result)
    put_endpoint, put_data = fake.put_calls[0]
    assert put_endpoint == "/patients/p1/supplements/page2-item"
    assert put_data["supplement_name"] == "Vitamin D"


@pytest.mark.asyncio
async def test_allergies_filtered_to_zero_on_nonempty_page_mentions_filters(monkeypatch) -> None:
    """Self-review finding: the outer gate used to check the RAW page, so a
    filter emptying an otherwise non-empty page fell into the "found items"
    branch and said "Showing 0 allergies" with no mention of filtering."""
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/allergies": {
            "allergies": _allergies(2),  # both Moderate, below
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientAllergies(
        action="list", patient_id="p1", severity_filter="Severe",
    ))

    assert "Showing 0 allergies" not in result["guidance"]
    assert "match the provided filters" in result["guidance"]
    assert "list_truncated" in result


@pytest.mark.asyncio
async def test_allergies_empty_page_past_end_sets_list_truncated_key(monkeypatch) -> None:
    """Self-review finding: list_truncated was entirely absent (not even
    False) when the raw page itself was empty."""
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/allergies": {"allergies": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientAllergies(action="list", patient_id="p1", page=3))

    assert "list_truncated" in result
    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_supplements_empty_page_past_end_sets_list_truncated_key(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/supplements": {"supplements": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="supplement", page=3,
    ))

    assert "list_truncated" in result
    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_recalls_limit_zero_is_not_misattributed_to_filters(monkeypatch) -> None:
    """Self-review finding: a limit-induced empty result (no date/type filter
    supplied) was blamed on "the provided filters" and told to page forward,
    which cannot surface limit-dropped rows."""
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/recalls": {
            "recall": _recalls(5),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientRecalls(action="list", patient_id="p1", limit=0))

    assert "limit=0" in result["guidance"]
    assert "hid" in result["guidance"].lower()
    assert "More pages exist" not in result["guidance"]  # paging won't surface limit-dropped rows
    assert "No recalls" not in result["guidance"]  # 5 recalls DID match — limit hid them, not "none found"
    assert result["list_truncated"] is True


# ---------------------------------------------------------------------------
# Self-review finding: _find_supplement_by_id / _find_medication_by_id
# treated a failed GET identically to "no more pages" and reported a real
# record as "not found" instead of surfacing the backend error.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_find_supplement_by_id_surfaces_backend_error_not_a_false_not_found(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/supplements": lambda params: {"error": "upstream timeout"},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    # with_tool_metrics() raises ToolError for any dict result carrying an
    # "error" key — the tool itself never returns it as a plain dict here.
    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientDrugs(
            action="update", patient_id="p1", substance_type="supplement", record_id="real-id", dosage="5",
        )

    assert "Supplement record real-id not found" not in str(exc_info.value)
    assert "upstream timeout" in str(exc_info.value)


@pytest.mark.asyncio
async def test_find_medication_by_id_surfaces_backend_error_not_a_false_not_found(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": lambda params: {"error": "upstream timeout"},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientDrugs(
            action="update", patient_id="p1", substance_type="medication", record_id="real-id", directions="x",
        )

    assert "Medication record real-id not found" not in str(exc_info.value)
    assert "upstream timeout" in str(exc_info.value)


@pytest.mark.asyncio
async def test_supplement_discontinue_finds_record_on_page_2(monkeypatch) -> None:
    page1 = {"supplements": _supplements(50), "page_context": {"has_more_page": "true"}}
    page2 = {
        "supplements": [{"patient_supplement_id": "page2-item", "supplement_name": "Vitamin D", "status": "Active"}],
        "page_context": {"has_more_page": "false"},
    }

    def paged_get(params):
        return page2 if (params or {}).get("page") == 2 else page1

    fake = _FakeAPIClient(
        get_responses={"/patients/p1/supplements": paged_get},
        put_responses={"/patients/p1/supplements/page2-item": {"supplements": [{"supplement_name": "Vitamin D"}]}},
    )
    _patch_client(monkeypatch, clinical_data, fake)

    result = await clinical_data.managePatientDrugs(
        action="discontinue", patient_id="p1", substance_type="supplement", record_id="page2-item",
    )

    assert "not found" not in json.dumps(result)
    put_endpoint, put_data = fake.put_calls[0]
    assert put_endpoint == "/patients/p1/supplements/page2-item"
    assert put_data["status"] == "Inactive"


# ---------------------------------------------------------------------------
# Vibhu's PR #47 review: a failed GET must short-circuit before any flags or
# guidance are computed — otherwise all five list branches report an empty,
# complete-looking (list_truncated=false) list instead of surfacing the error.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_allergies_list_surfaces_backend_error_instead_of_empty_result(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/patients/p1/allergies": {"error": "upstream timeout"}})
    _patch_client(monkeypatch, clinical_data, fake)

    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientAllergies(action="list", patient_id="p1")

    assert "upstream timeout" in str(exc_info.value)
    assert "No allergies documented" not in str(exc_info.value)
    assert "list_truncated" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_supplements_list_surfaces_backend_error_instead_of_empty_result(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/patients/p1/supplements": {"error": "upstream timeout"}})
    _patch_client(monkeypatch, clinical_data, fake)

    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientDrugs(action="list", patient_id="p1", substance_type="supplement")

    assert "upstream timeout" in str(exc_info.value)


@pytest.mark.asyncio
async def test_medications_list_surfaces_backend_error_instead_of_empty_result(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/patients/p1/medications": {"error": "upstream timeout"}})
    _patch_client(monkeypatch, clinical_data, fake)

    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientDrugs(action="list", patient_id="p1", substance_type="medication")

    assert "upstream timeout" in str(exc_info.value)


@pytest.mark.asyncio
async def test_notes_list_surfaces_backend_error_instead_of_empty_result(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/patients/p1/quicknotes": {"error": "upstream timeout"}})
    _patch_client(monkeypatch, clinical_support, fake)

    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError) as exc_info:
        await clinical_support.managePatientNotes(action="list", patient_id="p1")

    assert "upstream timeout" in str(exc_info.value)


@pytest.mark.asyncio
async def test_recalls_list_surfaces_backend_error_instead_of_empty_result(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/patients/p1/recalls": {"error": "upstream timeout"}})
    _patch_client(monkeypatch, clinical_support, fake)

    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError) as exc_info:
        await clinical_support.managePatientRecalls(action="list", patient_id="p1")

    assert "upstream timeout" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Vibhu's PR #47 review: the medication branch never had empty-page handling
# at all (no else clause) — page past the end gave no guidance.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_medications_empty_page_past_end_is_not_a_false_negative(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {"medications": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication", page=3,
    ))

    assert "end of" in result["guidance"].lower()
    assert "list_truncated" in result
    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_medications_filtered_to_zero_on_nonempty_page_mentions_filters(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {
            "medications": _meds(2, active=False),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, clinical_data, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication", status_filter="active",
    ))

    assert "Showing 0 medications" not in result["guidance"]
    assert "match the provided filters" in result["guidance"]


# ---------------------------------------------------------------------------
# managePatientLabs(action="list") — Vibhu's second PR #47 review: labs was new
# in this PR (not in the ticket) and got the same read_failure/truncation
# treatment, but with three of its own bugs — labs pages via start_index/
# no_of_records, not page, so the generic helpers' "page=N+1" wording is wrong
# here, and the next start_index was computed from the post-filter/limit
# result_count instead of the response's own page_context. patient_id is
# int(...)-coerced for this endpoint, so fixtures use a numeric string.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_labs_list_surfaces_backend_error_instead_of_empty_result(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/labs/results": {"error": "upstream timeout"}})
    _patch_client(monkeypatch, clinical_support, fake)

    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError) as exc_info:
        await clinical_support.managePatientLabs(action="list", patient_id="1")

    assert "upstream timeout" in str(exc_info.value)
    assert "No lab results found" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_labs_truncated_next_start_index_uses_page_context_not_post_limit_count(monkeypatch) -> None:
    # 25 raw rows, has_more_page true, but limit=5 cuts the returned page down to 5 —
    # the next start_index must be derived from page_context's own start_index/
    # no_of_records (0 + 25 = 25), not from the 5 rows actually returned.
    fake = _FakeAPIClient(get_responses={
        "/labs/results": {
            "lab_results": [{"lab_order_id": str(i), "test_name": f"Test {i}"} for i in range(25)],
            "page_context": {"has_more_page": "true", "start_index": 0, "no_of_records": 25},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientLabs(action="list", patient_id="1", limit=5))

    assert "start_index=25" in result["guidance"]
    assert "start_index=5" not in result["guidance"]
    assert "page=" not in result["guidance"]


@pytest.mark.asyncio
async def test_labs_filtered_to_empty_on_nonempty_page_suggests_start_index_not_page(monkeypatch) -> None:
    # from_date filters out every row on an otherwise non-empty page — the
    # empty-page guidance must not say "try page=2" (labs ignores `page`).
    fake = _FakeAPIClient(get_responses={
        "/labs/results": {
            "lab_results": [{"lab_order_id": "1", "test_name": "CBC", "date": "2020-01-01"}],
            "page_context": {"has_more_page": "true", "start_index": 0, "no_of_records": 1},
        },
    })
    _patch_client(monkeypatch, clinical_support, fake)

    result = _payload(await clinical_support.managePatientLabs(
        action="list", patient_id="1", from_date="2026-01-01",
    ))

    assert "No lab results found" not in result["guidance"]
    assert "match the provided filters" in result["guidance"]
    assert "start_index=1" in result["guidance"]
    assert "page=" not in result["guidance"]
