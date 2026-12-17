"""Tests for manageEncounter(action="review")'s attached_templates — CH-416.

A SOAP encounter's templates reach it either from the practice's visit-type
configuration (attached by CharmHealth at creation) or from an explicit
manageEncounter(action="update", template_ids=...). A client populating
entries needs to read back what is attached either way; before this, the
only call that fetched /soap/encounters/{id} was the sign action's existence
check, which discarded the templates.

Fakes CharmHealthAPIClient — same pattern as test_procedure_codes_ch790.py.
"""

from __future__ import annotations

import json

import pytest
from fastmcp.exceptions import ToolError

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


def _base_responses(soap=None, chart_type="SOAP"):
    responses = {
        "/encounters": {"encounters": [{
            "encounter_id": "e1", "date": "2026-09-21",
            "physician_name": "Dr. Jones", "facility_id": "f1",
            "visit_name": "New Patient Visit", "is_approved": "false",
            "chart_type": chart_type,
        }]},
        "/patients/p1": {"patient": {"first_name": "Amy", "last_name": "Test"}},
    }
    if soap is not None:
        responses["/soap/encounters/e1"] = soap
    return responses


async def _review(monkeypatch, fake):
    _patch_client(monkeypatch, fake)
    return await encounter_management.manageEncounter(
        action="review", patient_id="p1", encounter_id="e1",
    )


@pytest.mark.asyncio
async def test_review_surfaces_attached_templates(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"templates": [
            {"template_id": "t1", "template_name": "New Patient SOAP",
             "position": "1", "is_template_deleted": "false"},
        ]},
    }))

    result = await _review(monkeypatch, fake)

    assert result["encounter_details"]["attached_templates"] == [
        {"template_id": "t1", "template_name": "New Patient SOAP", "position": "1"},
    ]
    assert "New Patient SOAP (template_id t1)" in result["guidance"]


@pytest.mark.asyncio
async def test_review_drops_deleted_templates(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"templates": [
            {"template_id": "t1", "template_name": "Live", "is_template_deleted": "false"},
            {"template_id": "t2", "template_name": "Removed", "is_template_deleted": "true"},
        ]},
    }))

    result = await _review(monkeypatch, fake)

    ids = [t["template_id"] for t in result["encounter_details"]["attached_templates"]]
    assert ids == ["t1"]


@pytest.mark.asyncio
async def test_soap_encounter_with_no_templates_reports_none_attached(monkeypatch) -> None:
    """Empty list is a real answer — the chart can carry templates and has none."""
    fake = _FakeAPIClient(get_responses=_base_responses(soap={
        "soap_encounter": {"templates": []},
    }))

    result = await _review(monkeypatch, fake)

    assert result["encounter_details"]["attached_templates"] == []
    assert "none attached" in result["guidance"]


@pytest.mark.asyncio
async def test_non_soap_chart_reports_none_without_suggesting_a_soap_template(monkeypatch) -> None:
    """CharmHealth answers the SOAP read for every chart type — a Brief or
    Comprehensive chart gets success with an empty list (checked live
    2026-09-23). So "none attached" is true, but offering to attach a SOAP
    template to a non-SOAP chart would not be."""
    fake = _FakeAPIClient(get_responses=_base_responses(
        soap={"soap_encounter": {"templates": []}}, chart_type="Brief",
    ))

    result = await _review(monkeypatch, fake)

    assert result["encounter_details"]["attached_templates"] == []
    assert "none attached (Brief chart)" in result["guidance"]
    assert "Attach one with" not in result["guidance"]


@pytest.mark.asyncio
async def test_failed_template_read_is_flagged_not_silent(monkeypatch) -> None:
    """The client returns {"error": ...} rather than raising, so a transient
    failure used to look like "no templates" to whoever reviews before
    signing. It must be distinguishable."""
    fake = _FakeAPIClient(get_responses=_base_responses(
        soap={"error": "HTTP 503: Service Unavailable"},
    ))

    result = await _review(monkeypatch, fake)

    details = result["encounter_details"]
    assert "attached_templates" not in details
    assert details["attached_templates_unavailable"] is True
    assert "could not be read just now" in result["guidance"]
    # The rest of the review still came back.
    assert details["encounter_info"]["encounter_id"] == "e1"


