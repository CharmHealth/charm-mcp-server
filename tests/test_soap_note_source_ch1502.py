"""Tests for manageEncounter(action="review")'s soap_entries/soap_notes — CH-1502.

Response contract agreed with CH-1368 (cortex half, Vibhu): two new keys in
encounter_details, soap_entries (list) and soap_notes (dict), built from the
same /soap/encounters/{id} read that already supplies attached_templates.
A failed read must set soap_note_unavailable and omit both keys — same
invariant as attached_templates_unavailable, because cortex reads "no note"
and "unknown" differently (unknown -> not evaluated -> action goes through;
empty note -> evidence nothing was documented).

This ticket also removes the date-matched medication fallback in the same
review case (the fallback doesn't carry a real encounter_id, so it can't
count as guardrail evidence per the CH-1352 design doc).

Fakes CharmHealthAPIClient — same pattern as test_attached_templates_ch416.py.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import encounter_management


class _FakeAPIClient:
    def __init__(self, get_responses=None, errors=None):
        self._get = get_responses or {}
        self._errors = errors or {}
        self.get_calls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, endpoint, params=None):
        self.get_calls.append(endpoint)
        if endpoint in self._errors:
            raise self._errors[endpoint]
        return self._get.get(endpoint, {})


def _patch_client(monkeypatch, fake_client) -> None:
    monkeypatch.setattr(
        encounter_management, "CharmHealthAPIClient", lambda **kwargs: fake_client
    )


def _base_responses(soap=None, encounter_date="2026-09-21", medications=None):
    responses = {
        "/encounters": {"encounters": [{
            "encounter_id": "e1", "date": encounter_date,
            "physician_name": "Dr. Jones", "facility_id": "f1",
            "visit_name": "New Patient Visit", "is_approved": "false",
            "chart_type": "SOAP",
        }]},
        "/patients/p1": {"patient": {"first_name": "Amy", "last_name": "Test"}},
        # Vitals/diagnoses/medications/supplements/lab-orders/clinical_notes
        # all now come from this one call (confirmed against
        # ChartsAPIHandler.fetchChartNoteDetails) instead of five separate
        # /patients/{id}/<field> fetches — see the "medication date-fallback
        # removal" tests below for why trusting this response wholesale is
        # safe: the backend already scopes it by a real encounter_id join.
        "/encounters/e1": {"encounter": {"medications": medications or [], "notes": {}}},
    }
    if soap is not None:
        responses["/soap/encounters/e1"] = soap
    return responses


async def _review(monkeypatch, fake):
    _patch_client(monkeypatch, fake)
    return await encounter_management.manageEncounter(
        action="review", patient_id="p1", encounter_id="e1",
    )


LIVE_ENTRY = {
    "entry_id": 100234000001234567,
    "entry_name": "Mood",
    "entry_type": "Checkbox",
    "entry_chart_section": "Symptoms",
    "answer": "Check2^^>>Subcheck2",
    "is_entry_deleted": "false",
    "is_answer_deleted": "false",
}

NOTES = {
    "assessment_notes": "<div>Adjustment disorder, improving.</div>",
    "history_of_present_illness": "<div>Reports low mood since job loss in June.</div>",
    "physical_examination": None,
    "past_medical_history": "",
}


@pytest.mark.asyncio
async def test_review_surfaces_soap_entries_and_notes(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"templates": [], "entries": [LIVE_ENTRY], "notes": NOTES},
    }))

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["soap_entries"] == [{
        "entry_id": "100234000001234567",
        "entry_name": "Mood",
        "entry_type": "Checkbox",
        "entry_chart_section": "Symptoms",
        "answer": "Check2^^>>Subcheck2",
    }]
    assert details["soap_notes"] == {
        "assessment_notes": "<div>Adjustment disorder, improving.</div>",
        "history_of_present_illness": "<div>Reports low mood since job loss in June.</div>",
    }
    assert "soap_note_unavailable" not in details
    assert "SOAP note" in result["guidance"]


@pytest.mark.asyncio
async def test_entry_with_null_metadata_keeps_the_full_key_set(monkeypatch) -> None:
    """strip_empty_values recurses into every dict in a list, including each
    soap_entries item — an entry whose entry_name/entry_type/entry_chart_section
    came back null or "" from the EHR must not silently lose that key. The
    per-entry contract promises all five keys on every entry, regardless of
    which fields are null upstream (caught in PR review)."""
    sparse_entry = {
        "entry_id": 9,
        "entry_name": None,
        "entry_type": "",
        "entry_chart_section": "Symptoms",
        "answer": "yes",
        "is_entry_deleted": "false",
        "is_answer_deleted": "false",
    }
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"entries": [sparse_entry], "notes": {}},
    }))

    result = await _review(monkeypatch, fake)

    entry = result["encounter_details"]["soap_entries"][0]
    assert set(entry.keys()) == {
        "entry_id", "entry_name", "entry_type", "entry_chart_section", "answer",
    }
    assert entry["entry_name"] is None
    assert entry["entry_type"] == ""


@pytest.mark.asyncio
async def test_entry_id_is_passed_through_as_a_string(monkeypatch) -> None:
    """cortex cites entry_id, so an int from the API must become a string, not
    silently stay an int that a downstream citation check could mismatch."""
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"entries": [LIVE_ENTRY], "notes": {}},
    }))

    result = await _review(monkeypatch, fake)

    assert isinstance(result["encounter_details"]["soap_entries"][0]["entry_id"], str)


@pytest.mark.asyncio
async def test_deleted_entry_and_deleted_answer_are_dropped(monkeypatch) -> None:
    deleted_entry = {**LIVE_ENTRY, "entry_id": 2, "is_entry_deleted": "true"}
    deleted_answer = {**LIVE_ENTRY, "entry_id": 3, "is_answer_deleted": "true"}
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"entries": [LIVE_ENTRY, deleted_entry, deleted_answer], "notes": {}},
    }))

    result = await _review(monkeypatch, fake)

    ids = [e["entry_id"] for e in result["encounter_details"]["soap_entries"]]
    assert ids == ["100234000001234567"]


@pytest.mark.asyncio
async def test_empty_and_null_answers_are_dropped(monkeypatch) -> None:
    empty_answer = {**LIVE_ENTRY, "entry_id": 4, "answer": ""}
    null_answer = {**LIVE_ENTRY, "entry_id": 5, "answer": None}
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"entries": [LIVE_ENTRY, empty_answer, null_answer], "notes": {}},
    }))

    result = await _review(monkeypatch, fake)

    ids = [e["entry_id"] for e in result["encounter_details"]["soap_entries"]]
    assert ids == ["100234000001234567"]


@pytest.mark.asyncio
async def test_is_deleted_flags_are_not_in_the_output(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"entries": [LIVE_ENTRY], "notes": {}},
    }))

    result = await _review(monkeypatch, fake)

    entry = result["encounter_details"]["soap_entries"][0]
    assert "is_entry_deleted" not in entry
    assert "is_answer_deleted" not in entry


@pytest.mark.asyncio
async def test_null_and_empty_note_fields_are_omitted(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"entries": [], "notes": NOTES},
    }))

    result = await _review(monkeypatch, fake)

    notes = result["encounter_details"]["soap_notes"]
    assert "physical_examination" not in notes
    assert "past_medical_history" not in notes


@pytest.mark.asyncio
async def test_empty_entries_and_notes_still_present_on_success(monkeypatch) -> None:
    """Both keys must be present whenever the read succeeded, even when empty
    -- distinguishing "nothing documented" from "couldn't check". This is the
    case strip_empty_values would otherwise break for soap_notes, since it
    unconditionally drops empty dicts."""
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"entries": [], "notes": {}},
    }))

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["soap_entries"] == []
    assert details["soap_notes"] == {}
    assert "soap_note_unavailable" not in details


@pytest.mark.asyncio
async def test_failed_soap_read_sets_unavailable_and_omits_both_keys(monkeypatch) -> None:
    """A failed read must never look like an empty note: cortex reads "no
    note" and "unknown" differently, so the two cases cannot share a shape."""
    fake = _FakeAPIClient(get_responses=_base_responses(
        soap={"error": "HTTP 503: Service Unavailable"},
    ))

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["soap_note_unavailable"] is True
    assert "soap_entries" not in details
    assert "soap_notes" not in details
    assert "could not be read just now" in result["guidance"]


