"""Updates keep the fields they don't send (CH-2274).

The EHR treats some updates as "replace the whole record": a field the request
leaves out is stored as empty. These tests fake the EHR and check that each
affected tool reads the record first and sends back the fields the caller left
out, and that a record it can't read is never written.
"""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError

from common.update_merge import merge_update
from tools import clinical_data


class _FakeEHR:
    """Canned replies keyed by endpoint, recording every call in order."""

    def __init__(self, get=None, put=None):
        self._get = get or {}
        self._put = put or {}
        self.calls: list[tuple[str, str, object]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, endpoint, params=None):
        self.calls.append(("GET", endpoint, params))
        reply = self._get.get(endpoint, {})
        return reply(params) if callable(reply) else reply

    async def put(self, endpoint, data=None, params=None):
        self.calls.append(("PUT", endpoint, data))
        return self._put.get(endpoint, {})

    def puts(self):
        return [c for c in self.calls if c[0] == "PUT"]


def _patch(monkeypatch, module, fake) -> None:
    monkeypatch.setattr(module, "CharmHealthAPIClient", lambda **kwargs: fake)


# --- the shared overlay -------------------------------------------------------

def test_merge_caller_wins_and_unsent_fields_are_carried():
    body, carried = merge_update(
        {"status": "Active", "comments": "on lisinopril"},
        {"status": "Resolved", "comments": None},
    )
    assert body == {"status": "Resolved", "comments": "on lisinopril"}
    assert carried == ["comments"]


def test_merge_never_sends_unknown_values():
    body, carried = merge_update({"status": None, "comments": "x"}, {"from_date": None})
    assert body == {"comments": "x"}
    assert carried == ["comments"]


# --- diagnoses ----------------------------------------------------------------

DX_PATH = "/patients/p1/diagnoses/d1"


def _dx_reply(**fields):
    return {"patient_diagnoses": [{"patient_diagnosis_id": "d1", "diagnosis_name": "Hypertension", **fields}]}


async def test_diagnosis_status_only_update_keeps_comments(monkeypatch):
    """Ticket test case 1, and the guardrail card's Mark Resolved button: it
    sends only patient_id, record_id, diagnosis_name and diagnosis_status."""
    fake = _FakeEHR(
        get={DX_PATH: _dx_reply(status="Active", comments="Follow up in 3 months")},
        put={DX_PATH: _dx_reply(status="Resolved", comments="Follow up in 3 months")},
    )
    _patch(monkeypatch, clinical_data, fake)

    result = await clinical_data.managePatientDiagnoses(
        action="update", patient_id="p1", record_id="d1",
        diagnosis_name="Hypertension", diagnosis_status="Resolved",
    )

    assert [c[0] for c in fake.calls] == ["GET", "PUT"]
    assert fake.puts()[0][2] == {"status": "Resolved", "comments": "Follow up in 3 months"}
    assert "error" not in result


async def test_diagnosis_comments_only_update_keeps_status(monkeypatch):
    fake = _FakeEHR(
        get={DX_PATH: _dx_reply(status="Inactive", comments="old")},
        put={DX_PATH: _dx_reply()},
    )
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDiagnoses(
        action="update", patient_id="p1", record_id="d1", comments="new note",
    )

    assert fake.puts()[0][2] == {"status": "Inactive", "comments": "new note"}


async def test_diagnosis_dates_are_not_carried_over(monkeypatch):
    """The EHR keeps from_date and to_date when they aren't sent, so the
    read's copy (in whatever format the read uses) isn't sent back."""
    fake = _FakeEHR(
        get={DX_PATH: _dx_reply(status="Active", comments="c", from_date="1700000000000")},
        put={DX_PATH: _dx_reply()},
    )
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDiagnoses(
        action="update", patient_id="p1", record_id="d1", diagnosis_status="Resolved",
    )

    assert "from_date" not in fake.puts()[0][2]


async def test_diagnosis_status_key_variant_is_read(monkeypatch):
    fake = _FakeEHR(
        get={DX_PATH: _dx_reply(diagnosis_status="Active", comments=None)},
        put={DX_PATH: _dx_reply()},
    )
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDiagnoses(
        action="update", patient_id="p1", record_id="d1", comments="note",
    )

    assert fake.puts()[0][2] == {"status": "Active", "comments": "note"}


