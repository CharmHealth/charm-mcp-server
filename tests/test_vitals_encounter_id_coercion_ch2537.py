"""manageEncounter(action="review"): a vitals entry whose encounter_id is a
number still matches a string review id — CH-2537.

The EHR returns each vitals entry's encounter_id as a number while the
review's encounter_id param is a str. The original CH-2537 fix (PR #50) did
`str(v.get("encounter_id")) == str(encounter_id)` directly in a try/except
block; that code was superseded when #35/CH-1902 rewrote this whole section
around `_REVIEW_SECTIONS`/`_read_patient_records`, which does the same str()
comparison for "vitals" and "diagnoses" (see the `key in ("vitals",
"diagnoses")` branch). This test covers that comparison directly — a case
#35's own test_failed_subreads_ch1902.py doesn't exercise, since its fixtures
only ever use matching string ids on both sides.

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
    # The EHR's own shape: encounter_id as a number (1), reviewed with "1" (str).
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