@pytest.mark.asyncio
async def test_soap_fetch_failure_does_not_break_review(monkeypatch) -> None:
    fake = _FakeAPIClient(
        get_responses=_base_responses(),
        errors={"/soap/encounters/e1": RuntimeError("boom")},
    )

    result = await _review(monkeypatch, fake)

    assert result["action"] == "review"
    assert "error" not in result


# ── manageEncounter(action="update") template attach ───────────────────
#
# CharmHealth attaches a visit type's configured templates itself when an
# encounter is created with a visit type (confirmed 2026-09-23 on both
# create paths). So update now often runs against an encounter that already
# has templates. Three things it used to get wrong:
#   - numbered each call's templates from 0, colliding with the
#     auto-attached template at position 0
#   - reported a template as attached without checking the response;
#     client.post returns {"error": ...} rather than raising
#   - re-sent templates already there; CharmHealth dedupes silently but
#     answers "added successfully", which was passed on as fact
# And a template-only call POSTed an empty body to save "entries", whose
# failure reported the whole call as failed.


class _UpdateFakeClient:
    def __init__(self, templates=None, soap_error=None, attach_responses=None,
                 save_response=None, chart_type=None, is_signed="false",
                 is_html_content=None, patient_id="p1", encounter_read_error=None,
                 response_encounter_id="e1", confirmed_without_chart_type=False):
        self._templates = templates
        self._soap_error = soap_error
        self._attach = attach_responses or {}
        self._save = save_response if save_response is not None else {"code": "0"}
        # None (the default) means GET /encounters/{id} comes back without an
        # "encounter" key at all, which is how chart_type comes back unknown
        # and the update action defaults to SOAP — the pre-existing legacy
        # fallback every other test here relies on. Set
        # confirmed_without_chart_type=True instead to simulate a real
        # QuickRx/paper-chart encounter: the read succeeds and matches ids,
        # but chart_type itself comes back empty (CharmHealth nulls it right
        # after creating a QuickRx chart) — a different case from an
        # unconfirmed read, handled separately in the tool.
        self._chart_type = chart_type
        self._confirmed_without_chart_type = confirmed_without_chart_type
        self._is_signed = is_signed
        self._is_html_content = is_html_content
        self._patient_id = patient_id
        self._encounter_read_error = encounter_read_error
        self._response_encounter_id = response_encounter_id
        self.posts: list[tuple[str, dict]] = []
        self.encounter_get_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, endpoint, params=None):
        if endpoint == "/soap/encounters/e1":
            if self._soap_error:
                raise self._soap_error
            if self._templates is None:
                return {"error": "HTTP 503: Service Unavailable"}
            return {"soap_encounter": {"templates": self._templates}}
        if endpoint == "/encounters/e1":
            self.encounter_get_calls += 1
            if self._encounter_read_error:
                raise self._encounter_read_error
            if self._chart_type is None and not self._confirmed_without_chart_type:
                return {}
            encounter = {
                "encounter_id": self._response_encounter_id,
                "chart_type": self._chart_type,
                "patient_id": self._patient_id,
                "is_signed": self._is_signed,
            }
            if self._is_html_content is not None:
                encounter["is_html_content"] = self._is_html_content
            return {"encounter": encounter}
        return {}

    async def post(self, endpoint, data=None, params=None):
        self.posts.append((endpoint, data))
        if endpoint == "/soap/encounters/e1/template":
            return self._attach.get(data["template_id"], {"code": "0", "message": "Soap template added successfully."})
        return self._save

    def attach_calls(self):
        return [d for e, d in self.posts if e.endswith("/template")]

    def save_calls(self):
        return [d for e, d in self.posts if e == "/soap/encounters/e1"]

    def non_soap_save_calls(self):
        return [d for e, d in self.posts if e == "/patients/p1/encounters/e1/save"]