@pytest.mark.asyncio
async def test_soap_fetch_exception_also_sets_unavailable(monkeypatch) -> None:
    fake = _FakeAPIClient(
        get_responses=_base_responses(),
        errors={"/soap/encounters/e1": RuntimeError("boom")},
    )

    result = await _review(monkeypatch, fake)

    assert result["encounter_details"]["soap_note_unavailable"] is True
    assert "error" not in result


# ── clinical_notes / additional_notes — same invariant, same pattern,
# mirrored for the GET /encounters/{id} fetch that now also supplies
# vitals/diagnoses/medications/supplements/lab_orders/injections/vaccines/
# image_orders/addendums/handouts/follow_up alongside the chief complaint.
# clinical_notes keeps its original contract unchanged (the chief
# complaint, a plain string); the other 11 of 17 note fields CH-2105 stops
# dropping go to the new additional_notes key, informational only — they
# never factor into clinical_summary_items or ready_to_sign (CH-2105
# review, veeeceee: a nurse note or self-note alone isn't clinical
# documentation a clinician attests to by signing).
# A failed fetch sets every section's own <key>_unavailable (not one
# generic flag), so cortex's existing per-section reads from #35
# (vitals_unavailable, diagnoses_unavailable, clinical_notes_unavailable,
# ...) see it too, and the chief complaint's signed-copy fallback still
# applies (CH-1902).


