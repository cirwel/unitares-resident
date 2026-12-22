"""Resident against the real installed SDK client, with only the MCP session faked.

The other doctor tests inject a fake client, which skips the SDK's own
transport discovery, progressive ``use_tool`` routing, and check-in parsing.
These drive the real ``GovernanceClient`` so a change in any of those
surfaces fails here instead of against a live Core.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from unitares_sdk.agent import CycleResult
from unitares_sdk.client import GovernanceClient
from unitares_sdk.errors import (
    GovernanceToolRefused,
    IdentityBootstrapRefused,
    VerdictError,
)

from unitares_resident import ResidentAgent, ResidentConfig
from unitares_resident.cli import run_live_doctor
from unitares_resident.contract import REQUIRED_LIFECYCLE_CAPABILITIES


def _contract(version: str) -> dict:
    return {
        "schema": "unitares.interface-contract.v1",
        "version": version,
        "federation": {
            "negotiation": {"tool": "list_tools"},
            "mcp": {"version_specifier": ">=1.26.0,<3.0.0"},
            "lifecycle": {
                "schema": "unitares.lifecycle-envelope.v1",
                "capabilities": list(REQUIRED_LIFECYCLE_CAPABILITIES),
                "success_envelope": {"required": ["success", "tool", "next_action"]},
            },
        },
    }


def _reply(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(payload))])


def _catalog(*names: str) -> SimpleNamespace:
    return SimpleNamespace(
        tools=[SimpleNamespace(name=name) for name in names], nextCursor=None
    )


def _wired_client(advertised: tuple[str, ...], replies: list[dict]):
    """A real GovernanceClient whose MCP session is the only fake."""

    session = AsyncMock()
    session.list_tools.return_value = _catalog(*advertised)
    session.call_tool.side_effect = [_reply(payload) for payload in replies]

    class WiredClient(GovernanceClient):
        async def connect(self) -> None:
            self._session = session
            await self._discover_tools()

        async def disconnect(self) -> None:
            self._session = None

    return WiredClient, session


def _list_tools_reply(version: str) -> dict:
    return {
        "success": True,
        "tool": "list_tools",
        "next_action": "describe_tool",
        "interface_contract": _contract(version),
        "tools": [{"name": name} for name in REQUIRED_LIFECYCLE_CAPABILITIES],
    }


PROGRESSIVE_SURFACE = (*REQUIRED_LIFECYCLE_CAPABILITIES, "list_tools", "use_tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["2.5.0", "2.11.0", "3.1.0"])
async def test_doctor_negotiates_through_the_real_sdk_client(version):
    factory, session = _wired_client(PROGRESSIVE_SURFACE, [_list_tools_reply(version)])
    report = await run_live_doctor(ResidentConfig(), client_factory=factory)

    assert report["status"] == "ok", report
    assert report["checks"]["contract_compatibility"]["interface"]["version"] == (
        version
    )
    session.call_tool.assert_awaited_once()
    assert session.call_tool.await_args.args[0] == "list_tools"


@pytest.mark.asyncio
async def test_doctor_reaches_list_tools_through_use_tool_when_not_advertised():
    """A reduced default surface must not break negotiation."""
    factory, session = _wired_client(
        (*REQUIRED_LIFECYCLE_CAPABILITIES, "use_tool"),
        [_list_tools_reply("3.1.0")],
    )
    report = await run_live_doctor(ResidentConfig(), client_factory=factory)

    assert report["status"] == "ok", report
    wire_name, wire_args = session.call_tool.await_args.args
    assert wire_name == "use_tool"
    assert wire_args["tool_name"] == "list_tools"
    assert wire_args["arguments"]["lite"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", REQUIRED_LIFECYCLE_CAPABILITIES)
async def test_doctor_rejects_a_core_that_does_not_advertise_a_capability(missing):
    reply = _list_tools_reply("3.1.0")
    reply["tools"] = [
        {"name": name} for name in REQUIRED_LIFECYCLE_CAPABILITIES if name != missing
    ]
    factory, _ = _wired_client(PROGRESSIVE_SURFACE, [reply])
    report = await run_live_doctor(ResidentConfig(), client_factory=factory)

    assert report["status"] == "error"
    error = report["checks"]["contract_compatibility"]["error"]
    assert error == f"list_tools did not advertise {missing!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", REQUIRED_LIFECYCLE_CAPABILITIES)
async def test_doctor_rejects_a_contract_that_does_not_declare_a_capability(missing):
    reply = _list_tools_reply("3.1.0")
    reply["interface_contract"]["federation"]["lifecycle"]["capabilities"] = [
        name for name in REQUIRED_LIFECYCLE_CAPABILITIES if name != missing
    ]
    factory, _ = _wired_client(PROGRESSIVE_SURFACE, [reply])
    report = await run_live_doctor(ResidentConfig(), client_factory=factory)

    assert report["status"] == "error"
    error = report["checks"]["contract_compatibility"]["error"]
    assert error == f"lifecycle contract does not declare {missing!r}"


def _compact_checkin_reply(action: str) -> dict:
    """The default compact sync_state envelope: the verdict is the effective
    action, lifted to ``state_summary.action``; no ``raw_governance``."""
    return {
        "success": True,
        "tool": "sync_state",
        "next_action": "continue",
        "state_summary": {"action": action},
    }


def _full_checkin_reply(effective: str, recommended: str) -> dict:
    """A full-mode reply carrying only ``raw_governance`` (no ``state_summary``).

    Core keeps the monitor's raw recommendation in ``policy_evaluation`` and
    projects ``decision.action`` to the effective action for the operator's
    actuation posture, so the two can differ.
    """
    return {
        "success": True,
        "tool": "sync_state",
        "next_action": "continue",
        "raw_governance": {
            "decision": {"action": effective},
            "policy_evaluation": {"action": recommended},
        },
    }


def _assert_one_compact_checkin(session: AsyncMock) -> None:
    session.call_tool.assert_awaited_once()
    wire_name, wire_args = session.call_tool.await_args.args
    assert wire_name == "sync_state"
    # contract.py accepts interface 3.x because Resident names a response
    # mode; without one, 3.x returns a receipt that may omit next_action.
    assert wire_args["response_mode"] == "compact"
    assert wire_args["response_text"] == "bounded work"
    assert wire_args["confidence"] == 0.7


async def _check_in(reply: dict) -> AsyncMock:
    """Run one cycle result through the real client and check the wire call,
    on the error path too."""
    factory, session = _wired_client(PROGRESSIVE_SURFACE, [reply])
    agent = ResidentAgent(ResidentConfig(), backend=None)  # type: ignore[arg-type]
    try:
        async with factory() as client:
            await agent._handle_cycle_result(
                client, CycleResult(summary="bounded work", confidence=0.7)
            )
    finally:
        _assert_one_compact_checkin(session)
    return session


@pytest.mark.asyncio
async def test_effective_proceed_checks_in_once_in_compact_mode():
    await _check_in(_compact_checkin_reply("proceed"))


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["pause", "reject"])
async def test_compact_pause_or_reject_surfaces_as_verdict_error(verdict):
    with pytest.raises(VerdictError) as raised:
        await _check_in(_compact_checkin_reply(verdict))
    assert raised.value.verdict == verdict


@pytest.mark.asyncio
async def test_observed_pause_recommendation_does_not_stop_the_resident():
    """Core 4.x default posture: a recommended pause is advice, not a hold."""
    await _check_in(_full_checkin_reply("proceed", recommended="pause"))


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["pause", "reject"])
async def test_effective_pause_or_reject_surfaces_as_verdict_error(verdict):
    """The effective action decides, even when the recommendation says proceed."""
    with pytest.raises(VerdictError) as raised:
        await _check_in(_full_checkin_reply(verdict, recommended="proceed"))
    assert raised.value.verdict == verdict


@pytest.mark.asyncio
async def test_unassessed_checkin_is_recorded_without_a_verdict(monkeypatch):
    """A Core with no assessor returns a receipt. The Resident must neither
    stop nor report a verdict nobody gave."""
    on_after_checkin = AsyncMock()
    monkeypatch.setattr(ResidentAgent, "on_after_checkin", on_after_checkin)
    reply = {
        "success": True,
        "tool": "sync_state",
        "assessor": "none",
        "checkpoint": {
            "checkpoint_id": "c1",
            "seq": 1,
            "status": "accepted",
            "assessment": {"assessor": "none", "status": "not_requested"},
        },
    }
    await _check_in(reply)
    on_after_checkin.assert_not_awaited()

    await _check_in(_compact_checkin_reply("proceed"))
    on_after_checkin.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_run", [None, "1"])
async def test_failed_resume_never_falls_back_to_a_fresh_mint(
    tmp_path, monkeypatch, first_run
):
    """An anchor whose proof Core refuses must stop the cycle, not onboard,
    even when the operator has allowed a first run."""
    if first_run is None:
        monkeypatch.delenv("UNITARES_FIRST_RUN", raising=False)
    else:
        monkeypatch.setenv("UNITARES_FIRST_RUN", first_run)
    agent_uuid = "11111111-2222-3333-4444-555555555555"
    anchor = tmp_path / "anchor.json"
    anchor.write_text(
        json.dumps({"agent_uuid": agent_uuid, "continuity_token": "v1.stale"})
    )
    factory, session = _wired_client(
        PROGRESSIVE_SURFACE + ("identity", "onboard"),
        [
            {"success": False, "error": "continuity proof rejected"},
            # A fallback mint would get this reply and succeed, failing the
            # raises check below as well as the single-call check.
            {
                "success": True,
                "tool": "onboard",
                "next_action": "sync_state",
                "agent_uuid": "99999999-8888-7777-6666-555555555555",
                "client_session_id": "fresh-session",
            },
        ],
    )
    agent = ResidentAgent(ResidentConfig(), backend=None)  # type: ignore[arg-type]
    agent.session_file = anchor
    agent.legacy_session_file = None

    async with factory() as client:
        with pytest.raises(GovernanceToolRefused, match="continuity proof rejected"):
            await agent._ensure_identity(client)

    session.call_tool.assert_awaited_once()
    wire_name, wire_args = session.call_tool.await_args.args
    assert wire_name == "identity"
    assert wire_args["agent_uuid"] == agent_uuid
    assert wire_args["continuity_token"] == "v1.stale"
    assert wire_args["resume"] is True


@pytest.mark.asyncio
async def test_missing_anchor_bootstrap_makes_no_core_request(tmp_path, monkeypatch):
    monkeypatch.delenv("UNITARES_FIRST_RUN", raising=False)
    factory, session = _wired_client(PROGRESSIVE_SURFACE, [])
    agent = ResidentAgent(ResidentConfig(), backend=None)  # type: ignore[arg-type]
    agent.session_file = tmp_path / "absent.json"
    agent.legacy_session_file = None

    async with factory() as client:
        requests_after_connect = len(session.mock_calls)
        with pytest.raises(IdentityBootstrapRefused):
            await agent._ensure_identity(client)
        assert len(session.mock_calls) == requests_after_connect
    session.call_tool.assert_not_awaited()