AUTO = {"template_id": "tA", "template_name": "Visit type SOAP", "position": "0", "is_template_deleted": "false"}


async def _update(monkeypatch, fake, **kwargs):
    monkeypatch.setattr(encounter_management, "CharmHealthAPIClient", lambda **kw: fake)
    return await encounter_management.manageEncounter(
        action="update", patient_id="p1", encounter_id="e1", **kwargs,
    )


@pytest.mark.asyncio
async def test_new_template_goes_after_the_auto_attached_one(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[AUTO])

    result = await _update(monkeypatch, fake, template_ids="tB")

    assert fake.attach_calls() == [{"template_id": "tB", "position": "1"}]
    assert result["templates_attached"] == ["tB"]


@pytest.mark.asyncio
async def test_already_attached_template_is_skipped_and_reported(monkeypatch) -> None:
    """CharmHealth would answer "added successfully" to the repeat — the
    tool must not pass that on as a fresh attach."""
    fake = _UpdateFakeClient(templates=[AUTO])

    result = await _update(monkeypatch, fake, template_ids="tA")

    assert fake.attach_calls() == []
    assert result["already_attached"] == ["tA"]
    assert "templates_attached" not in result


@pytest.mark.asyncio
async def test_mixed_call_skips_the_existing_and_numbers_the_new(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[AUTO])

    result = await _update(monkeypatch, fake, template_ids="tA,tB,tC")

    assert fake.attach_calls() == [
        {"template_id": "tB", "position": "1"},
        {"template_id": "tC", "position": "2"},
    ]
    assert result["already_attached"] == ["tA"]
    assert result["templates_attached"] == ["tB", "tC"]


@pytest.mark.asyncio
async def test_a_repeat_within_one_call_is_sent_once(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[])

    result = await _update(monkeypatch, fake, template_ids="tB,tB")

    assert fake.attach_calls() == [{"template_id": "tB", "position": "0"}]
    assert result["templates_attached"] == ["tB"]
    assert result["already_attached"] == ["tB"]


@pytest.mark.asyncio
async def test_deleted_templates_keep_their_slot(monkeypatch) -> None:
    """A soft-deleted template doesn't count as attached, but its position
    isn't reused either."""
    deleted = {"template_id": "tX", "position": "2", "is_template_deleted": "true"}
    fake = _UpdateFakeClient(templates=[AUTO, deleted])

    result = await _update(monkeypatch, fake, template_ids="tX")

    assert fake.attach_calls() == [{"template_id": "tX", "position": "3"}]
    assert result["templates_attached"] == ["tX"]


@pytest.mark.asyncio
async def test_rejected_attach_is_reported_as_failed(monkeypatch) -> None:
    """The old loop appended every id, because client.post returns an error
    dict instead of raising."""
    fake = _UpdateFakeClient(
        templates=[AUTO],
        attach_responses={"tB": {"error": "HTTP 400: Invalid template_id"}},
    )

    result = await _update(monkeypatch, fake, template_ids="tB,tC")

    assert result["templates_attached"] == ["tC"]
    assert result["templates_failed"] == [
        {"template_id": "tB", "reason": "HTTP 400: Invalid template_id"},
    ]
    assert "could not be attached" in result["guidance"]
    # The failed one didn't take a slot: tC gets the position tB would have.
    assert fake.attach_calls()[1] == {"template_id": "tC", "position": "1"}


@pytest.mark.asyncio
async def test_partial_attach_is_not_a_protocol_error(monkeypatch) -> None:
    """A nested failure reason must not trip the metrics decorator, which
    raises ToolError on a top-level "error" key."""
    fake = _UpdateFakeClient(
        templates=[AUTO],
        attach_responses={"tB": {"error": "HTTP 400: nope"}},
    )

    result = await _update(monkeypatch, fake, template_ids="tB")

    assert "error" not in result
    assert result["templates_failed"][0]["template_id"] == "tB"