@pytest.mark.asyncio
async def test_review_surfaces_clinical_notes(monkeypatch) -> None:
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"encounter": {
        "medications": [],
        "notes": {
            "chief_complaints": "<div>Persistent worry.</div>",
            "symptoms": "<div>Restlessness.</div>",
            "history_of_present_illness": None,
            "past_medical_history": "",
        },
    }}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["clinical_notes"] == "<div>Persistent worry.</div>"
    assert details["additional_notes"] == {"symptoms": "<div>Restlessness.</div>"}
    assert "clinical_notes_unavailable" not in details


@pytest.mark.asyncio
async def test_empty_clinical_data_still_present_on_success(monkeypatch) -> None:
    """Same invariant as test_empty_entries_and_notes_still_present_on_success:
    a genuinely empty additional_notes must survive strip_empty_values and
    stay distinguishable from the fetch having failed."""
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"encounter": {
        "vital_entry": {"vitals": []}, "diagnoses": [], "medications": [],
        "supplements": [], "lab_order": {"order_tests": []}, "notes": {},
    }}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["vitals"] == []
    assert details["additional_notes"] == {}
    assert "clinical_notes" not in details
    assert "clinical_notes_unavailable" not in details


@pytest.mark.asyncio
async def test_failed_encounter_detail_read_sets_every_section_unavailable(monkeypatch) -> None:
    """A failed read must never look like nothing documented — same invariant
    as the SOAP note above, now covering this whole bundle since they share
    one fetch. Every section gets its own <key>_unavailable flag, not one
    generic clinical_data_unavailable, so cortex's existing per-section
    sign checks from #35 still see the failure (CH-2105 review, veeeceee)."""
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"error": "HTTP 503: Service Unavailable"}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    for key in (
        "vitals", "diagnoses", "medications", "supplements", "lab_orders",
        "injections", "vaccines", "image_orders", "addendums", "handouts",
        "follow_up",
    ):
        assert details[f"{key}_unavailable"] is True, key
        assert key not in details
    assert details["clinical_notes_unavailable"] is True
    assert "clinical_notes" not in details
    assert result["ready_to_sign"] is False
    assert "COULD NOT BE READ" in result["guidance"]
    assert "NOT READY TO SIGN" in result["guidance"]


