"""Tests for the MCP App views in common/app_views.py.

These views are what an MCP App client renders. Two properties matter for every
one of them, and both are easy to break while editing a column list:

1. **An empty or partial response must not raise.** Views run inside a tool
   call, so a KeyError here turns a successful clinical read into a failed one.
   Field names also vary across CharmHealth endpoints for the same concept, so
   every column reads a list of candidate keys.
2. **`app_result` must keep the JSON in `content`.** That block is what cortex
   (`mcp/connector.py`) and NoEHR's ToolResponseRegistry read. See
   tests/test_wire_contract.py for the end-to-end version of this.
"""

from __future__ import annotations

import json

import pytest

from common import app_views
from common.app_views import _VIEWS, app_result

# One realistic payload per registered widget type, using the response keys the
# tools actually emit.
PAYLOADS = {
    "patient_list": {"patients": [{"patient_name": "Stan R.", "record_id": "123456"}]},
    "appointment_list": {"appointments": [{"start_time": "09:00", "patient_name": "Stan R."}]},
    "medication_list": {"medications": [{"trade_name": "Sertraline", "strength_description": "100 mg",
                                        "doseform_description": "Tablet", "route_description": "Oral",
                                        "directions": "1 tablet daily", "is_active": "true",
                                        "start_date": "2026-04-22", "dispense": "30",
                                        "dispense_unit": "tablets"}]},
    "supplement_list": {"supplements": [{"supplement_name": "Vitamin D3"}]},
    "allergy_list": {"allergies": [{"allergen": "Penicillin", "severity": "Severe", "status": "Active",
                                   "reactions": ["Hives", "Swelling"], "observed_on": "2024-03-11",
                                   "type": "Drug"}]},
    "diagnosis_list": {"diagnoses": [{"name": "Insomnia", "code": "G47.00"}]},
    "vitals_list": {"vital_entries": [{"entry_date": "2026-08-01", "vital_name": "BP"}]},
    "lab_list": {"lab_results": [{"test_names": ["Hemoglobin A1c"], "result_status": "Abnormal",
                                 "interpretation": "Above reference range",
                                 "reported_date": "2026-04-22", "lab_name": "Quest"}]},
    "recall_list": {"recalls": [{"recall_name": "Annual", "due_date": "2026-12-01"}]},
    "note_list": {"quick_notes": [{"note": "Sleep improving", "date": "2026-08-02"}]},
    "task_list": {"tasks": [{"task": "Call patient re: labs", "status": "In-progress",
                            "priority": "High", "due_date": "2026-09-05",
                            "comments": "Discuss A1c", "owner": {"full_name": "Dr Smith"}}]},
    "encounter_list": {"encounters": [{"date": "2026-04-22", "visit_name": "Follow-up"}]},
    "facility_list": {"facilities": [{"facility_name": "Main Clinic", "city": "SF"}]},
    "provider_list": {"providers": [{"provider_name": "Dr Smith"}]},
    "patient_detail": {"patient": {"full_name": "Stan R.", "record_id": "123456"}},
    "appointment_detail": {"appointment": {"patient_name": "Stan R.", "start_time": "09:00"}},
    "encounter_detail": {"encounter_details": {"encounter_info": {"visit_name": "Follow-up"}}},
    "lab_detail": {"result_report": {"test_name": "A1c",
                                     "results": [{"test_name": "A1c", "result": "5.6", "unit": "%"}]}},
    "patient_history": {"demographics": {"full_name": "Stan R."},
                        "diagnoses": [{"name": "Insomnia"}]},
}


def test_every_registered_widget_type_has_a_test_payload() -> None:
    """A new view without a payload here would go untested silently."""
    assert set(_VIEWS) == set(PAYLOADS), set(_VIEWS) ^ set(PAYLOADS)


@pytest.mark.parametrize("widget_type", sorted(PAYLOADS))
def test_view_builds_from_a_realistic_payload(widget_type: str) -> None:
    view = _VIEWS[widget_type](PAYLOADS[widget_type])
    assert view is not None


@pytest.mark.parametrize("widget_type", sorted(PAYLOADS))
@pytest.mark.parametrize("payload", [{}, {"unexpected": None}, {"appointments": []}])
def test_view_survives_an_empty_or_unexpected_payload(widget_type: str, payload: dict) -> None:
    """A missing section means "not returned", not "none recorded" — the view
    has to render something rather than raise."""
    assert _VIEWS[widget_type](dict(payload)) is not None


@pytest.mark.parametrize("widget_type", sorted(PAYLOADS))
def test_app_result_keeps_the_json_payload(widget_type: str) -> None:
    payload = PAYLOADS[widget_type]
    result = app_result(payload, widget_type)

    assert json.loads(result.content[0].text) == json.loads(json.dumps(payload, default=str))
    assert "$prefab" in result.structured_content


