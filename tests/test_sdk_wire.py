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
from unitares_sdk.errors import IdentityBootstrapRefused, VerdictError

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
async def test_doctor_rejects_a_core_missing_a_lifecycle_capability():
    reply = _list_tools_reply("3.1.0")
    reply["tools"] = [{"name": "start_session"}]
    factory, _ = _wired_client(PROGRESSIVE_SURFACE, [reply])
    report = await run_live_doctor(ResidentConfig(), client_factory=factory)

    assert report["status"] == "error"
    assert "sync_state" in report["checks"]["contract_compatibility"]["error"]


def _checkin_reply(effective: str, recommended: str | None = None) -> dict:
    """A full-mode sync_state reply in the shape Core 4.x returns.

    Core keeps the monitor's raw recommendation in ``policy_evaluation`` and
    projects ``decision.action`` to the effective action for the operator's
    actuation posture.
    """
    return {
        "success": True,
        "tool": "sync_state",
        "next_action": "continue",
        "state_summary": {"action": effective},
        "raw_governance": {
            "decision": {"action": effective},
            "policy_evaluation": {"action": recommended or effective},
        },
    }


async def _check_in(reply: dict) -> AsyncMock:
    factory, session = _wired_client(PROGRESSIVE_SURFACE, [reply])
    agent = ResidentAgent(ResidentConfig(), backend=None)  # type: ignore[arg-type]
    async with factory() as client:
        await agent._handle_cycle_result(
            client, CycleResult(summary="bounded work", confidence=0.7)
        )
    return session


@pytest.mark.asyncio
async def test_effective_proceed_checks_in():
    session = await _check_in(_checkin_reply("proceed"))
    assert session.call_tool.await_args.args[0] == "sync_state"


@pytest.mark.asyncio
async def test_observed_pause_recommendation_does_not_stop_the_resident():
    """Core 4.x default posture: a recommended pause is advice, not a hold."""
    await _check_in(_checkin_reply("proceed", recommended="pause"))


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["pause", "reject"])
async def test_effective_pause_or_reject_surfaces_as_verdict_error(verdict):
    with pytest.raises(VerdictError) as raised:
        await _check_in(_checkin_reply(verdict))
    assert raised.value.verdict == verdict


@pytest.mark.asyncio
async def test_failed_resume_never_falls_back_to_a_fresh_mint(tmp_path):
    """An anchor whose proof Core refuses must stop the cycle, not onboard."""
    anchor = tmp_path / "anchor.json"
    anchor.write_text(
        json.dumps(
            {
                "agent_uuid": "11111111-2222-3333-4444-555555555555",
                "continuity_token": "v1.stale",
            }
        )
    )
    factory, session = _wired_client(
        PROGRESSIVE_SURFACE + ("identity", "onboard"),
        [{"success": False, "error": "continuity proof rejected"}] * 2,
    )
    agent = ResidentAgent(ResidentConfig(), backend=None)  # type: ignore[arg-type]
    agent.session_file = anchor
    agent.legacy_session_file = None

    async with factory() as client:
        with pytest.raises(Exception, match="continuity proof rejected"):
            await agent._ensure_identity(client)

    called = [call.args[0] for call in session.call_tool.await_args_list]
    assert called and set(called) == {"identity"}
    assert "onboard" not in called and "start_session" not in called


@pytest.mark.asyncio
async def test_missing_anchor_makes_no_core_call(tmp_path, monkeypatch):
    monkeypatch.delenv("UNITARES_FIRST_RUN", raising=False)
    factory, session = _wired_client(PROGRESSIVE_SURFACE, [])
    agent = ResidentAgent(ResidentConfig(), backend=None)  # type: ignore[arg-type]
    agent.session_file = tmp_path / "absent.json"
    agent.legacy_session_file = None

    async with factory() as client:
        with pytest.raises(IdentityBootstrapRefused):
            await agent._ensure_identity(client)
    session.call_tool.assert_not_awaited()