@pytest.mark.asyncio
async def test_template_only_update_sends_no_empty_save(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[AUTO], save_response={"code": "1", "message": "empty body"})

    result = await _update(monkeypatch, fake, template_ids="tB")

    assert fake.save_calls() == []
    assert result["templates_attached"] == ["tB"]


@pytest.mark.asyncio
async def test_failed_save_keeps_the_attach_results(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[AUTO], save_response={"code": "1"})

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, template_ids="tB", chief_complaint="cough")

    body = json.loads(str(exc_info.value))
    assert body["error"] == "Failed to update encounter"
    assert body["templates_attached"] == ["tB"]
    assert "don't re-attach" in body["guidance"]


@pytest.mark.asyncio
async def test_unreadable_encounter_attaches_nothing(monkeypatch) -> None:
    """If the read of what's attached fails, any position picked could collide
    with the auto-attached template — so nothing is attached, and every
    requested template is reported as failed for the caller to retry."""
    fake = _UpdateFakeClient(templates=None)

    result = await _update(monkeypatch, fake, template_ids="tA,tB,tA")

    assert fake.attach_calls() == []
    assert [f["template_id"] for f in result["templates_failed"]] == ["tA", "tB"]
    assert "retry" in result["templates_failed"][0]["reason"]
    assert "templates_attached" not in result


@pytest.mark.asyncio
async def test_notes_only_update_still_saves(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[AUTO])

    result = await _update(monkeypatch, fake, chief_complaint="cough")

    assert fake.attach_calls() == []
    assert fake.save_calls() == [{"chief_complaints": "cough"}]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_free_text_note_sections_are_translated_to_write_keys(monkeypatch) -> None:
    """physical_examination/assessment_notes/treatment_notes/past_medical_history/
    family_history/social_history/diets are the same spelling on read (soap_notes)
    and write — only history_of_present_illness, life_style and instructions
    differ, per ChartsAPIHandler.saveSOAPNotes (charm-charmehr)."""
    fake = _UpdateFakeClient(templates=[AUTO], chart_type="SOAP")

    result = await _update(
        monkeypatch, fake,
        physical_examination="clear",
        assessment_notes="stable",
        treatment_notes="rest",
        history_of_present_illness="3 days of cough",
        past_medical_history="none",
        family_history="none",
        social_history="non-smoker",
        diets="low sodium",
        life_style="sedentary",
        instructions="follow up in 1 week",
    )

    assert fake.save_calls() == [{
        "physical_examination": "clear",
        "assessment_notes": "stable",
        "treatment_notes": "rest",
        "present_illness_history": "3 days of cough",
        "past_medical_history": "none",
        "family_history": "none",
        "social_history": "non-smoker",
        "diets": "low sodium",
        "lifestyle": "sedentary",
        "patient_notes": "follow up in 1 week",
    }]
    assert result["updated"] is True


# ── manageEncounter(action="update") on a non-SOAP chart ────────────────
#
# This tool's own action="create" always makes a SOAP chart, but action="update"
# can be pointed at any pre-existing encounter_id — including a legacy
# Comprehensive/Brief/Quick chart. That chart type has no SOAP templates/entries
# and a different (and differently-spelled) note-field set, saved through
# /patients/{patient_id}/encounters/{encounter_id}/save instead of
# /soap/encounters/{encounter_id} — per ChartsBeanImpl.addOrUpdateEncounterNotes
# (charm-charmehr), which is also the only place family_history/social_history
# collapse into one combined family_and_social_history field.