def test_app_result_degrades_when_no_view_is_registered(caplog) -> None:
    """A tool naming a widget type with no view should keep working on plain
    data rather than failing a clinical read."""
    payload = {"something": 1}

    assert app_result(payload, "not_a_widget_type") is payload
    assert "not_a_widget_type" in caplog.text


def test_list_view_hides_search_and_pagination_on_short_lists() -> None:
    """Chrome that helps on a full clinic day is noise on three rows."""
    short = app_views.patient_list_view({"patients": [{"patient_name": "A"}]})
    long = app_views.patient_list_view({"patients": [{"patient_name": str(i)} for i in range(30)]})

    assert short.search is False and short.paginated is False
    assert long.search is True and long.paginated is True


# A real reviewPatientHistory response, trimmed. Kept verbatim in shape because
# the bug it pins was a *structural* miss: `recent_vitals` is a list of entries
# each holding its own `vitals` list, so a flat name lookup found nothing and the
# card announced "No clinical detail" for a patient with seven vitals entries.
REAL_PATIENT_HISTORY = {
    "patient_id": "1995529000000147021",
    "demographics": {
        "record_id": "PAT0002", "full_name": "Hulk Ketchum",
        "dob": "2026-07-01", "gender": "male",
    },
    "current_medications": [], "current_supplements": [], "allergies": [],
    "diagnoses": [], "recent_encounters": [], "upcoming_appointments": [],
    "recent_vitals": [
        {"entry_date": "2026-07-29 16:13:00.0", "vitals": [
            {"vital_name": "Weight", "vital_value": "30.0", "vital_unit": "lbs"},
            {"vital_name": "Height", "vital_value": "12.0", "vital_unit": "ft"},
            {"vital_name": "BMI", "vital_value": "1.02"},
        ]},
        {"entry_date": "2026-07-27 00:00:00.0", "vitals": [
            {"vital_name": "Amphetamines", "vital_value": "Pos (+)"},
        ]},
        {"entry_date": "2026-07-26 00:00:00.0", "vitals": [
            {"vital_name": "Amphetamines", "vital_value": "Neg (-)"},
        ]},
    ],
}


def test_patient_summary_renders_vitals_from_a_real_response() -> None:
    blob = json.dumps(app_result(REAL_PATIENT_HISTORY, "patient_history").structured_content)

    assert "Recent vitals" in blob
    assert "Weight: 30.0 lbs" in blob
    assert "BMI: 1.02" in blob
    # Newest reading per vital wins; the older Amphetamines results are repeats.
    assert "Amphetamines: Pos (+)" in blob
    assert "Amphetamines: Neg (-)" not in blob


def test_patient_summary_does_not_claim_empty_when_a_section_rendered() -> None:
    """The card said "No clinical detail" while showing seven vitals entries,
    because the emptiness check listed keys by hand instead of asking whether
    anything actually rendered."""
    blob = json.dumps(app_result(REAL_PATIENT_HISTORY, "patient_history").structured_content)

    assert "No clinical detail" not in blob


def test_patient_summary_still_says_empty_when_nothing_rendered() -> None:
    blob = json.dumps(
        app_result({"demographics": {"full_name": "Stan R."}}, "patient_history").structured_content
    )

    assert "No clinical detail" in blob


def test_empty_sections_are_omitted_rather_than_shown_empty() -> None:
    """A heading with nothing under it reads as "none recorded" on a clinical
    summary, which may be false — omit it instead."""
    # Inspect the serialized wire form rather than the component object:
    # `model_dump_json` on a Prefab component only dumps its own fields, not
    # its children, so it would pass whatever the tree contains.
    with_allergies = json.dumps(
        app_result(
            {"demographics": {"full_name": "Stan R."}, "allergies": [{"allergen": "Latex"}]},
            "patient_history",
        ).structured_content
    )
    without = json.dumps(
        app_result({"demographics": {"full_name": "Stan R."}}, "patient_history").structured_content
    )

    assert "Latex" in with_allergies
    assert "Allergies" in with_allergies
    assert "Allergies" not in without


# ── Detail parity with NoEHR's list widgets ───────────────────────────


@pytest.mark.parametrize(
    "widget_type,expected",
    [
        ("medication_list", ["Sertraline", "Active", "100 mg", "Oral", "1 tablet daily", "30 tablets"]),
        ("allergy_list", ["Penicillin", "Severe", "Hives", "Drug", "11 Mar 2024"]),
        ("lab_list", ["Hemoglobin A1c", "Abnormal", "Above reference range", "Quest"]),
        ("task_list", ["Call patient re: labs", "In-progress", "High priority", "Dr Smith", "Discuss A1c"]),
    ],
)
def test_clinical_lists_render_the_fields_noehr_shows(widget_type: str, expected: list) -> None:
    """A four-column table dropped most of what these rows carry. The field sets
    come from NoEHR's typed models, so a regression here means the card is
    quietly showing a clinician less than the app does."""
    blob = json.dumps(app_result(PAYLOADS[widget_type], widget_type).structured_content)

    missing = [field for field in expected if field not in blob]
    assert not missing, f"{widget_type} dropped {missing}"


