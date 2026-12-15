"""manageEncounter(action="review"): a vitals entry whose encounter_id is a
number still matches a string review id.

CH-2537's original report guessed the EHR returns vitals' encounter_id as a
number, causing a bare `==` to silently fail on every review. Vibhu checked a
real sandbox response (PR #50) and found that guess was wrong — the EHR sends
encounter_id as a string there too, so the type mismatch was never the actual
cause of the reported bug.

The actual cause turned out to be a vitals entry charted with no encounter_id
at all, standalone, outside the visit flow (confirmed live). A date-fallback
fix was tried (match by entry_date when there's no encounter_id match) and
reverted: Vibhu showed it leaks another visit's vitals across two same-day
encounters (CharmEHR sets a *linked* entry's entry_date to its own encounter's
date too, so date alone can't tell two visits apart), and CharmEHR's own
encounter view doesn't show a standalone entry on the visit either — so the
review's empty list was already correct, matching the chart. Closed as
expected behavior, not a bug; see CH-2537 for the full thread.

This test is kept anyway as a cheap defensive guard — comparing as strings
costs nothing even though no live response has been found that needs it — not
as a fix for a confirmed bug. #35/CH-1902's rewrite of this section
(`_REVIEW_SECTIONS`/`_read_patient_records`) already does the same str()
comparison for "vitals" and "diagnoses"; this covers that comparison
directly, a case #35's own test_failed_subreads_ch1902.py doesn't exercise
since its fixtures only ever use matching string ids on both sides.

Fakes CharmHealthAPIClient — same pattern as test_review_facility_and_unlock_ch1901.py.
"""

from __future__ import annotations

import pytest

from tools import encounter_management


class _FakeAPIClient:
    def __init__(self, get_responses=None):
        self._get = get_responses or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, endpoint, params=None):
        return self._get.get(endpoint, {})


def _patch_client(monkeypatch, fake_client) -> None:
    monkeypatch.setattr(
        encounter_management, "CharmHealthAPIClient", lambda **kwargs: fake_client
    )


def _review_responses(vital_entries):
    return {
        # The list endpoint's own encounter_id is compared with a bare `==`
        # against the str param elsewhere in this handler (line 328) — give it
        # the same string "1" the review is called with so that pre-existing,
        # out-of-scope comparison still matches and this test isolates the
        # vitals filter.
        "/encounters": {"encounters": [{
            "encounter_id": "1", "date": "2026-10-30",
            "physician_name": "Dr. Jones", "facility_id": "f1",
            "is_approved": "false", "chart_type": "SOAP",
        }]},
        "/patients/p1": {"patient": {"first_name": "Amy", "last_name": "Test"}},
        "/soap/encounters/1": {"soap_encounter": {"templates": [], "entries": [], "notes": {}}},
        "/patients/p1/vitals": {"vital_entries": vital_entries},
    }


@pytest.mark.asyncio
async def test_a_numeric_encounter_id_matches_the_string_review_id(monkeypatch) -> None:
    # A hypothetical shape, not a confirmed live one (see module docstring):
    # encounter_id as a number (1), reviewed with "1" (str).
    fake = _FakeAPIClient(get_responses=_review_responses(vital_entries=[
        {"encounter_id": 1, "vital_name": "Height", "vital_value": "70"},
    ]))
    _patch_client(monkeypatch, fake)

    result = await encounter_management.manageEncounter(
        action="review", patient_id="p1", encounter_id="1",
    )

    vitals = result["encounter_details"]["vitals"]
    assert len(vitals) == 1
    assert vitals[0]["vital_name"] == "Height"


@pytest.mark.asyncio
async def test_a_vitals_entry_for_a_different_encounter_is_excluded(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses=_review_responses(vital_entries=[
        {"encounter_id": 2, "vital_name": "Weight", "vital_value": "150"},
    ]))
    _patch_client(monkeypatch, fake)

    result = await encounter_management.manageEncounter(
        action="review", patient_id="p1", encounter_id="1",
    )

    assert result["encounter_details"].get("vitals", []) == []
