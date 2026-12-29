"""Tests for CH-2443: managePatientDrugs(action="list", substance_type="medication")
silently reporting a page of medications as the patient's complete list.

/patients/{id}/medications paginates server-side (EHR default per_page=50,
PatientsAPIUtil.fetchPatientMedications, PatientsAPIUtil.java:4904) and writes
page_context.has_more_page as the STRING "true"/"false" on every response
(PatientsAPIUtil.java:5216) — not a JSON boolean. Covers the shared
set_list_truncated() helper in isolation, then its wiring into the medication
list branch: page/per_page pass-through, the has_more_page string-coercion
trap, and the independent client-side limit-drop trap documented in
patient_management.py's encounters read.

Fixture copied rather than imported from tests.test_clinical_data — per the
CH-2081 PR review, importing it there resolves under `python -m pytest` (adds
cwd to sys.path) but raises ModuleNotFoundError under plain `uv run pytest`
(no tests/__init__.py). Always verify with `uv run pytest`.
"""

from __future__ import annotations

import json

import pytest
from fastmcp.exceptions import ToolError

from common.utils import set_list_truncated
from tools import clinical_data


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
    monkeypatch.setattr(clinical_data, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _meds(n: int, *, active: bool = True) -> list[dict]:
    return [{"patient_medication_id": str(i), "drug_name": f"Drug {i}", "is_active": active} for i in range(n)]


def _payload(tool_result) -> dict:
    """managePatientDrugs is an app tool — app_result() puts the JSON data in
    `content` (what cortex/NoEHR read) and the Prefab component in
    `structured_content` (see test_wire_contract.py). Unwrap to the data."""
    return json.loads("\n".join(b.text for b in tool_result.content if hasattr(b, "text")))


# ---------------------------------------------------------------------------
# set_list_truncated() — helper in isolation
# ---------------------------------------------------------------------------

def test_set_list_truncated_true_when_has_more_page_bool_true():
    result = {}
    truncated = set_list_truncated(result, {"page_context": {"has_more_page": True}}, returned=5)
    assert truncated is True
    assert result["list_truncated"] is True


def test_set_list_truncated_string_false_is_not_truthy():
    """Pins the bool("false") == True trap the EHR's string serialization invites."""
    result = {}
    truncated = set_list_truncated(result, {"page_context": {"has_more_page": "false"}}, returned=5)
    assert truncated is False
    assert result["list_truncated"] is False


def test_set_list_truncated_string_true_case_insensitive():
    result = {}
    truncated = set_list_truncated(result, {"page_context": {"has_more_page": "TRUE"}}, returned=5)
    assert truncated is True


def test_set_list_truncated_missing_page_context_is_false():
    result = {}
    truncated = set_list_truncated(result, {}, returned=5)
    assert truncated is False


def test_set_list_truncated_fetched_omitted_no_limit_drop_detected():
    """Call sites that apply no client-side limit pass no `fetched` — must not
    crash comparing None to an int, and must rely on has_more_page alone."""
    result = {}
    truncated = set_list_truncated(result, {"page_context": {"has_more_page": "false"}}, returned=5)
    assert truncated is False


def test_set_list_truncated_limit_drop_flags_even_when_api_reports_complete():
    result = {}
    truncated = set_list_truncated(
        result, {"page_context": {"has_more_page": "false"}}, returned=10, fetched=13,
    )
    assert truncated is True


def test_set_list_truncated_returns_the_flag_it_set():
    result = {}
    assert set_list_truncated(result, {"page_context": {"has_more_page": "true"}}, returned=1) == result["list_truncated"]


# ---------------------------------------------------------------------------
# managePatientDrugs(action="list", substance_type="medication") — ticket's
# own Test Cases field (customfield_10186), in order
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_case1_truncated_page_warns_and_page_param_fetches_next(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {
            "medications": _meds(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication",
    ))

    assert result["list_truncated"] is True
    assert "more" in result["guidance"].lower() or "NOT the patient's complete" in result["guidance"]
    assert "total medications" not in result["guidance"]  # never states page count as the total

    await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication", page=2,
    )
    endpoint, params = fake.get_calls[-1]
    assert endpoint == "/patients/p1/medications"
    assert params == {"page": 2}


@pytest.mark.asyncio
async def test_case2_single_page_is_not_flagged_and_guidance_is_unchanged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {
            "medications": _meds(3),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication",
    ))

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 of 3 medications on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_list_medications_get_failure_is_not_read_as_empty_or_complete(monkeypatch) -> None:
    """Vibhu, PR #46 review: a failed GET must not reach list_truncated/guidance
    construction at all -- not report an empty list, and not report list_truncated:
    false (which would read as "confirmed complete")."""
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {"error": "HTTP 503: Service Unavailable"},
    })
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientDrugs(
            action="list", patient_id="p1", substance_type="medication",
        )

    payload = json.loads(str(exc_info.value))
    assert "HTTP 503" in payload["error"]
    assert "list_truncated" not in payload
    assert "medications" not in payload


