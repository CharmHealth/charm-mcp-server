from fastmcp import FastMCP, Context
from common.auth import resolve_auth
from common.app_views import app_result
from typing import Optional, List, Dict, Any, Literal, TypedDict, Union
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
from common.filtering import filter_items
from common.field_validation import check_email
import asyncio
import json
import logging
import time
from telemetry import telemetry, with_tool_metrics

logger = logging.getLogger(__name__)

clinical_support_mcp = FastMCP(name="CharmHealth Clinical Support MCP Server")


def _parse_order_tests(value: Optional[Union[str, List[Dict[str, Any]]]]) -> Optional[List[Dict[str, Any]]]:
    """LLMs sometimes stringify array-typed params — accept either a native list or a JSON-encoded string."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError("order_tests must be a JSON array of objects, or a valid JSON-encoded string of one")
    if not isinstance(value, list):
        raise ValueError("order_tests must be a list of objects")
    if not all(isinstance(item, dict) for item in value):
        raise ValueError("order_tests must be a list of objects — each item must be a JSON object with lab_id/lab_name/medical_record_id/lab_record_id, not a bare string or number")
    return value


@clinical_support_mcp.tool(app=True)
@with_tool_metrics()
async def managePatientNotes(
    action: Literal["add", "list", "update", "delete"],
    patient_id: str,
    record_id: Optional[str] = None,
    notes: Optional[str] = None,

    # List filters
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: Optional[int] = None,
    page: Optional[int] = None,
    per_page: Optional[int] = None,
    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient notes.

    <usecase>
    Quick clinical note management for important patient information - add care notes, provider communications,
    and clinical observations that need to be highlighted across all patient interactions.
    </usecase>
    
    <instructions>
    Actions:
    - "add": Add new clinical note (requires notes content)
    - "list": Show all patient notes (optionally filter by date range)
    - "update": Modify existing note (requires record_id + notes content)
    - "delete": Remove note (requires record_id). Ask the user if they are sure they want to delete the note before proceeding.
    
    Use for: Important care instructions, provider alerts, patient preferences, social determinants
    Formal encounter notes should use manageEncounter() instead

    List filters:
    - from_date / to_date: e.g., from_date="2025-01-01", to_date="2025-12-31"
    - limit: e.g., limit=50
    - page / per_page: the EHR paginates notes server-side at 20 rows per page by default. A note list result carries list_truncated — when it is true the patient has MORE notes than the ones returned, and the counts in the guidance describe the returned page, NOT the patient's total. Pass page=2, page=3, ... to read the rest. per_page raises the page size.

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>

    Args:
        record_id: Identifies one specific note, for "update"/"delete" only — must come from this tool's own "list" output. Never reuse an id from another tool here.
    """
    auth = resolve_auth("managePatientNotes")

    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "list":
                    # /patients/{id}/quicknotes paginates server-side via the generic
                    # ReportSelectQuery engine, defaulting to 20 rows/page, and writes
                    # page_context.has_more_page on every response.
                    list_params: Dict[str, Any] = {}
                    if page is not None:
                        list_params["page"] = page
                    if per_page is not None:
                        list_params["per_page"] = per_page
                    response = await client.get(f"/patients/{patient_id}/quicknotes", params=list_params)
                    if (reason := read_failure(response)) is not None:
                        return failed_read_result("this patient's clinical notes", reason)
                    notes_list = response.get("quick_notes") or []
                    total_count = len(notes_list)

                    wrappers = []
                    for n in notes_list:
                        note_date = (n or {}).get("created_date") or (n or {}).get("date") or (n or {}).get("createdDate")
                        wrappers.append({**(n or {}), "_orig": n, "note_date": note_date})

                    filtered_wrappers = wrappers
                    if from_date:
                        filtered_wrappers = filter_items(filtered_wrappers, {"note_date": {"op": "gte", "value": from_date}})["items"]
                    if to_date:
                        filtered_wrappers = filter_items(filtered_wrappers, {"note_date": {"op": "lte", "value": to_date}})["items"]

                    filtered_count = len(filtered_wrappers)
                    limited = filter_items(filtered_wrappers, filters=None, limit=limit)["items"] if limit is not None else filtered_wrappers

                    response["quick_notes"] = [w.get("_orig", w) for w in limited]
                    response["total_count"] = total_count
                    response["filtered_count"] = filtered_count

                    # Compute truncation on the raw page before deciding how to word
                    # guidance — from_date/to_date/limit can legitimately empty this
                    # page while more notes exist elsewhere (has_more_page true), and
                    # a page-aware empty message must not read as "patient has zero
                    # notes" when it's really "zero notes on THIS page" (CH-2444 review).
                    note_count = len(response["quick_notes"])
                    truncated = set_list_truncated(
                        response,
                        response,
                        returned=note_count,
                        fetched=filtered_count,
                    )
                    _api_has_more = page_has_more(response)
                    _limit_dropped = filtered_count > note_count

                    if note_count > 0:
                        guidance = (
                            f"Showing {total_count} clinical notes on this page; {filtered_count} match the provided filters."
                            " These are visible to all providers during patient care."
                        )
                        if truncated:
                            guidance = build_truncation_warning(
                                guidance, "notes", api_has_more=_api_has_more,
                                limit_dropped=_limit_dropped, page=page,
                            )
                        guidance += " Use action='add' for new important clinical information."
                    else:
                        guidance = build_empty_page_guidance(
                            "clinical notes", total_count=total_count, filtered_count=filtered_count,
                            page=page, api_has_more=_api_has_more, limit=limit,
                            none_documented_msg=(
                                "No clinical notes documented. Use action='add' to document important"
                                " patient information for provider awareness."
                            ),
                        )
                    response["guidance"] = guidance
                    return app_result(strip_empty_values(response), "note_list")
                    
                case "add":
                    if not notes:
                        return {
                            "error": "Notes content required",
                            "guidance": "Provide the clinical note content. Use clear, professional language as this will be visible to all providers."
                        }
                    
                    response = await client.post(f"/patients/{patient_id}/quicknotes", data={"notes": notes})
                    if response.get("data"):
                        response["guidance"] = f"Clinical note added successfully. This important information is now visible to all providers during patient care. For detailed encounter documentation, use manageEncounter()()."
                    return strip_empty_values(response)
                    
                case "update":
                    if not record_id or not notes:
                        return {
                            "error": "record_id and notes content required for updates",
                            "guidance": "Use action='list' to find the note record_id, then provide the updated notes content."
                        }
                    
                    response = await client.put(f"patients/quicknotes/{record_id}", data={"notes": notes})
                    if response.get("code") == "0":
                        response["guidance"] = f"Clinical note {record_id} updated successfully. Updated information is now available to all providers."
                    return strip_empty_values(response)
                    
                case "delete":
                    if not record_id:
                        return {
                            "error": "record_id required for deletion",
                            "guidance": "Use action='list' to find the note record_id first."
                        }
                    
                    response = await client.delete(f"patients/quicknotes/{record_id}")
                    if response.get("code") == "0":
                        response["guidance"] = f"Clinical note {record_id} deleted successfully. Information is no longer visible to providers."
                    return strip_empty_values(response)
                    
        except Exception as e:
            logger.error(f"Error in managePatientNotes: {e}")
            return {
                "error": str(e),
                "guidance": f"Clinical note {action} failed. Consider documenting important patient information for provider awareness."
            }

