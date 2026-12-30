from fastmcp import FastMCP, Context
from common.auth import resolve_auth
from common.app_views import app_result
from typing import Optional, List, Dict, Any, Literal, TypedDict
from datetime import date
from api import CharmHealthAPIClient
from common.utils import (
    build_empty_page_guidance,
    build_params_from_locals,
    build_truncation_warning,
    failed_read_result,
    page_has_more,
    read_failure,
    set_list_truncated,
    strip_empty_values,
)
from html import escape as _html_escape
import logging
import re
from telemetry import telemetry, with_tool_metrics

logger = logging.getLogger(__name__)

encounter_management_mcp = FastMCP(name="CharmHealth Encounter Management MCP Server")


def _is_truthy_flag(value) -> bool:
    """True for any of the encodings a boolean-ish EHR field might come back
    as ("true", "yes", "1"), case-insensitively. Used for fields whose
    EntityXMLFormat.xml tag has no explicit type="boolean" (unlike this
    file's other is_approved reads), so the live wire encoding isn't pinned
    down — matching only "true" risked silently treating a signed or
    HTML-formatted encounter as neither."""
    return str(value).strip().lower() in ("true", "yes", "1")


def _as_html_note_value(value: str) -> str:
    """Match the web editor's HTML note format: escape the text and turn
    newlines into <br> line breaks. Used only for a non-SOAP note save whose
    current note is HTML (ChartsBeanImpl.addOrUpdateEncounterNotes), so the
    stored row stays one consistently-formatted note instead of a plain-text
    section next to HTML ones."""
    # Normalize \r\n and bare \r first — replacing only "\n" would leave a
    # stray \r sitting in front of every <br> for Windows-style line endings.
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    return _html_escape(normalized).replace("\n", "<br>")


def _refuse_unconfirmed_encounter(response, encounter_id, patient_id) -> Optional[Dict[str, Any]]:
    """The error to return when a GET /encounters/{encounter_id} answer doesn't
    prove the encounter is this patient's, or None when it does.

    The EHR's SOAP save and template attach find the encounter by id alone and
    never compare the patient, so this is the only thing stopping a mismatched
    pair of ids from writing to another patient's chart. The guidance differs by
    cause because the caller's next step does.
    """
    reason = read_failure(response)
    encounter = response.get("encounter") if reason is None and isinstance(response, dict) else None
    if reason is None and (
        not isinstance(encounter, dict)
        or str(encounter.get("encounter_id")) != str(encounter_id)
        or not encounter.get("patient_id")
    ):
        reason = "the response did not contain this encounter"

    if reason is None:
        if str(encounter["patient_id"]) == str(patient_id):
            return None
        return {
            "error": f"Encounter {encounter_id} belongs to a different patient, not patient_id {patient_id}. Nothing was saved.",
            "guidance": "Retrying with the same ids won't help. Use action='list' with this patient_id to find the right encounter_id, and confirm the patient before writing.",
        }

    error = f"Could not read encounter {encounter_id}: {reason}. Nothing was saved."
    status_match = re.match(r"HTTP (\d{3})", reason)
    status = int(status_match.group(1)) if status_match else None
    if status in (401, 403):
        guidance = (
            "This is a sign-in or permission problem, not a wrong encounter_id, so retrying won't help. "
            "The user needs to sign in again or be given access."
        )
    elif status is not None and 400 <= status < 500 and status != 429:
        guidance = (
            "CharmHealth refused to open this encounter, so retrying won't help. Tell the user the reason in the error. "
            "If the encounter is private, only someone with access to it can update it. "
            "If it is missing or deleted, use action='list' with this patient_id to find the right encounter_id."
        )
    else:
        # A nonexistent encounter_id also lands here for a user without the
        # private-encounter privilege: the EHR's privacy check throws a plain
        # Exception (ConsultationUtil.isPrivateConsultationAccessible), which
        # it reports as HTTP 500 "Internal Error".
        guidance = (
            "This is usually temporary: retry the same call shortly. If it keeps failing, the encounter_id may not exist — "
            "use action='list' with this patient_id to check it."
        )
    return {"error": error, "guidance": guidance}


def _describe_attached_templates(encounter_details: dict) -> str:
    """One line for the review guidance about this encounter's SOAP templates."""
    if encounter_details.get("attached_templates_unavailable"):
        return (
            "SOAP Templates: could not be read just now. Don't assume none are "
            "attached — retry the review before attaching or populating templates."
        )
    templates = encounter_details.get("attached_templates")
    if templates is None:
        return ""
    if not templates:
        chart_type = str(encounter_details.get("encounter_info", {}).get("chart_type") or "")
        if chart_type and chart_type.upper() != "SOAP":
            # CharmHealth answers the SOAP read for every chart type, with an
            # empty list for a non-SOAP one — so "none attached" is true here,
            # but suggesting a SOAP template would not be.
            return f"SOAP Templates: none attached ({chart_type} chart)."
        return (
            "SOAP Templates: none attached. Attach one with "
            "manageEncounter(action='update', template_ids='...'); "
            "getPracticeInfo(info_type='templates') lists what the practice has."
        )
    names = ", ".join(
        f"{t.get('template_name') or 'unnamed'} (template_id {t.get('template_id')})"
        for t in templates
    )
    return (
        f"SOAP Templates attached: {names}. Use getPracticeInfo("
        "info_type='template_details') with these template_ids to get the "
        "entry_ids before populating entries via manageEncounter(action='update')."
    )


async def _fetch_soap_encounter(client, encounter_id):
    """The raw soap_encounter payload for an encounter — templates, entries
    and notes all come from this one call.

    Returns None only when the read failed or the response doesn't have the
    expected shape. CharmHealth answers /soap/encounters/{id} with success
    for every chart type — Comprehensive, Brief and untyped charts get an
    empty templates/entries list, and so does an encounter id that doesn't
    exist (checked live 2026-09-23). So a genuine answer is always a dict,
    and None always means "unknown". Callers must never read None as "there's
    nothing here" — see attached_templates_unavailable / soap_note_unavailable,
    which exist specifically so that distinction survives into the response.
    """
    try:
        response = await client.get(f"/soap/encounters/{encounter_id}")
    except Exception as e:
        logger.warning(f"Could not fetch SOAP encounter data: {e}")
        return None
    soap_encounter = response.get("soap_encounter") if isinstance(response, dict) else None
    if not isinstance(soap_encounter, dict):
        return None
    return soap_encounter


async def _fetch_encounter_templates(client, encounter_id):
    """Every template record on an encounter, soft-deleted ones included.

    Returns None only when the read failed — see _fetch_soap_encounter.
    Callers must never read None as "no templates".
    """
    soap_encounter = await _fetch_soap_encounter(client, encounter_id)
    if soap_encounter is None:
        return None
    return [t for t in (soap_encounter.get("templates") or []) if isinstance(t, dict)]


def _is_live_template(template: dict) -> bool:
    return str(template.get("is_template_deleted", "")).lower() != "true"


# The EHR's own soap_encounter["notes"] field names (CH-1502's response
# contract — cortex cites soap_notes entries by these exact names, so they
# must stay the EHR's names, not be renamed for readability).
_SOAP_NOTE_FIELDS = (
    "physical_examination",
    "assessment_notes",
    "history_of_present_illness",
    "past_medical_history",
    "family_history",
    "social_history",
    "treatment_notes",
    "instructions",
    "diets",
    "life_style",
)


# Param name -> EHR field name for manageEncounter(action="update")'s free-text
# note sections on a SOAP chart, written via POST /soap/encounters/{id}. Per
# ChartsAPIHandler.saveSOAPNotes (charm-charmehr): physical_examination,
# assessment_notes, treatment_notes, past_medical_history, family_history,
# social_history and diets share their read-contract spelling (_SOAP_NOTE_FIELDS
# above); history_of_present_illness, life_style and instructions do not.
_SOAP_NOTE_WRITE_KEYS = {
    "physical_examination": "physical_examination",
    "assessment_notes": "assessment_notes",
    "treatment_notes": "treatment_notes",
    "history_of_present_illness": "present_illness_history",
    "past_medical_history": "past_medical_history",
    "family_history": "family_history",
    "social_history": "social_history",
    "diets": "diets",
    "life_style": "lifestyle",
    "instructions": "patient_notes",
}