@pytest.mark.asyncio
async def test_case3_has_more_page_literal_string_false_is_not_truthy(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {
            "medications": _meds(1),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication",
    ))

    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_case4_client_side_limit_truncates_even_when_api_reports_complete(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {
            "medications": _meds(13),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication", limit=10,
    ))

    assert result["list_truncated"] is True
    assert len(result["medications"]) == 10


@pytest.mark.asyncio
async def test_per_page_is_passed_through_to_the_api(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {"medications": _meds(1), "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication", per_page=100,
    )

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/patients/p1/medications"
    assert params == {"per_page": 100}


@pytest.mark.asyncio
async def test_per_page_zero_is_rejected_instead_of_masking_truncation(monkeypatch) -> None:
    """Vibhu, PR #46 review: per_page=0 comes back from the EHR as medications:
    [] with has_more_page "true" -- since list_truncated/guidance are only built
    in the non-empty branch, that silently read as "no medications" instead of
    the truncation it actually is. Reject it before the call instead."""
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {"medications": [], "page_context": {"has_more_page": "true"}},
    })
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientDrugs(
            action="list", patient_id="p1", substance_type="medication", per_page=0,
        )

    assert "per_page" in json.loads(str(exc_info.value))["error"]
    assert fake.get_calls == []  # rejected before ever calling the EHR


@pytest.mark.asyncio
async def test_per_page_over_cap_is_rejected(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={})
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError):
        await clinical_data.managePatientDrugs(
            action="list", patient_id="p1", substance_type="medication", per_page=101,
        )

    assert fake.get_calls == []


@pytest.mark.asyncio
async def test_page_below_one_is_rejected(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={})
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientDrugs(
            action="list", patient_id="p1", substance_type="medication", page=0,
        )

    assert "page" in json.loads(str(exc_info.value))["error"]
    assert fake.get_calls == []


@pytest.mark.asyncio
async def test_showing_count_reflects_limit_not_the_full_page(monkeypatch) -> None:
    """Vibhu, PR #46 review: with limit=10 on a page of 13, the caller gets 10
    rows but the guidance said "Showing 13 medications on this page"."""
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {"medications": _meds(13), "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication", limit=10,
    ))

    assert len(result["medications"]) == 10
    assert "Showing 10 of 13 medications on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_no_page_params_sends_no_page_or_per_page(monkeypatch) -> None:
    """Default call (no page/per_page passed) must not send empty/None params —
    matches the existing convention (task_management.py's `list` action)."""
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {"medications": _meds(1)},
    })
    _patch_client(monkeypatch, fake)

    await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication",
    )

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/patients/p1/medications"
    assert params == {}