@pytest.mark.asyncio
async def test_non_soap_chart_routes_to_the_patient_save_endpoint(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Comprehensive")

    result = await _update(
        monkeypatch, fake,
        chief_complaint="cough",
        physical_examination="clear",
        history_of_present_illness="3 days of cough",
        family_and_social_history="non-smoker",
        symptoms="fatigue",
        self_notes="patient anxious",
        follow_up_appointment="2 weeks",
        review_of_systems="negative",
        condition_related_to="work",
        life_style="sedentary",
        instructions="rest",
    )

    assert fake.attach_calls() == []
    assert fake.save_calls() == []
    assert fake.non_soap_save_calls() == [{
        "chief_complaints": "cough",
        "physical_examination": "clear",
        "present_illness_history": "3 days of cough",
        "family_social_history": "non-smoker",
        "symptoms": "fatigue",
        "self_notes": "patient anxious",
        "followup_notes": "2 weeks",
        "review_of_systems": "negative",
        "condition_related_to": "work",
        "lifestyle": "sedentary",
        "patient_notes": "rest",
        "is_html": "No",
    }]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_template_ids_rejected_on_non_soap_chart(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Brief")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, template_ids="tB")

    body = json.loads(str(exc_info.value))
    assert fake.attach_calls() == []
    assert fake.posts == []
    assert "template_ids" in body["error"]
    assert "SOAP-chart" in body["error"]


@pytest.mark.asyncio
async def test_entries_rejected_on_non_soap_chart(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Brief")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, entries='[{"entry_id":"1","answer":"x"}]')

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "entries" in body["error"]


@pytest.mark.asyncio
async def test_separate_family_and_social_history_rejected_on_non_soap_chart(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Brief")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, family_history="none")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "family_history" in body["error"]
    assert "family_and_social_history" in body["guidance"]


@pytest.mark.asyncio
async def test_non_soap_only_fields_rejected_on_soap_chart(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[AUTO], chart_type="SOAP")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, symptoms="fatigue")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "symptoms" in body["error"]
    assert "non-SOAP-chart" in body["error"]


@pytest.mark.asyncio
async def test_unconfirmed_chart_type_rejects_new_note_fields(monkeypatch) -> None:
    """If GET /encounters/{id} never confirms the encounter (read failed, or
    it belongs to a different patient_id), a new note-section field can't be
    routed or validated safely — it must error out rather than silently
    guess SOAP and risk writing to the wrong endpoint."""
    fake = _UpdateFakeClient()  # "/encounters/e1" returns {}: no match, ever

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, physical_examination="clear")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "chart_type" in body["error"]


@pytest.mark.asyncio
async def test_encounter_read_exception_is_treated_as_unconfirmed(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Brief", encounter_read_error=RuntimeError("boom"))

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, symptoms="fatigue")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "chart_type" in body["error"]


@pytest.mark.asyncio
async def test_encounter_belonging_to_a_different_patient_is_treated_as_unconfirmed(monkeypatch) -> None:
    """GET /encounters/{id} isn't filtered by patient_id — it has to be
    checked here, or a caller could end up routing a write using another
    patient's encounter."""
    fake = _UpdateFakeClient(chart_type="Brief", patient_id="someone-else")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, symptoms="fatigue")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "chart_type" in body["error"]


@pytest.mark.asyncio
async def test_encounter_id_mismatch_in_response_is_treated_as_unconfirmed(monkeypatch) -> None:
    """Likewise if the response's own encounter_id doesn't match the one
    requested — don't adopt another encounter's chart_type/is_signed/
    is_html_content for this write."""
    fake = _UpdateFakeClient(chart_type="Brief", response_encounter_id="other")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, symptoms="fatigue")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "chart_type" in body["error"]


@pytest.mark.asyncio
async def test_unconfirmed_chart_type_still_allows_legacy_fields(monkeypatch) -> None:
    """template_ids/entries/chief_complaint always went to the SOAP endpoint
    before this feature existed, regardless of actual chart_type — an
    unconfirmed chart_type must not newly block them."""
    fake = _UpdateFakeClient(templates=[AUTO])  # AUTO occupies position "0"

    result = await _update(monkeypatch, fake, chief_complaint="cough", template_ids="tB")

    assert fake.attach_calls() == [{"template_id": "tB", "position": "1"}]
    assert fake.save_calls() == [{"chief_complaints": "cough"}]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_unconfirmed_chart_type_points_to_list_instead_of_a_bare_retry(monkeypatch) -> None:
    """A bare "retry" is bad advice here: the usual cause is that
    encounter_id doesn't belong to patient_id, or the read failed, and an
    identical retry gets the same answer. Point the caller at action='list'
    instead."""
    fake = _UpdateFakeClient()  # "/encounters/e1" returns {}: no match, ever

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, physical_examination="clear")

    body = json.loads(str(exc_info.value))
    assert "action='list'" in body["guidance"]


