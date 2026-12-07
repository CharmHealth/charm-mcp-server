"""CH-2380: a failed lookup GET in managePatient update was being misreported as
"Patient not found" -- api_client.py's _make_request() never raises on a failed
GET, it returns {"error": "..."} as the response body, same shape as a success.
current_patient.get("patient") couldn't tell that apart from a genuinely missing
patient; both collapsed to the same falsy check.

Same bug class as CH-2081 (managePatientDrugs/managePatientAllergies). Fixed here
by reusing common/utils.py's get_error_response(), called right after each of the
two GETs (update_specific_details=True and =False branches) and before the
existing "patient" key check. Four cases per the ticket's Test Cases field: GET
fails on each branch, GET succeeds but patient genuinely absent, happy path.
"""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError

from tools import patient_management

PATIENT_RECORD = {
    "patient_id": "p1",
    "first_name": "Jane",
    "last_name": "Smith",
    "gender": "female",
    "dob": "1990-01-01",
    "facilities": [{"facility_id": 1}],
}


class _FakeAPIClient:
    """Stands in for CharmHealthAPIClient -- returns canned responses keyed
    by exact endpoint string, per HTTP method, and records what was sent."""

    def __init__(self, get_responses=None, put_responses=None):
        self._get = get_responses or {}
        self._put = put_responses or {}
        self.put_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, endpoint, params=None):
        return self._get.get(endpoint, {})

    async def put(self, endpoint, data=None, params=None):
        self.put_calls.append((endpoint, data))
        return self._put[endpoint]


def _patch_client(monkeypatch, fake_client) -> None:
    monkeypatch.setattr(patient_management, "CharmHealthAPIClient", lambda **kwargs: fake_client)


@pytest.mark.asyncio
async def test_update_specific_details_true_surfaces_real_error_when_get_fails(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1": {"error": "HTTP 500: Internal Server Error"},
    })
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await patient_management.managePatient(
            action="update", patient_id="p1", first_name="Janet",
            update_specific_details=True,
        )

    message = str(exc_info.value)
    assert "Could not verify patient p1" in message
    assert "HTTP 500" in message
    assert "not found" not in message


@pytest.mark.asyncio
async def test_update_specific_details_false_surfaces_real_error_when_get_fails(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1": {"error": "HTTP 503: Service Unavailable"},
    })
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await patient_management.managePatient(
            action="update", patient_id="p1", first_name="Janet",
            update_specific_details=False,
        )

    message = str(exc_info.value)
    assert "Could not verify patient p1" in message
    assert "HTTP 503" in message
    assert "not found" not in message


@pytest.mark.asyncio
async def test_update_specific_details_true_still_reports_not_found_when_get_succeeds_but_patient_absent(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1": {},
    })
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await patient_management.managePatient(
            action="update", patient_id="p1", first_name="Janet",
            update_specific_details=True,
        )

    message = str(exc_info.value)
    assert "Patient not found" in message
    assert "findPatients" in message


@pytest.mark.asyncio
async def test_update_specific_details_false_still_reports_not_found_when_get_succeeds_but_patient_absent(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1": {},
    })
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await patient_management.managePatient(
            action="update", patient_id="p1", first_name="Janet",
            update_specific_details=False,
        )

    message = str(exc_info.value)
    assert "Patient not found" in message
    assert "findPatients" in message


@pytest.mark.asyncio
async def test_update_specific_details_true_happy_path_still_works(monkeypatch) -> None:
    fake = _FakeAPIClient(
        get_responses={"/patients/p1": {"patient": PATIENT_RECORD}},
        put_responses={"/patients/p1": {"patient": PATIENT_RECORD}},
    )
    _patch_client(monkeypatch, fake)

    await patient_management.managePatient(
        action="update", patient_id="p1", first_name="Janet",
        update_specific_details=True,
    )

    assert len(fake.put_calls) == 1
    endpoint, sent_data = fake.put_calls[0]
    assert endpoint == "/patients/p1"
    assert sent_data["first_name"] == "Janet"


@pytest.mark.asyncio
async def test_update_specific_details_false_happy_path_still_works(monkeypatch) -> None:
    fake = _FakeAPIClient(
        get_responses={"/patients/p1": {"patient": PATIENT_RECORD}},
        put_responses={"/patients/p1": {"patient": PATIENT_RECORD}},
    )
    _patch_client(monkeypatch, fake)

    await patient_management.managePatient(
        action="update", patient_id="p1", first_name="Janet",
        update_specific_details=False,
    )

    assert len(fake.put_calls) == 1
    endpoint, sent_data = fake.put_calls[0]
    assert endpoint == "/patients/p1"
    assert sent_data["first_name"] == "Janet"


@pytest.mark.asyncio
async def test_update_surfaces_auth_guidance_not_patient_id_guidance_on_401(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1": {"error": "HTTP 401: scope denied"},
    })
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await patient_management.managePatient(
            action="update", patient_id="p1", first_name="Janet",
            update_specific_details=True,
        )

    message = str(exc_info.value)
    assert "Could not verify patient p1" in message
    assert "credentials/permissions" in message
    assert "findPatients" not in message


@pytest.mark.asyncio
async def test_update_surfaces_auth_guidance_not_retry_guidance_on_token_refresh_failure(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/patients/p1": {"error": "Token refresh failed: invalid_grant"},
    })
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await patient_management.managePatient(
            action="update", patient_id="p1", first_name="Janet",
            update_specific_details=False,
        )

    message = str(exc_info.value)
    assert "Could not verify patient p1" in message
    assert "credentials/permissions" in message
    assert "likely temporary" not in message