# ---------------------------------------------------------------------------
# Cause-specific WARNING text — PR review findings: a one-size-fits-all
# "pass page=2" is wrong when the real cause is a client-side `limit` (paging
# won't surface rows dropped from the current page) or when the caller is
# already past page 1 (page=2 would repeat a page they've seen).
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_truncation_from_api_pages_suggests_the_actual_next_page(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {
            "medications": _meds(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication", page=3,
    ))

    assert "page=4" in result["guidance"]
    assert "hidden by the limit filter" not in result["guidance"]


@pytest.mark.asyncio
async def test_truncation_from_limit_alone_does_not_suggest_paging(monkeypatch) -> None:
    """has_more_page false, but `limit` cut rows from the page already fetched —
    paging forward would not help, so the guidance must not tell the caller to."""
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {
            "medications": _meds(8),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication", limit=5,
    ))

    assert result["list_truncated"] is True
    assert "hidden by the limit filter" in result["guidance"]
    assert "page=" not in result["guidance"].split("WARNING")[1].split("hidden by the limit")[0]


@pytest.mark.asyncio
async def test_truncation_from_both_causes_mentions_both(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {
            "medications": _meds(8),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication", limit=5,
    ))

    assert "page=2" in result["guidance"]
    assert "hidden by the limit filter" in result["guidance"]