@pytest.mark.asyncio
async def test_encounter_detail_fetch_exception_also_sets_unavailable(monkeypatch) -> None:
    fake = _FakeAPIClient(
        get_responses=_base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}}),
        errors={"/encounters/e1": RuntimeError("boom")},
    )

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["vitals_unavailable"] is True
    assert details["clinical_notes_unavailable"] is True
    assert "error" not in result


@pytest.mark.asyncio
async def test_failed_chief_complaint_fetch_keeps_the_signed_copy(monkeypatch) -> None:
    """The signed-copy fallback (CH-1902) still applies when the shared
    fetch fails, exactly as it did for the separate chief-complaint-only
    read before this fetch was merged into one."""
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters"]["encounters"][0]["chief_complaints"] = "Cough x 3 days"
    responses["/encounters/e1"] = {"error": "HTTP 503: Service Unavailable"}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["clinical_notes_unavailable"] is True
    assert details["clinical_notes"] == "Cough x 3 days"
    assert details["clinical_notes_source"] == "signed_copy"


# ── medication sourcing: client-side filtering retired, server trusted ──
#
# Superseded by the single-call rewrite: medications/diagnoses/vitals/
# supplements/lab_orders now all come from GET /encounters/{id}
# (ChartsAPIHandler.fetchChartNoteDetails) instead of /patients/{id}/medications
# filtered client-side by encounter_id. The date-matching fallback these two
# tests originally guarded against doesn't exist to regress anymore — there
# is no client-side filtering logic left at all. The CH-1352 evidence model
# (a medication must carry a real encounter_id to count as belonging to this
# encounter, never a date match) is instead enforced authoritatively
# server-side: fetchMedicationListForPatients joins on
# ConsultationMedicationMap.CONSULTATION_ID = encounterId, a real foreign-key
# relationship, not a heuristic (confirmed in ChartsAPIHandler.java). So the
# only thing left to test here is that the response's medications are passed
# through as-is, trusting that join.


@pytest.mark.asyncio
async def test_medications_come_from_the_single_encounter_fetch(monkeypatch) -> None:
    med = {"drug_name": "Sertraline", "encounter_id": "e1"}
    fake = _FakeAPIClient(get_responses=_base_responses(
        soap={"soap_encounter": {"entries": [], "notes": {}}},
        medications=[med],
    ))

    result = await _review(monkeypatch, fake)

    assert result["encounter_details"]["medications"] == [med]
    assert "/patients/p1/medications" not in fake.get_calls


@pytest.mark.asyncio
async def test_vitals_keep_the_visit_entry_shape_cortex_expects(monkeypatch) -> None:
    """cortex's vitals widget (_build_vitals_list_field) reads a list of
    visit entries, each a dict with a nested "vitals" list — not a flat
    list of readings (CH-2105 review, veeeceee). vital_entry here is
    singular (this one encounter), so it must come back wrapped in a
    one-item list of that same shape, not flattened to just its readings."""
    vital_entry = {"encounter_id": "e1", "vitals": [{"vital_type": "BP", "value": "120/80"}]}
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"encounter": {
        "medications": [], "vital_entry": vital_entry, "notes": {},
    }}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    assert result["encounter_details"]["vitals"] == [vital_entry]


@pytest.mark.asyncio
async def test_a_real_encounter_detail_response_passes_through_correctly(monkeypatch) -> None:
    """Guards against test fixtures drifting from the real API shape
    (CH-2105 review, veeeceee): earlier fixtures here used made-up keys
    like "name"/"trade_name" for diagnoses/medications, which cortex
    doesn't actually read. encounter_detail_sample.json is a sanitized
    copy of a real GET /encounters/{id} response (ids replaced, every
    field name and nesting kept) — this asserts the real diagnosis_name/
    diagnosis_code, generic_product_name, supplement_name/
    generic_supplement_name, and the 17 real "notes" keys all survive
    the passthrough untouched."""
    fixture_path = Path(__file__).parent / "fixtures" / "encounter_detail_sample.json"
    real_response = json.loads(fixture_path.read_text())
    real_response.pop("_provenance")

    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = real_response
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["diagnoses"][0]["diagnosis_name"] == "Essential hypertension"
    assert details["diagnoses"][0]["diagnosis_code"] == "I10"
    assert details["diagnoses"][0]["diagnosis_type"] == "ICD10"
    assert details["medications"][0]["generic_product_name"] == "Lisinopril 10mg"
    assert details["supplements"][0]["supplement_name"] == "Encounter-Linked Supplement"
    assert details["supplements"][0]["generic_supplement_name"] == "Encounter-Linked Supplement"
    # Every real note field _extract_additional_notes expects to find is
    # actually present in the real response (even though all empty here,
    # so none end up in additional_notes).
    real_notes = real_response["encounter"]["notes"]
    for field in encounter_management._ADDITIONAL_NOTE_FIELDS:
        assert field in real_notes
    assert details.get("additional_notes", {}) == {}
    assert "clinical_notes_unavailable" not in details


