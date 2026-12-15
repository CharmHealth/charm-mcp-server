"""manageEncounter(action="review"): vitals matching for CH-2537.

CH-2537's original report guessed the EHR returns vitals' encounter_id as a
number, causing a bare `==` to silently fail on every review. Vibhu checked a
real sandbox response (PR #50) and found that guess was wrong — the EHR sends
encounter_id as a string there too, so the type mismatch was never the actual
cause of the reported bug. The str()-comparison tests below are kept anyway as
a cheap defensive guard, not as a fix for a confirmed bug.

The real cause, confirmed against a live Copilot session: a vitals entry can
be charted with no encounter_id key at all (not "", just absent — e.g. a
standalone vitals check, not tied to the visit flow). The review only matched
vitals by exact encounter_id, so that entry was invisible to every review,
including the one for the encounter on the same date it was actually taken.
Fixed by giving vitals the same date-fallback supplements already had: when no
vitals match by encounter_id, fall back to entries whose entry_date falls on
the encounter's date.

Diagnoses can apparently also lack encounter_id (seen in the same live
session), but unlike vitals/supplements there's no evidence yet of a reliable
date field to fall back on for diagnoses specifically — from_date looks right
when present, but the diagnosis missing encounter_id in the sample also had no
from_date. Left as a separate, unresolved question; not fixed here.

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


@pytest.mark.asyncio
async def test_a_vitals_entry_with_no_encounter_id_matches_by_visit_date(monkeypatch) -> None:
    # The live shape that actually reproduces CH-2537: no "encounter_id" key
    # at all, just entry_date — the review's encounter is on the same date.
    fake = _FakeAPIClient(get_responses=_review_responses(vital_entries=[
        {"vital_entry_id": "v1", "entry_date": "2026-10-30 02:50:00.0",
         "vitals": [{"vital_name": "Weight", "vital_value": "150"}]},
    ]))
    _patch_client(monkeypatch, fake)

    result = await encounter_management.manageEncounter(
        action="review", patient_id="p1", encounter_id="1",
    )

    vitals = result["encounter_details"]["vitals"]
    assert len(vitals) == 1
    assert vitals[0]["vital_entry_id"] == "v1"


@pytest.mark.asyncio
async def test_a_vitals_entry_with_no_encounter_id_on_a_different_date_is_excluded(monkeypatch) -> None:
    # Same missing-id shape, but charted on a date that isn't this encounter's
    # — the fallback must not grab every unlinked vitals entry regardless of date.
    fake = _FakeAPIClient(get_responses=_review_responses(vital_entries=[
        {"vital_entry_id": "v1", "entry_date": "2025-01-01 09:00:00.0",
         "vitals": [{"vital_name": "Weight", "vital_value": "150"}]},
    ]))
    _patch_client(monkeypatch, fake)

    result = await encounter_management.manageEncounter(
        action="review", patient_id="p1", encounter_id="1",
    )

    assert result["encounter_details"].get("vitals", []) == []


@pytest.mark.asyncio
async def test_a_vitals_entry_with_no_encounter_id_and_no_entry_date_does_not_crash(monkeypatch) -> None:
    # Neither field present — the date-fallback must not assume entry_date
    # exists (an earlier version of this fix did `.split()[0]` on an empty
    # string, which raises IndexError instead of just excluding the entry).
    fake = _FakeAPIClient(get_responses=_review_responses(vital_entries=[
        {"encounter_id": 2, "vital_name": "Weight", "vital_value": "150"},
    ]))
    _patch_client(monkeypatch, fake)

    result = await encounter_management.manageEncounter(
        action="review", patient_id="p1", encounter_id="1",
    )

    assert result["encounter_details"].get("vitals", []) == []