# ── manageEncounter(action="update") on a signed encounter ──────────────
#
# Both EHR save endpoints reject every field in this list once the encounter
# is signed (ChartsAPIHandler.saveSOAPNotes, ChartsBeanImpl.
# addOrUpdateEncounterNotes), and attaching templates to an encounter whose
# note save is then rejected just leaves orphaned templates. is_signed comes
# from the same GET /encounters/{id} read the chart_type lookup already
# does, so the check costs no extra call.


@pytest.mark.asyncio
async def test_signed_encounter_rejects_the_update_before_attaching_anything(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[AUTO], chart_type="SOAP", is_signed="true")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, template_ids="tB", physical_examination="clear")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "signed" in body["error"]
    assert "action='unlock'" in body["guidance"]


@pytest.mark.asyncio
async def test_signed_encounter_blocks_a_non_soap_note_update_too(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Brief", is_signed="true")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, symptoms="fatigue")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "signed" in body["error"]


@pytest.mark.asyncio
async def test_unsigned_encounter_is_not_blocked(monkeypatch) -> None:
    """is_signed="false" (the default) must not trip the new check."""
    fake = _UpdateFakeClient(chart_type="SOAP", is_signed="false")

    result = await _update(monkeypatch, fake, physical_examination="clear")

    assert result["updated"] is True


@pytest.mark.asyncio
async def test_is_signed_yes_also_blocks_the_update(monkeypatch) -> None:
    """is_signed has no explicit type="boolean" in EntityXMLFormat.xml
    (unlike the list endpoint's is_approved), so its live wire encoding
    isn't verified — "Yes" must be read as signed too, not just "true"."""
    fake = _UpdateFakeClient(chart_type="SOAP", is_signed="Yes")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, physical_examination="clear")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "signed" in body["error"]


# ── manageEncounter(action="update") save-failure detail ────────────────


@pytest.mark.asyncio
async def test_save_failure_passes_through_the_ehr_error_detail(monkeypatch) -> None:
    """client.post returns {"error": ...} rather than raising, and that
    detail (e.g. why a save was actually rejected) is more useful than the
    tool's generic guidance alone — pass it through instead of masking it."""
    fake = _UpdateFakeClient(
        templates=[AUTO], chart_type="SOAP",
        save_response={"code": "1", "error": "HTTP 400: Note can not be edited for signed encounter"},
    )

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, physical_examination="clear")

    body = json.loads(str(exc_info.value))
    assert "HTTP 400: Note can not be edited for signed encounter" in body["error"]


@pytest.mark.asyncio
async def test_save_failure_without_a_detail_keeps_the_generic_message(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[AUTO], chart_type="SOAP", save_response={"code": "1"})

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, physical_examination="clear")

    body = json.loads(str(exc_info.value))
    assert body["error"] == "Failed to update encounter"


# ── manageEncounter(action="update") no-wipe behavior, pinned per-field ──
#
# The existing translation tests above send every field and compare exact
# dicts, so a change that accidentally sent every key regardless of which
# were actually passed would only be caught by accident. These pin the
# behavior the save endpoints are relied on for (CH-2461): a partial update
# sends only the field(s) given, leaving the rest of the encounter's note
# untouched server-side.