def test_status_badges_pick_a_variant_from_the_text() -> None:
    """Colour reads as clinical meaning, so an unrecognised status must stay
    neutral rather than being guessed into a severity."""
    assert app_views._badge_variant("Severe") == "destructive"
    assert app_views._badge_variant("Active") == "success"
    assert app_views._badge_variant("Moderate") == "warning"
    assert app_views._badge_variant("Something we have never seen") == "outline"


def test_vitals_list_reads_readings_nested_inside_entries() -> None:
    blob = json.dumps(
        app_result({"vital_entries": [{"entry_date": "2026-07-29", "vitals": [
            {"vital_name": "Weight", "vital_value": "30.0", "vital_unit": "lbs"}]}]},
            "vitals_list").structured_content
    )

    assert "Weight: 30.0 lbs" in blob


# ── Dates ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-07-22 15:01:00", "22 Jul 2026 · 3:01pm"),
        # A midnight time is the API saying "no time recorded" — rendering
        # "00:00:00" states something the record does not.
        ("2026-05-04 00:00:00", "4 May 2026"),
        ("2026-07-29 16:13:00.0", "29 Jul 2026 · 4:13pm"),
        ("2026-07-01", "1 Jul 2026"),
        ("2026-09-16 09:00:00", "16 Sep 2026 · 9:00am"),
        # Epoch milliseconds — task due dates and last_modified_time arrive this
        # way. Date only: the value is midnight in the practice's timezone, so a
        # UTC clock reading would invent a "7:00am" the record never stated.
        ("1789023600000", "10 Sep 2026"),
        ("1787266571009", "20 Aug 2026"),
        # Not timestamps: 8 digits is a bare date, 10 would be seconds.
        ("20260722", "20260722"),
        ("1789023600", "1789023600"),
        # Anything unparseable is passed through rather than mangled.
        ("sometime last spring", "sometime last spring"),
        ("", ""),
    ],
)
def test_dates_render_readably(raw: str, expected: str) -> None:
    assert app_views._fmt_date(raw) == expected


def test_patient_summary_formats_dates_and_omits_missing_parts() -> None:
    """Regression: `_fmt_date` shipped without its `re` import and 212 tests
    passed, because nothing drove a date string through a rendered card."""
    blob = json.dumps(app_result({
        "demographics": {"full_name": "Dummy Patient"},
        "recent_encounters": [
            {"date": "2026-07-22 15:01:00", "visit_name": "Follow-up Visit",
             "physician_name": "Dr Smith"},
            {"date": "2026-05-04 00:00:00"},
        ],
    }, "patient_history").structured_content, ensure_ascii=False)

    assert "22 Jul 2026 · 3:01pm · Follow-up Visit · Dr Smith" in blob
    # A record with no visit name renders as a date, not a date and a stray dash.
    assert "4 May 2026" in blob
    assert "00:00:00" not in blob
    assert "4 May 2026 ·" not in blob


def test_long_sections_are_capped_with_a_count() -> None:
    """A summary listing every encounter back to 2013 buries the recent ones."""
    blob = json.dumps(app_result({
        "demographics": {"full_name": "Dummy Patient"},
        "recent_encounters": [{"date": f"2026-0{i}-01", "visit_name": f"Visit {i}"}
                              for i in range(1, 9)],
    }, "patient_history").structured_content)

    assert "+2 more" in blob


# ── Field names taken from the shipped app, not inferred ──────────────

# The raw shape of GET /patients/{id}/medications, which reviewPatientHistory
# passes through untouched. None of these records carries "drug_name" or "name",
# which is what the summary card used to look for — so it rendered "• —" per
# medication while the JSON held all three.
RAW_MEDICATIONS = {
    "demographics": {"full_name": "Dummy Patient"},
    "current_medications": [
        {"trade_name": "Zoloft", "generic_drug_name": "sertraline",
         "strength_description": "100 mg", "is_active": "true"},
        {"generic_product_name": "metformin HCl", "strength_description": "500 mg",
         "is_active": "1"},
        {"generic_drug_name": "lisinopril"},
    ],
    "current_supplements": [
        {"supplement_name": "Vitamin D3", "strength": "1000 IU", "status": "1"},
    ],
}


