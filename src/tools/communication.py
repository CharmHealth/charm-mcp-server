from fastmcp import FastMCP, Context
from common.auth import resolve_auth
from typing import Optional, List, Dict, Any, Literal
from api import CharmHealthAPIClient
from common.utils import (
    build_empty_page_guidance,
    build_truncation_warning,
    failed_read_result,
    page_has_more,
    read_failure,
    set_list_truncated,
    strip_empty_values,
    read_failure,
    failed_read_result,
)
import logging
from telemetry import with_tool_metrics

logger = logging.getLogger(__name__)

communication_mcp = FastMCP(name="CharmHealth Communication MCP Server")


@communication_mcp.tool
@with_tool_metrics()
async def manageMessages(
    action: Literal["send", "list", "get_thread"],

    # Common
    patient_id: Optional[str] = None,
    facility_id: Optional[str] = None,

    # Send fields
    content: Optional[str] = None,
    channel: Optional[Literal["sms", "whatsapp", "secure", "auto"]] = "auto",
    subject: Optional[str] = None,  # For secure messages
    recipient_member_ids: Optional[str] = None,  # Comma-separated, for secure messages to providers
    template_name: Optional[str] = None,  # For WhatsApp templated messages
    template_header_placeholders: Optional[List[str]] = None,
    template_body_placeholders: Optional[List[str]] = None,

    # List fields
    message_type: Optional[Literal["incoming", "outgoing", "all"]] = "all",
    section: Optional[Literal["FROM_PATIENTS", "TO_PATIENTS", "ALL"]] = "ALL",
    page: Optional[int] = 1,
    page_size: Optional[int] = 20,

    # Get thread fields
    thread_channel: Optional[Literal["sms", "whatsapp", "secure", "all"]] = "all",

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage patient and provider messaging across SMS, WhatsApp, and secure messaging channels.

    <usecase>
    Send messages to patients, read inbox messages, and retrieve conversation threads.
    Supports SMS (Twilio/Telnyx), WhatsApp Business, and secure portal messaging.
    Use this for patient communication, follow-ups, appointment confirmations, and
    responding to patient inquiries.
    </usecase>

    <instructions>
    Actions:
    - "send": Send a message to a patient (requires patient_id, content, and facility_id).
      Channel options:
        - "sms": Send via text message (patient must have TEXT_NOTIFY_ENABLED)
        - "whatsapp": Send via WhatsApp (patient must be opted in)
        - "secure": Send via secure portal message (requires subject)
        - "auto": Automatically select best available channel (default)
      facility_id is required for all channels. Use getPracticeInfo() to look up facility IDs.
      For WhatsApp templates, provide template_name and placeholder values.
      For secure messages to providers, use recipient_member_ids.

    - "list": Show recent secure portal messages from inbox.
      Filter by section: "FROM_PATIENTS" (inbox) or "TO_PATIENTS" (sent).
      Use facility_id to filter by facility.
      Note: SMS and WhatsApp conversations are not available via list — use action='get_thread'
      with a patient_id to retrieve those.
      The EHR paginates this server-side (default 50 per page) — a result carries
      list_truncated; when true more messages exist than are shown here. Pass
      page=2, page=3, ... to read the rest.

    - "get_thread": Get full conversation history with a specific patient (requires patient_id).
      Filter by thread_channel to see SMS, secure, or all channels. WhatsApp reads
      are disabled (the only available endpoint cannot be scoped to one patient —
      see code comments) and return no messages regardless of thread_channel.
      list_truncated here reflects the secure-message channel only — SMS has a
      separate correctness issue (not pagination — see code comments) and isn't
      included in the signal yet.

    Before sending clinical content, confirm with the provider. Routine messages
    (appointment reminders, general notifications) can be sent directly.
    </instructions>
    """
    auth = resolve_auth("manageMessages")

    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "send":
                    if not patient_id or not content:
                        return {
                            "error": "Missing required fields",
                            "guidance": "For sending, provide: patient_id and content. Optionally specify channel (sms/whatsapp/secure/auto)."
                        }

                    resolved_channel = channel or "auto"

                    if resolved_channel == "auto":
                        resolved_channel = await _resolve_channel(client, patient_id)

                    match resolved_channel:
                        case "sms":
                            return await _send_sms(client, patient_id, content, facility_id)
                        case "whatsapp":
                            return await _send_whatsapp(
                                client, patient_id, content, facility_id,
                                template_name, template_header_placeholders,
                                template_body_placeholders,
                            )
                        case "secure":
                            return await _send_secure_message(
                                client, patient_id, content, subject,
                                recipient_member_ids, facility_id,
                            )
                        case _:
                            return {
                                "error": f"Unknown channel: {resolved_channel}",
                                "guidance": "Use channel: sms, whatsapp, secure, or auto."
                            }

                case "list":
                    return await _list_messages(
                        client, section, facility_id,
                        page, page_size,
                    )

                case "get_thread":
                    if not patient_id:
                        return {
                            "error": "patient_id required for get_thread",
                            "guidance": "Provide patient_id to retrieve their conversation history."
                        }
                    return await _get_thread(
                        client, patient_id, thread_channel, page, page_size,
                    )

        except Exception as e:
            logger.error(f"Error in manageMessages: {e}")
            return {
                "error": str(e),
                "guidance": f"Message {action} failed. Check parameters and try again."
            }


async def _resolve_channel(client: CharmHealthAPIClient, patient_id: str) -> str:
    """Determine the best channel for a patient based on their preferences."""
    try:
        response = await client.get(f"/patients/{patient_id}/contactdetails")
        contact = response if isinstance(response, dict) else {}

        text_enabled = contact.get("text_notify_enabled", False)
        if isinstance(text_enabled, str):
            text_enabled = text_enabled.lower() == "true"

        whatsapp_enabled = contact.get("whatsapp_opted_in", False)
        if isinstance(whatsapp_enabled, str):
            whatsapp_enabled = whatsapp_enabled.lower() == "true"

        if whatsapp_enabled:
            return "whatsapp"
        if text_enabled:
            return "sms"
        return "secure"
    except Exception:
        return "secure"


async def _send_sms(
    client: CharmHealthAPIClient,
    patient_id: str,
    content: str,
    facility_id: Optional[str],
) -> Dict[str, Any]:
    """Send SMS to a patient."""
    if not facility_id:
        return {
            "error": "facility_id is required to send SMS",
            "guidance": "Provide facility_id. Use getPracticeInfo() to look up facility IDs."
        }

    data: Dict[str, Any] = {
        "content": content,
        "type": "plain_text",
        "facility_id": int(facility_id),
    }

    response = await client.post(
        f"/textmessages/patient/{patient_id}/outgoing",
        data=data,
    )

    if response.get("error"):
        error_msg = str(response["error"]).lower()
        if "disabled" in error_msg or "preference" in error_msg:
            response["guidance"] = "Patient has text notifications disabled. Try channel='secure' for portal messaging."
        elif "10dlc" in error_msg or "registration" in error_msg:
            response["guidance"] = "Practice needs 10DLC registration for SMS. Try channel='secure' instead."
        else:
            response["guidance"] = "SMS send failed. Try channel='secure' as an alternative."
    else:
        response["channel_used"] = "sms"
        response["guidance"] = "SMS sent successfully."

    return strip_empty_values(response)


async def _send_whatsapp(
    client: CharmHealthAPIClient,
    patient_id: str,
    content: str,
    facility_id: Optional[str],
    template_name: Optional[str],
    header_placeholders: Optional[List[str]],
    body_placeholders: Optional[List[str]],
) -> Dict[str, Any]:
    """Send WhatsApp message to a patient."""
    if not facility_id:
        return {
            "error": "facility_id is required to send a WhatsApp message",
            "guidance": "Provide facility_id. Use getPracticeInfo() to look up facility IDs."
        }

    data: Dict[str, Any] = {"facility_id": int(facility_id)}

    if template_name:
        data["template_name"] = template_name
        template_content: Dict[str, Any] = {}
        if header_placeholders:
            template_content["HEADER_PLACEHOLDERS"] = header_placeholders
        if body_placeholders:
            template_content["BODY_PLACEHOLDERS"] = body_placeholders
        data["content"] = template_content
    else:
        data["freeform_content"] = content

    response = await client.post(
        f"/messages/whatsapp/patient/{patient_id}/send",
        data=data,
    )

    if response.get("error"):
        response["guidance"] = "WhatsApp send failed. Patient may not be opted in. Try channel='sms' or channel='secure'."
    else:
        response["channel_used"] = "whatsapp"
        response["guidance"] = "WhatsApp message sent successfully."

    return strip_empty_values(response)


async def _send_secure_message(
    client: CharmHealthAPIClient,
    patient_id: str,
    content: str,
    subject: Optional[str],
    recipient_member_ids: Optional[str],
    facility_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Send secure portal message."""
    if not facility_id:
        return {
            "error": "facility_id is required to send a secure message",
            "guidance": "Provide facility_id. Use getPracticeInfo() to look up facility IDs."
        }

    receivers: Dict[str, Any] = {
        "patients": [{"patient_id": int(patient_id)}]
    }
    if recipient_member_ids:
        member_ids = [mid.strip() for mid in recipient_member_ids.split(",") if mid.strip()]
        receivers["members"] = [{"member_id": int(mid)} for mid in member_ids]

    data: Dict[str, Any] = {
        "content": content,
        "subject": subject or "Message from your care team",
        "related_patient_id": int(patient_id),
        "facility_id": int(facility_id),
        "receivers": receivers,
    }

    response = await client.post("/messages", data=data)

    if response.get("error"):
        response["guidance"] = "Secure message send failed. Verify patient has portal access and facility_id is correct."
    else:
        response["channel_used"] = "secure"
        response["guidance"] = "Secure message sent successfully. Patient will see it in their portal."

    return strip_empty_values(response)


async def _list_messages(
    client: CharmHealthAPIClient,
    section: Optional[str],
    facility_id: Optional[str],
    page: Optional[int],
    page_size: Optional[int],
) -> Dict[str, Any]:
    """List secure portal messages from inbox. SMS messages require a patient_id — use action='get_thread' instead."""
    results: Dict[str, Any] = {"messages": []}

    # Secure messages inbox — section is required by the API
    resolved_section = "inbox"
    if section == "FROM_PATIENTS":
        resolved_section = "inbox"
    elif section == "TO_PATIENTS":
        resolved_section = "sent"

    secure_params: Dict[str, Any] = {
        "section": resolved_section,
        "page": page or 1,
        "per_page": page_size or 20,
    }
    if facility_id:
        secure_params["facility_id"] = int(facility_id)

    secure_response = await client.get("/messages", params=secure_params)
    # A failed read must not read as zero messages / end of list — same
    # reasoning as encounter_management.py's list action (review finding on
    # PR #51).
    if (reason := read_failure(secure_response)) is not None:
        return failed_read_result("secure messages", reason)
    secure_messages = secure_response.get("messages", [])
    for msg in secure_messages:
        msg["channel"] = "secure"
    results["messages"].extend(secure_messages)

    results["total_count"] = len(results["messages"])
    results["page"] = page or 1

    # /messages runs on the generic ReportSelectQuery engine with a <PageContext>
    # block (APIRequestByGet.xml, MessagesListSelectQuery, default per_page=50) —
    # same engine as allergies/supplements/notes/recalls/referrals, so
    # page_context.has_more_page is real here.
    truncated = set_list_truncated(results, secure_response, returned=len(results["messages"]))
    _api_has_more = page_has_more(secure_response)

    if results["messages"]:
        guidance = f"Showing {results['total_count']} secure messages on this page. Use action='get_thread' with a patient_id to see SMS/WhatsApp conversations."
        if truncated:
            guidance = build_truncation_warning(
                guidance, "messages", api_has_more=_api_has_more,
                limit_dropped=False, page=page,
            )
        results["guidance"] = guidance
    else:
        results["guidance"] = build_empty_page_guidance(
            "messages", total_count=0, filtered_count=0, page=page,
            api_has_more=_api_has_more, limit=None,
            none_documented_msg="No messages found. Use action='get_thread' with a patient_id to check SMS conversations.",
        )

    return strip_empty_values(results)


async def _get_thread(
    client: CharmHealthAPIClient,
    patient_id: str,
    channel: Optional[str],
    page: Optional[int],
    page_size: Optional[int],
) -> Dict[str, Any]:
    """Get full conversation thread with a patient."""
    results: Dict[str, Any] = {"messages": [], "patient_id": patient_id}

    include_sms = channel in ("sms", "all", None)
    include_secure = channel in ("secure", "all", None)

    # CH-2315 review (Vibhu, PR #51): /messages/whatsapp/fetch_patient_records takes
    # only `sent`/`page` (APIRequestByGet.xml — no patient_id parameter declared at
    # all, WhatsAppDBHandler.fetchWhatsappPatientRecords(boolean sent, Integer page)).
    # It returns a practice-wide list of WhatsApp conversation records, not one
    # patient's thread — the patient_id below was silently dropped by the route, so
    # this could label another patient's WhatsApp messages as this patient's. A
    # possible cross-patient PHI exposure isn't something to leave gated behind a
    # code comment, so the read is disabled outright rather than flagged.
    # /messages/whatsapp/fetch_conversation (pracPatId/toNumber) looks like the
    # correctly-scoped replacement, but needs live verification before swapping in.
    if channel == "whatsapp":
        return strip_empty_values({
            "patient_id": patient_id,
            "messages": [],
            "total_count": 0,
            "guidance": (
                "WhatsApp thread reading is disabled, not empty: the only available "
                "endpoint cannot be scoped to one patient and could return another "
                "patient's messages. This is not \"no WhatsApp messages\" for this "
                "patient. Use thread_channel='sms' or 'secure' instead."
            ),
        })

    # CH-2315 found, did not fix (out of scope — not a pagination/disclosure bug,
    # and risky to patch without live verification): /textmessages's real response
    # wraps messages under "list", not "messages" (confirmed against
    # MessagesUtil.fetchTextMessages, newui/MessagesUtil.java:5934 —
    # msgDobj.put("list", jArr)). `.get("messages", [])` below has therefore always
    # read as empty — the SMS branch has never actually returned any messages.
    # The real response does carry a completion signal (`has_next_page`, a literal
    # JSON bool, set only when present) that would make a fine list_truncated
    # source once the key bug above is fixed — not wired here since the messages
    # list it would describe is itself broken.
    # Fetched only on page 1, not every page: not deduped against what the caller
    # already has, so refetching on page 2+ (once the secure channel's own
    # pagination invites "pass page=2") would re-append the same records every
    # time (review finding on PR #51).
    if include_sms and (page or 1) == 1:
        sms_response = await client.get(
            f"/textmessages",
            params={"patient_id": patient_id, "type": "BOTH", "page": page or 1},
        )
        for msg in sms_response.get("messages", []):
            msg["channel"] = "sms"
            results["messages"].append(msg)

    # /messages/patient/{id} runs on the generic ReportSelectQuery engine with a
    # <PageContext> block (APIRequestByGet.xml, PatientMessagesListSelectQuery,
    # default per_page=50) — its real paging params are page/per_page, not
    # startIndex/noOfRecords (neither is declared by the route at all). The
    # previous code sent startIndex/noOfRecords, which the route silently
    # ignored — paging this branch forward has never actually worked.
    secure_has_more = False
    if include_secure:
        secure_params = {"page": page or 1}
        if page_size:
            secure_params["per_page"] = page_size
        secure_response = await client.get(
            f"/messages/patient/{patient_id}",
            params=secure_params,
        )
        # A failed read must not read as "no more secure messages" — the same
        # false-complete trap as the other list sites (review finding on PR #51).
        # sms above may have partially succeeded, but the secure channel is the
        # only completeness signal this result has, so a failure here is
        # surfaced rather than silently reported as list_truncated=False.
        if (reason := read_failure(secure_response)) is not None:
            return failed_read_result("secure messages", reason)
        for msg in secure_response.get("messages", []):
            msg["channel"] = "secure"
            results["messages"].append(msg)
        secure_has_more = page_has_more(secure_response)

    results["total_count"] = len(results["messages"])

    # list_truncated only reflects the secure-messages source — the only one of
    # the two remaining sources (sms, secure; whatsapp reads are disabled above)
    # with a real, wired completion signal right now (see the sms notes above).
    # It is an honest partial signal, not a guarantee that sms is complete. Set
    # only when the secure channel was actually fetched (thread_channel in
    # 'secure'/'all'/None) — otherwise secure_has_more is just its unread
    # initial False, and reporting that as list_truncated: false would claim
    # completeness for a channel (sms-only) this code admits it cannot measure
    # (review finding on PR #51). Omitting the key is the honest answer, same
    # as billing's no-signal endpoints.
    if include_secure:
        results["list_truncated"] = secure_has_more

    if results["messages"]:
        guidance = f"Showing {results['total_count']} messages with this patient on this page. Use action='send' to respond."
        if secure_has_more:
            guidance = build_truncation_warning(
                guidance, "secure messages", api_has_more=True,
                limit_dropped=False, page=page,
            )
        results["guidance"] = guidance
    elif include_sms and not include_secure and (page or 1) > 1:
        # thread_channel="sms" specifically, on page 2+: the SMS branch above only
        # ever fetches page 1 (review finding on PR #51), so this is not "no SMS
        # history" — it's "this page was never checked."
        results["guidance"] = (
            "No messages on this page — SMS is only fetched on page 1 of get_thread,"
            " so this does not mean the patient has no SMS history."
        )
    elif channel in ("all", None) and (page or 1) > 1:
        # Default/"all" on page 2+: secure was actually re-fetched (it's the only
        # channel that pages for real), but SMS wasn't, and WhatsApp is never
        # included here at all (Vibhu's second review on PR #51) — zero results
        # does not mean no history on either of those two channels.
        results["guidance"] = (
            "No secure messages on this page. SMS is only fetched on page 1 of"
            " get_thread, and WhatsApp reading is disabled (thread_channel='whatsapp'"
            " explains why) — neither being empty here means the patient has none."
        )
    elif channel in ("all", None):
        # Page 1, default channel: WhatsApp is never included here (disabled —
        # see thread_channel='whatsapp' above), so zero results across sms+secure
        # specifically doesn't rule out WhatsApp history (Vibhu's second review on
        # PR #51 — a WhatsApp-only patient previously got the same wording as a
        # patient with no history at all).
        results["guidance"] = (
            "No SMS or secure message history found with this patient. WhatsApp is not"
            " checked here — thread_channel='whatsapp' explains why, rather than confirming"
            " there's none."
        )
    else:
        results["guidance"] = "No message history found with this patient."

    return strip_empty_values(results)


