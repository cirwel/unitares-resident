from __future__ import annotations

import sys
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet
from packaging.version import Version

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from bump_sdk_pin import next_pin  # noqa: E402
from check_sdk_drift import DriftError, assess, read_pin  # noqa: E402

PIN = SpecifierSet(">=0.3.0,<0.4.0")


def test_reads_the_real_pin_from_this_repo():
    """Not a fixture: if the dependency is renamed, this check goes blind.

    Version-agnostic on purpose: naming the current floor here made every pin
    bump (including the ones bump_sdk_pin.py opens) fail this test. What stays
    fixed is the shape: one `>=` floor plus one `<M.N.0` minor ceiling at or
    one minor above the single-minor window `bump_sdk_pin.py` writes (wider by
    one minor only when pre-validating an upcoming SDK minor before PyPI tag).
    """
    root = Path(__file__).resolve().parents[1]
    pin = read_pin((root / "pyproject.toml").read_text())
    floors = [spec.version for spec in pin if spec.operator == ">="]
    ceilings = [spec.version for spec in pin if spec.operator == "<"]
    assert len(pin) == 2 and len(floors) == 1 and len(ceilings) == 1, (
        f"expected '>=floor,<ceiling' in {pin}"
    )
    default_window = SpecifierSet(next_pin(floors[0]))
    default_ceiling = Version(
        next(spec.version for spec in default_window if spec.operator == "<")
    )
    ceiling = Version(ceilings[0])
    assert ceiling.micro == 0 and ceiling.pre is None
    assert default_ceiling <= ceiling <= Version(
        f"{default_ceiling.major}.{default_ceiling.minor + 1}.0"
    )


@pytest.mark.parametrize(
    "pyproject",
    [
        '[project]\ndependencies = ["httpx>=0.27"]\n',
        '[project]\ndependencies = ["unitares-sdk"]\n',
        '[project]\ndependencies = ["unitares-sdk>=not-a-version"]\n',
    ],
)
def test_unreadable_pin_raises_instead_of_reporting_clean(pyproject: str):
    """A missing subject must never render as 'no drift'.

    Absent dependency, absent specifier and unparseable specifier all produce
    zero findings if handled quietly, which is indistinguishable from health.
    """
    with pytest.raises(DriftError):
        read_pin(pyproject)


def test_no_drift_when_pin_covers_the_latest_release():
    report = assess(["0.2.2", "0.3.0"], PIN)
    assert report["drift"] is False
    assert report["highest_allowed_by_pin"] == "0.3.0"
    assert report["published_beyond_pin"] == []


def test_drift_when_core_publishes_past_the_upper_bound():
    """The failure this exists for: nothing breaks, the pin just stops tracking."""
    report = assess(["0.3.0", "0.4.0", "0.4.1"], PIN)
    assert report["drift"] is True
    assert report["published_beyond_pin"] == ["0.4.0", "0.4.1"]
    assert report["latest_published"] == "0.4.1"


def test_prereleases_do_not_count_as_drift():
    """A 0.4.0a1 is not a contract Resident should be chasing."""
    report = assess(["0.3.0", "0.4.0a1", "0.4.0rc2"], PIN)
    assert report["drift"] is False


def test_pin_matching_nothing_is_reported_separately():
    """Distinct from drift, and worse: the pin resolves to no release at all."""
    report = assess(["0.2.2", "0.4.0"], PIN)
    assert report["pin_matches_nothing"] is True


def test_malformed_upstream_versions_are_skipped_not_fatal():
    report = assess(["0.3.0", "not-a-version", "0.4.0"], PIN)
    assert report["drift"] is True
    assert "not-a-version" not in report["published_beyond_pin"]


def test_no_parseable_versions_is_blind_not_clean():
    with pytest.raises(DriftError):
        assess(["nonsense", "also-nonsense"], PIN)