@pytest.mark.asyncio
async def test_truncated_guidance_includes_dedupe_advice(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1/medications": {
            "medications": _meds(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await clinical_data.managePatientDrugs(
        action="list", patient_id="p1", substance_type="medication",
    ))

    assert "dedupe" in result["guidance"].lower()
    assert "patient_medication_id" in result["guidance"]


# ---------------------------------------------------------------------------
# PR review finding: update/discontinue only ever fetched page 1 of
# medications when looking up a record by id, so a medication the caller just
# found via action="list" page=2+ came back "not found". _find_medication_by_id
# must walk pages until it finds the record or the EHR says there are no more.
# ---------------------------------------------------------------------------

class _PagedFakeAPIClient:
    """GET response depends on the `page` param — plain _FakeAPIClient (one
    canned response per endpoint, params ignored) can't simulate paging."""

    def __init__(self, pages, put_responses=None):
        self._pages = pages  # {endpoint: {page_number: response_dict}}
        self._put = put_responses or {}
        self.get_calls: list[tuple[str, dict | None]] = []
        self.put_calls: list[tuple[str, object]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, endpoint, params=None):
        self.get_calls.append((endpoint, params))
        page = (params or {}).get("page", 1)
        return self._pages.get(endpoint, {}).get(page, {})

    async def put(self, endpoint, data=None, params=None):
        self.put_calls.append((endpoint, data))
        return self._put.get(endpoint, {})


def _paged_patch_client(monkeypatch, fake_client) -> None:
    monkeypatch.setattr(clinical_data, "CharmHealthAPIClient", lambda **kwargs: fake_client)


@pytest.mark.asyncio
async def test_find_medication_by_id_walks_pages_until_found():
    fake = _PagedFakeAPIClient(pages={
        "/patients/p1/medications": {
            1: {"medications": [{"patient_medication_id": "other"}], "page_context": {"has_more_page": "true"}},
            2: {"medications": [{"patient_medication_id": "target", "directions": "old"}], "page_context": {"has_more_page": "false"}},
        },
    })

    match, error = await clinical_data._find_medication_by_id(fake, "p1", "target")

    assert match == {"patient_medication_id": "target", "directions": "old"}
    assert error is None
    assert [p.get("page", 1) for _, p in fake.get_calls] == [1, 2]


@pytest.mark.asyncio
async def test_find_medication_by_id_stops_when_api_reports_no_more_pages():
    fake = _PagedFakeAPIClient(pages={
        "/patients/p1/medications": {
            1: {"medications": [{"patient_medication_id": "other"}], "page_context": {"has_more_page": "false"}},
        },
    })

    match, error = await clinical_data._find_medication_by_id(fake, "p1", "target")

    assert match is None
    assert error is None
    assert len(fake.get_calls) == 1  # never asked for page 2 — has_more_page was false


@pytest.mark.asyncio
async def test_find_medication_by_id_stops_and_surfaces_a_failed_page(monkeypatch) -> None:
    """CH-2081 + CH-2443 merge: a failed page must stop the walk and surface the
    error, not be read as "no match on this page, keep paging" (which would
    eventually report the real record as "not found")."""
    fake = _PagedFakeAPIClient(pages={
        "/patients/p1/medications": {
            1: {"medications": [{"patient_medication_id": "other"}], "page_context": {"has_more_page": "true"}},
            2: {"error": "HTTP 503: Service Unavailable"},
        },
    })

    match, error = await clinical_data._find_medication_by_id(fake, "p1", "target")

    assert match is None
    assert error is not None
    assert "503" in error["error"]
    assert len(fake.get_calls) == 2  # stopped at the failed page, never tried a 3rd


@pytest.mark.asyncio
async def test_update_reports_the_failed_page_not_not_found(monkeypatch) -> None:
    fake = _PagedFakeAPIClient(pages={
        "/patients/p1/medications": {
            1: {"error": "HTTP 503: Service Unavailable"},
        },
    })
    _paged_patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientDrugs(
            action="update", patient_id="p1", substance_type="medication",
            record_id="m2", directions="new directions",
        )

    payload = json.loads(str(exc_info.value))
    assert "503" in payload["error"]
    assert "not found" not in payload["error"].lower()


@pytest.mark.asyncio
async def test_update_finds_and_updates_a_medication_on_page_2(monkeypatch) -> None:
    fake = _PagedFakeAPIClient(
        pages={
            "/patients/p1/medications": {
                1: {"medications": [{"patient_medication_id": "other"}], "page_context": {"has_more_page": "true"}},
                2: {"medications": [{"patient_medication_id": "m2", "directions": "old", "dispense": "30", "refills": "0"}],
                    "page_context": {"has_more_page": "false"}},
            },
        },
        put_responses={"/patients/p1/medications/m2": {"medications": [{"patient_medication_id": "m2"}]}},
    )
    _paged_patch_client(monkeypatch, fake)

    result = await clinical_data.managePatientDrugs(
        action="update", patient_id="p1", substance_type="medication",
        record_id="m2", directions="new directions",
    )

    assert "error" not in result
    endpoint, sent_data = fake.put_calls[0]
    assert endpoint == "/patients/p1/medications/m2"
    assert sent_data["directions"] == "new directions"


@pytest.mark.asyncio
async def test_discontinue_finds_and_discontinues_a_medication_on_page_2(monkeypatch) -> None:
    fake = _PagedFakeAPIClient(
        pages={
            "/patients/p1/medications": {
                1: {"medications": [{"patient_medication_id": "other"}], "page_context": {"has_more_page": "true"}},
                2: {"medications": [{"patient_medication_id": "m2", "directions": "take daily", "dispense": "30", "refills": "0"}],
                    "page_context": {"has_more_page": "false"}},
            },
        },
        put_responses={"/patients/p1/medications/m2": {"medications": [{"patient_medication_id": "m2"}]}},
    )
    _paged_patch_client(monkeypatch, fake)

    result = await clinical_data.managePatientDrugs(
        action="discontinue", patient_id="p1", substance_type="medication", record_id="m2",
    )

    assert "error" not in result
    endpoint, sent_data = fake.put_calls[0]
    assert endpoint == "/patients/p1/medications/m2"
    assert sent_data["is_active"] is False


@pytest.mark.asyncio
async def test_update_still_reports_not_found_after_exhausting_all_pages(monkeypatch) -> None:
    fake = _PagedFakeAPIClient(pages={
        "/patients/p1/medications": {
            1: {"medications": [{"patient_medication_id": "other"}], "page_context": {"has_more_page": "false"}},
        },
    })
    _paged_patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await clinical_data.managePatientDrugs(
            action="update", patient_id="p1", substance_type="medication",
            record_id="does-not-exist", directions="x",
        )

    assert json.loads(str(exc_info.value))["error"] == "Medication record does-not-exist not found"
    assert fake.put_calls == []
