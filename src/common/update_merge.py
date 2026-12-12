"""Read, merge and save for EHR updates that replace the whole record (CH-2274).

Some EHR update endpoints treat the request as the new version of the whole
record. A field the request leaves out is stored as empty, not left alone. For
example, a diagnosis update that sends only a new status wipes the diagnosis's
comments (`PatientsBeanImpl.updateDiagnosis`), and a task update without
`patient_id` deletes the task's patient link (`TODOUtil.editTODO`).

The tools that call those endpoints read the current record first, map it to
the update's field names, and lay the caller's fields over it. This module holds
the part every such tool shares: the overlay itself, and a log line that names
fields but never their values.

The rule is: a field the caller doesn't send keeps its current value. There is
no way to clear a field through these tools yet; that is a deliberate known
limit, decided 2026-11-28, with explicit clearing left to a follow-up ticket.

A field the EHR's read doesn't return can't be carried over, and the EHR will
still erase it. Each tool's carry-over function says which fields those are.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping


def merge_update(
    current: Mapping[str, Any], changes: Mapping[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Lay the caller's changes over the current record's fields.

    Both arguments use the update endpoint's field names. A value of None means
    "not sent" in `changes` and "not known" in `current`; neither is ever sent.

    Returns the full update body, and the sorted names of the fields that came
    from the current record rather than from the caller.
    """
    sent = {k: v for k, v in changes.items() if v is not None}
    carried = {k: v for k, v in current.items() if v is not None and k not in sent}
    return {**carried, **sent}, sorted(carried)


def log_merge(
    logger: logging.Logger,
    tool: str,
    record_id: str,
    changes: Mapping[str, Any],
    carried: list[str],
) -> None:
    """Log which fields an update sends and which it carried over.

    Names and ids only. The values are clinical data and must not reach the log
    (see tests/test_no_phi_in_logs.py).
    """
    logger.info(
        "%s update %s: caller sent %s; carried over %s",
        tool,
        record_id,
        sorted(k for k, v in changes.items() if v is not None),
        carried,
    )