# Same, for a non-SOAP (Comprehensive/Brief/Quick) chart, written via POST
# /patients/{patient_id}/encounters/{encounter_id}/save. Per
# ChartsBeanImpl.addOrUpdateEncounterNotes (charm-charmehr) — this endpoint has
# its own field set, distinct from the SOAP one above: family_history and
# social_history collapse into one family_and_social_history field, and it adds
# symptoms, self_notes, follow_up_appointment, review_of_systems and
# condition_related_to, which don't exist on a SOAP chart. psychotherapy_notes
# is also only accepted here, but this tool refuses it outright — see
# manageEncounter's "update" handling — so it isn't in this write-key map.
_CLINICAL_NOTE_WRITE_KEYS = {
    "physical_examination": "physical_examination",
    "assessment_notes": "assessment_notes",
    "treatment_notes": "treatment_notes",
    "history_of_present_illness": "present_illness_history",
    "past_medical_history": "past_medical_history",
    "family_and_social_history": "family_social_history",
    "diets": "diets",
    "life_style": "lifestyle",
    "instructions": "patient_notes",
    "symptoms": "symptoms",
    "self_notes": "self_notes",
    "follow_up_appointment": "followup_notes",
    "review_of_systems": "review_of_systems",
    "condition_related_to": "condition_related_to",
}


def _is_live_entry(entry: dict) -> bool:
    return (
        str(entry.get("is_entry_deleted", "")).lower() != "true"
        and str(entry.get("is_answer_deleted", "")).lower() != "true"
    )


def _extract_soap_entries(soap_encounter: dict) -> list:
    """soap_entries per CH-1502's response contract.

    Live entries only, with a live, non-empty answer. entry_id is cast to a
    string because cortex cites it. answer is passed through raw — the
    EHR's "^^"/">>" checklist encoding and any HTML are decoded entirely on
    the cortex side (CH-1368), not here.
    """
    result = []
    for entry in soap_encounter.get("entries") or []:
        if not isinstance(entry, dict) or not _is_live_entry(entry):
            continue
        answer = entry.get("answer")
        if not answer:
            continue
        result.append({
            "entry_id": str(entry.get("entry_id")),
            "entry_name": entry.get("entry_name"),
            "entry_type": entry.get("entry_type"),
            "entry_chart_section": entry.get("entry_chart_section"),
            "answer": answer,
        })
    return result


def _extract_soap_notes(soap_encounter: dict) -> dict:
    """soap_notes per CH-1502's response contract: the EHR's field names,
    raw strings (HTML included), omitting fields that are null or empty.
    """
    notes = soap_encounter.get("notes")
    if not isinstance(notes, dict):
        return {}
    return {field: notes[field] for field in _SOAP_NOTE_FIELDS if notes.get(field)}


def _describe_soap_note_source(encounter_details: dict) -> str:
    """One line for the review guidance about this encounter's note text."""
    if encounter_details.get("soap_note_unavailable"):
        return (
            "SOAP Note: could not be read just now. Don't assume nothing is "
            "documented — retry the review before relying on this for a guardrail check."
        )
    has_entries = bool(encounter_details.get("soap_entries"))
    has_notes = bool(encounter_details.get("soap_notes"))
    if has_entries or has_notes:
        return "SOAP Note: entries and/or free-text notes present (see soap_entries/soap_notes)."
    return "SOAP Note: no entries or free-text notes documented on this encounter."


# Clinical sections read from the single GET /encounters/{id} fetch below
# (CH-2105). CharmEHR's UI makes these four plus lab orders read-only once
# an encounter is signed, and the signed visit-summary PDF includes them,
# so they are part of what a clinician signs. A failed read sets
# <key>_unavailable instead of leaving the key as an empty list, because an
# empty list here reads as "nothing documented" to whoever signs.
_CLINICAL_SECTION_LABELS = {
    "vitals": "Vitals",
    "diagnoses": "Diagnoses",
    "medications": "Medications",
    "supplements": "Supplements",
    "lab_orders": "Lab orders",
}

# The administrative categories the same fetch also carries (CH-2105) —
# display-only. A handout, follow-up item, injection, vaccine, imaging
# order or addendum isn't clinical documentation a clinician attests to by
# signing, so these never factor into _SIGN_BLOCKING or ready_to_sign; an
# unread one is still listed so the guidance doesn't call it "none
# documented" when it is really "unknown" (CH-2105 review, veeeceee).
_ADMIN_SECTION_LABELS = {
    "injections": "Injections",
    "vaccines": "Vaccines",
    "image_orders": "Imaging orders",
    "addendums": "Addendums",
    "handouts": "Handouts",
    "follow_up": "Follow-up items",
}

# Labels for every flag the review can set, in the order the guidance lists them.
_UNAVAILABLE_LABELS = {
    "patient_info": "Patient demographics",
    "facility_name": "Facility name",
    **_CLINICAL_SECTION_LABELS,
    **_ADMIN_SECTION_LABELS,
    "clinical_notes": "Chief complaint",
    "attached_templates": "SOAP templates",
    "soap_note": "SOAP note",
}


# Sections that, unread, make the review not ready to sign: the note, plus the
# clinical sections. CharmEHR's server locks only the note text on signing
# (ChartsAPIHandler.saveSoapChartDetails), but its UI makes vitals, diagnoses,
# medications and supplements read-only on a signed encounter, and the signed
# visit-summary PDF includes them, so they are part of what a clinician signs.
# Facility name and patient demographics are labels: the encounter's facility
# id and patient are known either way. The administrative categories above
# are display-only, not blocking — a handout or follow-up note alone isn't
# clinical documentation. Vibhu's call, 2026-10-31 (CH-1902).
_SIGN_BLOCKING = frozenset({
    "clinical_notes", "attached_templates", "soap_note", *_CLINICAL_SECTION_LABELS,
})


def _unavailable_sections(encounter_details: dict) -> list:
    """Labels of the review sections whose read failed, in display order."""
    return [
        label for key, label in _UNAVAILABLE_LABELS.items()
        if encounter_details.get(f"{key}_unavailable")
    ]


def _blocking_unavailable(encounter_details: dict) -> list:
    """Labels of the unread sections that stop ready_to_sign."""
    return [
        label for key, label in _UNAVAILABLE_LABELS.items()
        if key in _SIGN_BLOCKING and encounter_details.get(f"{key}_unavailable")
    ]


def _describe_unavailable(encounter_details: dict) -> str:
    """The review guidance's warning about sections that could not be read."""
    lines = []
    blocking = _blocking_unavailable(encounter_details)
    labels_only = [s for s in _unavailable_sections(encounter_details) if s not in blocking]
    if blocking:
        lines.append(
            f"COULD NOT BE READ: {', '.join(blocking)}. These are unknown, not empty. "
            "Retry the review before signing, and don't tell the clinician none are documented."
        )
    if labels_only:
        lines.append(
            f"Could not be read: {', '.join(labels_only)}. This doesn't affect signing."
        )
    if encounter_details.get("clinical_notes_source") == "signed_copy":
        lines.append(
            "Chief complaint: the current text could not be read. clinical_notes holds the "
            "version saved at the last signing, which is out of date if the note was unlocked "
            "and edited since. Say so when showing it, and retry the review to get the current text."
        )
    return "\n                ".join(lines)


async def _fetch_encounter_detail(client, encounter_id):
    """The raw encounter payload from GET /encounters/{id} — vitals,
    diagnoses, medications, supplements, lab orders, injections, vaccines,
    image orders, addendums, handouts, follow-up items and clinical notes
    all come from this one call, confirmed live against the real backend's
    APIRequestByGet.xml routing GET /encounters/(\\d+) to
    ChartsAPIHandler.fetchChartNoteDetails.

    That handler scopes each of these to the real encounter_id server-side
    via an actual join (e.g. fetchMedicationListForPatients filters on
    ConsultationMedicationMap.CONSULTATION_ID = encounterId, not a date
    heuristic) — the same evidentiary guarantee CH-1352 enforced
    client-side against the old /patients/{id}/medications-based
    implementation, now done authoritatively server-side. This replaces
    both the five separate per-field over-fetch-then-filter calls
    (vitals/diagnoses/medications/supplements/lab-orders) and the separate
    chief-complaint-only read: all of it is the same one encounter, so one
    fetch serves it instead of hitting GET /encounters/{id} twice.

    Returns None only when the read failed or the response doesn't have the
    expected shape — mirrors _fetch_soap_encounter's contract. Callers must
    never read None as "nothing here"; every <key>_unavailable flag this
    fetch can set exists for that reason.

    "supplements" is the one section this join doesn't fully cover,
    confirmed live 2026-12-12 (CH-2105 review, veeeceee): it is scoped by
    encounter_id exactly like medications, but a supplement added without
    one (a plain patient-level log entry, which the "add" action allows
    and real patients commonly have) never appears here — confirmed by
    creating one supplement with an encounter_id and one without, against
    the same encounter, on a live sandbox: only the linked one came back.
    See _merge_unlinked_supplements below, which this fetch's caller
    layers on top to cover that case the same way the pre-CH-2105
    implementation did.
    """
    try:
        response = await client.get(f"/encounters/{encounter_id}")
    except Exception as e:
        logger.warning(f"Could not fetch encounter detail: {e}")
        return None
    if isinstance(response, dict) and response.get("error"):
        return None
    encounter_detail = response.get("encounter") if isinstance(response, dict) else None
    if not isinstance(encounter_detail, dict):
        return None
    return encounter_detail


