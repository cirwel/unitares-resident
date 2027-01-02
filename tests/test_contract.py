from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from unitares_resident.cli import run_live_doctor
from unitares_resident.config import ResidentConfig
from unitares_resident.contract import (
    REQUIRED_LIFECYCLE_CAPABILITIES,
    ContractCompatibilityError,
    validate_core_contract,
    validate_discovery,
)


def _contract(version: str = "1.1.0") -> dict:
    return {
        "schema": "unitares.interface-contract.v1",
        "version": version,
        "federation": {
            "negotiation": {"tool": "list_tools"},
            "mcp": {
                "version_specifier": ">=1.26.0,<3.0.0",
                "tested_majors": [1, 2],
                "newest_in_range_ci": "blocking",
            },
            "lifecycle": {
                "schema": "unitares.lifecycle-envelope.v1",
                "capabilities": list(REQUIRED_LIFECYCLE_CAPABILITIES),
                "success_envelope": {
                    "required": ["success", "tool", "next_action"]
                },
            },
        },
    }


def _discovery(version: str = "1.1.0") -> dict:
    return {
        "interface_contract": _contract(version),
        "tools": [{"name": name} for name in REQUIRED_LIFECYCLE_CAPABILITIES],
    }


def test_accepts_compatible_live_discovery():
    report = validate_discovery(_discovery())
    assert report["compatible"] is True
    assert report["interface"]["version"] == "1.1.0"
    assert report["lifecycle_envelope"] == "unitares.lifecycle-envelope.v1"


@pytest.mark.parametrize(
    "version",
    ["1.1.0", "1.52.0", "2.0.0", "2.5.0", "2.11.0", "3.0.0", "3.1.0", "4.0.0"],
)
def test_accepts_supported_interface_majors(version):
    """Core ships interface 1.x through 4.x; Resident's lifecycle contract holds."""
    report = validate_discovery(_discovery(version))
    assert report["compatible"] is True
    assert report["interface"]["version"] == version


def test_check_core_contract_accepts_2_11_0_artifact(tmp_path: Path):
    """Interface 2.11.0 adds progressive advertisement and opt-in receipt metadata."""
    artifact = _contract("2.11.0")
    artifact["advertisement"] = {
        "default_mode": "progressive",
        "progressive_entrypoints": ["list_tools", "describe_tool", "use_tool"],
    }
    artifact["capabilities"] = [
        {"name": name} for name in REQUIRED_LIFECYCLE_CAPABILITIES
    ]
    artifact["federation"]["lifecycle"]["success_envelope"]["opt_in_omissions"] = [
        {
            "tool": "sync_state",
            "arguments": {"response_mode": "receipt"},
            "schema": "sync_state.receipt.v1",
            "may_omit": ["next_action"],
        }
    ]
    contract_path = tmp_path / "interface-contract.v1.json"
    contract_path.write_text(json.dumps(artifact), encoding="utf-8")

    script = Path(__file__).resolve().parents[1] / "scripts" / "check_core_contract.py"
    proc = subprocess.run(
        [sys.executable, str(script), str(contract_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report = json.loads(proc.stdout)
    assert report["compatible"] is True
    assert report["interface"]["version"] == "2.11.0"


@pytest.mark.parametrize("version", ["1.0.0", "6.0.0", "banana"])
def test_rejects_unsupported_interface_versions(version):
    with pytest.raises(ContractCompatibilityError):
        validate_discovery(_discovery(version), sdk_supports_start_session=True)


def test_newer_major_error_names_the_supported_major():
    with pytest.raises(ContractCompatibilityError, match="supported major 5"):
        validate_discovery(_discovery("6.0.0"), sdk_supports_start_session=True)


def test_5x_requires_start_session_sdk_support(monkeypatch):
    from unitares_sdk import GovernanceClient

    # Default path against locked unitares-sdk 0.7.1 (dispatches onboard): refused.
    monkeypatch.delattr(GovernanceClient, "ONBOARD_TOOL", raising=False)
    with pytest.raises(ContractCompatibilityError, match="prunes onboard"):
        validate_discovery(_discovery("5.0.0"))

    # Default path when SDK declares ONBOARD_TOOL == "start_session": accepted.
    monkeypatch.setattr(
        GovernanceClient, "ONBOARD_TOOL", "start_session", raising=False
    )
    report = validate_discovery(_discovery("5.0.0"))
    assert report["compatible"] is True
    assert report["interface"]["version"] == "5.0.0"

    # Explicit override remains available for offline artifact checks.
    with pytest.raises(ContractCompatibilityError, match="prunes onboard"):
        validate_discovery(_discovery("5.0.0"), sdk_supports_start_session=False)


def test_rejects_missing_live_capability():
    tools = set(REQUIRED_LIFECYCLE_CAPABILITIES) - {"record_result"}
    with pytest.raises(ContractCompatibilityError, match="record_result"):
        validate_core_contract(_contract(), tools)


class _FakeClient:
    def __init__(self, payload, **kwargs):
        self.payload = payload
        self.kwargs = kwargs
        self.call = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def call_tool(self, name, arguments):
        self.call = (name, arguments)
        return self.payload


@pytest.mark.asyncio
async def test_live_doctor_uses_public_list_tools_handshake():
    clients = []

    def factory(**kwargs):
        client = _FakeClient(_discovery(), **kwargs)
        clients.append(client)
        return client

    report = await run_live_doctor(ResidentConfig(), client_factory=factory)

    assert report["status"] == "ok"
    assert report["checks"]["contract_compatibility"]["compatible"] is True
    assert clients[0].call == ("list_tools", {"lite": True})


@pytest.mark.asyncio
async def test_live_doctor_reports_connection_failure():
    class FailingClient(_FakeClient):
        async def __aenter__(self):
            raise OSError("Core unavailable")

    report = await run_live_doctor(
        ResidentConfig(),
        client_factory=lambda **kwargs: FailingClient({}, **kwargs),
    )

    assert report["status"] == "error"
    assert report["checks"]["core_connection"]["status"] == "error"
    assert report["checks"]["contract_compatibility"]["status"] == "skipped"