def test_summary_names_medications_from_the_raw_record() -> None:
    """Priority is NoEHR's: tradeName ?? genericProductName ?? genericDrugName."""
    blob = json.dumps(app_result(RAW_MEDICATIONS, "patient_history").structured_content,
                      ensure_ascii=False)

    assert "Zoloft · 100 mg" in blob
    assert "metformin HCl · 500 mg" in blob
    assert "lisinopril" in blob


def test_no_section_ever_renders_a_placeholder_row() -> None:
    """A bullet reading "—" says a medication exists but not which one, which is
    worse than omitting it. Unnameable records are dropped and stay in the JSON."""
    result = app_result(
        {"demographics": {"full_name": "Dummy Patient"},
         "current_medications": [{"patient_medication_id": "m1"}, {"trade_name": "Zoloft"}]},
        "patient_history",
    )
    blob = json.dumps(result.structured_content, ensure_ascii=False)

    # A dash inside a labelled Metric ("MRN —") reads as "not recorded" and is
    # fine. A dash as a bullet does not — that is the case being pinned.
    assert "• —" not in blob
    assert "Zoloft" in blob
    # The unnameable record is still in the payload the model reads.
    assert "m1" in result.content[0].text


def test_supplement_status_is_decoded_from_its_numeric_flag() -> None:
    """Supplements report status as "1"/"0"; a badge reading "1" says nothing."""
    blob = json.dumps(app_result(RAW_MEDICATIONS, "supplement_list").structured_content,
                      ensure_ascii=False)

    assert "Active" in blob
    assert '"label": "1"' not in blob


@pytest.mark.parametrize(
    "raw,expected",
    [("1", "Active"), ("0", "Inactive"), ("true", "Active"), ("false", "Inactive"),
     ("Active", "Active"), ("Resolved", "Resolved"),
     # Word-shaped statuses from appointments/diagnoses/recalls pass through
     # unchanged — only a genuinely boolean-shaped value gets decoded.
     ("Confirmed", "Confirmed"), ("Completed", "Completed"), ("In-progress", "In-progress"),
     # A number we cannot name is not a status — better absent than shown.
     ("7", ""), ("", ""),
     # Real bool/int (as opposed to the string "1"/"0") must decode the same
     # way, not fall through to "" the way `value or ""` used to.
     (True, "Active"), (False, "Inactive"), (1, "Active"), (0, "Inactive")],
)
def test_numeric_status_flags_are_decoded_or_dropped(raw: object, expected: str) -> None:
    assert app_views._decode_status(raw) == expected


def test_allergy_shows_severity_and_a_readable_status() -> None:
    """Screenshot regression: the meta line read "Medication · 1" — the numeric
    status flag, included by an inverted condition that added it *because*
    severity was present."""
    blob = json.dumps(app_result(
        {"allergies": [{"allergen": "procaine penicillin", "severity": "Severe",
                        "type": "Medication", "status": "1", "reactions": ["Rash"]}]},
        "allergy_list").structured_content, ensure_ascii=False)

    assert "Severe" in blob
    assert "Medication · Active" in blob
    assert "Medication · 1" not in blob


def test_allergy_status_chip_is_dropped_when_it_repeats_the_badge() -> None:
    blob = json.dumps(app_result(
        {"allergies": [{"allergen": "Latex", "severity": "Active", "status": "1"}]},
        "allergy_list").structured_content, ensure_ascii=False)

    assert blob.count("Active") == 1


def test_task_priority_is_decoded_from_its_numeric_code() -> None:
    """Screenshot regression: cards read "0 priority", which is meaningless and
    reads as "no priority" when 0 means Low. Mapping is NoEHR's
    `TaskItem.priorityLabel`."""
    blob = json.dumps(app_result({"tasks": [
        {"task": "Reconcile supplement list", "status": "Completed",
         "due_date": "1789023600000", "priority": "0",
         "owner": {"full_name": "Jerry Liang"}},
        {"task": "Call patient", "status": "In-progress",
         "due_date": "1788850800000", "priority": "2"},
    ]}, "task_list").structured_content, ensure_ascii=False)

    assert "Low priority" in blob and "High priority" in blob
    assert "0 priority" not in blob and "2 priority" not in blob
    # And the due dates are dates, not raw epoch milliseconds.
    assert "Due 10 Sep 2026" in blob
    assert "1789023600000" not in blob


@pytest.mark.parametrize("code,label", [("0", "Low"), ("1", "Medium"), ("2", "High"),
                                        ("3", "Critical"), ("Urgent", "Urgent"), ("", "")])
def test_task_priority_mapping(code: str, label: str) -> None:
    assert app_views._task_priority(code) == label


# ── Nothing renders a record it cannot identify ───────────────────────