# ── injections/vaccines/image_orders/addendums/handouts/follow_up — the
# same single GET /encounters/{id} fetch also carries these, confirmed live
# against the real backend. Passed through as-is, same trust as medications
# above.


@pytest.mark.asyncio
async def test_review_surfaces_the_remaining_encounter_detail_categories(monkeypatch) -> None:
    injection = {"drug_name": "Vitamin B12"}
    vaccine = {"vaccine_name": "Influenza"}
    image_order = {"test_name": "Chest X-ray"}
    addendum = {"addendum_text": "Clarified dosage."}
    handout = {"handout_name": "GAD patient education"}
    follow_up_item = {"follow_up_notes": "Return in 4 weeks"}
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"encounter": {
        "medications": [],
        "injections": [injection],
        "vaccines": [vaccine],
        "image_orders": [image_order],
        "addendums": [addendum],
        "handouts": [handout],
        "follow_up": [follow_up_item],
        "notes": {},
    }}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["injections"] == [injection]
    assert details["vaccines"] == [vaccine]
    assert details["image_orders"] == [image_order]
    assert details["addendums"] == [addendum]
    assert details["handouts"] == [handout]
    assert details["follow_up"] == [follow_up_item]
    assert "1 injection(s)" in "\n".join(result["summary"])
    assert "1 vaccine(s)" in "\n".join(result["summary"])
    assert "1 imaging order(s)" in "\n".join(result["summary"])
    assert "1 addendum(s)" in "\n".join(result["summary"])
    assert "1 handout(s) given" in "\n".join(result["summary"])
    assert "1 follow-up item(s)" in "\n".join(result["summary"])


@pytest.mark.asyncio
async def test_an_admin_category_alone_does_not_make_it_ready_to_sign(monkeypatch) -> None:
    """CH-2105's own test case 4: an encounter with only a handout or
    follow-up item, and no other clinical documentation, must not read as
    ready to sign — this is the open question the ticket left for a
    product/clinical call, resolved by keeping admin categories
    summary-only (CH-2105 review, veeeceee / claude[bot])."""
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"encounter": {
        "medications": [],
        "handouts": [{"handout_name": "GAD patient education"}],
        "follow_up": [{"follow_up_notes": "Return in 4 weeks"}],
        "notes": {},
    }}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    assert result["ready_to_sign"] is False
    assert "action='sign'" not in result["guidance"]
    assert "minimal documentation" in result["guidance"]


@pytest.mark.asyncio
async def test_review_surfaces_the_expanded_clinical_note_fields(monkeypatch) -> None:
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"encounter": {
        "medications": [],
        "notes": {
            "chief_complaints": "<div>Persistent worry.</div>",
            "assessment_notes": "Meets criteria for GAD.",
            "treatment_notes": "Psychoeducation provided.",
            "review_of_systems": "Negative except as noted.",
            "follow_up_appointment": "4 weeks",
            "instructions": "Continue worry-time technique.",
            "diets": "",
            "life_style": None,
            "nurse_notes": "Vitals stable.",
            "self_notes": "Private provider note.",
        },
    }}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert details["clinical_notes"] == "<div>Persistent worry.</div>"
    assert details["additional_notes"] == {
        "assessment_notes": "Meets criteria for GAD.",
        "treatment_notes": "Psychoeducation provided.",
        "review_of_systems": "Negative except as noted.",
        "follow_up_appointment": "4 weeks",
        "instructions": "Continue worry-time technique.",
        "nurse_notes": "Vitals stable.",
        "self_notes": "Private provider note.",
    }
    assert "diets" not in details["additional_notes"]
    assert "life_style" not in details["additional_notes"]


