"""Tests for CH-2315: getPracticeInfo's "providers" and "overview" info_types.

Scope correction from the ticket itself (Jira comment 17777): the ticket's
cited "already does this right" reference (core_tools.py:465) is actually
inside case "providers_by_privilege" — a separate case. The plain "providers"
and "overview" cases called the same /members endpoint with no per_page and
never read page_context at all, despite the ticket reading as if
getPracticeInfo were already done.

/members is on the generic ReportSelectQuery engine. per_page is explicitly
set to 200 — confirmed live (2026-12-24) that /members with no per_page
already defaults to 200 (page_context.per_page: "200"); an earlier version of
this fix sent per_page=100, which was a regression (review finding on PR #51,
Vibhu).

Fixture copied rather than imported from tests.test_entity_name_fields — per
the CH-2081 PR review, importing fixtures across test files resolves under
`python -m pytest` (adds cwd to sys.path) but raises ModuleNotFoundError
under plain `uv run pytest` (no tests/__init__.py). Always verify with
`uv run pytest`.
"""

from __future__ import annotations

import json

import pytest
from fastmcp.exceptions import ToolError

from tools import core_tools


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
    monkeypatch.setattr(core_tools, "CharmHealthAPIClient", lambda **kwargs: fake_client)


def _members(n: int) -> list[dict]:
    return [{"member_id": str(i), "full_name": f"Provider {i}"} for i in range(n)]


def _payload(tool_result) -> dict:
    """"providers" is wrapped via app_result (in _PRACTICE_INFO_VIEWS); "overview"
    isn't (no widget_type mapped for it) and comes back as a plain dict."""
    if isinstance(tool_result, dict):
        return tool_result
    return json.loads("\n".join(b.text for b in tool_result.content if hasattr(b, "text")))


# ---------------------------------------------------------------------------
# info_type="providers"
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_providers_per_page_is_now_sent_matching_the_ehrs_own_default(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/members": {"members": _members(1), "page_context": {"has_more_page": False}},
    })
    _patch_client(monkeypatch, fake)

    await core_tools.getPracticeInfo(info_type="providers")

    endpoint, params = fake.get_calls[0]
    assert endpoint == "/members"
    assert params["per_page"] == 200
    assert params["privilege"] == "sign_encounter"


@pytest.mark.asyncio
async def test_providers_truncated_sets_the_flag_and_warns(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/members": {"members": _members(100), "page_context": {"has_more_page": True}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="providers"))

    assert result["list_truncated"] is True
    assert "WARNING" in result["guidance"]
    assert "more providers exist" in result["guidance"]


@pytest.mark.asyncio
async def test_providers_single_page_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/members": {"members": _members(3), "page_context": {"has_more_page": False}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="providers"))

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert result["provider_count"] == 3


@pytest.mark.asyncio
async def test_providers_has_more_page_literal_string_false_is_not_truthy(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/members": {"members": _members(1), "page_context": {"has_more_page": "false"}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="providers"))

    assert result["list_truncated"] is False


# ---------------------------------------------------------------------------
# info_type="overview"
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_overview_providers_per_page_is_now_sent(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": []},
        "/members": {"members": _members(1), "page_context": {"has_more_page": False}},
        "/vitals/metrics": {"vitals": []},
        "/templates": {"templates": []},
    })
    _patch_client(monkeypatch, fake)

    await core_tools.getPracticeInfo(info_type="overview")

    members_calls = [c for c in fake.get_calls if c[0] == "/members"]
    assert len(members_calls) == 1
    assert members_calls[0][1]["per_page"] == 200


@pytest.mark.asyncio
async def test_overview_providers_truncated_warns_scoped_to_providers_section(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": [{"facility_id": "f1"}]},
        "/members": {"members": _members(100), "page_context": {"has_more_page": True}},
        "/vitals/metrics": {"vitals": [{"vital_name": "Weight"}]},
        "/templates": {"templates": [{"template_id": "t1"}]},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="overview"))

    assert result["list_truncated"] is True
    assert "providers section" in result["guidance"]
    # Must not imply facilities/vitals/templates are also truncated.
    assert "facilities" not in result["guidance"].split("providers section")[1].split(".")[0]


@pytest.mark.asyncio
async def test_overview_single_page_providers_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": []},
        "/members": {"members": _members(2), "page_context": {"has_more_page": False}},
        "/vitals/metrics": {"vitals": []},
        "/templates": {"templates": []},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="overview"))

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
    assert result["provider_count"] == 2


@pytest.mark.asyncio
async def test_overview_providers_bare_list_is_not_truncated(monkeypatch) -> None:
    """A bare list has no page_context — set_list_truncated/page_has_more both
    call .get() on the response and would raise AttributeError on a list
    (review finding on PR #51, Vibhu). read_failure treats a bare list as a
    success (same as the pre-existing facilities case), so this must not crash
    the whole overview."""
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": []},
        "/members": _members(2),
        "/vitals/metrics": {"vitals": []},
        "/templates": {"templates": []},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="overview"))

    assert result["provider_count"] == 2
    assert result["list_truncated"] is False


@pytest.mark.asyncio
async def test_overview_templates_bare_list_is_not_truncated(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": []},
        "/members": {"members": [], "page_context": {"has_more_page": False}},
        "/vitals/metrics": {"vitals": []},
        "/templates": [{"template_id": "t1"}],
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="overview"))

    assert result["template_count"] == 1
    assert result["list_truncated"] is False