@pytest.mark.asyncio
async def test_single_soap_field_sends_only_that_key(monkeypatch) -> None:
    fake = _UpdateFakeClient(templates=[AUTO], chart_type="SOAP")

    result = await _update(monkeypatch, fake, assessment_notes="stable")

    assert fake.save_calls() == [{"assessment_notes": "stable"}]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_single_non_soap_field_sends_only_that_key(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Brief")

    result = await _update(monkeypatch, fake, symptoms="fatigue")

    assert fake.non_soap_save_calls() == [{"symptoms": "fatigue", "is_html": "No"}]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_a_no_op_update_says_so_without_reading_as_failure(monkeypatch) -> None:
    """Nothing changed, so don't claim an update — but keep "success" in the
    message, which CharmAnywhere's current decoder reads to decide success."""
    fake = _UpdateFakeClient(templates=[AUTO])

    result = await _update(monkeypatch, fake, template_ids="tA")

    assert result["updated"] is False
    assert "no changes were needed" in result["message"]
    assert "success" in result["message"]


# ── manageEncounter(action="update") IS_HTML on a non-SOAP save ─────────
#
# addOrUpdateEncounterNotes re-sets PhysicianNotes.IS_HTML on every call
# (ChartsBeanImpl.java 1202-1214), defaulting it to false unless the request
# sends is_html: "Yes". GET /encounters/{id} answers is_html_content, so the
# tool reads it first and writes the new text back in that same format
# instead of silently flattening an HTML note to raw tags (CH-2609).


@pytest.mark.asyncio
async def test_html_note_is_escaped_and_sent_with_is_html_yes(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Brief", is_html_content="true")

    result = await _update(monkeypatch, fake, symptoms="fatigue & chills\nnausea")

    assert fake.non_soap_save_calls() == [{
        "symptoms": "fatigue &amp; chills<br>nausea",
        "is_html": "Yes",
    }]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_html_note_normalizes_windows_line_endings(monkeypatch) -> None:
    """Replacing only "\\n" would leave a stray "\\r" sitting in front of
    every <br> for \\r\\n input."""
    fake = _UpdateFakeClient(chart_type="Brief", is_html_content="true")

    result = await _update(monkeypatch, fake, symptoms="fatigue\r\nchills\rnausea")

    assert fake.non_soap_save_calls() == [{
        "symptoms": "fatigue<br>chills<br>nausea",
        "is_html": "Yes",
    }]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_plain_note_is_sent_as_is_with_is_html_no(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Brief", is_html_content="false")

    result = await _update(monkeypatch, fake, symptoms="fatigue")

    assert fake.non_soap_save_calls() == [{"symptoms": "fatigue", "is_html": "No"}]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_missing_is_html_content_defaults_to_plain(monkeypatch) -> None:
    """Absent only on a brand-new encounter with no note row yet — there's no
    existing HTML content to mis-render, so this defaults to plain rather
    than refusing the write."""
    fake = _UpdateFakeClient(chart_type="Brief")  # is_html_content left unset

    result = await _update(monkeypatch, fake, symptoms="fatigue")

    assert fake.non_soap_save_calls() == [{"symptoms": "fatigue", "is_html": "No"}]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_is_html_content_one_value_also_triggers_html_formatting(monkeypatch) -> None:
    """is_html_content has no explicit type="boolean" either — its live wire
    encoding isn't verified, so a "1" value must be read as HTML too, not
    just "true"."""
    fake = _UpdateFakeClient(chart_type="Brief", is_html_content="1")

    result = await _update(monkeypatch, fake, symptoms="fatigue")

    assert fake.non_soap_save_calls() == [{"symptoms": "fatigue", "is_html": "Yes"}]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_html_note_escaping_also_covers_chief_complaint(monkeypatch) -> None:
    """chief_complaints is stored on the same PhysicianNotes row IS_HTML
    covers, and addOrUpdateEncounterNotes rewrites IS_HTML even when
    chief_complaints is the only field sent."""
    fake = _UpdateFakeClient(chart_type="Brief", is_html_content="true")

    result = await _update(monkeypatch, fake, chief_complaint="cough\nfever")

    assert fake.non_soap_save_calls() == [{
        "chief_complaints": "cough<br>fever",
        "is_html": "Yes",
    }]
    assert result["updated"] is True


@pytest.mark.asyncio
async def test_soap_save_does_not_get_the_is_html_treatment(monkeypatch) -> None:
    """IS_HTML handling is scoped to the non-SOAP save (ChartsBeanImpl);
    saveSOAPNotes's own pre-existing IS_HTML reset is a separate, untouched
    issue."""
    fake = _UpdateFakeClient(templates=[AUTO], chart_type="SOAP", is_html_content="true")

    result = await _update(monkeypatch, fake, assessment_notes="stable")

    assert fake.save_calls() == [{"assessment_notes": "stable"}]
    assert result["updated"] is True


# ── manageEncounter(action="update") on a QuickRx / no-chart_type encounter
#
# A real QuickRx encounter's chart_type comes back empty, not the literal
# string "QuickRx": ChartsBeanImpl.java:736-750 approves it and clears
# CHART_NOTES_TYPE to null right at creation, and GET /encounters/{id} takes
# chart_type straight from that column. The two tests below pin the real
# case (confirmed_without_chart_type=True, chart_type empty). The literal
# "QuickRx" string match is defense-in-depth only — verified separately
# further down since it's a different, hypothetical code path.


@pytest.mark.asyncio
async def test_confirmed_encounter_with_no_chart_type_is_refused(monkeypatch) -> None:
    """This is what a real QuickRx (or paper-chart) encounter looks like:
    the read succeeds and ids match, but chart_type is empty — not the
    literal string "QuickRx"."""
    fake = _UpdateFakeClient(confirmed_without_chart_type=True)

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, symptoms="fatigue")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "no chart_type" in body["error"]
    assert "QuickRx" in body["guidance"]


@pytest.mark.asyncio
async def test_confirmed_encounter_with_no_chart_type_refuses_legacy_fields_too(monkeypatch) -> None:
    """Unlike a genuinely unconfirmed read, a confirmed-but-empty chart_type
    must not fall back to the legacy "default to SOAP" behavior for
    template_ids/entries/chief_complaint either — that's exactly the gap
    that let a write land as SOAP note rows on a non-SOAP chart."""
    fake = _UpdateFakeClient(confirmed_without_chart_type=True)

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, chief_complaint="cough")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "no chart_type" in body["error"]


@pytest.mark.asyncio
async def test_signed_check_fires_even_with_no_chart_type_when_no_write_is_attempted_there(monkeypatch) -> None:
    """The no-chart_type refusal takes priority over the signed error when
    both apply (a real QuickRx encounter is signed from creation) — telling
    the caller to unlock first would be misleading since it would never
    become writable regardless of sign status."""
    fake = _UpdateFakeClient(confirmed_without_chart_type=True, is_signed="true")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, symptoms="fatigue")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "no chart_type" in body["error"]
    assert "signed" not in body["error"]


