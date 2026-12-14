"""Tests for CH-2315: manageMessages — both action="list" (secure inbox) and
action="get_thread"'s secure-message channel.

Covers only the secure-message paths, which have a real, wired completion
signal. One other, unrelated bug was found reading the EHR backend while
doing this work and is deliberately NOT fixed here (flagged in a code comment
in communication.py instead, as a separate finding):

1. /textmessages (SMS, get_thread) wraps its response under "list", not
   "messages" — the SMS branch has always silently returned nothing.

A second finding — /messages/whatsapp/fetch_patient_records (WhatsApp,
get_thread) takes no patient_id at all, so it returns a practice-wide
conversation list, not one patient's thread — was a possible cross-patient
PHI exposure, not just a correctness bug, so WhatsApp thread reading was
disabled outright (PR #51 review, Vibhu) rather than left live with a comment.

The SMS bug above is a correctness bug, not a pagination/disclosure gap, and
is out of CH-2315's scope. This file pins that get_thread's list_truncated is
deliberately sourced from the secure channel only, so a future reader doesn't
assume it covers SMS too.

Fixture copied rather than imported from another test file — per the
CH-2081 PR review, importing fixtures across test files resolves under
`python -m pytest` (adds cwd to sys.path) but raises ModuleNotFoundError
under plain `uv run pytest` (no tests/__init__.py). Always verify with
`uv run pytest`.
"""

from __future__ import annotations

import json

import pytest
from fastmcp.exceptions import ToolError

from tools import communication


class _FakeAPIClient:
    def __init__(self, get_responses=None):
        self._get = get_responses or {}
        self.get_calls: list[tuple[str, dict | None]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, endpoint, params=None):
        self.get_calls.append((endpoint, params))
        return self._get.get(endpoint, {})