def _dicts_only(records) -> list:
    """A list field from _fetch_encounter_detail, trusted record shape
    and all, except that any item which isn't itself a dict (e.g. a
    stray null the EHR emits) is dropped — the same per-item filter
    _read_patient_records applied before this file moved to the
    single-fetch design. Also tolerates records being None or any other
    non-list value, same as the `or []` it replaces.
    """
    if not isinstance(records, list):
        return []
    return [r for r in records if isinstance(r, dict)]


async def _merge_unlinked_supplements(client, patient_id, encounter_date, linked_supplements):
    """Fills the one gap _fetch_encounter_detail's encounter_id join leaves
    in "supplements" (CH-2105 review, veeeceee): a supplement logged
    without an encounter_id — a plain patient-level entry, which
    managePatientDrugs(action="add") allows and real patients commonly
    have — never comes back from GET /encounters/{id} at all, confirmed
    live against a real sandbox. A second read of
    /patients/{id}/supplements, restricted to rows this visit's
    encounter_id join could never have caught and matched to this visit
    by date, recovers those — the same fallback the pre-CH-2105
    implementation used, now layered on top of the encounter_id join
    instead of replacing it.

    Two conditions, both required, not a bare date match:

    1. The candidate's own encounter_id must be empty. /patients/{id}/
       supplements carries that field too (confirmed live — it was
       missing from an earlier, since-reset capture of this same
       endpoint, which is what made the original CH-2105 design think a
       bare date match was the best available signal). A supplement tied
       to a *different* encounter is not "unlinked" — it is evidence for
       that other visit. Also confirmed live: CharmHealth stamps a
       linked supplement's start_date from its encounter's date, so on a
       day with more than one encounter, a bare date match pulls in
       another encounter's supplement by coincidence. The empty-
       encounter_id check is what keeps this from happening.
    2. Its date_of_entry or start_date — whichever is set; an entry made
       with no encounter_id also tends to arrive with no start_date, per
       the same live capture — must equal this visit's date. Without
       this, every never-linked supplement the patient has ever logged
       would reappear on every encounter's review.

    A date match is not the authoritative evidence CH-1352 required for
    medications (that join is a real foreign key; this isn't) — but for a
    record type the EHR doesn't reliably tie to a visit, it is the best
    available evidence, and the alternative is silently dropping the
    supplement from the review altogether.

    Returns (supplements, ok). ok is False only when this second read
    itself failed — the caller must then treat the whole section as
    unverified (not just use the encounter_id-linked list alone), since
    the two reads together are what make it complete.
    """
    try:
        response = await client.get(f"/patients/{patient_id}/supplements")
    except Exception as e:
        logger.warning(f"Could not fetch {patient_id}'s supplements for the visit-date fallback: {e}")
        return linked_supplements, False
    if read_failure(response):
        return linked_supplements, False
    # read_failure counts a bare list as success, and some of these
    # /patients/{id}/<field> endpoints answer with one (same caveat
    # _read_patient_records used to guard against before this file moved
    # to the single-fetch design) — it is the records themselves, not a
    # dict to look "supplements" up in.
    if isinstance(response, list):
        all_supplements = response
    elif isinstance(response, dict):
        all_supplements = response.get("supplements") or []
    else:
        return linked_supplements, False

    encounter_date_str = str(encounter_date).split()[0] if encounter_date else None
    linked_ids = {
        s.get("patient_supplement_id") for s in linked_supplements
        if isinstance(s, dict) and s.get("patient_supplement_id")
    }
    unlinked_matches = [
        s for s in all_supplements
        if isinstance(s, dict)
        and s.get("patient_supplement_id") not in linked_ids
        and not s.get("encounter_id")
        and encounter_date_str and (s.get("date_of_entry") or s.get("start_date")) == encounter_date_str
    ]
    return [*linked_supplements, *unlinked_matches], True


# The EHR's own encounter["notes"] field names from GET /encounters/{id}
# (confirmed live), besides chief_complaints (clinical_notes' own contract
# field, read separately below) — a different, free-text intake/history
# note from the SOAP note (soap_notes above, sourced from
# /soap/encounters/{id}). Kept as the EHR's own names, same rationale as
# _SOAP_NOTE_FIELDS: don't rename a response contract field for
# readability. Informational only (additional_notes below): unlike
# clinical_notes, none of these factor into clinical_summary_items or
# ready_to_sign — a nurse note, diet instructions, or a self-note alone
# isn't clinical documentation a clinician attests to by signing (CH-2105
# review, veeeceee).
_ADDITIONAL_NOTE_FIELDS = (
    "symptoms",
    "history_of_present_illness",
    "past_medical_history",
    "family_and_social_history",
    "family_history",
    "social_history",
    "physical_examination",
    "review_of_systems",
    "assessment_notes",
    "treatment_notes",
    "follow_up_appointment",
    "instructions",
    "diets",
    "life_style",
    "nurse_notes",
    "self_notes",
)


def _extract_additional_notes(notes: dict) -> dict:
    """additional_notes: the EHR's field names, raw strings (HTML
    included), omitting fields that are null or empty. Mirrors
    _extract_soap_notes' contract for the separate SOAP note object.
    """
    return {field: notes[field] for field in _ADDITIONAL_NOTE_FIELDS if notes.get(field)}


def _next_template_position(templates) -> int:
    """The first position after every existing template, deleted ones included.

    Deleted templates count so a slot is never reused. Unparseable positions
    are ignored rather than guessed at.
    """
    positions = []
    for t in templates or []:
        try:
            positions.append(int(str(t.get("position")).strip()))
        except (TypeError, ValueError):
            continue
    return max(positions) + 1 if positions else 0