@pytest.mark.parametrize("reply", [
    {"error": "HTTP 404: not found"},
    {"patient_diagnoses": []},
    {"patient_diagnoses": [{"patient_diagnosis_id": "other", "status": "Active"}]},
])
async def test_diagnosis_not_found_sends_no_write(monkeypatch, reply):
    """Ticket test case 5."""
    fake = _FakeEHR(get={DX_PATH: reply})
    _patch(monkeypatch, clinical_data, fake)

    with pytest.raises(ToolError, match="nothing was changed"):
        await clinical_data.managePatientDiagnoses(
            action="update", patient_id="p1", record_id="d1", diagnosis_status="Resolved",
        )

    assert fake.puts() == []


@pytest.mark.parametrize("stored", [{}, {"status": ""}, {"status": None, "diagnosis_status": ""}])
async def test_diagnosis_without_a_readable_status_sends_no_write(monkeypatch, stored):
    """The EHR writes status on every update, so sending none would blank it
    (PR #44 review). A comments-only update on such a record is refused."""
    fake = _FakeEHR(get={DX_PATH: _dx_reply(comments="old", **stored)})
    _patch(monkeypatch, clinical_data, fake)

    with pytest.raises(ToolError, match="no current value for status"):
        await clinical_data.managePatientDiagnoses(
            action="update", patient_id="p1", record_id="d1", comments="new note",
        )

    assert fake.puts() == []


async def test_diagnosis_without_a_readable_status_takes_the_callers(monkeypatch):
    fake = _FakeEHR(get={DX_PATH: _dx_reply(comments="old")}, put={DX_PATH: _dx_reply()})
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDiagnoses(
        action="update", patient_id="p1", record_id="d1", diagnosis_status="Resolved",
    )

    assert fake.puts()[0][2] == {"status": "Resolved", "comments": "old"}


# --- tasks --------------------------------------------------------------------

from tools import task_management  # noqa: E402


def _task(**overrides):
    t = {
        "task_id": "t1",
        "task": "Call patient about labs",
        "priority": "1",
        "status": "Pending",
        "comments": "Prefers mornings",
        "due_date": "2026-12-01",
        "owner": {"member_id": "m7", "full_name": "Dr. Smith"},
        "tasklist": {"tasklist_id": "L3", "tasklist": "Follow-ups"},
        "patient": {"patient_id": "p9", "full_name": "Antoine Lockman"},
        "reminders": [
            {"reminder_option_id": 1, "reminder_option": "On Due Date"},
            {"reminder_option_id": 2, "reminder_option": "3 Days Before"},
        ],
    }
    t.update(overrides)
    return t


def _task_lists(by_view, has_more=None):
    """A /tasks reply per (view, page). by_view maps view -> list of pages."""
    has_more = has_more or {}

    def reply(params):
        pages = by_view.get(params["view"], [[]])
        idx = params["page"] - 1
        tasks = pages[idx] if idx < len(pages) else []
        more = idx + 1 < len(pages)
        return {"tasks": tasks, "page_context": {"page": str(params["page"]), "has_more_page": str(more).lower()}}

    return reply


def _task_fake(by_view):
    return _FakeEHR(
        get={"/tasks": _task_lists(by_view)},
        put={"/tasks/t1": {"output_string": {"message": "Success: Task has been updated successfully."}}},
    )


async def test_task_text_edit_keeps_patient_link_comments_and_reminders(monkeypatch):
    """Ticket test case 4."""
    fake = _task_fake({"All": [[_task()]]})
    _patch(monkeypatch, task_management, fake)

    result = await task_management.manageTasks(action="update", task_id="t1", task="Call patient about A1c")

    assert fake.puts()[0][2] == {
        "task": "Call patient about A1c",
        "owner_id": "m7",
        "priority": "1",
        "status": "Pending",
        "comments": "Prefers mornings",
        "tasklist_id": "L3",
        "patient_id": "p9",
        "due_date": "2026-12-01",
        "reminder_options": "On Due Date,3 Days Before",
    }
    assert result["guidance"] == "Task t1 updated successfully."


async def test_task_found_on_a_later_page(monkeypatch):
    other = _task(task_id="t0")
    fake = _task_fake({"All": [[other], [other, _task()]]})
    _patch(monkeypatch, task_management, fake)

    await task_management.manageTasks(action="update", task_id="t1", status="Completed")

    assert fake.puts()[0][2]["status"] == "Completed"
    assert [c[2]["page"] for c in fake.calls if c[0] == "GET"] == [1, 2]


async def test_task_found_only_in_assigned_to_me(monkeypatch):
    """Without TASKS_ALL:READ, 'All' hides a task someone else assigned to
    you, though you may still update it."""
    fake = _task_fake({"All": [[]], "AssignedToMe": [[_task()]]})
    _patch(monkeypatch, task_management, fake)

    await task_management.manageTasks(action="update", task_id="t1", priority="2")

    assert fake.puts()[0][2]["patient_id"] == "p9"
    assert [c[2]["view"] for c in fake.calls if c[0] == "GET"] == ["All", "AssignedToMe"]


