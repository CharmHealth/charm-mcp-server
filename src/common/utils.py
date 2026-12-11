import re
from typing import Dict, Any, List, Optional
from datetime import date, time

def build_params_from_locals(locals_dict: Dict, exclude: List[str] = None) -> Dict[str, Any]:
    """
    Build a dictionary of API parameters from the locals dictionary
    """
    exclude = exclude or []
    exclude.append("client")
    params = {}
    for k, v in locals_dict.items():
        if k not in exclude and v is not None:
            if isinstance(v, date):
                params[k] = v.isoformat()
            elif isinstance(v, bool):
                params[k] = str(v).lower()
            elif isinstance(v, time):
                params[k] = v.strftime("%I:%M %p")
            else:
                params[k] = v
    return params


def page_has_more(api_response: Dict[str, Any]) -> bool:
    """Coerce api_response["page_context"]["has_more_page"] to a real bool.

    The EHR serializes this as the STRING "true"/"false" on the hand-written
    medication pagination (PatientsAPIUtil.java:5216 does `hasMorePages+""`),
    but as a real JSON boolean on the generic ReportSelectQuery engine
    (allergies/supplements/notes/recalls) — so bool(has_more_page) would read
    the string "false" as True, and a naive `== "true"` would miss a real
    `True`. `str(x).strip().lower() == "true"` handles both: Python's
    str(True).lower() is already "true". This is the one place that coercion
    lives — set_list_truncated and every list action's guidance call this
    instead of re-deriving it.
    """
    page_context = api_response.get("page_context") or {}
    return str(page_context.get("has_more_page", "")).strip().lower() == "true"


def set_list_truncated(
    result: Dict[str, Any],
    api_response: Dict[str, Any],
    *,
    returned: int,
    fetched: Optional[int] = None,
) -> bool:
    """
    Set result["list_truncated"] — "rows exist that you were not shown."

    Two independent ways a list action hides rows, and either one counts:
      1. The EHR reports further pages (page_context.has_more_page).
      2. A client-side limit dropped rows from the page already fetched.

    (2) is not hypothetical — patient_management.py's encounters read hit it:
    encounters_limit=5 against a patient with 8 encounters came back with
    has_more_page false and 3 rows silently dropped by the slice. A flag wired
    to the API's pagination alone would have reported that list as complete.

    Args:
        result: The dict to set the flag on (usually the mutated API response).
        api_response: The raw API response carrying page_context.
        returned: Number of rows actually handed back to the caller.
        fetched: Number of rows available before any client-side limit was
                 applied. Omit when the call site applies no limit.

    Returns:
        The flag, so callers can branch their guidance text on it.
    """
    dropped = fetched is not None and fetched > returned
    result["list_truncated"] = bool(page_has_more(api_response) or dropped)
    return result["list_truncated"]


def read_failure(response: Any) -> Optional[str]:
    """Why a CharmHealthAPIClient read failed, or None when it succeeded.

    The client returns {"error": "HTTP 503: ..."} instead of raising, so a
    caller that goes straight to `response.get("medications", [])` turns a
    failed read into "no medications" (Vibhu, PR #46 review). Check this
    first. A bare list (some endpoints answer with one) is a success. The
    text is capped because it is the backend's own message and can be long.
    """
    if response is None:
        return "no response"
    if isinstance(response, dict) and response.get("error"):
        return str(response["error"])[:200]
    return None


def failed_read_result(what: str, reason: str) -> Dict[str, Any]:
    """The error a list read returns when its only read failed.

    Return this immediately, before computing list_truncated or guidance from
    the (failed) response — a failed fetch must not read as an empty or
    complete list.
    """
    # A 4xx other than 429 fails the same way on retry: it is a wrong id or a
    # missing parameter. Only a 5xx, a 429 or a network error is worth retrying.
    match = re.match(r"HTTP (\d{3})", reason)
    status = int(match.group(1)) if match else None
    if status is not None and 400 <= status < 500 and status != 429:
        advice = (
            "The request was rejected, so retrying won't help. Check the ids and "
            "parameters (findPatients or getPracticeInfo can confirm them)."
        )
    else:
        advice = "This is likely temporary. Retry; don't treat this as none."
    return {
        "error": f"Could not read {what}: {reason}",
        "guidance": f"The {what} read failed, so it is not known what is there. {advice}",
    }