def _patch_client(monkeypatch, fake_client) -> None:
    monkeypatch.setattr(communication, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _messages(n: int) -> list[dict]:
    return [{"message_id": str(i), "content": f"Message {i}"} for i in range(n)]


# ---------------------------------------------------------------------------
# action="list" (secure inbox)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_truncated_page_warns_and_page_param_fetches_next(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/messages": {
            "messages": _messages(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(action="list")

    assert result["list_truncated"] is True
    assert "page=2" in result["guidance"]

    await communication.manageMessages(action="list", page=2)
    endpoint, params = fake.get_calls[-1]
    assert endpoint == "/messages"
    assert params["page"] == 2


@pytest.mark.asyncio
async def test_list_single_page_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/messages": {
            "messages": _messages(3),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(action="list")

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert "Showing 3 secure messages on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_list_has_more_page_literal_string_false_is_not_truthy(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/messages": {"messages": _messages(1), "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(action="list")

    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_list_empty_result_keeps_original_message(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/messages": {"messages": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(action="list")

    assert result["list_truncated"] is False
    assert "No messages found" in result["guidance"]


# ---------------------------------------------------------------------------
# action="get_thread", secure channel
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_thread_secure_page_now_translates_correctly_not_a_noop(monkeypatch) -> None:
    """Pins the param-name fix: the secure branch previously sent
    startIndex/noOfRecords, which the route doesn't declare — page never
    actually worked. Must now send page/per_page."""
    fake = _FakeAPIClient(get_responses={
        "/messages/patient/p1": {"messages": _messages(1), "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    await communication.manageMessages(
        action="get_thread", patient_id="p1", thread_channel="secure", page=2, page_size=10,
    )

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/messages/patient/p1"
    assert "startIndex" not in params and "noOfRecords" not in params
    assert params["page"] == 2
    assert params["per_page"] == 10


@pytest.mark.asyncio
async def test_get_thread_secure_truncated_is_reported(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/messages/patient/p1": {
            "messages": _messages(2),
            "page_context": {"has_more_page": "true"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(
        action="get_thread", patient_id="p1", thread_channel="secure",
    )

    assert result["list_truncated"] is True
    assert "page=2" in result["guidance"]


@pytest.mark.asyncio
async def test_get_thread_secure_single_page_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/messages/patient/p1": {
            "messages": _messages(2),
            "page_context": {"has_more_page": "false"},
        },
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(
        action="get_thread", patient_id="p1", thread_channel="secure",
    )

    assert result["list_truncated"] is False
    assert "Showing 2 messages with this patient on this page" in result["guidance"]


@pytest.mark.asyncio
async def test_get_thread_sms_key_bug_is_unchanged_not_silently_fixed(monkeypatch) -> None:
    """Documents, rather than hides, the pre-existing /textmessages "list" vs
    "messages" key bug (found during this work, deliberately not fixed here —
    see communication.py comments). If this starts failing because someone
    fixed the real bug, update/delete this pin, don't just widen the assert."""
    fake = _FakeAPIClient(get_responses={
        "/textmessages": {"list": [{"message_id": "sms1"}]},  # real key is "list"
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(
        action="get_thread", patient_id="p1", thread_channel="sms",
    )

    assert result["total_count"] == 0  # the bug: real messages under "list" are invisible


@pytest.mark.asyncio
async def test_get_thread_whatsapp_is_disabled_not_fetched(monkeypatch) -> None:
    """PR #51 review (Vibhu): /messages/whatsapp/fetch_patient_records has no
    patient_id param at all — it could return another patient's WhatsApp
    messages labeled as this patient's. A possible cross-patient PHI exposure,
    so the read is disabled outright rather than left live behind a comment.
    Pinned so this surfaces clearly if anyone re-enables the call without
    confirming a correctly-scoped endpoint first."""
    fake = _FakeAPIClient(get_responses={
        "/messages/whatsapp/fetch_patient_records": {"messages": [{"message_id": "wa1"}]},
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(
        action="get_thread", patient_id="p1", thread_channel="whatsapp",
    )

    assert fake.get_calls == []  # the endpoint is never called
    assert result["messages"] == []
    assert result["total_count"] == 0
    assert "disabled" in result["guidance"].lower()


# ---------------------------------------------------------------------------
# Claude's review on PR #51
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_failed_read_surfaces_the_error_not_zero_messages(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/messages": {"error": "HTTP 503: Service Unavailable"}})
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await communication.manageMessages(action="list")

    payload = json.loads(str(exc_info.value))
    assert "503" in payload["error"]
    assert "list_truncated" not in payload


@pytest.mark.asyncio
async def test_get_thread_secure_failed_read_surfaces_the_error(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/messages/patient/p1": {"error": "HTTP 503: Service Unavailable"}})
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await communication.manageMessages(
            action="get_thread", patient_id="p1", thread_channel="secure",
        )

    payload = json.loads(str(exc_info.value))
    assert "503" in payload["error"]


@pytest.mark.asyncio
async def test_get_thread_sms_is_not_refetched_on_page_2(monkeypatch) -> None:
    """Claude's review on PR #51: the secure channel now genuinely paginates
    and tells the caller to "pass page=2", but SMS is not deduped against what
    the caller already has — fetching it again on page 2+ would re-append the
    exact same records every time. (WhatsApp was covered by this same
    not-refetched check before its read was disabled entirely — see
    test_get_thread_whatsapp_is_disabled_not_fetched, which no longer depends
    on page at all.)"""
    fake = _FakeAPIClient(get_responses={
        "/textmessages": {"messages": []},
        "/messages/patient/p1": {"messages": _messages(1), "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    await communication.manageMessages(
        action="get_thread", patient_id="p1", thread_channel="all", page=2,
    )

    endpoints_called = [c[0] for c in fake.get_calls]
    assert "/textmessages" not in endpoints_called
    assert "/messages/patient/p1" in endpoints_called


@pytest.mark.asyncio
async def test_get_thread_sms_only_omits_list_truncated_not_false(monkeypatch) -> None:
    """Claude's review on PR #51: list_truncated was being set to False
    unconditionally even when the secure channel (the only measured source)
    was never fetched — claiming completeness for a channel this code admits
    it cannot measure. Omitting the key is the honest answer. (Originally
    pinned via thread_channel="whatsapp"; that channel now short-circuits
    before reaching this logic at all, so sms exercises the same path instead
    — see test_get_thread_whatsapp_is_disabled_not_fetched for whatsapp's own,
    separate behavior.)"""
    fake = _FakeAPIClient(get_responses={
        "/textmessages": {"messages": [{"message_id": "sms1"}]},
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(
        action="get_thread", patient_id="p1", thread_channel="sms",
    )

    assert "list_truncated" not in result


# ---------------------------------------------------------------------------
# Vibhu's second review on PR #51: with the default thread_channel (None/
# "all"), a patient with only WhatsApp history got "No message history found"
# — indistinguishable from a patient with genuinely no history at all, even
# though WhatsApp was never checked (disabled) and, on page 2+, SMS wasn't
# rechecked either.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_thread_default_channel_empty_page1_notes_whatsapp_not_checked(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/textmessages": {"messages": []},
        "/messages/patient/p1": {"messages": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(action="get_thread", patient_id="p1")

    assert "WhatsApp" in result["guidance"]
    assert "not checked" in result["guidance"].lower()


@pytest.mark.asyncio
async def test_get_thread_default_channel_empty_page2_notes_sms_and_whatsapp_skipped(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/messages/patient/p1": {"messages": [], "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    result = await communication.manageMessages(
        action="get_thread", patient_id="p1", page=2,
    )

    endpoints_called = [c[0] for c in fake.get_calls]
    assert "/textmessages" not in endpoints_called
    assert "SMS" in result["guidance"]
    assert "WhatsApp" in result["guidance"]
    assert "page 1" in result["guidance"]