# A record carrying only its own id is the realistic minimum a list can return.
MINIMAL_RECORDS = {
    "patient_list": {"patients": [{"patient_id": "1"}]},
    "appointment_list": {"appointments": [{"appointment_id": "1"}]},
    "medication_list": {"medications": [{"patient_medication_id": "1"}]},
    "supplement_list": {"supplements": [{"patient_supplement_id": "1"}]},
    "allergy_list": {"allergies": [{"patient_allergy_id": "1"}]},
    "diagnosis_list": {"diagnoses": [{"patient_diagnosis_id": "1"}]},
    "vitals_list": {"vital_entries": [{"vital_entry_id": "1"}]},
    "lab_list": {"lab_results": [{"group_id": "1"}]},
    "recall_list": {"recalls": [{"recall_id": "1"}]},
    "note_list": {"quick_notes": [{"quick_notes_id": "1"}]},
    "task_list": {"tasks": [{"task_id": "1"}]},
    "encounter_list": {"encounters": [{"encounter_id": "1"}]},
    "facility_list": {"facilities": [{"facility_id": "1"}]},
    "provider_list": {"providers": [{"member_id": "1"}]},
}


@pytest.mark.parametrize("widget_type", sorted(MINIMAL_RECORDS))
def test_unidentifiable_records_render_nothing(widget_type: str) -> None:
    """The quick-notes card drew a block containing a single em-dash, because
    every field was looked up under the wrong name and the title fell through to
    the placeholder. A card that asserts a record exists while showing none of it
    is worse than an empty state — this pins every list against that."""
    result = app_result(MINIMAL_RECORDS[widget_type], widget_type)
    blob = json.dumps(result.structured_content, ensure_ascii=False)

    assert "• —" not in blob
    # Tables: a row of nothing but placeholders is dropped entirely. A dash in
    # *some* cells is fine, since a missing phone number is a fact.
    rows = result.structured_content.get("view", {})
    assert '"Patient": "—", "MRN": "—"' not in blob
    # The record is still in the JSON the model reads.
    assert "1" in result.content[0].text


def test_table_keeps_rows_that_are_only_partly_populated() -> None:
    result = app_result(
        {"patients": [{"patient_id": "1"}, {"full_name": "Stan R.", "record_id": "PAT1"}]},
        "patient_list",
    )
    blob = json.dumps(result.structured_content, ensure_ascii=False)

    assert "Stan R." in blob
    # One identifiable row, not two.
    assert blob.count("PAT1") == 1


def test_quick_notes_render_their_text_and_date() -> None:
    """The real managePatientNotes response: the field is `notes`, plural, and
    the only date is `last_modified_time` in epoch milliseconds."""
    blob = json.dumps(app_result({"quick_notes": [
        {"quick_notes_id": "1995529000000094015", "last_modified_time": 1759334015919,
         "last_modified_by": "1995529000000021021", "notes": "Hi"},
    ]}, "note_list").structured_content, ensure_ascii=False)

    assert "Hi" in blob
    assert "1 Oct 2025" in blob


def test_appointment_time_comes_from_the_date_string() -> None:
    """Screenshot regression: the Time column was a dash on every row.

    There is no `start_time` field. The API returns `appointment_date` as
    "2026-09-10 09:00:00" and the time is the part after the space — NoEHR's
    `AppointmentItem.displayTime` reads it the same way.
    """
    blob = json.dumps(app_result({"appointments": [
        {"appointment_date": "2026-09-10 09:00:00", "patient_name": "Eve Ortega",
         "reason_for_appointment": "Follow-up", "physician_name": "Jerry Liang",
         "status": "Confirmed", "appointment_mode": "In Person"},
    ]}, "appointment_list").structured_content, ensure_ascii=False)

    assert '"Time": "9:00am"' in blob
    assert '"Reason": "Follow-up"' in blob
    assert '"Provider": "Jerry Liang"' in blob


@pytest.mark.parametrize(
    "appt,expected",
    [
        ({"appointment_date": "2026-09-10 09:00:00"}, "9:00am"),
        ({"appointment_date": "2026-09-10 14:30:00"}, "2:30pm"),
        ({"appointment_date": "2026-09-10 00:15:00"}, "12:15am"),
        ({"appointment_date": "2026-09-10 12:05:00"}, "12:05pm"),
        # Fallback: the UTC epoch-millisecond start time.
        ({"appointment_start_time_utc": "1789023600000"}, "7:00am"),
        # A date with no time part yields nothing rather than a wrong time.
        ({"appointment_date": "2026-09-10"}, ""),
        ({}, ""),
    ],
)
def test_time_of_day_parsing(appt: dict, expected: str) -> None:
    assert app_views._time_of_day(appt) == expected