def build_truncation_warning(
    guidance: str,
    item_name: str,
    *,
    api_has_more: bool,
    limit_dropped: bool,
    page: Optional[int],
) -> str:
    """Append a "there's more, and here's what to do about it" warning.

    Two independent causes, two independent fixes: paging forward only helps
    for api_has_more (the hidden rows are on a later page); it does nothing
    for limit_dropped (the hidden rows are on the page already fetched, cut
    by the caller's own `limit`). Telling a caller already on page 5 to "pass
    page=2" re-reads a page it has seen — hence `(page or 1) + 1`, not a
    hardcoded "2" (CH-2444 review).
    """
    sep = "" if guidance.rstrip().endswith((".", "!", "?")) else "."
    guidance = (
        f"{guidance.rstrip()}{sep} WARNING: this is NOT the patient's complete {item_name} list — "
        f"more {item_name} exist than are shown here."
    )
    if api_has_more:
        guidance += f" Pass page={(page or 1) + 1} to read the rest."
    if limit_dropped:
        guidance += (
            f" Some {item_name} were also hidden by the limit filter — raise or remove limit to see"
            " them; paging will not surface rows cut by limit."
        )
    return guidance


def build_empty_page_guidance(
    item_name: str,
    *,
    total_count: int,
    filtered_count: int,
    page: Optional[int],
    api_has_more: bool,
    limit: Optional[int],
    none_documented_msg: str,
) -> str:
    """Word an empty list result so it never reads as "patient has none" when
    that's not actually what happened (CH-2444 review). Three distinct
    causes, each needing different wording:
      1. `page` is past the last page the EHR has — end of list, not "none".
      2. The raw page itself is genuinely empty (only possible on page 1,
         since a prior page already proved records exist) — the one case
         where `none_documented_msg` is actually true.
      3. Filters or `limit` emptied an otherwise non-empty page — distinguish
         the two: paging helps for filters (try the next page), but not for
         a limit cutting every row from a page that did match.
    """
    if total_count == 0 and page and page > 1:
        return f"No {item_name} on page {page} — you've reached the end of this patient's {item_name} list."
    if total_count == 0:
        return none_documented_msg
    if filtered_count == 0:
        guidance = f"No {item_name} on this page match the provided filters."
        if api_has_more:
            guidance += f" More pages exist — try page={(page or 1) + 1} in case they match there."
        return guidance
    # filtered_count > 0 but limit cut every remaining row (e.g. limit=0).
    return (
        f"{filtered_count} {item_name} on this page match the provided filters, but limit={limit} hid"
        " all of them. Raise or remove limit to see them."
    )


def strip_empty_values(data: Any, preserve_empty_lists: bool = True) -> Any:
    """
    Recursively remove empty values from API responses to reduce LLM token usage.
    
    Removes: None, empty strings, empty dicts
    Preserves: False, 0, and optionally empty lists (which may indicate "none found")
    
    Args:
        data: The data structure to clean (dict, list, or scalar)
        preserve_empty_lists: If True, keeps empty lists (clinically meaningful: 
                              "no allergies" ≠ "allergies unknown"). Default True.
    
    Returns:
        Cleaned data structure with empty values removed
    """
    if isinstance(data, dict):
        cleaned = {}
        for k, v in data.items():
            # Skip None, empty strings, and empty dicts
            if v is None or v == "" or v == {}:
                continue
            # Skip empty lists if not preserving them
            if not preserve_empty_lists and v == []:
                continue
            # Recursively clean nested structures
            cleaned_value = strip_empty_values(v, preserve_empty_lists)
            # After cleaning, check if the result became empty
            if cleaned_value is None or cleaned_value == "" or cleaned_value == {}:
                continue
            if not preserve_empty_lists and cleaned_value == []:
                continue
            cleaned[k] = cleaned_value
        return cleaned
    elif isinstance(data, list):
        return [strip_empty_values(item, preserve_empty_lists) for item in data]
    return data