@pytest.mark.asyncio
async def test_quickrx_chart_is_refused(monkeypatch) -> None:
    """Defense-in-depth: chart_type coming back as the literal string
    "QuickRx" isn't what the real EHR does (see above), but is refused the
    same way if it ever happens."""
    fake = _UpdateFakeClient(chart_type="QuickRx")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, symptoms="fatigue")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "QuickRx" in body["error"]


@pytest.mark.asyncio
async def test_quickrx_chart_type_match_is_case_insensitive(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="quickrx")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, chief_complaint="cough")

    body = json.loads(str(exc_info.value))
    assert fake.posts == []
    assert "QuickRx" in body["error"]


# ── manageEncounter(action="update") psychotherapy_notes ─────────────────
#
# The save replaces the whole stored note, and no API route reads it back
# first (PsychotherapyNotes isn't part of the encounter read), so this tool
# refuses it outright rather than attempting it blind.


@pytest.mark.asyncio
async def test_psychotherapy_notes_is_refused_without_any_api_call(monkeypatch) -> None:
    fake = _UpdateFakeClient(chart_type="Brief")

    with pytest.raises(ToolError) as exc_info:
        await _update(monkeypatch, fake, psychotherapy_notes="n/a")

    body = json.loads(str(exc_info.value))
    assert fake.encounter_get_calls == 0
    assert fake.posts == []
    assert "psychotherapy_notes" in body["error"]
