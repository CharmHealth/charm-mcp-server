from fastmcp import FastMCP, Context
from common.auth import resolve_auth
from typing import Optional, List, Dict, Any, Literal, Union
from datetime import date, timedelta
from api import CharmHealthAPIClient
from common.utils import build_empty_page_guidance, strip_empty_values
from common.update_merge import log_merge, merge_update
import json
import logging
from telemetry import telemetry, with_tool_metrics

logger = logging.getLogger(__name__)

billing_mcp = FastMCP(name="CharmHealth Billing MCP Server")


def _inferred_page_full_notice(guidance: str, item_name: str, page: Optional[int]) -> str:
    """Hedge, not warn — for the two billing endpoints with no page_context at all.

    build_truncation_warning() states "more X exist" as fact, which is right when
    page_context.has_more_page actually said so. Here list_truncated is inferred purely
    from "the page came back full" — a real possibility, not a reported one. A patient
    whose invoice count lands exactly on a page boundary would otherwise be told more
    invoices exist when there are none (review finding on PR #51).
    """
    sep = "" if guidance.rstrip().endswith((".", "!", "?")) else "."
    return (
        f"{guidance.rstrip()}{sep} This page is full, so more {item_name} may exist —"
        f" check page={(page or 1) + 1} to see."
    )