def get_error_response(
    resp: Dict[str, Any],
    resource_label: str,
    record_id: str,
    verify_guidance: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Surface a failed lookup GET instead of letting it masquerade as "record not found".

    api_client.py's _make_request() never raises on a failed GET -- it returns
    {"error": "..."} as the whole response body, same shape as a success. A caller
    that does current_resp.get("<resource>", []) then can't tell a transient 500
    apart from a genuinely empty/non-matching list; both collapse to [].

    Call this right after the GET, before doing that list lookup. Returns an error
    dict to return immediately when the GET itself failed; returns None when the GET
    succeeded, so the caller proceeds to its own not-found check against the real list.
    """
    if "error" not in resp:
        return None

    reason = str(resp["error"])[:200]  # the backend's own message -- can be long

    # Auth/permission failures aren't a bad record_id and retrying won't help
    # either -- neither the "verify the id" advice nor the "just retry" advice
    # is true here. api_client.py surfaces these as "HTTP 401/403: ..." (a 401
    # that survives its one refresh-and-retry) or "Token refresh failed: ..."
    # (bad/expired credentials, no HTTP status at all).
    match = re.match(r"HTTP (\d{3})", reason)
    status = int(match.group(1)) if match else None
    if status in (401, 403) or reason.startswith("Token refresh failed"):
        advice = "This isn't a bad record_id -- the request itself wasn't authorized. Check the caller's credentials/permissions; retrying with the same auth won't help."
    # A 4xx other than 429 fails the same way on retry: it's a wrong id or a
    # missing parameter, not a transient condition. Only a 5xx, a 429, or a
    # network error is worth retrying.
    elif status is not None and 400 <= status < 500 and status != 429:
        advice = verify_guidance or (
            f"The lookup was rejected, so retrying won't help. Verify the {resource_label} record_id with action='list'."
        )
    else:
        advice = "This is likely temporary. Retry; don't treat this as a bad record_id."

    return {
        "error": f"Could not verify {resource_label} {record_id}: {reason}",
        "guidance": advice,
    }


def read_failure(response: Any) -> Optional[str]:
    """Why a CharmHealthAPIClient read failed, or None when it succeeded.

    The client returns {"error": "HTTP 503: ..."} instead of raising, so a
    caller that goes straight to `response.get("allergies", [])` turns a failed
    read into "no allergies". Check this first. A bare list (some endpoints
    answer with one) is a success. The text is capped because it is the
    backend's own message and can be long.
    """
    if response is None:
        return "no response"
    if isinstance(response, dict) and response.get("error"):
        return str(response["error"])[:200]
    return None


def failed_read_result(what: str, reason: str) -> Dict[str, Any]:
    """The error a list read returns when its only read failed.

    A top-level "error" makes `@with_tool_metrics()` raise ToolError, so the
    caller sees a failure instead of an empty list (CH-1902).
    """
    # A 4xx other than 429 fails the same way on retry: it is a wrong id or a
    # missing parameter. Only a 5xx, a 429 or a network error is worth retrying.
    match = re.match(r"HTTP (\d{3})", reason)
    status = int(match.group(1)) if match else None
    if status is not None and 400 <= status < 500 and status != 429:
        advice = (
            "The request was rejected, so retrying won't help. Check the ids and "
            "parameters (findPatients or getPracticeInfo can confirm them)."
        )
    else:
        advice = "This is likely temporary. Retry; don't treat this as none."
    return {
        "error": f"Could not read {what}: {reason}",
        "guidance": f"The {what} read failed, so it is not known what is there. {advice}",
    }