@encounter_management_mcp.tool(app=True)
@with_tool_metrics()
async def manageEncounter(
    patient_id: Optional[str] = None,
    action: Literal["create", "review", "sign", "unlock", "update", "list"] = "create",
    provider_id: Optional[str] = None,
    facility_id: Optional[str] = None,
    encounter_date: Optional[date] = None,
    encounter_id: Optional[str] = None,  # Required for review/sign/unlock actions
    appointment_id: Optional[str] = None,
    visit_type_id: Optional[str] = None,
    encounter_mode: Optional[Literal["In Person", "Phone Call", "Video Consult"]] = "In Person",
    chief_complaint: Optional[str] = None,
    reason: Optional[str] = None,  # Required for unlock action
    template_ids: Optional[str] = None,  # comma-separated template IDs to attach (update action)
    entries: Optional[str] = None,  # JSON array: [{"entry_id": "...", "answer": "..."}] (update action)

    # Update action: free-text encounter-note sections. Shared by both chart
    # types unless noted; chart_type is auto-detected (see <instructions>).
    physical_examination: Optional[str] = None,
    assessment_notes: Optional[str] = None,
    treatment_notes: Optional[str] = None,
    history_of_present_illness: Optional[str] = None,
    past_medical_history: Optional[str] = None,
    family_history: Optional[str] = None,  # SOAP-chart only
    social_history: Optional[str] = None,  # SOAP-chart only
    family_and_social_history: Optional[str] = None,  # non-SOAP-chart only
    diets: Optional[str] = None,
    life_style: Optional[str] = None,
    instructions: Optional[str] = None,
    symptoms: Optional[str] = None,  # non-SOAP-chart only
    self_notes: Optional[str] = None,  # non-SOAP-chart only
    follow_up_appointment: Optional[str] = None,  # non-SOAP-chart only
    review_of_systems: Optional[str] = None,  # non-SOAP-chart only
    condition_related_to: Optional[str] = None,  # non-SOAP-chart only
    psychotherapy_notes: Optional[str] = None,  # not supported yet — always returns an error, see <instructions>

    # List action fields
    filter_by: Optional[Literal["Status.Signed", "Status.Unsigned", "Status.All"]] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    per_page: Optional[int] = None,
    page: Optional[int] = None,

    response_format: Optional[Literal["concise", "detailed"]] = None,  # reserved for cortex; no behavior change yet (J13/CH-695)

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage encounters.
    
    <usecase>
    Complete encounter workflow - create, review, and sign encounters with comprehensive clinical documentation.
    Essential for clinical workflow from initial documentation through final signature.
    </usecase>
    
    <instructions>
    Actions:
    - "list": List encounters (patient_id optional — omit it to list across the practice, e.g. filter_by="Status.Unsigned" for every unsigned note; optionally filter by start_date, end_date, per_page, page). The EHR paginates this server-side — an encounter list result carries list_truncated; when true, more encounters exist than are shown here and the counts describe this page, not the full query. Pass page=2, page=3, ... to read the rest.
    - "create": Create new encounter and document clinical findings (default)
    - "review": Display complete encounter details for review before signing
    - "sign": Electronically sign encounter after review and confirmation
    - "unlock": Unlock a previously signed encounter to allow modifications
    
    For creating encounters (two paths):
    - From appointment: patient_id + appointment_id (provider/facility/date come from the appointment)
    - From scratch: patient_id + provider_id + facility_id + encounter_date
    - Optional: visit_type_id, encounter_mode, chief_complaint
    
    For reviewing encounters:
    - Requires: patient_id, encounter_id
    - Shows comprehensive encounter details: vitals, diagnoses, medications, supplements, lab
      orders, injections, vaccines, imaging orders, addendums, handouts, follow-up items, the
      chief complaint (clinical_notes), and the encounter's other note fields (additional_notes,
      informational only — doesn't affect ready_to_sign)
    
    For signing encounters:
    - Requires: patient_id, encounter_id  
    - Only use after reviewing and confirming all information is accurate
    
    For unlocking encounters:
    - Requires: patient_id, encounter_id, reason
    - Used to unlock signed encounters when modifications are needed
    - Must provide a valid reason for unlocking the encounter

    For updating encounters with template data:
    - action="update" with chief_complaint always saved as narrative fallback
    - template_ids: comma-separated IDs of templates to attach to the encounter (SOAP-chart only)
    - entries: JSON array string of populated template entries, e.g. '[{"entry_id":"123","answer":"text"}]' (SOAP-chart only)
    - Templates are attached first, then entries + chief_complaints saved together
    - entry_id values must come from getPracticeInfo(info_type='template_details') — hallucinated IDs are dropped client-side

    For writing encounter-note sections with action="update":
    - The encounter is read first, for its patient, chart_type, sign status and note format (plain text or HTML). If that read fails, or the encounter belongs to a different patient, every write is refused (note-section fields, template_ids, entries and chief_complaint alike) and nothing is saved; the error says whether to retry, use action="list" to find the right encounter_id, or tell the user they don't have access
    - Shared fields (any chart type): physical_examination, assessment_notes, treatment_notes, history_of_present_illness, past_medical_history, diets, life_style, instructions
    - SOAP-chart only: template_ids, entries, family_history, social_history
    - Non-SOAP-chart only (Comprehensive/Brief/Quick): family_and_social_history, symptoms, self_notes, follow_up_appointment, review_of_systems, condition_related_to
    - Passing a field meant for the other chart type returns an error and saves nothing
    - An empty string for any note-section field is dropped, not sent — it cannot be used to clear a section that already has content
    - psychotherapy_notes is not supported yet and always returns an error — the save would replace the whole stored note and there's no way to read the current one back first
    - An encounter whose chart_type comes back empty (a QuickRx chart, or an older paper chart — this tool can't tell them apart) refuses any write (note-section fields, template_ids, entries, or chief_complaint) with an error
    - A signed encounter rejects every field in this list; unlock it first with action="unlock"

    Recommended workflow:
    1. Create encounter: manageEncounter(patient_id, appointment_id, action="create") — or without appointment: manageEncounter(patient_id, provider_id, facility_id, encounter_date, action="create")
    2. Add clinical data using managePatientVitals(), managePatientDrugs(), managePatientDiagnoses()
    3. Review before signing: manageEncounter(patient_id, encounter_id, action="review")
    4. Sign to finalize: manageEncounter(patient_id, encounter_id, action="sign")
    5. If modifications needed: manageEncounter(patient_id, encounter_id, reason="reason for changes", action="unlock")
    
    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>

    Args:
        encounter_id: Identifies the encounter itself — the id returned by this tool's own "create"/"list" output. Never reuse a different kind of id (e.g. an appointment_id or a record_id from another tool) in its place.
    """
    auth = resolve_auth("manageEncounter")

    # Only "list" works without a patient. Every other action builds a path of
    # the form /patients/{patient_id}/..., so a missing id there would request
    # /patients/None/... and fail as something unrelated — a 404 about an
    # encounter rather than a message about the argument that was left out.
    if action != "list" and not patient_id:
        return {
            "error": f"patient_id is required for action='{action}'",
            "guidance": "Only action='list' can omit patient_id. Pass the patient_id you are acting on.",
        }

    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "list":
                    # Omitting patient_id lists across the practice. The EHR's
                    # GET /encounters treats it as optional — verified against
                    # the live API, which returns the practice-wide list rather
                    # than an error. Combined with filter_by="Status.Unsigned"
                    # that makes "every unsigned note" one call, where a caller
                    # previously had to fan out per patient and so could only
                    # see the patients it already knew to ask about.
                    params: Dict[str, Any] = {}
                    if patient_id:
                        params["patient_id"] = int(patient_id)
                    if filter_by:
                        params["filter_by"] = filter_by
                    if facility_id:
                        params["facility_id"] = int(facility_id)
                    if provider_id:
                        params["member_id"] = int(provider_id)
                    if start_date:
                        params["start_date"] = start_date.isoformat()
                    if end_date:
                        params["end_date"] = end_date.isoformat()
                    if per_page:
                        params["per_page"] = per_page
                    if page:
                        params["page"] = page

                    response = await client.get("/encounters", params=params)
                    # client.get() returns {"error": ...} rather than raising on a failed
                    # request — `.get("encounters", [])` below would otherwise read that
                    # as "zero encounters", and set_list_truncated() would then write
                    # list_truncated=False on a response with no page_context, which
                    # build_empty_page_guidance reads as "end of list" (review finding
                    # on PR #51). Fail loudly instead, before either runs.
                    if (reason := read_failure(response)) is not None:
                        return failed_read_result("encounters", reason)
                    encounters = response.get("encounters") or []
                    response["total_count"] = len(encounters)
                    # Computed unconditionally so list_truncated is always present,
                    # even on an empty page (CH-2444 review).
                    truncated = set_list_truncated(response, response, returned=len(encounters))
                    _api_has_more = page_has_more(response)

                    if encounters:
                        scope = "for this patient" if patient_id else "across the practice"
                        guidance = (
                            f"Showing {len(encounters)} encounters on this page {scope}."
                            " Use action='review' with an encounter_id to see full details."
                        )
                        if truncated:
                            guidance = build_truncation_warning(
                                guidance, "encounters", api_has_more=_api_has_more,
                                limit_dropped=False, page=page,
                            )
                        response["guidance"] = guidance
                    else:
                        response["guidance"] = build_empty_page_guidance(
                            "encounters", total_count=0, filtered_count=0, page=page,
                            api_has_more=_api_has_more, limit=None,
                            none_documented_msg="No encounters found matching the filters.",
                        )
                    return app_result(strip_empty_values(response), "encounter_list")

                case "review":
                    if not encounter_id:
                        return {
                            "error": "encounter_id required for review",
                            "guidance": "To review an encounter, provide the encounter_id. Use action='create' to create a new encounter."
                        }
                    
                    # Get comprehensive encounter details
                    encounter_details = {}
                    
                    # Get basic encounter info from list endpoint
                    encounter_response = await client.get("/encounters", params={
                        "patient_id": patient_id
                    })
                    
                    if reason := read_failure(encounter_response):
                        return failed_read_result("this patient's encounters", reason)

                    found_encounter = None
                    for enc in encounter_response.get("encounters", []):
                        if enc.get("encounter_id") == encounter_id:
                            found_encounter = enc
                            break
                    
                    if not found_encounter:
                        return {
                            "error": "Encounter not found",
                            "guidance": f"No encounter found with ID {encounter_id} for patient {patient_id}. Verify the encounter_id is correct."
                        }
                    
                    # Map API fields to our structure
                    encounter_details["encounter_info"] = {
                        "encounter_id": found_encounter.get("encounter_id"),
                        "encounter_date": found_encounter.get("date"),  # Changed from encounter_date
                        "provider": found_encounter.get("physician_name"),  # Changed from provider_name
                        # Canonical display-name field (additive, J13/CH-695):
                        # same source as "provider" above, just under the key
                        # cortex's entity-cache convention expects.
                        "provider_name": found_encounter.get("physician_name"),
                        "facility": found_encounter.get("facility_id"),  # Note: This is ID not name
                        "encounter_mode": found_encounter.get("appointment_mode"),  # Changed from encounter_mode
                        "visit_type": found_encounter.get("visit_name"),  # Changed from visit_type
                        "status": "signed" if found_encounter.get("is_approved") == "true" else "unsigned",  # Changed
                        "chart_type": found_encounter.get("chart_type"),
                    }

                    # The list gives the facility's id only, and "facility" keeps
                    # that id for existing callers. The name a clinician recognizes
                    # needs the facility list. A failed read leaves the name out
                    # and sets facility_name_unavailable rather than failing the
                    # review. A facility that isn't in a successful list just has
                    # no name — that is an answer, not a failure.
                    facility_id = found_encounter.get("facility_id")
                    if facility_id:
                        try:
                            facilities_response = await client.get("/facilities")
                            if reason := read_failure(facilities_response):
                                raise RuntimeError(reason)
                            facility_name = next(
                                (
                                    f.get("facility_name")
                                    for f in (facilities_response.get("facilities") or [])
                                    if isinstance(f, dict) and str(f.get("facility_id")) == str(facility_id)
                                ),
                                None,
                            )
                            if facility_name:
                                encounter_details["encounter_info"]["facility_name"] = facility_name
                        except Exception as e:
                            logger.error(f"Error fetching facilities: {e}")
                            encounter_details["facility_name_unavailable"] = True

                    # Get patient demographics for context
                    patient_response = await client.get(f"/patients/{patient_id}")
                    if read_failure(patient_response):
                        encounter_details["patient_info_unavailable"] = True
                    elif patient_response.get("patient"):
                        patient = patient_response["patient"]
                        encounter_details["patient_info"] = {
                            "name": f"{patient.get('first_name', '')} {patient.get('last_name', '')}".strip(),
                            "dob": patient.get("date_of_birth"),
                            "gender": patient.get("gender"),
                            "record_id": patient.get("record_id")
                        }
                    
                    # SOAP templates already attached to this encounter, plus the
                    # note itself (soap_entries/soap_notes, CH-1502) — one read of
                    # /soap/encounters/{id} covers all three. Templates reach an
                    # encounter two ways — the practice's visit-type configuration
                    # (attached by CharmHealth at creation) or an explicit
                    # manageEncounter(action="update", template_ids=...) — and this
                    # read doesn't distinguish them, because a caller populating
                    # entries only needs to know what is attached now.
                    #
                    # A failed read is flagged rather than silently omitted, for
                    # both templates and the note. The client returns {"error":
                    # ...} instead of raising, so without the flag a transient
                    # failure looked like "no templates"/"no note" to whoever
                    # reads this before signing — and for the note specifically,
                    # a guardrail reads "no note" and "unknown" differently:
                    # unknown becomes "not evaluated" and the action goes through,
                    # while an empty note is evidence nothing was documented.
                    soap_encounter = await _fetch_soap_encounter(client, encounter_id)
                    if soap_encounter is None:
                        encounter_details["attached_templates_unavailable"] = True
                        encounter_details["soap_note_unavailable"] = True
                    else:
                        encounter_details["attached_templates"] = [
                            {
                                "template_id": t.get("template_id"),
                                "template_name": t.get("template_name"),
                                "position": t.get("position"),
                            }
                            for t in (soap_encounter.get("templates") or [])
                            if isinstance(t, dict) and _is_live_template(t)
                        ]
                        encounter_details["soap_entries"] = _extract_soap_entries(soap_encounter)
                        encounter_details["soap_notes"] = _extract_soap_notes(soap_encounter)

                    # Vitals/diagnoses/medications/supplements/lab orders/
                    # injections/vaccines/image orders/addendums/handouts/
                    # follow-up/clinical notes — one read of
                    # GET /encounters/{id}, scoped to this encounter
                    # server-side (see _fetch_encounter_detail), replacing
                    # both the five per-field over-fetch-then-filter calls
                    # and the separate chief-complaint-only read: they
                    # would otherwise hit the same endpoint twice. A failed
                    # read sets every section's <key>_unavailable instead
                    # of leaving it empty — same invariant as the SOAP read
                    # above, now covering this whole bundle since they
                    # share one fetch.
                    encounter_detail = await _fetch_encounter_detail(client, encounter_id)
                    notes = None
                    if encounter_detail is None:
                        for key in (*_CLINICAL_SECTION_LABELS, *_ADMIN_SECTION_LABELS):
                            encounter_details[f"{key}_unavailable"] = True
                        encounter_details["clinical_notes_unavailable"] = True
                        signed_copy = found_encounter.get("chief_complaints")
                        if signed_copy:
                            encounter_details["clinical_notes"] = signed_copy
                            encounter_details["clinical_notes_source"] = "signed_copy"
                    else:
                        vital_entry = encounter_detail.get("vital_entry")
                        # cortex's vitals widget expects visit entries — a
                        # list of {"encounter_id", "vitals": [...]} — not a
                        # flat list of readings (CH-2105 review, veeeceee).
                        encounter_details["vitals"] = (
                            [vital_entry] if isinstance(vital_entry, dict) and vital_entry.get("vitals") else []
                        )
                        encounter_details["diagnoses"] = _dicts_only(encounter_detail.get("diagnoses"))
                        encounter_details["medications"] = _dicts_only(encounter_detail.get("medications"))
                        # The encounter_id join above misses supplements
                        # logged without one — see _merge_unlinked_supplements.
                        # A failure here, unlike the sections above, doesn't
                        # mean nothing was read: it means the encounter_id-
                        # linked supplements we already have might be an
                        # incomplete picture, which is exactly what
                        # supplements_unavailable exists to say.
                        merged_supplements, supplements_ok = await _merge_unlinked_supplements(
                            client, patient_id,
                            encounter_details["encounter_info"].get("encounter_date"),
                            encounter_detail.get("supplements") or [],
                        )
                        if supplements_ok:
                            encounter_details["supplements"] = merged_supplements
                        else:
                            encounter_details["supplements_unavailable"] = True
                        # lab_order.order_tests: one order can carry several
                        # tests, so this is tests, not distinct orders.
                        encounter_details["lab_orders"] = _dicts_only((encounter_detail.get("lab_order") or {}).get("order_tests"))
                        encounter_details["injections"] = _dicts_only(encounter_detail.get("injections"))
                        encounter_details["vaccines"] = _dicts_only(encounter_detail.get("vaccines"))
                        encounter_details["image_orders"] = _dicts_only(encounter_detail.get("image_orders"))
                        encounter_details["addendums"] = _dicts_only(encounter_detail.get("addendums"))
                        encounter_details["handouts"] = _dicts_only(encounter_detail.get("handouts"))
                        encounter_details["follow_up"] = _dicts_only(encounter_detail.get("follow_up"))

                        # The chief complaint — same contract and
                        # signed-copy fallback as before (CH-1902), now
                        # read from this fetch instead of a second
                        # GET /encounters/{id}. The list's chief_complaints
                        # is a copy taken at the last signing: empty until
                        # the first sign, and the old text after an unlock
                        # and edit. A successful read is used even when
                        # empty, so a cleared chief complaint doesn't bring
                        # the stale copy back — the EHR sends "" for a
                        # cleared one. The key is left out only when the
                        # encounter has no physician notes row at all; then
                        # the signed copy is kept, labeled as such.
                        notes = encounter_detail.get("notes")
                        if isinstance(notes, dict) and "chief_complaints" in notes:
                            clinical_notes = notes["chief_complaints"]
                            if clinical_notes:
                                encounter_details["clinical_notes"] = clinical_notes
                        elif isinstance(notes, dict):
                            signed_copy = found_encounter.get("chief_complaints")
                            if signed_copy:
                                encounter_details["clinical_notes"] = signed_copy
                                encounter_details["clinical_notes_source"] = "signed_copy"
                        else:
                            logger.warning(
                                f"Encounter {encounter_id}: current chief complaint unavailable; "
                                "flagging it, with the signed copy if there is one"
                            )
                            encounter_details["clinical_notes_unavailable"] = True
                            signed_copy = found_encounter.get("chief_complaints")
                            if signed_copy:
                                encounter_details["clinical_notes"] = signed_copy
                                encounter_details["clinical_notes_source"] = "signed_copy"
                        if isinstance(notes, dict):
                            encounter_details["additional_notes"] = _extract_additional_notes(notes)

                    # Create summary for review. The administrative
                    # categories (injections/vaccines/image_orders/
                    # addendums/handouts/follow_up/additional_notes) go in
                    # summary_items for display only — they don't belong in
                    # clinical_summary_items, which drives ready_to_sign:
                    # none of them are clinical documentation a clinician
                    # attests to by signing (CH-2105 review, veeeceee).
                    summary_items = []
                    clinical_summary_items = []
                    if encounter_details.get("vitals"):
                        line = f"✓ {len(encounter_details['vitals'])} vital sign(s) recorded"
                        summary_items.append(line)
                        clinical_summary_items.append(line)
                    if encounter_details.get("diagnoses"):
                        line = f"✓ {len(encounter_details['diagnoses'])} diagnosis/diagnoses documented"
                        summary_items.append(line)
                        clinical_summary_items.append(line)
                    if encounter_details.get("medications"):
                        line = f"✓ {len(encounter_details['medications'])} medication(s) prescribed/reviewed"
                        summary_items.append(line)
                        clinical_summary_items.append(line)
                    if encounter_details.get("supplements"):
                        line = f"✓ {len(encounter_details['supplements'])} supplement(s) documented"
                        summary_items.append(line)
                        clinical_summary_items.append(line)
                    if encounter_details.get("lab_orders"):
                        line = f"✓ {len(encounter_details['lab_orders'])} lab test(s) ordered"
                        summary_items.append(line)
                        clinical_summary_items.append(line)
                    if encounter_details.get("injections"):
                        summary_items.append(f"✓ {len(encounter_details['injections'])} injection(s)")
                    if encounter_details.get("vaccines"):
                        summary_items.append(f"✓ {len(encounter_details['vaccines'])} vaccine(s)")
                    if encounter_details.get("image_orders"):
                        summary_items.append(f"✓ {len(encounter_details['image_orders'])} imaging order(s)")
                    if encounter_details.get("addendums"):
                        summary_items.append(f"✓ {len(encounter_details['addendums'])} addendum(s)")
                    if encounter_details.get("handouts"):
                        summary_items.append(f"✓ {len(encounter_details['handouts'])} handout(s) given")
                    if encounter_details.get("follow_up"):
                        summary_items.append(f"✓ {len(encounter_details['follow_up'])} follow-up item(s)")
                    if encounter_details.get("additional_notes"):
                        summary_items.append("✓ Additional notes recorded (see additional_notes)")
                    if encounter_details.get("clinical_notes") and not encounter_details.get("clinical_notes_unavailable"):
                        line = "✓ Clinical notes documented"
                        summary_items.append(line)
                        clinical_summary_items.append(line)
                    soap_entry_count = len(encounter_details.get("soap_entries") or [])
                    soap_note_count = len(encounter_details.get("soap_notes") or {})
                    if soap_entry_count or soap_note_count:
                        line = f"✓ SOAP note: {soap_entry_count} entry/entries, {soap_note_count} note field(s) documented"
                        summary_items.append(line)
                        clinical_summary_items.append(line)

                    # Check if already signed
                    is_signed = encounter_details["encounter_info"]["status"] == "signed"
                    unavailable = _unavailable_sections(encounter_details)
                    blocking = _blocking_unavailable(encounter_details)
                    # clinical_summary_items, not summary_items: an
                    # administrative item alone (a handout, a follow-up
                    # note, a self-note) must not make this ready to sign
                    # (CH-2105 review, veeeceee).
                    ready_to_sign = len(clinical_summary_items) > 0 and not is_signed and not blocking
                    if is_signed:
                        next_step = "SIGNED: This encounter is already signed."
                    elif ready_to_sign:
                        next_step = (
                            "IMPORTANT: Review all details above carefully. Once signed, this "
                            "encounter becomes legally binding and cannot be modified.\n\n"
                            f"To sign after review: manageEncounter(patient_id='{patient_id}', "
                            f"encounter_id='{encounter_id}', action='sign')"
                        )
                    elif blocking:
                        next_step = (
                            "NOT READY TO SIGN: part of what would be signed could not be read "
                            "(see above). Retry manageEncounter(action='review') first."
                        )
                    else:
                        next_step = (
                            "WARNING: This encounter has minimal documentation. Consider adding "
                            "vitals, diagnoses, or medications before signing.\n\n"
                            "To add documentation:\n"
                            f"- managePatientVitals(patient_id='{patient_id}', encounter_id='{encounter_id}', action='add')\n"
                            f"- managePatientDiagnoses(patient_id='{patient_id}', encounter_id='{encounter_id}', action='add')\n"
                            f"- managePatientDrugs(patient_id='{patient_id}', encounter_id='{encounter_id}', action='add')"
                        )
                    
                    review_response = strip_empty_values({
                        "action": "review",
                        "encounter_details": encounter_details,
                        "summary": summary_items,
                        "is_signed": is_signed,
                        # Not ready while part of what gets signed is unknown
                        # (see _SIGN_BLOCKING): signing then would attest to
                        # documentation nobody could see.
                        "ready_to_sign": ready_to_sign,
                        "guidance": f"""
                ENCOUNTER REVIEW - Please confirm all information is accurate:

                Patient: {encounter_details.get('patient_info', {}).get('name', 'Unknown')} ({encounter_details.get('patient_info', {}).get('record_id', 'No ID')})
                Date: {encounter_details['encounter_info']['encounter_date']}
                Provider: {encounter_details['encounter_info']['provider']}
                Facility: {encounter_details['encounter_info'].get('facility_name') or encounter_details['encounter_info']['facility']}
                Status: {encounter_details['encounter_info']['status']}

                Documentation Summary:
                {chr(10).join(summary_items) if summary_items else ('Nothing found in the sections that could be read.' if unavailable else 'WARNING: No clinical documentation found')}

                {_describe_unavailable(encounter_details)}
                {_describe_attached_templates(encounter_details)}
                {_describe_soap_note_source(encounter_details)}

                {next_step}
                """
                    })
                    # strip_empty_values unconditionally drops empty dicts (not
                    # just falsy values), which would silently erase
                    # soap_notes == {} on a successful-but-empty read. The
                    # contract requires the key present whenever the read
                    # succeeded, even empty — only a failed read (soap_encounter
                    # is None) omits it. soap_entries (the list itself) doesn't
                    # need this: empty lists survive strip_empty_values by
                    # default. But strip_empty_values also recurses *inside*
                    # each soap_entries item, so an entry whose entry_name/
                    # entry_type/entry_chart_section came back null or "" from
                    # the EHR would silently lose that key — breaking the
                    # contract's promise that every entry always carries all
                    # five keys. Reinserting the unstripped list fixes both.
                    if soap_encounter is not None:
                        review_response["encounter_details"]["soap_notes"] = encounter_details["soap_notes"]
                        review_response["encounter_details"]["soap_entries"] = encounter_details["soap_entries"]
                    # Same reinsertion, same reason — additional_notes == {}
                    # on a successful-but-empty read must stay present and
                    # distinguishable from a read that never happened.
                    if isinstance(notes, dict):
                        review_response["encounter_details"]["additional_notes"] = encounter_details.get("additional_notes", {})
                    return review_response
            
                case "sign":
                    if not encounter_id:
                        return {
                            "error": "encounter_id required for signing",
                            "guidance": "To sign an encounter, provide the encounter_id. Use action='review' first to confirm all details."
                        }
                    
                    # First verify encounter exists and get current status
                    encounter_response = await client.get(f"/soap/encounters/{encounter_id}")
                    # A failed read is not "not found": say it failed, so the
                    # caller retries instead of concluding the encounter is gone.
                    if reason := read_failure(encounter_response):
                        return failed_read_result(f"encounter {encounter_id}", reason)

                    encounter = encounter_response.get("soap_encounter", {})
                    if not encounter:
                        return {
                            "error": "Encounter not found", 
                            "guidance": f"Cannot sign - encounter {encounter_id} not found for patient {patient_id} or encounter is already signed."
                        }
                    
                    # Attempt to sign
                    sign_response = await client.post(
                        f"/patients/{patient_id}/encounters/{encounter_id}/sign"
                    )
                    
                    if sign_response.get("code") == "0":
                        return strip_empty_values({
                            "action": "sign",
                            "encounter_id": encounter_id,
                            "signed": True,
                            "message": sign_response.get("message", "Encounter signed successfully"),
                            "signed_encounter": sign_response.get("encounter", {}),
                            "guidance": "Encounter signed successfully! The encounter is now finalized and legally binding. No further modifications can be made unless you unlock the encounter."
                        })
                    else:
                        return {
                            "action": "sign",
                            "encounter_id": encounter_id,
                            "signed": False,
                            "error": f"Failed to sign encounter: {sign_response.get('message', 'Unknown error')}",
                            "guidance": "Signing failed. Verify you have permission to sign this encounter and that all required documentation is complete. Use action='review' to check encounter details."
                        }
                
                case "unlock":
                    if not encounter_id:
                        return {
                            "error": "encounter_id required for unlocking",
                            "guidance": "To unlock an encounter, provide the encounter_id. Use action='review' first to verify encounter status."
                        }
                    
                    if not reason:
                        return {
                            "error": "reason required for unlocking",
                            "guidance": "To unlock an encounter, provide a reason explaining why the signed encounter needs to be unlocked for modification."
                        }
                    
                    # Unlock the encounter using the API
                    unlock_data = {"reason": reason}
                    unlock_response = await client.post(
                        f"/encounters/{encounter_id}/unlock",
                        data=unlock_data
                    )
                    
                    if unlock_response.get("code") == "0":
                        return strip_empty_values({
                            "action": "unlock",
                            "encounter_id": encounter_id,
                            "unlocked": True,
                            "message": unlock_response.get("message", "Chart note unlocked successfully"),
                            "reason": reason,
                            "guidance": "Encounter unlocked successfully! The signed encounter can now be modified. Remember to sign it again after making necessary changes using action='sign'."
                        })
                    else:
                        return {
                            "action": "unlock",
                            "encounter_id": encounter_id,
                            "unlocked": False,
                            "error": f"Failed to unlock encounter: {unlock_response.get('message', 'Unknown error')}",
                            "reason": reason,
                            "guidance": "Unlocking failed. Verify you have permission to unlock this encounter and that it is currently signed. Only signed encounters can be unlocked."
                        }
                
            
                case "create":
                    if not appointment_id and (not provider_id or not facility_id or not encounter_date):
                        return {
                            "error": "Missing required parameters for encounter creation",
                            "guidance": "To create an encounter, provide: patient_id, provider_id, facility_id, encounter_date — OR provide appointment_id to create from an existing appointment. Use action='review' or 'sign' for existing encounters."
                        }
                        
                    encounter_response = None
                    
                    # Step 1: Create encounter
                    if appointment_id:
                        # Create from existing appointment
                        encounter_response = await client.post(
                            f"/appointments/{appointment_id}/encounter",
                            data={"chart_type": "SOAP"}
                        )
                    else:
                        # Create new encounter
                        encounter_data = {
                            "provider_id": provider_id,
                            "facility_id": facility_id,
                            "date": encounter_date.isoformat(),
                            "chart_type": "SOAP",
                            "encounter_mode": encounter_mode
                        }
                        if visit_type_id:
                            encounter_data["visittype_id"] = visit_type_id
                        encounter_response = await client.post(f"/patients/{patient_id}/encounter", data=encounter_data)
                    
                    if not encounter_response.get("encounter"):
                        return {
                            "error": "Failed to create encounter",
                            "guidance": "Check that patient_id is valid. If using appointment_id, verify the appointment exists and hasn't been converted to an encounter already. If creating from scratch, check that provider_id and facility_id are valid."
                        }
                    encounter_id = encounter_response["encounter"].get("encounter_id")
                    documentation_steps = [f"✓ Encounter created (ID: {encounter_id})"]
                    
                    # Step 2: Save clinical documentation
                    clinical_notes = {}
                    if chief_complaint:
                        clinical_notes["chief_complaints"] = chief_complaint
                    if clinical_notes:
                        notes_response = await client.post(
                            f"/patients/{patient_id}/encounters/{encounter_id}/save",
                            data=clinical_notes
                        )
                        if notes_response.get("notes"):
                            documentation_steps.append("✓ Clinical notes saved")
                    
                    # Prepare response with guidance
                    result = {
                        "action": "create",
                        "encounter_id": encounter_id,
                        "documentation_completed": documentation_steps,
                        "guidance": f"""Encounter created successfully (ID: {encounter_id})! 

    Next steps:
    1. Add clinical documentation:
    - managePatientVitals(patient_id='{patient_id}', encounter_id='{encounter_id}', action='add') 
    - managePatientDiagnoses(patient_id='{patient_id}', encounter_id='{encounter_id}', action='add')
    - managePatientDrugs(patient_id='{patient_id}', encounter_id='{encounter_id}', action='add')

    2. Review before signing:
    - manageEncounter(patient_id='{patient_id}', encounter_id='{encounter_id}', action='review')

    3. Sign when complete:
    - manageEncounter(patient_id='{patient_id}', encounter_id='{encounter_id}', action='sign')"""
                    }
                    return strip_empty_values(result)
                
                case "update":
                    if not encounter_id:
                        return {
                            "error": "encounter_id required for updating",
                            "guidance": "To update an encounter, provide the encounter_id. Use action='review' first to verify encounter status."
                        }

                    # The save replaces the whole stored psychotherapy note, and
                    # no API route reads it back first — it lives in
                    # PsychotherapyNotes, which the encounter read below doesn't
                    # include — so this tool can't show what would be overwritten.
                    # Refused outright rather than attempted blind.
                    if psychotherapy_notes:
                        return {
                            "error": "psychotherapy_notes is not supported yet.",
                            "guidance": "Saving it would replace the whole stored psychotherapy note with no way to read the current one back first. Use the EHR web app for psychotherapy notes for now.",
                        }

                    # Which chart type this encounter actually is decides both
                    # which note-section fields are valid and which EHR endpoint
                    # gets the free-text save (SOAP: /soap/encounters/{id};
                    # Comprehensive/Brief/Quick: /patients/{patient_id}/encounters/
                    # {encounter_id}/save — ChartsAPIHandler.saveSOAPNotes vs
                    # ChartsBeanImpl.addOrUpdateEncounterNotes in charm-charmehr).
                    # GET /encounters/{encounter_id} answers patient_id, chart_type,
                    # is_signed and is_html_content together in one call, and
                    # every write below depends on all four, so an encounter
                    # that can't be confirmed is refused outright. That is safe
                    # for normal use: the read has no chart-type branch and
                    # LEFT JOINs the note tables, so SOAP charts and brand-new
                    # encounters both come back.
                    try:
                        encounter_response = await client.get(f"/encounters/{encounter_id}")
                    except Exception as e:
                        logger.warning(f"Could not read encounter {encounter_id}: {e}")
                        encounter_response = {"error": str(e) or type(e).__name__}
                    if refusal := _refuse_unconfirmed_encounter(encounter_response, encounter_id, patient_id):
                        return refusal

                    encounter_info = encounter_response["encounter"]
                    chart_type = encounter_info.get("chart_type")
                    # Unlike the list endpoint's is_approved (used elsewhere in
                    # this file), EntityXMLFormat.xml gives neither is_signed nor
                    # is_html_content an explicit type="boolean" — their actual
                    # wire encoding isn't pinned down (not verified live), so read
                    # both defensively rather than only matching "true".
                    is_signed = _is_truthy_flag(encounter_info.get("is_signed"))
                    # Absent only on a brand-new encounter with no note row yet
                    # (unverified live) — false is also what
                    # addOrUpdateEncounterNotes already defaults to when is_html
                    # is left out, so there's no existing content this could
                    # mis-render.
                    is_html = _is_truthy_flag(encounter_info.get("is_html_content"))

                    note_field_values = {
                        "physical_examination": physical_examination,
                        "assessment_notes": assessment_notes,
                        "treatment_notes": treatment_notes,
                        "history_of_present_illness": history_of_present_illness,
                        "past_medical_history": past_medical_history,
                        "family_history": family_history,
                        "social_history": social_history,
                        "family_and_social_history": family_and_social_history,
                        "diets": diets,
                        "life_style": life_style,
                        "instructions": instructions,
                        "symptoms": symptoms,
                        "self_notes": self_notes,
                        "follow_up_appointment": follow_up_appointment,
                        "review_of_systems": review_of_systems,
                        "condition_related_to": condition_related_to,
                    }
                    write_attempted = bool(
                        template_ids or entries or chief_complaint or any(note_field_values.values())
                    )

                    # A confirmed encounter with an empty chart_type is a
                    # QuickRx chart — the EHR approves it and clears
                    # CHART_NOTES_TYPE to null right at creation
                    # (ChartsBeanImpl.java:736-750) — or an older paper chart;
                    # GET /encounters/{encounter_id} can't tell the two apart
                    # (no is_renewal or other marker on this read). It has to be
                    # refused here because saveSoapChartDetails only rejects a
                    # chart_type that is non-null and not SOAP — so a null one
                    # sails through and gets SOAP note rows written onto a
                    # chart that was never SOAP. Checked ahead of the signed
                    # check below: unlocking a signed QuickRx/paper chart would
                    # never make it writable, so leading with "is signed,
                    # unlock first" here would be misleading.
                    if write_attempted and not chart_type:
                        return {
                            "error": f"Encounter {encounter_id} has no chart_type on file, which this tool does not support.",
                            "guidance": "This usually means a QuickRx chart (CharmHealth clears its chart_type right after creation) or an older paper chart. Use the EHR web app for this encounter.",
                        }

                    # A signed encounter rejects every one of these fields
                    # server-side (ChartsAPIHandler.saveSoapChartDetails,
                    # ChartsBeanImpl.addOrUpdateEncounterNotes), and attaching
                    # templates to an encounter whose note save is then
                    # rejected just leaves orphaned templates.
                    if write_attempted and is_signed:
                        return {
                            "error": f"Encounter {encounter_id} is signed and cannot be modified.",
                            "guidance": "Unlock it first with action='unlock' (a reason is required), then retry this update. Use action='review' to confirm sign status.",
                        }

                    # Defense-in-depth only: chart_type comes back null for a
                    # real QuickRx chart (handled above), never the literal
                    # string "QuickRx" — but if that ever changes (a different
                    # EHR version, older data), refuse it the same way rather
                    # than silently routing it through the non-SOAP save path,
                    # whose field set was verified against Comprehensive/
                    # Brief/Quick charts only.
                    if write_attempted and str(chart_type).strip().lower() == "quickrx":
                        return {
                            "error": f"Encounter {encounter_id} is a QuickRx chart, which this tool does not support yet.",
                            "guidance": "Use the EHR web app for this encounter.",
                        }

                    is_soap_chart = str(chart_type).strip().upper() == "SOAP"

                    # SOAP-only and non-SOAP-only fields are mutually exclusive —
                    # reject before attaching or saving anything, rather than
                    # silently dropping the field or sending it to an endpoint
                    # that doesn't recognize it.
                    soap_only_fields = {
                        "template_ids": template_ids,
                        "entries": entries,
                        "family_history": family_history,
                        "social_history": social_history,
                    }
                    non_soap_only_fields = {
                        "family_and_social_history": family_and_social_history,
                        "symptoms": symptoms,
                        "self_notes": self_notes,
                        "follow_up_appointment": follow_up_appointment,
                        "review_of_systems": review_of_systems,
                        "condition_related_to": condition_related_to,
                    }
                    if not is_soap_chart:
                        rejected = [name for name, value in soap_only_fields.items() if value]
                        if rejected:
                            guidance = (
                                "Use family_and_social_history instead of family_history/social_history on a non-SOAP chart."
                                if ("family_history" in rejected or "social_history" in rejected)
                                else "These fields only apply to SOAP-chart encounters."
                            )
                            return {
                                "error": f"{', '.join(rejected)} can only be used on a SOAP-chart encounter; this encounter is a {chart_type} chart.",
                                "guidance": guidance,
                            }
                    else:
                        rejected = [name for name, value in non_soap_only_fields.items() if value]
                        if rejected:
                            return {
                                "error": f"{', '.join(rejected)} can only be used on a non-SOAP-chart encounter; this encounter is a SOAP chart.",
                                "guidance": "These fields only apply to non-SOAP-chart (Comprehensive/Brief/Quick) encounters.",
                            }

                    # Step 1: Attach templates (must happen before saving entries,
                    # since entries reference entry_ids that belong to attached templates)
                    # Templates may already be here: CharmHealth attaches a visit
                    # type's configured templates itself when an encounter is
                    # created with a visit type (confirmed 2026-09-23, both create
                    # paths). So read what's attached before adding to it.
                    #   - Already attached: skipped and reported as such. CharmHealth
                    #     silently dedupes a repeat but still answers "added
                    #     successfully", which would otherwise be passed on.
                    #   - New: placed after every existing template. Numbering from
                    #     0 per call collided with the auto-attached template, which
                    #     sits at position 0.
                    #   - Each attach's response is checked. client.post returns
                    #     {"error": ...} rather than raising, so an unchecked call
                    #     reported a rejected template as attached.
                    # If the read fails, nothing is attached. Without knowing
                    # what's there, any position picked could collide with the
                    # auto-attached template, which is exactly the bug above. Each
                    # requested template is reported as failed so the caller retries.
                    templates_attached = []
                    already_attached = []
                    templates_failed = []
                    if template_ids:
                        ids = [t.strip() for t in template_ids.split(",") if t.strip()]
                        existing = await _fetch_encounter_templates(client, encounter_id)
                        if existing is None:
                            templates_failed = [
                                {"template_id": t, "reason": "could not read the templates already on this encounter; retry"}
                                for t in dict.fromkeys(ids)
                            ]
                            ids = []
                        live_ids = {
                            str(t.get("template_id")) for t in (existing or []) if _is_live_template(t)
                        }
                        position = _next_template_position(existing)
                        for template_id in ids:
                            if template_id in live_ids:
                                already_attached.append(template_id)
                                continue
                            try:
                                attach_response = await client.post(
                                    f"/soap/encounters/{encounter_id}/template",
                                    data={"template_id": template_id, "position": str(position)}
                                )
                            except Exception as e:
                                attach_response = {"error": str(e)}
                            if isinstance(attach_response, dict) and attach_response.get("error"):
                                # "reason", not "error": the metrics decorator turns a
                                # top-level "error" into a protocol failure, and a
                                # partial attach isn't one.
                                templates_failed.append({
                                    "template_id": template_id,
                                    "reason": str(attach_response["error"])[:200],
                                })
                                logger.warning(f"Failed to attach template {template_id} to encounter {encounter_id}")
                                continue
                            templates_attached.append(template_id)
                            live_ids.add(template_id)  # a repeat later in the same call is skipped too
                            position += 1

                    # Step 2: Save chief_complaints narrative + note sections (+
                    # template entries, on a SOAP chart) together
                    update_data = {}
                    if chief_complaint:
                        update_data["chief_complaints"] = chief_complaint
                    if is_soap_chart:
                        if entries:
                            update_data["entries"] = entries
                        soap_note_values = {
                            "physical_examination": physical_examination,
                            "assessment_notes": assessment_notes,
                            "treatment_notes": treatment_notes,
                            "history_of_present_illness": history_of_present_illness,
                            "past_medical_history": past_medical_history,
                            "family_history": family_history,
                            "social_history": social_history,
                            "diets": diets,
                            "life_style": life_style,
                            "instructions": instructions,
                        }
                        for param_name, write_key in _SOAP_NOTE_WRITE_KEYS.items():
                            value = soap_note_values[param_name]
                            if value:
                                update_data[write_key] = value
                        save_url = f"/soap/encounters/{encounter_id}"
                    else:
                        clinical_note_values = {
                            "physical_examination": physical_examination,
                            "assessment_notes": assessment_notes,
                            "treatment_notes": treatment_notes,
                            "history_of_present_illness": history_of_present_illness,
                            "past_medical_history": past_medical_history,
                            "family_and_social_history": family_and_social_history,
                            "diets": diets,
                            "life_style": life_style,
                            "instructions": instructions,
                            "symptoms": symptoms,
                            "self_notes": self_notes,
                            "follow_up_appointment": follow_up_appointment,
                            "review_of_systems": review_of_systems,
                            "condition_related_to": condition_related_to,
                        }
                        for param_name, write_key in _CLINICAL_NOTE_WRITE_KEYS.items():
                            value = clinical_note_values[param_name]
                            if value:
                                update_data[write_key] = value
                        save_url = f"/patients/{patient_id}/encounters/{encounter_id}/save"

                        # addOrUpdateEncounterNotes re-sets PhysicianNotes.IS_HTML
                        # on every call that reaches it — even one that only
                        # sends chief_complaints — defaulting it to false unless
                        # is_html: "Yes" is sent (ChartsBeanImpl.java 1202-1214).
                        # Write back whatever format the note is already in
                        # (read above) instead of silently flattening an HTML
                        # note down to one raw-tag section.
                        if update_data:
                            if is_html:
                                update_data = {
                                    key: _as_html_note_value(value)
                                    for key, value in update_data.items()
                                }
                                update_data["is_html"] = "Yes"
                            else:
                                update_data["is_html"] = "No"

                    attach_results = {}
                    if templates_attached:
                        attach_results["templates_attached"] = templates_attached
                    if already_attached:
                        attach_results["already_attached"] = already_attached
                    if templates_failed:
                        attach_results["templates_failed"] = templates_failed

                    # A template-only call has nothing to save here. It used to
                    # POST an empty body anyway, and a non-"0" answer to that
                    # reported the whole call as failed — discarding templates that
                    # had in fact attached.
                    if update_data:
                        update_response = await client.post(save_url, data=update_data)
                        if update_response.get("code") != "0":
                            # client.post returns {"error": ...} rather than
                            # raising on a non-"0" response, and that detail
                            # (e.g. "encounter is signed") is the most useful
                            # part of the failure — pass it through instead of
                            # only the generic guidance below.
                            detail = update_response.get("error") or update_response.get("message")
                            return {
                                "error": f"Failed to update encounter: {detail}" if detail else "Failed to update encounter",
                                **attach_results,
                                "guidance": "Saving the note content failed. Check that patient_id and encounter_id are correct, that the encounter isn't signed, and that entries use valid entry_ids from templates on this encounter. Templates listed in templates_attached did attach — don't re-attach them."
                            }

                    guidance_parts = []
                    if templates_attached:
                        guidance_parts.append(f"Attached {len(templates_attached)} template(s).")
                    if already_attached:
                        guidance_parts.append(f"{len(already_attached)} template(s) were already on the encounter and were left as they are.")
                    if templates_failed:
                        guidance_parts.append(f"{len(templates_failed)} template(s) could not be attached — see templates_failed. Do not report them as attached.")
                    if update_data:
                        guidance_parts.append("Note content saved.")
                    changed = bool(templates_attached or update_data)
                    return strip_empty_values({
                        "action": "update",
                        "encounter_id": encounter_id,
                        "updated": changed,
                        **attach_results,
                        # Keeps "success" in both wordings on purpose: CharmAnywhere's
                        # decoder currently infers success from `message`, and a
                        # no-op must not render as a failure.
                        "message": "Encounter updated successfully" if changed
                                   else "Update completed successfully; no changes were needed",
                        "guidance": " ".join(guidance_parts) or "Nothing was saved: no field had a value. An empty string can't clear a section; use the EHR web app for that.",
                    })
            
        except Exception as e:
            logger.error(f"Error in manageEncounter: {e}")
            return {
                "error": str(e),
                "guidance": f"Failed to {action} encounter. Verify patient_id and encounter_id are correct and you have appropriate permissions."
            }