async def test_task_not_found_sends_no_write(monkeypatch):
    """Ticket test case 5."""
    fake = _task_fake({})
    _patch(monkeypatch, task_management, fake)

    with pytest.raises(ToolError, match="nothing was changed"):
        await task_management.manageTasks(action="update", task_id="t1", task="x")

    assert fake.puts() == []
    assert [c[2]["view"] for c in fake.calls if c[0] == "GET"] == ["All", "AssignedToMe", "AssignedByMe"]


async def test_task_new_list_name_is_not_overridden_by_carried_list_id(monkeypatch):
    fake = _task_fake({"All": [[_task()]]})
    _patch(monkeypatch, task_management, fake)

    await task_management.manageTasks(action="update", task_id="t1", tasklist="Urgent")

    sent = fake.puts()[0][2]
    assert sent["tasklist"] == "Urgent"
    assert "tasklist_id" not in sent


async def test_task_explicit_empty_comments_still_clears(monkeypatch):
    fake = _task_fake({"All": [[_task()]]})
    _patch(monkeypatch, task_management, fake)

    await task_management.manageTasks(action="update", task_id="t1", comments="")

    assert fake.puts()[0][2]["comments"] == ""


@pytest.mark.parametrize("raw, expected", [
    # Midnight on 10 Sep 2026 in the EHR server's timezone, as GET /tasks returns it.
    ("1789023600000", "2026-09-10"),  # Pacific daylight time: 07:00 UTC
    (1789027200000, "2026-09-10"),    # Pacific standard time: 08:00 UTC
    ("1788998400000", "2026-09-10"),  # UTC: 00:00 UTC
    ("1788978600000", "2026-09-10"),  # India: 18:30 UTC the day before
    ("2026-09-10", "2026-09-10"),
])
async def test_task_epoch_due_date_is_carried_with_reminders(monkeypatch, raw, expected):
    fake = _task_fake({"All": [[_task(due_date=raw)]]})
    _patch(monkeypatch, task_management, fake)

    await task_management.manageTasks(action="update", task_id="t1", status="Completed")

    sent = fake.puts()[0][2]
    assert sent["due_date"] == expected
    assert sent["reminder_options"] == "On Due Date,3 Days Before"


async def test_task_unreadable_due_date_drops_reminders_and_says_so(monkeypatch):
    fake = _task_fake({"All": [[_task(due_date="next week")]]})
    _patch(monkeypatch, task_management, fake)

    result = await task_management.manageTasks(action="update", task_id="t1", task="x")

    sent = fake.puts()[0][2]
    assert "due_date" not in sent and "reminder_options" not in sent
    assert "reminders were removed" in result["guidance"]


async def test_task_new_reminders_without_any_due_date_send_no_write(monkeypatch):
    fake = _task_fake({"All": [[_task(due_date=None, reminders=[])]]})
    _patch(monkeypatch, task_management, fake)

    with pytest.raises(ToolError, match="nothing was changed"):
        await task_management.manageTasks(action="update", task_id="t1", reminder_options="On Due Date")

    assert fake.puts() == []


# --- procedures ---------------------------------------------------------------

from tools import billing  # noqa: E402

PROC_PATH = "/patients/p1/encounters/e1/procedures"


class _FakeBillingEHR(_FakeEHR):
    async def post(self, endpoint, data=None, params=None):
        self.calls.append(("POST", endpoint, data))
        return {"procedures": [{"consultation_cpt_map_id": "cpt1"}]}

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


def _procedures(**overrides):
    p = {
        "consultation_cpt_map_id": "cpt1", "code_id": "c9", "code_number": "99213",
        "item_charge": "150.00", "item_quantity": "1.0", "place_of_service": "11",
        "modifier_1": "25", "modifier_2": "", "modifier_3": None, "modifier_4": None,
        "claim_comments": "Extended visit", "related_diagnosis_ids": ["dx1", "dx2"],
        "is_cpt_level_dx_ordering_available": True,
    }
    p.update(overrides)
    return {"procedures": [{"consultation_cpt_map_id": "other", "code_id": "c1"}, p]}