@clinical_support_mcp.tool(app=True)
@with_tool_metrics()
async def managePatientRecalls(
    action: Literal["add", "list", "update", "delete"],
    patient_id: str,
    record_id: Optional[str] = None,
    patient_recall_id: Optional[str] = None,  # alias: this tool's own "list" output names the id this way, not record_id (CH-1954 tracker #5)

    # Recall fields
    recall_type: Optional[str] = None,
    provider_id: Optional[str] = None,
    facility_id: Optional[str] = None,
    recall_date: Optional[date] = None,
    recall_time: Optional[int] = None,
    recall_timeunit: Optional[str] = None,
    recall_period: Optional[str] = None,
    notes: Optional[str] = None,
    encounter_id: Optional[int] = None,
    
    # Reminder settings
    send_email_reminder: Optional[bool] = None,
    email_reminder_before: Optional[int] = None,
    send_text_reminder: Optional[bool] = None,
    text_reminder_before: Optional[int] = None,

    # List filters
    type_filter: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: Optional[int] = None,
    page: Optional[int] = None,
    per_page: Optional[int] = None,

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient recalls.

    <usecase>
    Patient recall and follow-up management - schedule preventive care reminders, follow-up appointments,
    and care plan reminders. Ensures patients receive timely care according to clinical guidelines.
    </usecase>
    
    <instructions>
    Actions:
    - "add": Schedule new recall (requires recall_type, notes, provider_id, facility_id)
    - "list": Show all patient recalls (optionally filter by type/date range)
    - "update": Modify existing recall (requires record_id, recall_type, notes — use action='list' first to get current values, then pass all required fields with your changes)
    - "delete": Remove recall (requires record_id). Ask the user if they are sure they want to delete the recall before proceeding.
    
    recall_type is a free-form string set by the practice (e.g. "Office Visit", "Follow-up", "Imaging", "Annual Physical"). Do not invent verbose names — use short descriptive terms.
    Scheduling: PREFER recall_date (ISO date string, e.g. "2026-07-10"). If using recall_time/recall_timeunit instead, recall_period is also REQUIRED (e.g. recall_time=3, recall_timeunit="Months", recall_period="after") — omitting recall_period causes a server error.
    Reminder timing: email_reminder_before/text_reminder_before in days (e.g., 7 for one week)
    Use getPracticeInfo() to get valid provider_id and facility_id values

    List filters:
    - type_filter: e.g., type_filter="Annual Physical"
    - from_date / to_date: e.g., from_date="2025-01-01", to_date="2025-12-31" (compares against recall_date when available)
    - limit: e.g., limit=25
    - page / per_page: the EHR paginates recalls server-side at 25 rows per page by default. A recall list result carries list_truncated — when it is true the patient has MORE recalls than the ones returned, and the counts in the guidance describe the returned page, NOT the patient's total. Pass page=2, page=3, ... to read the rest. per_page raises the page size.

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>

    Args:
        record_id: Identifies one specific recall, for "update"/"delete" only — the value of that row's own "record_id" field from this tool's "list" output. Never reuse an encounter_id or another tool's record_id here.
        patient_recall_id: Same purpose as record_id — this tool's own "list" output actually names each row's id "patient_recall_id", not "record_id"; pass whichever one you read off the row, they're equivalent.
        encounter_id: Identifies the encounter a recall is tied to, if any — from manageEncounter()'s own output. Not interchangeable with record_id.
    """
    auth = resolve_auth("managePatientRecalls")
    record_id = record_id or patient_recall_id


    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "list":
                    # /patients/{id}/recalls paginates server-side via the generic
                    # ReportSelectQuery engine, defaulting to 25 rows/page, and writes
                    # page_context.has_more_page on every response.
                    list_params: Dict[str, Any] = {}
                    if page is not None:
                        list_params["page"] = page
                    if per_page is not None:
                        list_params["per_page"] = per_page
                    response = await client.get(f"/patients/{patient_id}/recalls", params=list_params)
                    if (reason := read_failure(response)) is not None:
                        return failed_read_result("this patient's recalls", reason)
                    recalls = response.get("recall") or []
                    total_count = len(recalls)

                    wrappers = []
                    for r in recalls:
                        recall_type_val = (r or {}).get("recall_type") or (r or {}).get("type")
                        recall_date_val = (r or {}).get("recall_date") or (r or {}).get("date") or (r or {}).get("created_date")
                        wrappers.append({
                            **(r or {}),
                            "_orig": r,
                            "recall_type": recall_type_val,
                            "recall_date": recall_date_val,
                        })

                    filters: Dict[str, Any] = {}
                    if type_filter:
                        filters["recall_type"] = type_filter

                    filtered_wrappers = wrappers
                    if filters:
                        filtered_wrappers = filter_items(filtered_wrappers, filters=filters)["items"]
                    if from_date:
                        filtered_wrappers = filter_items(filtered_wrappers, {"recall_date": {"op": "gte", "value": from_date}})["items"]
                    if to_date:
                        filtered_wrappers = filter_items(filtered_wrappers, {"recall_date": {"op": "lte", "value": to_date}})["items"]

                    filtered_count = len(filtered_wrappers)
                    limited = filter_items(filtered_wrappers, filters=None, limit=limit)["items"] if limit is not None else filtered_wrappers

                    response["recall"] = [w.get("_orig", w) for w in limited]
                    response["total_count"] = total_count
                    response["filtered_count"] = filtered_count

                    # Compute truncation on the raw page before deciding how to word
                    # guidance — type_filter/from_date/to_date/limit can legitimately
                    # empty this page while more recalls exist elsewhere (has_more_page
                    # true); see managePatientNotes above for the same fix (CH-2444 review).
                    recall_count = len(response["recall"])
                    truncated = set_list_truncated(
                        response,
                        response,
                        returned=recall_count,
                        fetched=filtered_count,
                    )
                    _api_has_more = page_has_more(response)
                    _limit_dropped = filtered_count > recall_count

                    if recall_count > 0:
                        active_recalls = [r for r in response["recall"] if str(r.get("status", "")).lower() == "active"]
                        guidance = f"Showing {recall_count} recalls on this page, {len(active_recalls)} active"
                        if truncated:
                            guidance = build_truncation_warning(
                                guidance, "recalls", api_has_more=_api_has_more,
                                limit_dropped=_limit_dropped, page=page,
                            )
                        guidance += ". These ensure timely preventive care and follow-up visits. Schedule appointments with manageAppointments() when recalls are due."
                    else:
                        guidance = build_empty_page_guidance(
                            "recalls", total_count=total_count, filtered_count=filtered_count,
                            page=page, api_has_more=_api_has_more, limit=limit,
                            none_documented_msg=(
                                "No recalls scheduled. Use action='add' to schedule preventive care reminders"
                                " based on clinical guidelines and patient needs."
                            ),
                        )
                    response["guidance"] = guidance
                    return app_result(strip_empty_values(response), "recall_list")
                    
                case "add":
                    required = [recall_type, notes, provider_id, facility_id]
                    if not all(required):
                        return {
                            "error": "Missing required fields for recall",
                            "guidance": "For recalls, provide: recall_type, notes, provider_id, and facility_id. Use getPracticeInfo() to get valid provider and facility IDs."
                        }

                    # Build payload with only present fields — CharmHealth 500s on null values
                    recall_entry: Dict[str, Any] = {
                        "recall_type": recall_type,
                        "notes": notes,
                        "provider_id": int(provider_id),
                        "facility_id": int(facility_id),
                    }
                    if recall_date:
                        recall_entry["recall_date"] = recall_date.isoformat()
                    if recall_time is not None:
                        recall_entry["recall_time"] = recall_time
                    if recall_timeunit:
                        recall_entry["recall_timeunit"] = recall_timeunit
                    if recall_period:
                        recall_entry["recall_period"] = recall_period
                    if encounter_id:
                        recall_entry["encounter_id"] = int(encounter_id)
                    if send_email_reminder is not None:
                        recall_entry["send_email_reminder"] = send_email_reminder
                    if email_reminder_before is not None:
                        recall_entry["email_reminder_before"] = str(email_reminder_before)
                    if send_text_reminder is not None:
                        recall_entry["send_text_reminder"] = send_text_reminder
                    if text_reminder_before is not None:
                        recall_entry["text_reminder_before"] = str(text_reminder_before)

                    response = await client.post(f"/patients/{patient_id}/recalls", data=[recall_entry])
                    if response.get("recalls"):
                        reminder_info = ""
                        if send_email_reminder or send_text_reminder:
                            reminder_info = " Patient will receive automated reminders."
                        response["guidance"] = f"Recall for '{recall_type}' scheduled successfully.{reminder_info} Use manageAppointments() to schedule the actual appointment when due."
                    return strip_empty_values(response)
                    
                case "update":
                    missing = [k for k, v in {
                        "record_id": record_id,
                        "recall_type": recall_type,
                        "notes": notes,
                    }.items() if not v]
                    if missing:
                        return {
                            "error": f"Missing required fields for update: {', '.join(missing)}",
                            "guidance": "Use action='list' first to get current recall values (patient_recall_id, recall_type, notes), then pass all required fields with your changes."
                        }

                    update_data: Dict[str, Any] = {
                        "recall_type": recall_type,
                        "notes": notes,
                    }
                    if recall_date:
                        update_data["recall_date"] = recall_date.isoformat()
                    if recall_time is not None:
                        update_data["recall_time"] = recall_time
                    if recall_timeunit:
                        update_data["recall_timeunit"] = recall_timeunit
                    if recall_period:
                        update_data["recall_period"] = recall_period
                    if provider_id:
                        update_data["provider_id"] = int(provider_id)
                    if send_email_reminder is not None:
                        update_data["send_email_reminder"] = send_email_reminder
                    if email_reminder_before is not None:
                        update_data["email_reminder_before"] = str(email_reminder_before)
                    if send_text_reminder is not None:
                        update_data["send_text_reminder"] = send_text_reminder
                    if text_reminder_before is not None:
                        update_data["text_reminder_before"] = str(text_reminder_before)

                    response = await client.put(f"/patients/{patient_id}/recalls/{record_id}", data=update_data)
                    if response.get("recalls"):
                        response["guidance"] = f"Recall {record_id} updated successfully. Updated reminder settings are now active."
                    return strip_empty_values(response)
                    
                case "delete":
                    if not record_id:
                        return {
                            "error": "record_id required for deletion",
                            "guidance": "Use action='list' to find the recall record_id first."
                        }
                    
                    response = await client.delete(f"/patients/{patient_id}/recalls/{record_id}")
                    if response.get("code") == "0":
                        response["guidance"] = f"Recall {record_id} deleted successfully. Patient will no longer receive reminders for this recall."
                    return strip_empty_values(response)
                    
        except Exception as e:
            logger.error(f"Error in managePatientRecalls: {e}")
            return {
                "error": str(e),
                "guidance": f"Recall {action} failed. Ensure patient_id is valid and provider/facility IDs exist. Use getPracticeInfo() to verify IDs."
            }

@clinical_support_mcp.tool
@with_tool_metrics()
async def managePatientFiles(
    action: Literal["upload_photo", "delete_photo", "upload_id", "send_phr_invite"],
    patient_id: str,
    # Photo fields
    photo_file: Optional[str] = None,
    
    # ID document fields  
    id_file: Optional[str] = None,
    id_qualifier: Optional[Literal["military_id", "state_issued_id", "unique_system_id", "permanent_resident_card", "passport_id", "drivers_license_id", "social_security_number", "tribal_id", "other"]] = None,
    id_of_patient: Optional[str] = None,
    
    # PHR invite fields
    email: Optional[str] = None,
    rep_first_name: Optional[str] = None,
    rep_last_name: Optional[str] = None,
    
    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient files and documents.

    <usecase>
    Patient file and document management - upload patient photos, manage identity documents, 
    and send PHR (Personal Health Record) invitations. Handles the complete patient file workflow.
    </usecase>
    
    <instructions>
    Actions:
    - "upload_photo": Upload patient photo (requires photo_file path)
    - "delete_photo": Remove patient photo (requires only patient_id)
    - "upload_id": Upload identity document (requires id_file, id_qualifier)
    - "send_phr_invite": Send PHR portal invitation (requires email)
    
    ID Qualifiers: military_id, state_issued_id, drivers_license_id, passport_id, social_security_number, etc.
    File paths should be absolute paths to image/PDF files on the system.

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>

    Args:
        email: Standard email address format (local@domain.tld), required for "send_phr_invite".
    """
    auth = resolve_auth("managePatientFiles")

    if action == "send_phr_invite" and email:
        email, email_err = check_email(email)
        if email_err:
            return {
                "error": "One or more fields failed format validation",
                "field_errors": {"email": email_err},
                "guidance": "Fix the listed field(s) and retry. Email: local@domain.tld.",
            }

    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "upload_photo":
                    if not photo_file:
                        return {
                            "error": "photo_file path required",
                            "guidance": "Provide the file path to the patient photo to upload (JPG, PNG formats supported)."
                        }
                    
                    files = {"file": photo_file}
                    response = await client.post(f"/patients/{patient_id}/photo", files=files)
                    
                    if response.get("code") == "0":
                        response["guidance"] = "Patient photo uploaded successfully. The photo will now appear in the patient's profile for identification purposes."
                    else:
                        response["guidance"] = "Photo upload failed. Verify the file path exists and the file is a valid image format (JPG, PNG)."
                    
                    return strip_empty_values(response)
                    
                case "delete_photo":
                    response = await client.delete(f"/patients/{patient_id}/photo")
                    
                    if response.get("code") == "0":
                        response["guidance"] = "Patient photo deleted successfully. The patient profile will no longer display a photo."
                    else:
                        response["guidance"] = "Photo deletion failed. Verify the patient has an existing photo to delete."
                    
                    return strip_empty_values(response)
                    
                case "upload_id":
                    if not id_file or not id_qualifier:
                        return {
                            "error": "id_file and id_qualifier required",
                            "guidance": "Provide the file path to the ID document and specify the ID type (e.g., 'drivers_license_id', 'passport_id')."
                        }
                    
                    # Map qualifier to number
                    qualifier_map = {
                        "military_id": 1,
                        "state_issued_id": 2,
                        "unique_system_id": 3,
                        "permanent_resident_card": 4,
                        "passport_id": 5,
                        "drivers_license_id": 6,
                        "social_security_number": 7,
                        "tribal_id": 8,
                        "other": 99
                    }
                    
                    form_data = {
                        "id_qualifier": qualifier_map[id_qualifier]
                    }
                    
                    if id_of_patient:
                        form_data["id_of_patient"] = id_of_patient
                    
                    files = {"file": id_file}
                    
                    response = await client.post(f"/patients/{patient_id}/identity", data=form_data, files=files)
                    
                    if response.get("data"):
                        response["guidance"] = f"Identity document ({id_qualifier}) uploaded successfully. This document is now stored in the patient's secure file repository."
                    else:
                        response["guidance"] = "ID document upload failed. Verify the file path exists and the file is a valid image or PDF format."
                    
                    return strip_empty_values(response)
                    
                case "send_phr_invite":
                    if not email:
                        return {
                            "error": "email required for PHR invitation",
                            "guidance": "Provide the patient's email address to send the PHR portal invitation."
                        }
                    
                    invite_data = {"email": email}
                    if rep_first_name:
                        invite_data["rep_first_name"] = rep_first_name
                    if rep_last_name:
                        invite_data["rep_last_name"] = rep_last_name
                    
                    response = await client.post(f"/patients/{patient_id}/invitations", data=invite_data)
                    
                    if response.get("code") == "0":
                        response["guidance"] = f"PHR invitation sent successfully to {email}. Patient will receive an email with instructions to access their personal health record portal."
                    else:
                        response["guidance"] = "PHR invitation failed. Verify the email address is valid and the patient doesn't already have an active PHR account."
                    
                    return strip_empty_values(response)
                    
        except Exception as e:
            logger.error(f"Error in managePatientFiles: {e}")
            return {
                "error": str(e),
                "guidance": f"Patient file {action} failed. Check your file paths and parameters. Ensure files exist and are in supported formats."
            }

# A test's parameters (what it measures, its units and reference range) change
# when a practice edits its lab catalog, which is rare. Searching "TSH" costs
# one call plus one per match, and the API allows 100 a minute across every
# caller, so each test's parameters are fetched once an hour at most.
# Entries are keyed by the caller's credential as well as the record id: one
# process serves many practices, and two practices can both have a record R1.
_TEST_PARAMS_TTL = 3600.0
_test_params_cache: Dict[tuple[str, str], tuple[float, List[Dict[str, Any]]]] = {}
# One lock per entry, as CharmHealthAPIClient._shared_token_locks does for
# tokens, so concurrent searches that miss on the same test fetch it once.
_test_params_locks: Dict[tuple[str, str], asyncio.Lock] = {}

# How many matches get their parameters looked up in one search. The rest are
# returned with name and code only, and the response says so.
_MAX_DETAILED_MATCHES = 8


async def _test_params(client: Any, lab_record_id: str) -> Optional[List[Dict[str, Any]]]:
    """A test's parameters, or None when the API returned an error. A failure
    is not cached: stored, it would read as "measures nothing" for an hour."""
    key = (client.credential_key(), lab_record_id)
    hit = _test_params_cache.get(key)
    if hit and time.monotonic() - hit[0] < _TEST_PARAMS_TTL:
        return hit[1]
    async with _test_params_locks.setdefault(key, asyncio.Lock()):
        hit = _test_params_cache.get(key)
        if hit and time.monotonic() - hit[0] < _TEST_PARAMS_TTL:
            return hit[1]
        resp = await client.get(f"/labs/test/{lab_record_id}/parameters")
        if error := _api_error(resp):
            logger.warning(f"Lab test {lab_record_id} parameters lookup failed: {error}")
            return None
        params = (resp or {}).get("lab_test_params") or []
        now = time.monotonic()
        _drop_expired_test_params(now)
        _test_params_cache[key] = (now, params)
        return params


def _drop_expired_test_params(now: float) -> None:
    """Remove expired entries and their idle locks. A bearer-auth caller's key
    changes with each access token, so without this both dicts only grow."""
    for k in [k for k, (at, _) in _test_params_cache.items() if now - at >= _TEST_PARAMS_TTL]:
        del _test_params_cache[k]
    for k in [k for k, lock in _test_params_locks.items() if k not in _test_params_cache and not lock.locked()]:
        del _test_params_locks[k]


def _range_text(p: Dict[str, Any]) -> Optional[str]:
    lo, hi = p.get("ref_min"), p.get("ref_max")
    if lo not in (None, "") and hi not in (None, ""):
        return f"{lo}-{hi}"
    return p.get("ref_range") or p.get("param_ref_range") or None


def _catalog_option(t: Dict[str, Any], params: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """One catalog entry, with what a person needs to tell it from the
    entries around it: lab, test code, what it measures, and the reference range."""
    option: Dict[str, Any] = {
        "lab_name": t.get("lab_name"),
        "lab_id": t.get("lab_id"),
        "test_name": t.get("test_name"),
        "test_code": t.get("test_code") or None,
        "lab_record_id": t.get("lab_record_id"),
        # The order action's medical_record_id is the search result's test_id.
        "medical_record_id": t.get("test_id"),
    }
    if params is not None:
        option["measures"] = [{
            "name": p.get("param_name"),
            "loinc_code": p.get("loinc_code") or None,
            "unit": p.get("rec_unit") or None,
            "reference_range": _range_text(p),
        } for p in params]
    return option


def _catalog_duplicates(options: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Entries in the same lab that measure the same thing (same LOINC codes)
    but flag results differently (different reference ranges). Ordering either
    is a real choice; the duplicate is the practice's to clean up."""
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for o in options:
        loincs = tuple(sorted(m["loinc_code"] for m in o.get("measures") or [] if m.get("loinc_code")))
        if loincs:
            groups.setdefault((o.get("lab_id"), loincs), []).append(o)
    out = []
    for (lab_id, loincs), members in groups.items():
        # One range per LOINC code, in the key's sorted order, so two entries
        # that list the same analytes in a different order, or carry an extra
        # measure with no code, compare equal when every analyte agrees.
        ranges = {tuple({m["loinc_code"]: m.get("reference_range") for m in o["measures"]
                         if m.get("loinc_code")}[code] for code in loincs) for o in members}
        if len(members) > 1 and len(ranges) > 1:
            out.append({
                "lab_name": members[0].get("lab_name"),
                "loinc_codes": list(loincs),
                "lab_record_ids": [o.get("lab_record_id") for o in members],
                "reference_ranges": [", ".join(r or "?" for r in rr) for rr in sorted(ranges, key=str)],
            })
    return out


def _inverted_ranges(options: List[Dict[str, Any]], raw: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Reference ranges stored with the minimum above the maximum. No value
    falls inside one, so every result for that test would read as abnormal.
    The demo catalog has two: a TSH stored as 5.5-0.35 and one as 3.0-0.5."""
    out = []
    for o in options:
        for prm in raw.get(str(o.get("lab_record_id")), []):
            try:
                lo, hi = float(prm.get("ref_min")), float(prm.get("ref_max"))
            except (TypeError, ValueError):
                continue
            if lo > hi:
                out.append({"lab_name": o.get("lab_name"), "test_name": o.get("test_name"),
                            "lab_record_id": o.get("lab_record_id"), "measure": prm.get("param_name"),
                            "reference_range": _range_text(prm)})
    return out


def _scope_error(e: Union[Exception, str]) -> bool:
    text = str(e).lower()
    return "scope" in text or "401" in text or "403" in text or "unauthorized" in text


def _api_error(response: Any) -> Optional[str]:
    """The error CharmHealthAPIClient returned in place of a response.

    The client does not raise on an HTTP failure; it returns
    {"error": "HTTP 403: ..."}. Read as a success, that dict has none of the
    keys a lookup expects, and an empty answer looks like "nothing found"."""
    if isinstance(response, dict) and response.get("error"):
        return str(response["error"])
    return None


_CATALOG_ACTIONS = ("list_labs", "search_tests", "test_questions")
_CATALOG_SCOPE_GUIDANCE = ("The lab catalog needs the charmhealth.defaults.READ scope, and this token may not "
                           "carry it. Sign in again with that scope; until then, catalog values cannot be looked up.")


def _lab_lookup_failed(action: str, error: str) -> Dict[str, Any]:
    if action in _CATALOG_ACTIONS and _scope_error(error):
        return {"error": error, "guidance": _CATALOG_SCOPE_GUIDANCE}
    return {"error": error,
            "guidance": f"Lab {action} failed at the CharmHealth API, so this is not an empty result. "
                        "Try again; if it keeps failing, report the error."}


@clinical_support_mcp.tool(app=True)
@with_tool_metrics()
async def managePatientLabs(
    action: Literal["list", "get_details", "order", "list_orders", "list_labs", "search_tests", "test_questions"],
    # Common fields
    patient_id: Optional[str] = None,
    group_id: Optional[str] = None,
    lab_order_id: Optional[str] = None,

    # Listing fields
    reviewer_id: Optional[str] = None,
    status: Optional[int] = None,  # 0 or 2
    status_filter: Optional[int] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: Optional[int] = None,
    start_index: Optional[int] = None,
    no_of_records: Optional[int] = None,
    sort_by: Optional[Literal["DATE", "FULL_NAME"]] = None,
    is_ascending: Optional[bool] = None,

    # order fields
    facility_id: Optional[str] = None,
    enc_facility_id: Optional[str] = None,  # confirmed against the real API's request XML; not in the published docs
    encounter_id: Optional[str] = None,
    member_id: Optional[str] = None,
    ordered_date: Optional[date] = None,
    order_tests: Optional[Union[str, List[Dict[str, Any]]]] = None,
    lab_notes: Optional[str] = None,
    intra_office_notes: Optional[str] = None,
    specimen_collection_date: Optional[str] = None,
    specimen_additional_comments: Optional[str] = None,  # same as enc_facility_id: confirmed via XML, absent from published docs

    # catalog lookup fields
    test_name: Optional[str] = None,
    lab_name: Optional[str] = None,
    lab_record_id: Optional[str] = None,
    page: Optional[int] = None,

    response_format: Optional[Literal["concise", "detailed"]] = None,  # reserved for cortex; no behavior change yet (J13/CH-695)

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient laboratory results and orders.

    <usecase>
    Laboratory results management (list results, get detailed reports) and placing
    new lab orders. Lab results arrive automatically from integrated labs (LabCorp,
    Quest). For manual entry, use the CharmHealth web portal.
    </usecase>

    <instructions>
    Actions:
    - "list": Show lab results with filtering (optionally filter by patient_id, reviewer_id, status, date range)
    - "get_details": Get detailed lab report (requires group_id OR lab_order_id)
    - "order": Place a new lab order (patient_id required). Requires either
      encounter_id (derives the ordering provider/facility/date from that
      encounter) or both member_id and facility_id. order_tests is required and
      must be non-empty — a list of objects (or a JSON-encoded string of one),
      each with at least lab_id, lab_name, medical_record_id, and lab_record_id.
      Get those from "search_tests" — never guess or fabricate them; a bad id
      fails clean, not silently. Optionally: test_name,
      test_code, test_type, specimen_condition_temperature, specimen_type,
      z_segment_aoe_map per test. Optional order-level fields: ordered_date
      (defaults to today, ignored if encounter_id is set), lab_order_id (add these
      tests to an existing open order instead of creating a new one), lab_notes,
      intra_office_notes, specimen_collection_date, specimen_additional_comments.
    - "list_orders": Lab orders placed for a patient (requires patient_id), with
      whether each reached the lab. e_order_status is the lab's side:
      QUEUED (sent, not yet pulled by the lab), SUCCESS (the lab has it),
      EXCEPTION (sending failed at Charm), ERROR (the lab rejected it). The lab
      does not say why it rejected an order. order_status is the results side:
      0 pending, 1 partial, 2 completed.
    - "list_labs": The labs this practice orders from (lab_id, lab_name).
    - "search_tests": Find a test in the practice's lab catalog (requires
      test_name; optional lab_name, page). Each match comes back ready to
      order — lab_id, lab_name, lab_record_id, medical_record_id — plus what a
      person needs to tell matches apart: test_code, and under "measures" the
      LOINC code, unit and reference range of each thing it measures. Names
      repeat: one demo catalog has four entries called "TSH" in the same lab.
      When more than one match fits, show the person every option with those
      fields rather than picking by name. "catalog_duplicates" lists entries in
      the same lab that measure the same thing but have different reference
      ranges — the same result would be flagged differently depending on which
      is ordered, which is worth telling the practice about. "inverted_ranges"
      lists reference ranges stored with the minimum above the maximum; every
      result for such a test would read as abnormal.
    - "test_questions": The ask-at-order-entry questions a test needs answered
      before it can be ordered (requires lab_record_id). Answer them in the
      order's z_segment_aoe_map; an unanswered required question can get the
      order rejected by the lab.
    The catalog actions need the charmhealth.defaults.READ scope on the token.
    For detailed results: Use group_id for result groups or lab_order_id for specific orders
    Status codes: 0 for pending, 2 for final results

    List filters (in addition to API parameters):
    - status_filter: 0 (pending) or 2 (final). Omit entirely to return results of
      any status — that is the right default for a plain "labs"/"recent labs"
      question. Only pass one when the user asks for a specific status (e.g.
      "her signed labs", "any pending results").
    - from_date / to_date: e.g., from_date="2025-01-01", to_date="2025-12-31" (best-effort against common date fields)
    - limit: e.g., limit=50
    - start_index / no_of_records: the EHR paginates lab results server-side. A result
      carries list_truncated — when true more results exist than are shown here. Pass
      a higher start_index (the guidance gives the exact next value) to read the rest.

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.
    </instructions>

    Args:
        group_id: Identifies one lab result group, for "get_details" only — from this tool's own "list" output.
        lab_order_id: Identifies one lab order — either from this tool's own "list_orders" output, or to add tests to an existing open order on "order".
        lab_record_id: Identifies one catalog test entry, for "order"/"test_questions" only — from this tool's own "search_tests" output. Never a lab_order_id or group_id.
        encounter_id: Identifies the encounter a lab order is tied to — from manageEncounter()'s own output. Not interchangeable with the lab-specific ids above.
    """
    auth = resolve_auth("managePatientLabs")
    
    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "list":
                    params = {}
                    if reviewer_id:
                        params["reviewer_id"] = int(reviewer_id)
                    if patient_id:
                        params["patient_id"] = int(patient_id)
                    effective_status = status_filter if status_filter is not None else status
                    if effective_status is not None:
                        params["status"] = effective_status
                    if start_index:
                        params["start_index"] = start_index
                    if no_of_records:
                        params["no_of_records"] = no_of_records
                    if sort_by:
                        params["sort_by"] = sort_by
                    if is_ascending is not None:
                        params["is_ascending"] = is_ascending
                    
                    response = await client.get("/labs/results", params=params)
                    if (reason := read_failure(response)) is not None:
                        return failed_read_result("this patient's lab results", reason)

                    results = response.get("lab_results") or []
                    total_count = len(results)

                    wrappers = []
                    for r in results:
                        lab_date = (
                            (r or {}).get("date")
                            or (r or {}).get("result_date")
                            or (r or {}).get("collected_date")
                            or (r or {}).get("created_date")
                            or (r or {}).get("order_date")
                        )
                        wrappers.append({**(r or {}), "_orig": r, "lab_date": lab_date})

                    filtered_wrappers = wrappers
                    if from_date:
                        filtered_wrappers = filter_items(filtered_wrappers, {"lab_date": {"op": "gte", "value": from_date}})["items"]
                    if to_date:
                        filtered_wrappers = filter_items(filtered_wrappers, {"lab_date": {"op": "lte", "value": to_date}})["items"]

                    filtered_count = len(filtered_wrappers)
                    limited = filter_items(filtered_wrappers, filters=None, limit=limit)["items"] if limit is not None else filtered_wrappers

                    response["lab_results"] = [w.get("_orig", w) for w in limited]
                    response["total_count"] = total_count
                    response["filtered_count"] = filtered_count

                    result_count = len(response["lab_results"])
                    # fetchGroupLabListResults builds page_context itself (not the
                    # generic ReportSelectQuery engine, but the same shape) — has_more_page
                    # is a real bool computed from an authoritative total-row count
                    # (LabsAPIHandler.java: start_index + no_of_records - 1 <
                    # total_records_count), not a fetch-one-extra heuristic. Computed
                    # unconditionally so list_truncated is always present, even on an
                    # empty page (CH-2444 review).
                    truncated = set_list_truncated(
                        response, response, returned=result_count, fetched=filtered_count,
                    )
                    _api_has_more = page_has_more(response)
                    _limit_dropped = filtered_count > result_count
                    # The response's own page_context (what the EHR actually served),
                    # not the result_count after filtering/limit — Vibhu's review:
                    # computing the next start_index from result_count re-reads rows
                    # a limit or date filter already cut from this page.
                    _page_context = response.get("page_context") or {}

                    def _next_start_index() -> int:
                        # .get(..., default) only falls back when the key is absent — the EHR
                        # always sends an int today, but if it ever sent an explicit null,
                        # .get would return that None and int(None) would crash (Vibhu, PR #47).
                        _start = _page_context.get("start_index")
                        _count = _page_context.get("no_of_records")
                        start = int(_start) if _start is not None else (start_index or 0)
                        count = int(_count) if _count is not None else (no_of_records or total_count or 1)
                        return start + count

                    if result_count > 0:
                        if patient_id:
                            guidance = f"Showing {result_count} lab results on this page for patient {patient_id}. If there is a group_id, use action='get_details' with group_id to see detailed results. Otherwise, use action='get_details' with lab_order_id to see detailed results."
                        else:
                            guidance = f"Showing {result_count} lab results on this page. Use action='get_details' to see specific result details or filter by patient_id."
                        if truncated:
                            # build_truncation_warning's api_has_more branch always says
                            # "Pass page=N+1" — wrong here, this action's own paging params
                            # are start_index/no_of_records, not page. Suppress that branch
                            # (api_has_more=False) to keep only the generic WARNING +
                            # limit-drop text, then append the correct next-step ourselves.
                            guidance = build_truncation_warning(
                                guidance, "lab results", api_has_more=False,
                                limit_dropped=_limit_dropped, page=None,
                            )
                            if _api_has_more:
                                guidance += f" Pass start_index={_next_start_index()} to read the rest."
                        response["guidance"] = guidance
                    elif total_count == 0:
                        # Genuinely no raw rows on this page — build_empty_page_guidance's
                        # "page" wording doesn't apply (this action pages via start_index/
                        # no_of_records, not page), so this case needs no page-aware branch.
                        if effective_status is not None:
                            # A caller-supplied status (0 pending / 2 final) producing zero
                            # rows is easy to misread as "this patient has no lab results" —
                            # it only means none match THAT status; the other status may
                            # still have rows. Name it, so the agent retries instead of
                            # reporting a false negative (confirmed live: a patient whose
                            # only labs are unsigned returns this for status_filter=2).
                            other_status = 0 if effective_status == 2 else 2
                            response["guidance"] = (
                                f"No lab results with status={effective_status} found for this patient. "
                                "This does not mean the patient has no lab results — it means none match "
                                f"that status. Retry with status_filter={other_status}, or omit status_filter "
                                "entirely to see results of any status, before concluding there are none."
                            )
                        else:
                            response["guidance"] = "No lab results found matching the criteria. Check your filter parameters or patient_id."
                    elif filtered_count == 0:
                        # from_date/to_date emptied an otherwise non-empty page — paging
                        # forward (not build_empty_page_guidance's "try page=N+1") is the
                        # right next step, same as the truncated branch above (Vibhu's
                        # review: labs ignores `page`, so that wording misleads here too).
                        guidance = "No lab results on this page match the provided filters."
                        if _api_has_more:
                            guidance += f" More results exist — try start_index={_next_start_index()} in case they match there."
                        response["guidance"] = guidance
                    else:
                        # filtered_count > 0 but limit cut every remaining row.
                        response["guidance"] = (
                            f"{filtered_count} lab results on this page match the provided filters, but limit={limit} hid"
                            " all of them. Raise or remove limit to see them."
                        )

                    return app_result(strip_empty_values(response), "lab_list")
                    
                case "get_details":
                    if not group_id and not lab_order_id:
                        return {
                            "error": "Either group_id or lab_order_id required",
                            "guidance": "Provide group_id for result groups or lab_order_id for specific lab orders. Use action='list' to find these IDs."
                        }
                    
                    if group_id:
                        endpoint = f"/labs/results/{group_id}"
                    else:
                        endpoint = f"/labs/order/results/{lab_order_id}"
                    
                    response = await client.get(endpoint)
                    
                    if response.get("result_report"):
                        response["guidance"] = "Detailed lab results retrieved successfully. Review the test parameters and values for clinical interpretation."
                    else:
                        response["guidance"] = "Lab details not found. Verify the group_id or lab_order_id is correct using action='list' first."

                    return app_result(strip_empty_values(response), "lab_detail")

                case "order":
                    if not patient_id:
                        return {
                            "error": "patient_id required for order",
                            "guidance": "Provide the patient_id to order labs for."
                        }
                    if not encounter_id and not (member_id and facility_id):
                        return {
                            "error": "Either encounter_id, or both member_id and facility_id, are required for order",
                            "guidance": "Provide encounter_id to order from within a visit, or member_id + facility_id otherwise."
                        }
                    try:
                        order_tests_parsed = _parse_order_tests(order_tests)
                    except ValueError as e:
                        return {"error": str(e), "guidance": "Fix order_tests and try again."}
                    if not order_tests_parsed:
                        return {
                            "error": "order_tests is required and must be non-empty for order",
                            "guidance": "Provide at least one test with real lab_id/lab_name/medical_record_id/lab_record_id values — e.g. looked up in the CharmHealth web UI's Settings > Labs."
                        }
                    missing_fields = [
                        i for i, t in enumerate(order_tests_parsed)
                        if not all(t.get(k) for k in ("lab_id", "lab_name", "medical_record_id", "lab_record_id"))
                    ]
                    if missing_fields:
                        return {
                            "error": f"order_tests[{missing_fields[0]}] is missing one of lab_id/lab_name/medical_record_id/lab_record_id",
                            "guidance": "Every order_tests item needs all four — use real catalog values, not guessed or fabricated ones."
                        }

                    order_body: Dict[str, Any] = {
                        "encounter_id": encounter_id,
                        "member_id": member_id,
                        "facility_id": facility_id,
                        "enc_facility_id": enc_facility_id,
                        "ordered_date": ordered_date.isoformat() if ordered_date else None,
                        "lab_order_id": lab_order_id,
                        "lab_notes": lab_notes,
                        "intra_office_notes": intra_office_notes,
                        "specimen_collection_date": specimen_collection_date,
                        "specimen_additional_comments": specimen_additional_comments,
                        "order_tests": order_tests_parsed,
                    }
                    order_body = {k: v for k, v in order_body.items() if v is not None}

                    response = await client.post(f"/patients/{patient_id}/labs/order", data=order_body)
                    if isinstance(response, dict) and response.get("error"):
                        return {
                            "error": response["error"],
                            "guidance": "Could not place the lab order. Verify patient_id, the encounter/member/facility fields, and that every order_tests item has real catalog values."
                        }
                    # Real response is a bare JSON array of created/updated LAB_ORDER_ID
                    # values, wrapped under "lab_orders_list" — confirmed against
                    # LabsAPIBeanImpl.addLabOrder's OutputXMLFormat.
                    order_ids = response if isinstance(response, list) else (response or {}).get("lab_orders_list") or []
                    result = {"lab_order_ids": order_ids, "guidance": "Lab order placed." if order_ids else "Lab order call succeeded but returned no order IDs — verify against action='list'."}
                    return strip_empty_values(result)

                case "list_orders":
                    if not patient_id:
                        return {"error": "patient_id required for list_orders",
                                "guidance": "Give the patient whose orders to list."}
                    response = await client.get("/labs/orders", params={"patient_id": patient_id})
                    if error := _api_error(response):
                        return _lab_lookup_failed(action, error)
                    orders = [{
                        "lab_order_id": o.get("lab_order_id"),
                        "order_date": o.get("order_date"),
                        "lab_name": o.get("lab_name"),
                        "test_names": o.get("test_names") or [],
                        # Renamed: the API spells it eORDER_STATUS, the one
                        # upper-case key in an otherwise snake_case payload.
                        "e_order_status": o.get("eORDER_STATUS") or None,
                        "order_status": o.get("order_status"),
                        "order_ref_number": o.get("order_ref_number"),
                    } for o in (response or {}).get("lab_orders") or []]
                    return strip_empty_values({
                        "lab_orders": orders,
                        "guidance": (f"{len(orders)} lab order(s). e_order_status SUCCESS means the lab has it; "
                                     "ERROR means the lab rejected it." if orders else "No lab orders for this patient."),
                    })

                case "list_labs":
                    response = await client.get("/labs/search", params={"per_page": 200})
                    if error := _api_error(response):
                        return _lab_lookup_failed(action, error)
                    labs = [{"lab_id": l.get("lab_id"), "lab_name": l.get("lab_name")}
                            for l in (response or {}).get("labs") or []]
                    return strip_empty_values({
                        "labs": labs,
                        "guidance": (f"{len(labs)} labs. Use action='search_tests' with test_name to find a test."
                                     if labs else "This practice has no labs set up."),
                    })

                case "search_tests":
                    if not test_name:
                        return {"error": "test_name required for search_tests",
                                "guidance": "Give the test's name as a clinician would say it, e.g. 'TSH'."}
                    params: Dict[str, Any] = {"test_name": test_name}
                    if lab_name:
                        params["lab_name"] = lab_name
                    if page:
                        params["page"] = page
                    response = await client.get("/labs/tests/search", params=params)
                    if error := _api_error(response):
                        return _lab_lookup_failed(action, error)
                    matches = (response or {}).get("lab_tests") or []
                    options = []
                    raw_params: Dict[str, List[Dict[str, Any]]] = {}
                    lookup_failed = 0
                    for i, t in enumerate(matches):
                        detail = None
                        if i < _MAX_DETAILED_MATCHES and t.get("lab_record_id"):
                            detail = await _test_params(client, str(t["lab_record_id"]))
                            if detail is None:
                                lookup_failed += 1
                        if detail is not None:
                            raw_params[str(t["lab_record_id"])] = detail
                        options.append(_catalog_option(t, detail))
                    omitted = max(0, len(matches) - _MAX_DETAILED_MATCHES)
                    duplicates = _catalog_duplicates(options)
                    inverted = _inverted_ranges(options, raw_params)
                    if not options:
                        guidance = f"No test matching '{test_name}' in this practice's catalog."
                    elif len(options) == 1:
                        guidance = "One match. Check its reference range and code before ordering."
                    else:
                        guidance = (f"{len(options)} matches. Show the person every option with its lab, test code, "
                                    "what it measures and reference range; do not pick by name.")
                    if omitted:
                        guidance += f" Only the first {_MAX_DETAILED_MATCHES} have measures looked up; {omitted} more are listed by name and code only — narrow with lab_name."
                    if lookup_failed:
                        guidance += (f" Measures could not be looked up for {lookup_failed} match(es) because the API "
                                     "returned an error; their reference ranges are unknown, so check them before ordering.")
                    if duplicates:
                        guidance += " Some entries measure the same thing with different reference ranges — see catalog_duplicates."
                    if inverted:
                        guidance += (" Some reference ranges are stored with the minimum above the maximum, so every result "
                                     "would read as abnormal — see inverted_ranges.")
                    return strip_empty_values({
                        "lab_tests": options,
                        "catalog_duplicates": duplicates,
                        "inverted_ranges": inverted,
                        "details_omitted": omitted,
                        "guidance": guidance,
                    })

                case "test_questions":
                    if not lab_record_id:
                        return {"error": "lab_record_id required for test_questions",
                                "guidance": "Use action='search_tests' to find the test's lab_record_id."}
                    response = await client.get(f"/labs/tests/{lab_record_id}/ask_at_order_entry")
                    if error := _api_error(response):
                        return _lab_lookup_failed(action, error)
                    questions = (response or {}).get("ask_at_order_entry") or []
                    return strip_empty_values({
                        "questions": questions,
                        "guidance": (f"{len(questions)} question(s) to answer in z_segment_aoe_map before ordering."
                                     if questions else "This test asks nothing at order entry."),
                    })

        except Exception as e:
            logger.error(f"Error in managePatientLabs: {e}")
            if action in _CATALOG_ACTIONS and _scope_error(e):
                return {"error": str(e), "guidance": _CATALOG_SCOPE_GUIDANCE}
            return {
                "error": str(e),
                "guidance": f"Lab {action} failed. Check your parameters and ensure IDs are valid. Use action='list' to find correct group_id or lab_order_id values."
            }