@billing_mcp.tool
@with_tool_metrics()
async def managePatientBilling(
    action: Literal["get_balance", "list_invoices", "get_receipts", "send_balance_reminder"],
    patient_id: str,

    # Listing fields (list_invoices, get_receipts)
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    per_page: Optional[int] = None,
    page: Optional[int] = None,
    facility_id: Optional[str] = None,   # accepted by get_balance/list_invoices/get_receipts; omit for "all facilities"

    # send_balance_reminder fields
    reminder_message: Optional[str] = None,
    send_via: Optional[Literal["email", "phr", "sms"]] = "email",

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient billing: balance, invoices, receipts, and balance reminders.

    <usecase>
    Patient-facing billing operations for front-desk and patient-outreach workflows —
    checking what a patient owes, reviewing their invoices and receipts, and sending
    them a reminder about an outstanding balance.
    </usecase>

    <instructions>
    Actions:
    - "get_balance": Get a patient's current balance, including unapplied credit and a
      per-invoice breakdown (requires patient_id).
    - "list_invoices": List a patient's invoices (requires patient_id; optionally filter
      by start_date, end_date, per_page, page). The EHR has no explicit "more pages
      exist" signal for invoices — list_truncated is an inference (a full page may mean
      more exist, not a guarantee) rather than a reported fact. per_page is capped at 100
      server-side.
    - "get_receipts": List a patient's receipts/payments on file (requires patient_id;
      optionally filter by start_date, end_date, page). per_page has no effect here — the
      EHR hardcodes 100 receipts per page. Same list_truncated inference caveat as
      list_invoices.
    - "send_balance_reminder": Send the patient a reminder about their outstanding
      balance (requires patient_id). This is a mutation — expect it to be gated for
      confirmation before it sends. send_via picks the delivery channel — "email"
      (default), "phr" (patient portal), or "sms". Exactly one channel is attempted
      per call; call again with a different send_via to try another channel.
      reminder_message becomes the message body sent to the patient.

    When required parameters are missing, ask the user to provide the specific values
    rather than proceeding with defaults or auto-generated values.
    </instructions>
    """
    auth = resolve_auth("managePatientBilling")

    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:

                case "get_balance":
                    if not patient_id:
                        return {
                            "error": "patient_id required for get_balance",
                            "guidance": "Provide the patient_id to check their balance."
                        }

                    # /patients/{id}/billing/balances (the "detail" variant, with a
                    # per-invoice breakdown) returns HTTP 404 "Invalid URL Passed" against
                    # the live sandbox — confirmed with and without facility_id, so it's
                    # not a missing-param issue, the route itself isn't reachable here.
                    # Switched to /patients/{id}/balance (BillingReportsAPI.fetchPatientBalance)
                    # instead — confirmed live. Trade-off: no per-invoice breakdown field
                    # (use list_invoices for that), but it actually works.
                    balance_params: Dict[str, Any] = {}
                    if facility_id:
                        balance_params["facility_id"] = facility_id
                    response = await client.get(
                        f"/patients/{patient_id}/balance",
                        params=balance_params
                    )

                    # Real field, confirmed against BillingReportsAPI.fetchPatientBalance:
                    # "total_balance_due" (plus patient_balance_due/insurance_balance_due).
                    total_due = response.get("total_balance_due")
                    if total_due is not None:
                        response["guidance"] = (
                            f"Patient balance retrieved (total due: {total_due}). "
                            "Use send_balance_reminder to notify the patient, or "
                            "list_invoices for a breakdown of individual invoices. "
                        )
                    elif response.get("error"):
                        response["guidance"] = "Could not retrieve balance. Verify patient_id is correct."
                    else:
                        response["guidance"] = "No outstanding balance found for this patient."

                    return strip_empty_values(response)

                case "list_invoices":
                    if not patient_id:
                        return {
                            "error": "patient_id required for list_invoices",
                            "guidance": "Provide the patient_id to list their invoices."
                        }

                    # Confirmed against InvoicesAPI.fetchInvoices: the real query params are
                    # from_date/to_date (not start_date/end_date), and both are effectively
                    # required — fetchInvoices passes them straight into date-parsing with no
                    # null-safe fallback, so omitting either throws "Mandatory parameters
                    # missing" before any results come back. Defaulting to the trailing year
                    # matches the API's own default assumption (limit_one_year=true).
                    #
                    # CH-2315: the route (APIRequestByGet.xml:1191-1207) does NOT declare
                    # page/per_page at all — its real paging params are start_index (1-based
                    # row offset) and count (page size, server-capped at 100,
                    # InvoicesAPI.java noOfObjects). Sending page/per_page as query params
                    # (as this code did before) is silently dropped by the route — page=2
                    # was a no-op that always returned the same first page. Translate here so
                    # the tool's own page/per_page interface (consistent with every other
                    # CH-2315 call site) actually reaches the EHR as start_index/count.
                    effective_per_page = min(per_page, 100) if per_page else 100
                    params: Dict[str, Any] = {
                        "patient_id": patient_id,
                        "from_date": (start_date or date.today() - timedelta(days=365)).isoformat(),
                        "to_date": (end_date or date.today()).isoformat(),
                    }
                    if facility_id:
                        params["facility_id"] = facility_id
                    # Always sent, not just when the caller passes per_page explicitly —
                    # start_index below assumes effective_per_page as the stride regardless.
                    # Omitting count whenever per_page is None let the EHR fall back to its
                    # own default page size (unknown, not necessarily 100) while start_index
                    # kept assuming 100, silently skipping or repeating rows between the two
                    # (review finding on PR #51).
                    params["count"] = effective_per_page
                    if page:
                        params["start_index"] = (page - 1) * effective_per_page + 1

                    # InvoicesAPI.fetchInvoices returns a bare JSON array, not
                    # {"invoices": [...]} — response.get(...) would crash with
                    # AttributeError on every call since a list has no .get().
                    # An error, though, still comes back as a dict ({"error": ...}
                    # from CharmHealthAPIClient's own exception handling).
                    response = await client.get("/invoices", params=params)
                    if isinstance(response, dict) and response.get("error"):
                        return {
                            "error": response["error"],
                            "guidance": "Could not retrieve invoices. Verify patient_id is correct."
                        }
                    invoices = response if isinstance(response, list) else []
                    result: Dict[str, Any] = {"invoices": invoices, "total_count": len(invoices)}

                    # No page_context here — fetchInvoices returns the bare array and
                    # nothing else, so there is no EHR-reported completion signal to
                    # pass through (set_list_truncated()/page_has_more() assume a
                    # page_context this endpoint never sends; not used here for that
                    # reason). list_truncated is therefore INFERRED, not reported: a
                    # full page (== what was asked for) means more MAY exist, not that
                    # they definitely do — the classic ambiguity of offset pagination
                    # with no total count. Documented rather than silently approximated.
                    api_has_more = len(invoices) > 0 and len(invoices) >= effective_per_page
                    result["list_truncated"] = api_has_more

                    if invoices:
                        guidance = (
                            f"Showing {len(invoices)} invoice(s) on this page for this patient. "
                            "Use send_balance_reminder to notify the patient."
                        )
                        if api_has_more:
                            guidance = _inferred_page_full_notice(guidance, "invoices", page)
                    else:
                        guidance = build_empty_page_guidance(
                            "invoices", total_count=0, filtered_count=0, page=page,
                            api_has_more=False, limit=None,
                            none_documented_msg="No invoices found matching the filters.",
                        )
                    result["guidance"] = guidance

                    return strip_empty_values(result)

                case "get_receipts":
                    if not patient_id:
                        return {
                            "error": "patient_id required for get_receipts",
                            "guidance": "Provide the patient_id to list their receipts."
                        }

                    # Same real date-param names/requiredness as list_invoices. Paging
                    # differs, though: ReceiptsAPI.fetchReceipts (confirmed against its
                    # route def + bean signature) takes only start_index (1-based row
                    # offset) — page size is hardcoded to 100 in the bean call itself,
                    # with no count/per_page parameter declared at all. per_page is kept
                    # in this tool's signature for consistency with list_invoices, but it
                    # has NO effect here; sending it was always a no-op, same as the
                    # page/per_page-as-query-params bug fixed in list_invoices above.
                    RECEIPTS_PAGE_SIZE = 100
                    params = {
                        "patient_id": patient_id,
                        "from_date": (start_date or date.today() - timedelta(days=365)).isoformat(),
                        "to_date": (end_date or date.today()).isoformat(),
                    }
                    if facility_id:
                        params["facility_id"] = facility_id
                    if page:
                        params["start_index"] = (page - 1) * RECEIPTS_PAGE_SIZE + 1

                    # ReceiptsAPI.fetchReceipts also returns a bare JSON array —
                    # same shape as /invoices, same crash risk.
                    response = await client.get("/receipts", params=params)
                    if isinstance(response, dict) and response.get("error"):
                        return {
                            "error": response["error"],
                            "guidance": "Could not retrieve receipts. Verify patient_id is correct."
                        }
                    receipts = response if isinstance(response, list) else []
                    result = {"receipts": receipts, "total_count": len(receipts)}

                    # Same inference caveat as list_invoices — no page_context, no
                    # EHR-reported completion signal. A full page (== the hardcoded
                    # 100-row size) means more MAY exist, not that they definitely do.
                    api_has_more = len(receipts) > 0 and len(receipts) >= RECEIPTS_PAGE_SIZE
                    result["list_truncated"] = api_has_more

                    if receipts:
                        guidance = f"Showing {len(receipts)} receipt(s) on this page for this patient."
                        if api_has_more:
                            guidance = _inferred_page_full_notice(guidance, "receipts", page)
                    else:
                        guidance = build_empty_page_guidance(
                            "receipts", total_count=0, filtered_count=0, page=page,
                            api_has_more=False, limit=None,
                            none_documented_msg="No receipts found matching the filters.",
                        )
                    result["guidance"] = guidance

                    return strip_empty_values(result)

                case "send_balance_reminder":
                    if not patient_id:
                        return {
                            "error": "patient_id required for send_balance_reminder",
                            "guidance": "Provide the patient_id to send a balance reminder."
                        }

                    # Statement-send endpoint, confirmed with Vibhu: {id} is the
                    # patient_id, not a separately-generated statement_id — there's
                    # no statement-listing/creation step to do first.
                    #
                    # The real API dispatches by *presence* of one of these three
                    # top-level keys — email_configuration/phr_configuration/
                    # text_message_configuration — not a flat "message" field, and
                    # exactly one is sent per call (matching send_via). Everything
                    # else in each channel's config (sender info, locale, practice
                    # details) is filled in automatically server-side; invoices,
                    # send_to_guarantor, and send_payment_link are deliberately
                    # left out here — advanced/RCM-adjacent fields out of scope for
                    # this Receptionist-facing action.
                    _CONFIG_KEY = {
                        "email": "email_configuration",
                        "phr": "phr_configuration",
                        "sms": "text_message_configuration",
                    }
                    _SUCCESS_MODE = {
                        "email": "EMAIL",
                        "phr": "PHR",
                        "sms": "TEXT_MESSAGE",
                    }
                    channel = send_via or "email"
                    channel_config: Dict[str, Any] = {}
                    if reminder_message:
                        channel_config["content"] = reminder_message

                    # Real API binds "send_configuration" as a named request PARAMETER
                    # (<param type="JSONObject">), not a raw JSON body (<inputstream>) —
                    # confirmed against the actual EHR frontend (billing_invoice.js
                    # formSendStatementData), which posts a form field named
                    # "send_configuration" whose value is a JSON string, not a nested
                    # JSON body key. BillingSendStatementManager.sendPatientStatement
                    # then reads email_configuration/phr_configuration/text_message_configuration
                    # out of that parsed object.
                    send_data: Dict[str, Any] = {
                        "send_configuration": json.dumps({_CONFIG_KEY[channel]: channel_config})
                    }

                    response = await client.post_form(
                        f"/billing/statements/{patient_id}/send",
                        data=send_data
                    )

                    successful_modes = response.get("successful_delivery_modes") or []
                    if _SUCCESS_MODE[channel] in successful_modes:
                        response["guidance"] = f"Balance reminder sent to the patient via {channel}."
                    else:
                        response["error"] = f"Sending the balance reminder via {channel} failed."
                        response["guidance"] = (
                            f"Sending the balance reminder via {channel} failed. Verify patient_id is "
                            f"correct and the patient has a valid {channel} contact on file, then try "
                            f"again — optionally with a different send_via."
                        )

                    return strip_empty_values(response)

        except Exception as e:
            logger.error(f"Error in managePatientBilling: {e}")
            return {
                "error": str(e),
                "guidance": f"Failed to {action} for patient billing. Verify patient_id and other "
                            "required fields are correct."
            }


# Place-of-service codes CH-489 documents as legal: 01-62, 65, 71, 72, 81, 99.
_VALID_PLACE_OF_SERVICE = {str(n).zfill(2) for n in range(1, 63)} | {"65", "71", "72", "81", "99"}


def _parse_diagnosis_ids(text: str) -> List[str]:
    """Diagnosis ids from a JSON array string or a comma-separated string.

    Used for the caller's `related_diagnosis_ids` and for the same field in
    the procedures read, so a comma-separated value from either isn't lost.
    A Python-repr list ("['d1', 'd2']") isn't valid JSON because of its single
    quotes, so the outer brackets and quote characters are stripped before the
    comma-split. Otherwise it would turn into mangled entries like "['d1'"
    (PR #22 review, Vibhu, 2026-10-06).
    """
    try:
        decoded = json.loads(text)
    except json.JSONDecodeError:
        decoded = None
    if isinstance(decoded, list):
        return decoded
    stripped = text.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        stripped = stripped[1:-1]
    return [d.strip().strip("'\"") for d in stripped.split(",") if d.strip().strip("'\"")]


def _procedure_carry_over(p: Dict[str, Any]) -> Dict[str, Any]:
    """Map a procedure from the encounter's procedure list to the update's fields.

    `InvoicesAPIUtil.addOrUpdateCPTRows` rewrites the whole procedure on update
    (CH-2274). It fails without the code, charge or quantity. It sets the
    modifiers, place of service and claim comments to empty when they aren't
    sent, and deletes every linked diagnosis before adding back the ones sent.
    So all of those are carried over, plus the flag that keeps the diagnoses'
    order.

    The date of service can't be carried: the list doesn't return it, and an
    update without `cpt_date` resets it to the encounter's date.
    """
    def text(key: str) -> Optional[str]:
        v = p.get(key)
        return str(v) if v is not None and str(v).strip() else None

    dx_ids = p.get("related_diagnosis_ids")
    dx_ids = _parse_diagnosis_ids(dx_ids) if isinstance(dx_ids, str) else dx_ids
    dx_ids = [str(d) for d in dx_ids if str(d).strip()] if isinstance(dx_ids, list) else []

    return {
        "code_id": text("code_id"),
        "item_charge": text("item_charge"),
        "item_quantity": text("item_quantity"),
        "modifier_1": text("modifier_1"),
        "modifier_2": text("modifier_2"),
        "modifier_3": text("modifier_3"),
        "modifier_4": text("modifier_4"),
        "place_of_service": text("place_of_service"),
        "claim_comments": text("claim_comments"),
        "related_diagnosis_ids": dx_ids or None,
        "is_cpt_level_dx_ordering_available": True if str(p.get("is_cpt_level_dx_ordering_available")).strip().casefold() in {"true", "1"} else None,
    }


@billing_mcp.tool
@with_tool_metrics()
async def manageEncounterProcedures(
    action: Literal["list", "add", "update", "delete"],
    patient_id: str,
    encounter_id: str,

    # add/update fields
    code_id: Optional[str] = None,  # from getPracticeInfo(info_type="procedure_codes")
    item_charge: Optional[float] = None,
    item_quantity: Optional[int] = None,  # defaults to 1 on add; on update, omitted means "leave unchanged"
    modifier_1: Optional[str] = None,
    modifier_2: Optional[str] = None,
    modifier_3: Optional[str] = None,
    modifier_4: Optional[str] = None,
    place_of_service: Optional[str] = None,  # defaults to "11" (Office) on add; on update, omitted means "leave unchanged"
    related_diagnosis_ids: Optional[Union[str, List[str]]] = None,  # diagnosis IDs from the encounter — comma-separated string or a native array
    claim_comments: Optional[str] = None,
    skip_invoice_check: Optional[bool] = False,

    # update/delete fields
    consultation_cpt_map_id: Optional[str] = None,

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Attach, update, remove, or list billing-grade CPT/HCPCS procedures on an encounter.

    <usecase>
    Per-encounter procedure coding — attaching a CPT code (with modifiers, place of service,
    and linked diagnoses) to an encounter so it's billable, not just narrative text in the
    chart note. Look up code_id first with getPracticeInfo(info_type="procedure_codes").
    </usecase>

    <instructions>
    Actions:
    - "list": List procedures already attached to an encounter (requires patient_id, encounter_id).
    - "add": Attach a new procedure to the encounter (requires patient_id, encounter_id, code_id,
      item_charge). item_quantity defaults to 1. place_of_service defaults to "11" (Office) —
      valid values are "01"-"62", "65", "71", "72", "81", "99". modifier_1-4 and
      related_diagnosis_ids (a comma-separated string or a native array of diagnosis IDs)
      is optional.
    - "update": Modify an already-attached procedure (requires patient_id, encounter_id,
      consultation_cpt_map_id — the ID returned by "list"/"add" — plus whichever fields are
      changing). The tool reads the procedure first, so fields you don't pass keep their
      current values, including modifiers, place of service, claim comments and linked
      diagnoses. A field can't be cleared through this tool. The date of service is the
      one exception: the EHR resets it to the encounter's date on every update.
    - "delete": Remove a procedure from the encounter (requires patient_id, encounter_id,
      consultation_cpt_map_id).

    If an invoice has already been generated for this encounter, add/update is rejected —
    the response will say so. Pass skip_invoice_check=True only if the caller explicitly
    intends to modify billed procedures after invoicing.

    When required parameters are missing, ask the user to provide the specific values rather
    than proceeding with defaults or auto-generated values.
    </instructions>
    """
    auth = resolve_auth("manageEncounterProcedures")

    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:

                case "list":
                    if not patient_id or not encounter_id:
                        return {
                            "error": "patient_id and encounter_id required for list",
                            "guidance": "Provide both patient_id and encounter_id to list procedures on the encounter."
                        }

                    # GET /patients/{pid}/encounters/{eid}/procedures (InvoicesAPI.getCPTsForEncounter)
                    # — confirmed against APIRequestByGet.xml + InvoicesAPIUtil.fetchCPTsForEncounterInJSON.
                    #
                    # CH-2315: deliberately not paginated. getCPTsForEncounter takes only
                    # patient_id/encounter_id — no page/count/range param exists in the route,
                    # the bean, or getCPTsForEncounterSQ's underlying SelectQuery (no setRange()
                    # call anywhere in that path, confirmed against InvoicesAPIUtil.java). One
                    # encounter's billed procedures is inherently small and bounded, unlike a
                    # growing patient-wide list — same bucket as managePatientVitals/
                    # managePatientDiagnoses. No list_truncated here is correct, not a gap.
                    response = await client.get(f"/patients/{patient_id}/encounters/{encounter_id}/procedures")
                    if isinstance(response, dict) and response.get("error"):
                        return {
                            "error": response["error"],
                            "guidance": "Could not list procedures. Verify patient_id and encounter_id are correct."
                        }
                    procedures = response.get("procedures") or []
                    result = {"procedures": procedures, "total_count": len(procedures)}

                    if procedures:
                        result["guidance"] = f"Found {len(procedures)} procedure(s) on this encounter. Use consultation_cpt_map_id with action='update' or 'delete'."
                    else:
                        result["guidance"] = "No procedures attached to this encounter yet. Use action='add' with a code_id from getPracticeInfo(info_type='procedure_codes')."

                    return strip_empty_values(result)

                case "add" | "update":
                    if not patient_id or not encounter_id:
                        return {
                            "error": "patient_id and encounter_id required",
                            "guidance": f"Provide both patient_id and encounter_id to {action} a procedure."
                        }
                    if action == "add" and not code_id:
                        return {
                            "error": "code_id required for add",
                            "guidance": "Look up code_id with getPracticeInfo(info_type='procedure_codes'), then retry."
                        }
                    if action == "add" and item_charge is None:
                        return {
                            "error": "item_charge required for add",
                            "guidance": "Provide item_charge (the practice's real API requires it explicitly — it does not fall back to the catalog's default charge)."
                        }
                    if action == "update" and not consultation_cpt_map_id:
                        return {
                            "error": "consultation_cpt_map_id required for update",
                            "guidance": "Use action='list' first to find the consultation_cpt_map_id of the procedure to update."
                        }
                    pos = place_of_service if place_of_service is not None else ("11" if action == "add" else None)
                    if pos is not None and pos not in _VALID_PLACE_OF_SERVICE:
                        return {
                            "error": f"Invalid place_of_service: {pos}",
                            "guidance": "place_of_service must be one of \"01\"-\"62\", \"65\", \"71\", \"72\", \"81\", \"99\"."
                        }

                    # Accept a native array directly (e.g. diagnosis IDs fetched from
                    # manageDiagnoses(action='list')) or a JSON-encoded array string,
                    # falling back to the documented comma-separated string. Callers
                    # sending a native list against a str-only param get rejected at
                    # the protocol layer before this code ever runs — same pitfall
                    # as create_template's `questions` (see CLAUDE.md).
                    if isinstance(related_diagnosis_ids, str):
                        related_diagnosis_ids = _parse_diagnosis_ids(related_diagnosis_ids)
                    elif related_diagnosis_ids is not None and not isinstance(related_diagnosis_ids, list):
                        return {
                            "error": "related_diagnosis_ids must be a comma-separated string or an array of diagnosis IDs",
                            "guidance": "Pass related_diagnosis_ids as e.g. [\"d1\", \"d2\"] or \"d1,d2\"."
                        }

                    # On "add", missing item_quantity/place_of_service take their real
                    # defaults (1 / "11"). On "update", a field the caller didn't pass is
                    # left out of the body entirely rather than reverting to those
                    # defaults — sending them unconditionally used to silently overwrite
                    # values the caller never touched (PR #22 review).
                    procedure_item: Dict[str, Any] = {}
                    if item_quantity is not None:
                        procedure_item["item_quantity"] = item_quantity
                    elif action == "add":
                        procedure_item["item_quantity"] = 1
                    if pos is not None:
                        procedure_item["place_of_service"] = pos
                    if code_id:
                        procedure_item["code_id"] = code_id
                    if item_charge is not None:
                        procedure_item["item_charge"] = item_charge
                    if modifier_1:
                        procedure_item["modifier_1"] = modifier_1
                    if modifier_2:
                        procedure_item["modifier_2"] = modifier_2
                    if modifier_3:
                        procedure_item["modifier_3"] = modifier_3
                    if modifier_4:
                        procedure_item["modifier_4"] = modifier_4
                    if claim_comments:
                        procedure_item["claim_comments"] = claim_comments
                    if related_diagnosis_ids:
                        procedure_item["related_diagnosis_ids"] = [
                            str(d).strip() for d in related_diagnosis_ids if str(d).strip()
                        ]
                    if action == "update":
                        procedure_item["consultation_cpt_map_id"] = consultation_cpt_map_id
                    if skip_invoice_check:
                        procedure_item["skip_invoice_check"] = True

                    if action == "update":
                        # The EHR rewrites the whole procedure on update (CH-2274).
                        # Find it on the encounter and carry over what the
                        # caller didn't send.
                        current_resp = await client.get(f"/patients/{patient_id}/encounters/{encounter_id}/procedures")
                        current_proc = None
                        if isinstance(current_resp, dict) and not current_resp.get("error"):
                            current_proc = next(
                                (
                                    p for p in current_resp.get("procedures") or []
                                    if isinstance(p, dict) and str(p.get("consultation_cpt_map_id")) == str(consultation_cpt_map_id)
                                ),
                                None,
                            )
                        if current_proc is None:
                            return {
                                "error": f"Procedure {consultation_cpt_map_id} not found on encounter {encounter_id}; nothing was changed.",
                                "guidance": "Use action='list' to find the consultation_cpt_map_id of the procedure to update.",
                            }
                        caller_item = procedure_item
                        procedure_item, carried = merge_update(_procedure_carry_over(current_proc), caller_item)
                        missing = [k for k in ("code_id", "item_charge", "item_quantity") if procedure_item.get(k) is None]
                        if missing:
                            return {
                                "error": f"Procedure {consultation_cpt_map_id} has no current value for {', '.join(missing)}, and the call didn't pass one; nothing was changed.",
                                "guidance": f"Pass {', '.join(missing)} explicitly.",
                            }
                        log_merge(logger, "manageEncounterProcedures", consultation_cpt_map_id, caller_item, carried)

                    # POST body is a batch envelope — {"procedures": [...]} — even for a
                    # single procedure. Confirmed against InvoicesAPIUtil.addOrUpdateCPTsForEncounter,
                    # which does inputStream.optJSONArray("procedures") and NPEs on a flat body.
                    # consultation_cpt_map_id presence/absence in each item (not a URL/action
                    # distinction) is what the real API uses to tell add from update.
                    response = await client.post(
                        f"/patients/{patient_id}/encounters/{encounter_id}/procedures",
                        data={"procedures": [procedure_item]}
                    )

                    if isinstance(response, dict) and response.get("error"):
                        error_msg = str(response["error"])
                        guidance = f"Failed to {action} the procedure. Verify code_id and consultation_cpt_map_id (if updating) are correct."
                        if "invoice" in error_msg.lower():
                            guidance = "An invoice has already been generated for this encounter, so its procedures are locked. Modifying billed charges after invoicing needs an explicit decision from the practice — surface this to the user rather than retrying on your own."
                        return {"error": error_msg, "guidance": guidance}

                    procedures = response.get("procedures") if isinstance(response, dict) else None
                    result = {"procedures": procedures or []}

                    # Surface the affected row's consultation_cpt_map_id as its own
                    # top-level field rather than leaving the caller to pull it out of
                    # `procedures` by position. On update it's already known — the
                    # caller supplied it, no response-shape guessing involved. On add
                    # it's only safe to report when the API echoed back a single new
                    # row; if it instead returns the encounter's full procedure list
                    # (undocumented either way), procedures[0] isn't reliably the new
                    # one, so the field is left out rather than risk a caller (e.g.
                    # cortex's add→delete Undo) silently targeting the wrong billing
                    # line (PR #22 review, Vibhu, 2026-10-05).
                    if action == "update":
                        result["consultation_cpt_map_id"] = consultation_cpt_map_id
                    elif isinstance(procedures, list) and len(procedures) == 1 and isinstance(procedures[0], dict):
                        new_id = procedures[0].get("consultation_cpt_map_id")
                        # Normalize to a string regardless of whether the EHR returns
                        # this id as a string or a number — str-only used to silently
                        # drop an int id, sending cortex's Undo back to guessing by
                        # position (PR #22 review, Vibhu, 2026-10-06).
                        if new_id is not None and str(new_id).strip():
                            result["consultation_cpt_map_id"] = str(new_id)

                    result["guidance"] = f"Procedure {'added to' if action == 'add' else 'updated on'} the encounter. Use action='list' to see the full current set, or action='delete' with consultation_cpt_map_id to remove one."
                    return strip_empty_values(result)

                case "delete":
                    if not patient_id or not encounter_id or not consultation_cpt_map_id:
                        return {
                            "error": "patient_id, encounter_id, and consultation_cpt_map_id required for delete",
                            "guidance": "Use action='list' first to find the consultation_cpt_map_id of the procedure to remove."
                        }

                    # DELETE /patients/{pid}/encounters/{eid}/procedures/{cpt_map_id}
                    # (InvoicesAPI.removeProcedure) — confirmed against APIRequestByDelete.xml.
                    response = await client.delete(
                        f"/patients/{patient_id}/encounters/{encounter_id}/procedures/{consultation_cpt_map_id}"
                    )
                    if isinstance(response, dict) and response.get("error"):
                        return {
                            "error": response["error"],
                            "guidance": "Could not remove the procedure. Verify consultation_cpt_map_id is correct via action='list'."
                        }
                    return {"guidance": "Procedure removed from the encounter."}

        except Exception as e:
            logger.error(f"Error in manageEncounterProcedures: {e}")
            return {
                "error": str(e),
                "guidance": f"Failed to {action} encounter procedure. Verify patient_id, encounter_id, "
                            "and other required fields are correct."
            }