async def test_procedure_charge_only_update_keeps_modifiers_and_diagnosis_links(monkeypatch):
    """Ticket test case 3."""
    fake = _FakeBillingEHR(get={PROC_PATH: _procedures()})
    _patch(monkeypatch, billing, fake)

    await billing.manageEncounterProcedures(
        action="update", patient_id="p1", encounter_id="e1",
        consultation_cpt_map_id="cpt1", item_charge=175.0,
    )

    assert fake.posts()[0][2] == {"procedures": [{
        "consultation_cpt_map_id": "cpt1",
        "code_id": "c9",
        "item_charge": 175.0,
        "item_quantity": "1.0",
        "place_of_service": "11",
        "modifier_1": "25",
        "claim_comments": "Extended visit",
        "related_diagnosis_ids": ["dx1", "dx2"],
        "is_cpt_level_dx_ordering_available": True,
    }]}


async def test_procedure_caller_diagnosis_links_replace_the_stored_ones(monkeypatch):
    fake = _FakeBillingEHR(get={PROC_PATH: _procedures()})
    _patch(monkeypatch, billing, fake)

    await billing.manageEncounterProcedures(
        action="update", patient_id="p1", encounter_id="e1",
        consultation_cpt_map_id="cpt1", related_diagnosis_ids="dx3",
    )

    assert fake.posts()[0][2]["procedures"][0]["related_diagnosis_ids"] == ["dx3"]


@pytest.mark.parametrize("reply", [{"error": "HTTP 500"}, {"procedures": []}, _procedures(consultation_cpt_map_id="x")])
async def test_procedure_not_found_sends_no_write(monkeypatch, reply):
    fake = _FakeBillingEHR(get={PROC_PATH: reply})
    _patch(monkeypatch, billing, fake)

    with pytest.raises(ToolError, match="nothing was changed"):
        await billing.manageEncounterProcedures(
            action="update", patient_id="p1", encounter_id="e1",
            consultation_cpt_map_id="cpt1", item_charge=1.0,
        )

    assert fake.posts() == []


@pytest.mark.parametrize("stored", ["dx1,dx2", " dx1 , dx2 ", '["dx1", "dx2"]', "['dx1', 'dx2']"])
async def test_procedure_diagnosis_links_read_as_text_are_kept(monkeypatch, stored):
    """The EHR deletes every diagnosis link an update doesn't send, so a
    comma-separated value in the read must still be carried (PR #44 review)."""
    fake = _FakeBillingEHR(get={PROC_PATH: _procedures(related_diagnosis_ids=stored)})
    _patch(monkeypatch, billing, fake)

    await billing.manageEncounterProcedures(
        action="update", patient_id="p1", encounter_id="e1",
        consultation_cpt_map_id="cpt1", item_charge=175.0,
    )

    assert fake.posts()[0][2]["procedures"][0]["related_diagnosis_ids"] == ["dx1", "dx2"]


async def test_procedure_single_diagnosis_link_read_as_text_is_kept(monkeypatch):
    fake = _FakeBillingEHR(get={PROC_PATH: _procedures(related_diagnosis_ids="123")})
    _patch(monkeypatch, billing, fake)

    await billing.manageEncounterProcedures(
        action="update", patient_id="p1", encounter_id="e1",
        consultation_cpt_map_id="cpt1", item_charge=175.0,
    )

    assert fake.posts()[0][2]["procedures"][0]["related_diagnosis_ids"] == ["123"]


@pytest.mark.parametrize("stored, expected", [
    (True, True), ("true", True), ("True", True), (1, True), ("1", True),
    (False, None), ("false", None), (0, None), (None, None),
])
async def test_procedure_dx_ordering_flag_read_forms(monkeypatch, stored, expected):
    fake = _FakeBillingEHR(get={PROC_PATH: _procedures(is_cpt_level_dx_ordering_available=stored)})
    _patch(monkeypatch, billing, fake)

    await billing.manageEncounterProcedures(
        action="update", patient_id="p1", encounter_id="e1",
        consultation_cpt_map_id="cpt1", item_charge=175.0,
    )

    assert fake.posts()[0][2]["procedures"][0].get("is_cpt_level_dx_ordering_available") is expected


# --- supplements and the drug tool's status default ---------------------------

SX_ONE = "/patients/p1/supplements/s1"
SX_LIST = "/patients/p1/supplements"


def _supplement(**overrides):
    s = {
        "patient_supplement_id": "s1", "supplement_name": "Vitamin D3", "strength": "1000 IU",
        "dosage_form": "Capsule", "dosage": "1", "dosage_unit": "capsule", "frequency": "Once daily",
        "route": "Oral", "status": "true", "comments": "Take with food", "refills": "2",
        "dispense_quantity": "30", "start_date": "2026-01-05", "encounter_id": "e5",
    }
    s.update(overrides)
    return s


_SX_EXPECTED_CARRIED = {
    "supplement_name": "Vitamin D3", "strength": "1000 IU", "dose_form": "Capsule",
    "dosage_unit": "capsule", "frequency": "Once daily", "route": "Oral",
    "comments": "Take with food", "refills": 2, "quantity": 30,
}