def test_epoch_only_appointments_sort_by_the_time_they_display() -> None:
    """A row known only by appointment_start_time_utc displayed its time but
    sorted after every row with an appointment_date, so 7:00am could follow
    5:00pm within a day."""
    seven_am = {"appointment_start_time_utc": "1789023600000"}  # 7:00am UTC
    five_pm = {"appointment_date": "2026-09-10 17:00:00"}

    ordered = sorted([five_pm, seven_am], key=app_views._appt_sort_key)

    assert [app_views._time_of_day(a) for a in ordered] == ["7:00am", "5:00pm"]


def test_directory_lists_carry_their_identifiers() -> None:
    """getPracticeInfo's guidance says "use facility IDs from this list" and
    "use provider IDs (member_id) from this list". A rendered list that omits
    them makes that instruction unfollowable for a caller reading the view —
    which is how a model came to pass the facility *name* as facility_ids after
    fetching this list twice.
    """
    facilities = json.dumps(app_result(
        {"facilities": [{"facility_id": "1995529000000021081",
                         "facility_name": "Ink Inc.", "city": "Oakland"}]},
        "facility_list").structured_content, ensure_ascii=False)
    providers = json.dumps(app_result(
        {"providers": [{"member_id": "1995529000000021021",
                        "provider_name": "Jerry Liang"}]},
        "provider_list").structured_content, ensure_ascii=False)

    assert '"Facility ID": "1995529000000021081"' in facilities
    assert '"Provider ID": "1995529000000021021"' in providers


# The id field each list's record carries on the wire, per CharmHealth's API
# reference — the value the owning tool's record_id (or task_id, ...) takes.
_WIRE_IDS = [
    ("medication_list", {"medications": [{"trade_name": "Zoloft", "patient_medication_id": "m1"}]}),
    ("supplement_list", {"supplements": [{"supplement_name": "Vitamin D3", "patient_supplement_id": "s1"}]}),
    ("allergy_list", {"allergies": [{"allergen": "Penicillin", "patient_allergy_id": "a1"}]}),
    ("diagnosis_list", {"diagnoses": [{"diagnosis_name": "Hypertension", "patient_diagnosis_id": "d1"}]}),
    ("note_list", {"quick_notes": [{"notes": "Call back Tuesday", "quick_notes_id": "n1"}]}),
    ("recall_list", {"recall": [{"recall_type": "Office Visit", "patient_recall_id": "r1"}]}),
    ("vitals_list", {"vital_entries": [{"entry_date": "2026-08-01", "vital_entry_id": "v1",
                                        "vitals": [{"vital_name": "Weight", "vital_value": "30"}]}]}),
    ("lab_list", {"lab_results": [{"test_names": ["Hemoglobin A1c"], "group_id": "g1"}]}),
]


@pytest.mark.parametrize("widget_type, payload", _WIRE_IDS, ids=[w for w, _ in _WIRE_IDS])
def test_clinical_lists_show_the_id_their_mutations_take(widget_type: str, payload: dict) -> None:
    """A model reading the view, not the JSON, needs the id to act on a row.
    These views once looked the id up as "record_id" — the tool parameter's
    name, which no response uses — so five lists rendered no id at all and
    "discontinue the lisinopril" had only a guess to go on."""
    record = next(iter(payload.values()))[0]
    wire_id = next(v for k, v in record.items() if k.endswith("_id"))

    blob = json.dumps(app_result(payload, widget_type).structured_content, ensure_ascii=False)

    assert f"ID {wire_id}" in blob


# ---------------------------------------------------------------------------
# CH-2443 review finding: list_truncated must reach the rendered view, not
# just the JSON guidance — an MCP Apps client may read structured_content
# instead of content (see app_result's docstring), so a flag that lives only
# in the JSON is invisible to a caller who only looks at the card.
# ---------------------------------------------------------------------------