# ---------------------------------------------------------------------------
# Claude's review on PR #51
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_providers_failed_read_surfaces_the_error_not_zero_providers(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={"/members": {"error": "HTTP 503: Service Unavailable"}})
    _patch_client(monkeypatch, fake)

    with pytest.raises(ToolError) as exc_info:
        await core_tools.getPracticeInfo(info_type="providers")

    payload = json.loads(str(exc_info.value))
    assert "503" in payload["error"]
    assert "list_truncated" not in payload


@pytest.mark.asyncio
async def test_overview_providers_failed_read_is_flagged_not_raised(monkeypatch) -> None:
    """A failed providers read doesn't fail the whole overview — same CH-1902
    flag-and-continue convention every other section here uses (see
    test_failed_subreads_ch1902.py::test_the_practice_overview_flags_a_failed_section).
    An earlier version of this fix raised ToolError instead (review finding on
    PR #51), but that made providers an inconsistent outlier against every other
    compound read in this repo, and discarded facilities/vitals/templates data
    that had already been read successfully."""
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": []},
        "/members": {"error": "HTTP 503: Service Unavailable"},
        "/vitals/metrics": {"vitals": []},
        "/templates": {"templates": []},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="overview"))

    assert result["providers_unavailable"] is True
    assert "providers" not in result and "provider_count" not in result
    assert "Could not be read just now: providers" in result["guidance"]


@pytest.mark.asyncio
async def test_overview_templates_truncation_is_also_reflected_and_named(monkeypatch) -> None:
    """Claude's review on PR #51: the overview's top-level list_truncated only
    reflected the providers fetch — templates also sends per_page=100 and never
    read page_context, so a practice with >100 templates and <=100 providers
    was told "Practice overview complete." with no warning at all."""
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": []},
        "/members": {"members": _members(2), "page_context": {"has_more_page": False}},
        "/vitals/metrics": {"vitals": []},
        "/templates": {"templates": [{"template_id": "t1"}], "page_context": {"has_more_page": True}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="overview"))

    assert result["list_truncated"] is True
    assert "templates section" in result["guidance"]
    assert "providers section" not in result["guidance"]


@pytest.mark.asyncio
async def test_overview_truncated_does_not_open_by_calling_itself_complete(monkeypatch) -> None:
    """PR #51 review (Vibhu): the opening sentence said "Practice overview
    complete." even when a WARNING immediately followed it — self-contradictory
    for a reader who stops at the first sentence."""
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": []},
        "/members": {"members": _members(2), "page_context": {"has_more_page": True}},
        "/vitals/metrics": {"vitals": []},
        "/templates": {"templates": [], "page_context": {"has_more_page": False}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="overview"))

    assert not result["guidance"].startswith("Practice overview complete")
    assert "providers section" in result["guidance"]


# ---------------------------------------------------------------------------
# Vibhu's second review on PR #51: the truncation guidance pointed at
# page/per_page and providers_by_privilege, neither of which actually helps —
# getPracticeInfo has no page/per_page parameter at all, and
# providers_by_privilege hits the same 100-row cap. Replaced with the honest
# "pagination isn't fully implemented for this info_type yet" wording the
# standalone "providers" case already used.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_providers_truncated_does_not_suggest_fields_this_tool_lacks(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/members": {"members": _members(100), "page_context": {"has_more_page": True}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="providers"))

    assert "page" not in result["guidance"].lower().split("warning")[1]
    assert "providers_by_privilege" not in result["guidance"]
    assert "isn't fully implemented" in result["guidance"]


@pytest.mark.asyncio
async def test_overview_templates_truncated_does_not_suggest_page_per_page(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": []},
        "/members": {"members": _members(2), "page_context": {"has_more_page": False}},
        "/vitals/metrics": {"vitals": []},
        "/templates": {"templates": [{"template_id": "t1"}], "page_context": {"has_more_page": True}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="overview"))

    assert "page/per_page" not in result["guidance"]
    assert "isn't fully implemented" in result["guidance"]


@pytest.mark.asyncio
async def test_overview_providers_truncated_does_not_suggest_providers_by_privilege(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/facilities": {"facilities": []},
        "/members": {"members": _members(100), "page_context": {"has_more_page": True}},
        "/vitals/metrics": {"vitals": []},
        "/templates": {"templates": []},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="overview"))

    assert "providers_by_privilege" not in result["guidance"]
    assert "isn't fully implemented" in result["guidance"]


# ---------------------------------------------------------------------------
# Vibhu's second review on PR #51: the standalone "templates" case (not just
# the overview aggregation) sent per_page=100 but never read page_context —
# so it never set list_truncated at all.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_templates_truncated_sets_the_flag_and_warns(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/templates": {"templates": [{"template_id": "t1"}], "page_context": {"has_more_page": True}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="templates"))

    assert result["list_truncated"] is True
    assert "WARNING" in result["guidance"]
    assert "more templates exist" in result["guidance"]
    assert "isn't fully implemented" in result["guidance"]


@pytest.mark.asyncio
async def test_templates_single_page_is_not_flagged(monkeypatch) -> None:
    fake = _FakeAPIClient(get_responses={
        "/templates": {"templates": [{"template_id": "t1"}], "page_context": {"has_more_page": False}},
    })
    _patch_client(monkeypatch, fake)

    result = _payload(await core_tools.getPracticeInfo(info_type="templates"))

    assert result["list_truncated"] is False
    assert "WARNING" not in result["guidance"]