async def test_supplement_dose_only_update_keeps_other_fields(monkeypatch):
    """Ticket test case 2, first half."""
    fake = _FakeEHR(get={SX_ONE: {"patient_supplements": [_supplement()]}})
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDrugs(
        action="update", patient_id="p1", substance_type="supplement", record_id="s1", dosage="2",
    )

    sent = fake.puts()[0][2]
    assert sent == {**_SX_EXPECTED_CARRIED, "dosage": "2", "status": "Active"}
    # Left to the EHR, which keeps them; encounter_id would reset the start date.
    assert "start_date" not in sent and "encounter_id" not in sent


async def test_supplement_discontinue_changes_only_status(monkeypatch):
    """Ticket test case 2, second half."""
    fake = _FakeEHR(get={SX_ONE: {"patient_supplements": [_supplement()]}})
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDrugs(
        action="discontinue", patient_id="p1", substance_type="supplement", record_id="s1",
    )

    assert fake.puts()[0][2] == {**_SX_EXPECTED_CARRIED, "dosage": "1", "status": "Inactive"}


async def test_supplement_update_without_status_keeps_it_inactive(monkeypatch):
    """Before CH-2274 the status parameter defaulted to "active", so any
    supplement update reactivated a discontinued supplement."""
    fake = _FakeEHR(get={SX_ONE: {"patient_supplements": [_supplement(status="false")]}})
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDrugs(
        action="update", patient_id="p1", substance_type="supplement", record_id="s1", comments="new",
    )

    assert fake.puts()[0][2]["status"] == "Inactive"


@pytest.mark.parametrize("stored", ["", None, "Discontinued"])
async def test_supplement_update_without_a_readable_status_sends_no_write(monkeypatch, stored):
    """The EHR sets a supplement sent with no status to Active, so an
    unreadable status would reactivate it (PR #44 review)."""
    fake = _FakeEHR(get={SX_ONE: {"patient_supplements": [_supplement(status=stored)]}})
    _patch(monkeypatch, clinical_data, fake)

    with pytest.raises(ToolError, match="no current value for status"):
        await clinical_data.managePatientDrugs(
            action="update", patient_id="p1", substance_type="supplement", record_id="s1", comments="new",
        )

    assert fake.puts() == []


async def test_supplement_read_falls_back_to_the_list(monkeypatch):
    fake = _FakeEHR(get={SX_ONE: {"error": "HTTP 404"}, SX_LIST: {"supplements": [_supplement()]}})
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDrugs(
        action="update", patient_id="p1", substance_type="supplement", record_id="s1", dosage="3",
    )

    assert fake.puts()[0][2]["comments"] == "Take with food"


@pytest.mark.parametrize("action", ["update", "discontinue"])
async def test_supplement_not_found_sends_no_write(monkeypatch, action):
    fake = _FakeEHR(get={SX_ONE: {"patient_supplements": []}, SX_LIST: {"supplements": []}})
    _patch(monkeypatch, clinical_data, fake)

    with pytest.raises(ToolError, match="nothing was changed"):
        await clinical_data.managePatientDrugs(
            action=action, patient_id="p1", substance_type="supplement", record_id="s1", dosage="2",
        )

    assert fake.puts() == []


async def test_medication_update_without_status_keeps_it_inactive(monkeypatch):
    """The same default made every medication update send is_active=True."""
    fake = _FakeEHR(get={"/patients/p1/medications": {"medications": [
        {"patient_medication_id": "m1", "is_active": False, "directions": "Take 1 daily", "dispense": "30"},
    ]}})
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDrugs(
        action="update", patient_id="p1", substance_type="medication", record_id="m1",
        directions="Take 2 daily",
    )

    assert fake.puts()[0][2]["is_active"] is False


class _FakePostEHR(_FakeEHR):
    async def post(self, endpoint, data=None, params=None):
        self.calls.append(("POST", endpoint, data))
        return {"medications": [{"id": "m1"}]}


@pytest.mark.parametrize("status,expected", [(None, True), ("active", True), ("inactive", False)])
async def test_medication_add_without_status_is_still_active(monkeypatch, status, expected):
    fake = _FakePostEHR()
    _patch(monkeypatch, clinical_data, fake)

    await clinical_data.managePatientDrugs(
        action="add", patient_id="p1", substance_type="medication", check_allergies=False,
        drug_name="Lisinopril 10mg", directions="Take 1 tablet by mouth once daily", status=status,
    )

    posted = [c for c in fake.calls if c[0] == "POST"][0][2]
    assert posted[0]["is_active"] is expected