def test_medication_list_shows_a_truncation_banner_when_flagged() -> None:
    blob = json.dumps(
        app_result(
            {"medications": [{"trade_name": "Zoloft", "patient_medication_id": "m1"}],
             "list_truncated": True},
            "medication_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More medications exist" in blob
    assert "not the patient's complete medication list" in blob


def test_medication_list_has_no_banner_when_not_truncated() -> None:
    blob = json.dumps(
        app_result(
            {"medications": [{"trade_name": "Zoloft", "patient_medication_id": "m1"}],
             "list_truncated": False},
            "medication_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More medications exist" not in blob


# CH-2444 review finding: allergy_list_view/supplement_list_view/
# recall_list_view/note_list_view never got the same banner medication_list_view
# has, so a client reading structured_content would see a complete-looking card
# for 4 of 5 list widgets even when list_truncated is true.

def test_allergy_list_shows_a_truncation_banner_when_flagged() -> None:
    blob = json.dumps(
        app_result(
            {"allergies": [{"allergen": "Penicillin", "patient_allergy_id": "a1"}],
             "list_truncated": True},
            "allergy_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More allergies exist" in blob
    assert "not the patient's complete allergy list" in blob


def test_allergy_list_has_no_banner_when_not_truncated() -> None:
    blob = json.dumps(
        app_result(
            {"allergies": [{"allergen": "Penicillin", "patient_allergy_id": "a1"}],
             "list_truncated": False},
            "allergy_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More allergies exist" not in blob


def test_supplement_list_shows_a_truncation_banner_when_flagged() -> None:
    blob = json.dumps(
        app_result(
            {"supplements": [{"supplement_name": "Vitamin D", "patient_supplement_id": "s1"}],
             "list_truncated": True},
            "supplement_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More supplements exist" in blob


def test_recall_list_shows_a_truncation_banner_when_flagged() -> None:
    blob = json.dumps(
        app_result(
            {"recall": [{"recall_type": "Annual Physical", "patient_recall_id": "r1"}],
             "list_truncated": True},
            "recall_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More recalls exist" in blob


def test_note_list_shows_a_truncation_banner_when_flagged() -> None:
    blob = json.dumps(
        app_result(
            {"quick_notes": [{"notes": "Patient called", "quick_notes_id": "n1"}],
             "list_truncated": True},
            "note_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More notes exist" in blob


# Claude's review on PR #51 (CH-2315): getPracticeInfo(info_type='providers') newly
# sets list_truncated on this PR, but provider_list_view never got the banner
# treatment the CH-2443/CH-2444 views did — same gap as allergy/supplement/recall/
# note above, just surfaced a PR later because this view wasn't touched until now.

def test_provider_list_shows_a_truncation_banner_when_flagged() -> None:
    blob = json.dumps(
        app_result(
            {"providers": [{"provider_name": "Dr. Smith", "member_id": "p1"}],
             "list_truncated": True},
            "provider_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More providers exist" in blob


def test_provider_list_has_no_banner_when_not_truncated() -> None:
    blob = json.dumps(
        app_result(
            {"providers": [{"provider_name": "Dr. Smith", "member_id": "p1"}],
             "list_truncated": False},
            "provider_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More providers exist" not in blob


# CH-2315: appointment_list_view didn't get the CH-2443/CH-2444 banner treatment
# either — same reasoning, a different widget. One check per return shape
# (single-day table, multi-day sections) since the banner is applied after
# the shape is decided.

def test_appointment_list_shows_a_truncation_banner_when_flagged_single_day() -> None:
    blob = json.dumps(
        app_result(
            {"appointments": [{"appointment_id": "a1", "appointment_date": "2026-09-10 09:00:00"}],
             "list_truncated": True},
            "appointment_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More appointments exist" in blob
    assert "not the complete schedule" in blob


def test_appointment_list_shows_a_truncation_banner_when_flagged_multi_day() -> None:
    blob = json.dumps(
        app_result(
            {"appointments": [
                {"appointment_id": "a1", "appointment_date": "2026-09-10 09:00:00"},
                {"appointment_id": "a2", "appointment_date": "2026-09-11 09:00:00"},
            ], "list_truncated": True},
            "appointment_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More appointments exist" in blob


def test_appointment_list_has_no_banner_when_not_truncated() -> None:
    blob = json.dumps(
        app_result(
            {"appointments": [{"appointment_id": "a1", "appointment_date": "2026-09-10 09:00:00"}],
             "list_truncated": False},
            "appointment_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More appointments exist" not in blob


def test_encounter_list_shows_a_truncation_banner_when_flagged() -> None:
    blob = json.dumps(
        app_result(
            {"encounters": [{"encounter_id": "e1", "patient_name": "Stan R."}],
             "list_truncated": True},
            "encounter_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More encounters exist" in blob


def test_encounter_list_has_no_banner_when_not_truncated() -> None:
    blob = json.dumps(
        app_result(
            {"encounters": [{"encounter_id": "e1", "patient_name": "Stan R."}],
             "list_truncated": False},
            "encounter_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More encounters exist" not in blob


def test_task_list_shows_a_truncation_banner_when_flagged() -> None:
    blob = json.dumps(
        app_result(
            {"tasks": [{"task_id": "t1", "task": "Call patient"}],
             "list_truncated": True},
            "task_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More tasks exist" in blob


def test_task_list_has_no_banner_when_not_truncated() -> None:
    blob = json.dumps(
        app_result(
            {"tasks": [{"task_id": "t1", "task": "Call patient"}],
             "list_truncated": False},
            "task_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More tasks exist" not in blob


def test_lab_list_shows_a_truncation_banner_when_flagged() -> None:
    blob = json.dumps(
        app_result(
            {"lab_results": [{"group_id": "g1", "test_name": "TSH"}],
             "list_truncated": True},
            "lab_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More lab results exist" in blob


def test_lab_list_has_no_banner_when_not_truncated() -> None:
    blob = json.dumps(
        app_result(
            {"lab_results": [{"group_id": "g1", "test_name": "TSH"}],
             "list_truncated": False},
            "lab_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More lab results exist" not in blob


# Vibhu's PR #47 review: the list widgets showed "No known allergies
# recorded." (etc.) even when a filter or paging emptied the page, sometimes
# right under the "More allergies exist" banner — contradictory messaging.

def test_allergy_list_shows_neutral_text_when_filtered_to_empty_on_a_nonempty_page() -> None:
    blob = json.dumps(
        app_result(
            {"allergies": [], "total_count": 2, "filtered_count": 0, "list_truncated": False},
            "allergy_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "No known allergies recorded" not in blob
    assert "No allergies on this page" in blob


def test_allergy_list_shows_real_none_message_when_genuinely_empty() -> None:
    blob = json.dumps(
        app_result(
            {"allergies": [], "total_count": 0, "list_truncated": False},
            "allergy_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "No known allergies recorded" in blob


def test_note_list_shows_neutral_text_when_filtered_to_empty_on_a_nonempty_page() -> None:
    blob = json.dumps(
        app_result(
            {"quick_notes": [], "total_count": 5, "filtered_count": 0, "list_truncated": False},
            "note_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "No notes on this page" in blob


# Vibhu's PR #47 review: page_context.page arrives as a STRING on the
# medications endpoint (PatientsAPIUtil.java:5188 does `pageNo+""`), unlike
# the other four list endpoints — comparing it to `1` raised TypeError for
# every patient with zero medications on page 1, which app_result turned into
# a tool error instead of a rendered empty-state card.

def test_medication_list_handles_string_page_without_raising() -> None:
    blob = json.dumps(
        app_result(
            {"medications": [], "total_count": 0, "list_truncated": False,
             "page_context": {"page": "1", "per_page": "50", "has_more_page": "false"}},
            "medication_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "No medications on the chart" in blob


def test_medication_list_shows_neutral_text_on_a_later_string_page() -> None:
    blob = json.dumps(
        app_result(
            {"medications": [], "total_count": 0, "list_truncated": False,
             "page_context": {"page": "2", "per_page": "50", "has_more_page": "false"}},
            "medication_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "No medications on the chart" not in blob
    assert "No medications on this page" in blob


# Claude's review on PR #51 (CH-2315): task_list_view, encounter_list_view and
# lab_list_view got the CH-2443/CH-2444 banner treatment but kept a hardcoded
# "No X." empty message — self-contradicting when a filter empties a page that
# the EHR reports has_more_page=true: "More tasks exist" directly above
# "No tasks." An MCP Apps client rendering only the view could read that as
# "no tasks" despite the banner immediately above it. Fixed with the same
# _page_aware_empty_message() the CH-2444 views above already use.

def test_task_list_shows_page_aware_text_not_contradicting_its_own_banner() -> None:
    blob = json.dumps(
        app_result(
            {"tasks": [], "total_count": 5, "list_truncated": True},
            "task_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More tasks exist" in blob
    assert "No tasks on this page" in blob
    # The old hardcoded message read as "none exist at all" — contradicting
    # the banner directly above it.
    assert blob.count('"No tasks.') == 0


def test_task_list_shows_real_none_message_when_genuinely_empty() -> None:
    blob = json.dumps(
        app_result(
            {"tasks": [], "total_count": 0, "list_truncated": False},
            "task_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "No tasks." in blob


def test_encounter_list_shows_page_aware_text_not_contradicting_its_own_banner() -> None:
    blob = json.dumps(
        app_result(
            {"encounters": [], "total_count": 5, "list_truncated": True},
            "encounter_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More encounters exist" in blob
    assert "No encounters on this page" in blob


def test_encounter_list_shows_real_none_message_when_genuinely_empty() -> None:
    blob = json.dumps(
        app_result(
            {"encounters": [], "total_count": 0, "list_truncated": False},
            "encounter_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "No encounters on file." in blob


def test_lab_list_shows_page_aware_text_not_contradicting_its_own_banner() -> None:
    blob = json.dumps(
        app_result(
            {"lab_results": [], "total_count": 5, "list_truncated": True},
            "lab_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "More lab results exist" in blob
    assert "No lab results on this page" in blob


def test_lab_list_shows_real_none_message_when_genuinely_empty() -> None:
    blob = json.dumps(
        app_result(
            {"lab_results": [], "total_count": 0, "list_truncated": False},
            "lab_list",
        ).structured_content,
        ensure_ascii=False,
    )

    assert "No lab results available." in blob
