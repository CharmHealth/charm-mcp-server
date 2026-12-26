from fastmcp import FastMCP, Context
from common.auth import resolve_auth
from common.app_views import app_result
from typing import Optional, Dict, Any, Literal, List
from datetime import date, timedelta
import logging
import re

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
from common.update_merge import log_merge, merge_update
from telemetry import with_tool_metrics

logger = logging.getLogger(__name__)

task_management_mcp = FastMCP(name="CharmHealth Task Management MCP Server")


# The EHR has no single-task read, so an update finds the task in the list.
# For a member without the TASKS_ALL:READ privilege, the "All" view returns only
# tasks they both own and assigned (TODOUtil.getCriteriaForTask), while they may
# update any task they own or assigned (TODOUtil.hasTaskAccesPrivilege). The
# three views together cover exactly the tasks they can update.
_TASK_LOOKUP_VIEWS = ("All", "AssignedToMe", "AssignedByMe")
_TASK_LOOKUP_PER_PAGE = 200  # the EHR's maximum page size
_TASK_LOOKUP_MAX_PAGES = 10  # per view: up to 2,000 tasks each

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_DAY_MS = 86_400_000


def _task_due_date(value: Any) -> Optional[str]:
    """The task's due date as YYYY-MM-DD, or None when it can't be read.

    `GET /tasks` returns the due date as epoch milliseconds. The EHR stores a
    plain date and hands it back as midnight in the EHR server's own timezone
    (`java.sql.Date`), the same for every practice. Rounding to the nearest
    UTC midnight gives the stored date for any server timezone from UTC-11 to
    UTC+12. A Pacific server's midnight is 07:00 or 08:00 UTC, which rounds
    down to the same day.
    """
    if value is None:
        return None
    text = str(value).strip()
    if _ISO_DATE.match(text):
        return text[:10]
    if text.isdigit() and 12 <= len(text) <= 14:
        days = (int(text) + _DAY_MS // 2) // _DAY_MS
        return (date(1970, 1, 1) + timedelta(days=days)).isoformat()
    return None


async def _find_task(client: CharmHealthAPIClient, task_id: str) -> Optional[Dict[str, Any]]:
    """Find one task by id in `GET /tasks`, or None if it isn't listed."""
    for view in _TASK_LOOKUP_VIEWS:
        for page in range(1, _TASK_LOOKUP_MAX_PAGES + 1):
            response = await client.get(
                "/tasks", params={"view": view, "page": page, "per_page": _TASK_LOOKUP_PER_PAGE}
            )
            if not isinstance(response, dict) or response.get("error"):
                break
            for t in response.get("tasks") or []:
                if isinstance(t, dict) and str(t.get("task_id")) == str(task_id):
                    return t
            more = str((response.get("page_context") or {}).get("has_more_page", "")).lower()
            if more != "true":
                break
    return None


def _task_carry_over(t: Dict[str, Any]) -> Dict[str, Any]:
    """Map a task from `GET /tasks` to the update's field names.

    `TODOUtil.editTODO` writes the name, priority, status, owner and comments on
    every update, deletes the patient link when no patient_id is sent, and drops
    the reminders and rebuilds them from the request. It keeps the due date and
    the task list when they aren't sent, but the due date is carried anyway:
    the EHR only accepts reminders when a due date is in the same request.

    The read returns the due date as epoch milliseconds, and the update parses
    only YYYY-MM-DD (`java.sql.Date.valueOf`). `_task_due_date` converts it.
    """
    owner = t.get("owner") if isinstance(t.get("owner"), dict) else {}
    tasklist = t.get("tasklist") if isinstance(t.get("tasklist"), dict) else {}
    patient = t.get("patient") if isinstance(t.get("patient"), dict) else {}
    due_date = _task_due_date(t.get("due_date"))
    reminder_names = [
        r.get("reminder_option") for r in (t.get("reminders") or [])
        if isinstance(r, dict) and r.get("reminder_option")
    ]
    priority = t.get("priority")
    return {
        "task": t.get("task"),
        "owner_id": owner.get("member_id") or t.get("owner_id"),
        "priority": str(priority) if priority is not None else None,
        "status": t.get("status"),
        "comments": t.get("comments"),
        "tasklist_id": tasklist.get("tasklist_id"),
        "patient_id": patient.get("patient_id"),
        "due_date": due_date,
        "reminder_options": ",".join(reminder_names) or None,
    }


@task_management_mcp.tool(app=True)
@with_tool_metrics()
async def manageTasks(
    action: Literal["add", "update", "list", "change_status"],

    # Identifiers
    task_id: Optional[str] = None,
    patient_id: Optional[str] = None,

    # Task fields (add/update)
    task: Optional[str] = None,
    owner_id: Optional[str] = None,
    priority: Optional[Literal["0", "1", "2", "3"]] = None,
    status: Optional[str] = None,  # Pending | In-progress | Completed (also used as list filter)
    comments: Optional[str] = None,
    due_date: Optional[date] = None,
    reminder_options: Optional[str] = None,  # "On Due Date,3 Days Before"
    tasklist: Optional[str] = None,

    # List filters
    view: Optional[Literal["All", "MyTasks", "AssignedToMe", "AssignedByMe"]] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    page: Optional[int] = None,
    per_page: Optional[int] = None,

    # Additional list filters (applied client-side after fetching)
    status_filter: Optional[str] = None,
    priority_filter: Optional[str] = None,
    owner_filter: Optional[str] = None,
    limit: Optional[int] = None,

    # Bulk ops (delete/print)
    task_ids: Optional[List[int]] = None,

    ctx: Context = None,
) -> Dict[str, Any]:
    """
    Manage CharmHealth tasks.

    <usecase>
    Task management with task creation, updating, and listing.
    </usecase>

    <instructions>
    Actions:
    - "add": Create new task (requires task, owner_id (look up members using getPracticeInfo()), priority (0-Low, 1-Medium, 2-High, 3-Critical), status (Pending, In-progress, Completed), comments, due_date, reminder_options, tasklist. optional: patient_id if task is related to a patient)
    - "update": Modify existing task (requires task_id + only the fields to change). Fields you don't pass keep their current values, including the patient link, comments and reminders. Passing comments="" clears the comments; no other field can be cleared through this tool.
    - "list": Show tasks with filtering (supports view/date range/pagination plus client-side filters)
    - "change_status": Change the status of a task (requires task_id (use manageTasks(action='list') to get task_id) + new_status (Pending, In-progress, Completed))

    When required parameters are missing, ask the user to provide the specific values rather than proceeding with defaults or auto-generated values.

    List filters:
    - status_filter: filter by status (e.g., status_filter="Pending")
    - priority_filter: "0"-"3" or "Low"/"Medium"/"High"/"Critical"
    - owner_filter: filter by owner_id (== member_id — the same ID getPracticeInfo(info_type="providers")
      returns for each provider). Matched client-side against each task's own owner_id after fetching,
      so a value that doesn't exactly match a task's owner_id silently returns zero results rather than
      an error — do not use this to answer "what are my tasks"/"my assigned tasks".
    - limit: max tasks to return (applied after filtering)
    - page / per_page: the EHR paginates tasks server-side. A task list result carries
      list_truncated — when it is true more tasks exist than are shown here, and the
      counts describe this page, not the full query. Pass page=2, page=3, ... to read
      the rest.

    For "what are my tasks" / "tasks assigned to me": use view="MyTasks" or view="AssignedToMe" instead of
    owner_filter. The request is already authenticated as the asking provider, so the server scopes the
    result to them directly — no ID needs to be supplied or matched. Only use owner_filter when asking
    about a *different* provider's tasks, with their member_id from getPracticeInfo(info_type="providers").

    Examples:
    - manageTasks(action="list", view="MyTasks", status_filter="In-progress", limit=20)
    - manageTasks(action="list", view="All", priority_filter="High", owner_filter="12345")
    </instructions>
    """
    auth = resolve_auth("manageTasks")
    
    async with CharmHealthAPIClient(**auth.client_kwargs()) as client:
        try:
            match action:
                case "add":
                    missing = [k for k, v in {
                        "task": task,
                        "owner_id": owner_id,
                        "priority": priority,
                        "status": status,
                        "tasklist": tasklist,
                    }.items() if not v]
                    if missing:
                        return {"error": f"Missing required fields for add: {', '.join(missing)}"}

                    task_data = {
                        "task": task,
                        "owner_id": owner_id,
                        "priority": priority,
                        "status": status,
                        "tasklist": tasklist,
                    }
                    # optional fields
                    if patient_id:
                        task_data["patient_id"] = patient_id
                    if comments:
                        task_data["comments"] = comments
                    if due_date:
                        task_data["due_date"] = due_date.isoformat()
                    if reminder_options:
                        task_data["reminder_options"] = reminder_options

                    return strip_empty_values(await client.post("/tasks", data=task_data))

                case "update":
                    if not task_id:
                        return {
                            "error": "task_id is required for update",
                            "guidance": "Use manageTasks(action='list') to find the task_id.",
                        }

                    # The EHR replaces the whole task on update: comments left
                    # out become empty, a missing patient_id unlinks the
                    # patient, and reminders are dropped and rebuilt from the
                    # request (CH-2274). There is no single-task read, so find
                    # the task in the list and carry its fields over.
                    current_task = await _find_task(client, task_id)
                    if current_task is None:
                        return {
                            "error": f"Task {task_id} not found among the tasks you can update; nothing was changed.",
                            "guidance": "Use manageTasks(action='list') to verify the task_id.",
                        }

                    carried_fields = _task_carry_over(current_task)
                    if tasklist:
                        # The EHR prefers tasklist_id over a list name, so a
                        # carried id would override the caller's new list.
                        carried_fields.pop("tasklist_id", None)
                    changes = {
                        "task": task or None,
                        "owner_id": owner_id or None,
                        "priority": priority or None,
                        "status": status or None,
                        "tasklist": tasklist or None,
                        # An explicit empty string still clears comments, as
                        # it did before this change.
                        "comments": comments,
                        "due_date": due_date.isoformat() if due_date else None,
                        "reminder_options": reminder_options or None,
                        "patient_id": patient_id or None,
                    }
                    update_data, carried = merge_update(carried_fields, changes)

                    guidance_notes = []
                    if "reminder_options" in update_data and "due_date" not in update_data:
                        # The EHR refuses reminders without a due date in the
                        # same request. This happens when the task has no due
                        # date, or its due date came back in a form
                        # `_task_due_date` doesn't read.
                        if changes["reminder_options"] is not None:
                            return {
                                "error": "reminder_options needs a due_date, and the task's current due date couldn't be read; nothing was changed.",
                                "guidance": "Pass due_date (YYYY-MM-DD) together with reminder_options.",
                            }
                        update_data.pop("reminder_options")
                        carried.remove("reminder_options")
                        guidance_notes.append(
                            "The task's reminders were removed: its due date couldn't be read back, "
                            "and the EHR only keeps reminders when the update sends a due date. "
                            "Pass due_date and reminder_options to restore them."
                        )

                    missing = [k for k in ("task", "owner_id", "priority", "status") if not update_data.get(k)]
                    if missing:
                        return {
                            "error": f"Task {task_id} has no current value for {', '.join(missing)}, and the call didn't pass one; nothing was changed.",
                            "guidance": f"Pass {', '.join(missing)} explicitly.",
                        }

                    log_merge(logger, "manageTasks", task_id, changes, carried)

                    response = strip_empty_values(await client.put(f"/tasks/{task_id}", data=update_data))
                    if (response.get("output_string") or {}).get("message", "").startswith("Success"):
                        response["guidance"] = " ".join([f"Task {task_id} updated successfully.", *guidance_notes])
                    elif guidance_notes:
                        response["guidance"] = " ".join(guidance_notes)
                    return response

                case "list":
                    params = {}
                    if view:
                        params["view"] = view
                    if from_date:
                        params["from_date"] = from_date.isoformat()
                    if to_date:
                        params["to_date"] = to_date.isoformat()
                    if page is not None:
                        params["page"] = page
                    if per_page is not None:
                        params["per_page"] = per_page
                    # allow API list filtering (legacy)
                    if status:
                        params["status"] = status
                    if patient_id:
                        params["patient_id"] = patient_id

                    response = await client.get("/tasks", params=params)
                    # Same reasoning as encounter_management.py's list action — a failed
                    # read must not read as zero tasks / end of list (review finding on
                    # PR #51).
                    if (reason := read_failure(response)) is not None:
                        return failed_read_result("tasks", reason)
                    tasks = response.get("tasks") or []
                    total_count = len(tasks)

                    # Canonical flat owner_id/owner_name fields (additive,
                    # J13/CH-695): /tasks returns owner as a nested object
                    # ({member_id, full_name, prefix}), not flat fields —
                    # but manageTasks' own "add"/"update" actions accept a
                    # flat owner_id argument, and cortex's entity-cache
                    # convention expects flat owner_id/owner_name too. Add
                    # both alongside the existing nested "owner" object
                    # (left untouched) rather than replacing it.
                    for task in tasks:
                        owner = task.get("owner") if isinstance(task, dict) else None
                        if isinstance(owner, dict):
                            if "member_id" in owner:
                                task.setdefault("owner_id", str(owner["member_id"]))
                            if "full_name" in owner:
                                task.setdefault("owner_name", owner["full_name"])

                    def _normalize_priority(p: Optional[str]) -> Optional[str]:
                        if p is None:
                            return None
                        s = str(p).strip()
                        if not s:
                            return None
                        s_cf = s.casefold()
                        if s_cf in {"0", "1", "2", "3"}:
                            return s_cf
                        name_map = {
                            "low": "0",
                            "medium": "1",
                            "high": "2",
                            "critical": "3",
                        }
                        return name_map.get(s_cf) or s

                    eff_status_filter = status_filter or status
                    # owner_id falls back here as a convenience for callers that pass it meaning
                    # "filter by this owner" — note it's also the "add"/"update" param for the task's
                    # *new* owner, a different meaning depending on `action`.
                    eff_owner_filter = owner_filter or owner_id
                    eff_priority_filter = priority_filter or priority

                    filters: Dict[str, Any] = {}
                    if eff_status_filter:
                        filters["status"] = eff_status_filter
                    if eff_owner_filter:
                        filters["owner_id"] = eff_owner_filter
                    if eff_priority_filter:
                        filters["priority"] = _normalize_priority(eff_priority_filter)

                    filtered = filter_items(tasks, filters=filters or None, limit=limit)
                    response["tasks"] = filtered["items"]
                    response["total_count"] = total_count
                    response["filtered_count"] = filtered["filtered_count"]

                    task_count = len(response["tasks"])
                    # Computed unconditionally so list_truncated is always present,
                    # even on an empty page (CH-2444 review).
                    truncated = set_list_truncated(
                        response, response, returned=task_count, fetched=filtered["filtered_count"],
                    )
                    _api_has_more = page_has_more(response)
                    _limit_dropped = filtered["filtered_count"] > task_count

                    if task_count > 0:
                        guidance = (
                            f"Showing {task_count} of {total_count} tasks on this page;"
                            f" {filtered['filtered_count']} match the provided filters."
                            " Use action='add' to create new tasks, action='update' to modify existing tasks, or action='change_status' to update task status."
                        )
                        if truncated:
                            guidance = build_truncation_warning(
                                guidance, "tasks", api_has_more=_api_has_more,
                                limit_dropped=_limit_dropped, page=page,
                            )
                        response["guidance"] = guidance
                    else:
                        guidance = build_empty_page_guidance(
                            "tasks", total_count=total_count, filtered_count=filtered["filtered_count"],
                            page=page, api_has_more=_api_has_more, limit=limit,
                            none_documented_msg="No tasks found matching the provided filters.",
                        )
                        if filtered["filtered_count"] == 0 and total_count > 0 and eff_owner_filter:
                            # Isolate whether the owner filter itself matched nothing, rather than
                            # blaming it when status_filter/priority_filter are what zeroed out an
                            # otherwise-valid owner match (e.g. a real provider with no Completed
                            # tasks) — that combination needs no hint, and "switch to view=MyTasks"
                            # would be actively wrong advice for a different-provider lookup.
                            owner_only_count = filter_items(tasks, filters={"owner_id": eff_owner_filter})["filtered_count"]
                            if owner_only_count == 0:
                                guidance += (
                                    f" 0 of {total_count} tasks matched owner_id='{eff_owner_filter}' — if you're looking for the"
                                    " asking provider's own tasks, use view='MyTasks' or view='AssignedToMe' instead of owner_filter;"
                                    " it's scoped to them automatically and doesn't require a matching ID."
                                )
                        response["guidance"] = guidance
                    return app_result(strip_empty_values(response), "task_list")

                case "change_status":
                    if not task_id or not status:
                        return {"error": "task_id and status are required for change_status"}
                    return strip_empty_values(await client.put(f"/tasks/{task_id}/status", data={"status": status}))
        except Exception as e:
            logger.error(f"Error in manageTasks: {e}")
            return {
                "error": str(e),
                "guidance": f"Task {action} failed. Check your parameters and try again. Use manageTasks(action='list') to verify task IDs."
            }