# ── ready_to_sign must stay a clinical-documentation guardrail — the new
# administrative categories (injections/vaccines/image_orders/addendums/
# handouts/follow_up) are display-only and must never flip it to True on
# their own (caught in PR review).


@pytest.mark.asyncio
async def test_administrative_only_categories_do_not_make_it_ready_to_sign(monkeypatch) -> None:
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"encounter": {
        "medications": [],
        "handouts": [{"handout_name": "GAD patient education"}],
        "follow_up": [{"follow_up_notes": "Return in 4 weeks"}],
        "notes": {},
    }}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    assert result["ready_to_sign"] is False
    assert "1 handout(s) given" in "\n".join(result["summary"])
    assert "minimal documentation" in result["guidance"]
    assert "action='sign'" not in result["guidance"]


@pytest.mark.asyncio
async def test_a_lone_additional_note_does_not_make_it_ready_to_sign(monkeypatch) -> None:
    """Regression for the CH-2105 review (veeeceee): nurse_notes, self_notes,
    instructions and diets are additional_notes, not clinical_notes, so an
    encounter with only one of them must not flip ready_to_sign to True —
    "An encounter with only {"self_notes": "call pharmacy"} returns
    ready_to_sign: True (False on main)" was the exact bug reported."""
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"encounter": {
        "medications": [],
        "notes": {"self_notes": "call pharmacy"},
    }}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    assert result["ready_to_sign"] is False
    assert "action='sign'" not in result["guidance"]


@pytest.mark.asyncio
async def test_clinical_categories_still_make_it_ready_to_sign(monkeypatch) -> None:
    med = {"drug_name": "Sertraline", "encounter_id": "e1"}
    fake = _FakeAPIClient(get_responses=_base_responses(
        soap={"soap_encounter": {"entries": [], "notes": {}}},
        medications=[med],
    ))

    result = await _review(monkeypatch, fake)

    assert result["ready_to_sign"] is True
    assert "action='sign'" in result["guidance"]


@pytest.mark.asyncio
async def test_failed_encounter_detail_read_does_not_prompt_adding_duplicate_documentation(monkeypatch) -> None:
    """A failed read must not look like an empty encounter: it must neither
    flip ready_to_sign True nor tell the caller to add vitals/diagnoses/
    medications that may already exist but just couldn't be read."""
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"error": "HTTP 503: Service Unavailable"}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    assert result["ready_to_sign"] is False
    assert "could not be" in result["guidance"]
    assert "No clinical documentation found" not in result["guidance"]
    assert "managePatientVitals" not in result["guidance"]
    assert "managePatientDiagnoses" not in result["guidance"]
    assert "managePatientDrugs" not in result["guidance"]


# ── lab_orders counts tests, not orders (one lab_order can carry several
# order_tests) — the summary line must say so, not "lab order(s)".


@pytest.mark.asyncio
async def test_lab_summary_line_counts_tests_not_orders(monkeypatch) -> None:
    responses = _base_responses(soap={"soap_encounter": {"entries": [], "notes": {}}})
    responses["/encounters/e1"] = {"encounter": {
        "medications": [],
        "lab_order": {"order_tests": [
            {"lab_name": "CBC"}, {"lab_name": "TSH"}, {"lab_name": "A1C"},
        ]},
        "notes": {},
    }}
    fake = _FakeAPIClient(get_responses=responses)

    result = await _review(monkeypatch, fake)

    assert result["encounter_details"]["lab_orders"] == [
        {"lab_name": "CBC"}, {"lab_name": "TSH"}, {"lab_name": "A1C"},
    ]
    assert "3 lab test(s) ordered" in "\n".join(result["summary"])
