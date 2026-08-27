"""3GPP release registry — the backbone of release-aware analysis.

Section 6 of the design brief makes the case: TS 38.331 differs materially
between Release 15 and Release 19, so "search 38.331" is not a well-formed
query. Every clause in the knowledge base, every rule in the rule engine and
every retrieval call carries a release, and the system prefers the release the
log actually came from.

This module is the single source of truth for:

* which releases exist and what each one introduced;
* the spec version numbering that goes with each release (38.331 v16.x.x is
  Release 16, and so on);
* which features are *available* in a release — used by the rule engine to
  avoid flagging a Release 18 feature as missing from a Release 16 log;
* the icon and colour each release gets in the UI selector.

Release content below is drawn from the 3GPP release descriptions and the
version numbering convention in TR 21.915/916/917/918 and the 38-series
specification listings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Release(str, Enum):
    """A 3GPP release. ``AUTO`` asks the system to infer it from the logs."""

    AUTO = "auto"
    REL_15 = "Rel-15"
    REL_16 = "Rel-16"
    REL_17 = "Rel-17"
    REL_18 = "Rel-18"
    REL_19 = "Rel-19"

    @property
    def number(self) -> int:
        """Numeric release, or 0 for ``AUTO``. Used for ordering comparisons."""
        return 0 if self is Release.AUTO else int(self.value.split("-")[1])

    def __lt__(self, other: object) -> bool:  # type: ignore[override]
        if isinstance(other, Release):
            return self.number < other.number
        return NotImplemented


@dataclass(frozen=True)
class ReleaseInfo:
    """Everything the system knows about one release."""

    release: Release
    label: str
    marketing_name: str
    spec_version_prefix: str
    icon: str
    colour: str
    summary: str
    #: Capabilities introduced in this release. A capability is available in a
    #: release if it was introduced in that release or any earlier one.
    introduces: list[str] = field(default_factory=list)
    frozen_year: str = ""


#: Ordered oldest-first. The UI renders these as the release selector row.
RELEASES: dict[Release, ReleaseInfo] = {
    Release.REL_15: ReleaseInfo(
        release=Release.REL_15,
        label="Release 15",
        marketing_name="5G Phase 1",
        spec_version_prefix="15",
        icon="①",
        colour="#64748B",
        frozen_year="2019",
        summary=(
            "First full 5G NR release. NSA and SA, eMBB, the baseline "
            "RRC/PDCP/RLC/MAC/PHY procedures the whole stack still rests on."
        ),
        introduces=[
            "nr_sa", "nr_nsa", "embb", "bwp", "beam_management",
            "network_slicing_basic", "dual_connectivity", "sdap",
        ],
    ),
    Release.REL_16: ReleaseInfo(
        release=Release.REL_16,
        label="Release 16",
        marketing_name="5G Phase 2",
        spec_version_prefix="16",
        icon="②",
        colour="#0EA5E9",
        frozen_year="2020",
        summary=(
            "URLLC enhancements, NR-U in unlicensed spectrum, V2X sidelink, "
            "integrated access and backhaul, positioning, and two-step RACH."
        ),
        introduces=[
            "urllc", "nr_u", "v2x_sidelink", "iab", "positioning",
            "two_step_rach", "pdcp_duplication_enhanced", "cli_rim",
            "mobility_enhancement", "ue_power_saving",
        ],
    ),
    Release.REL_17: ReleaseInfo(
        release=Release.REL_17,
        label="Release 17",
        marketing_name="5G Advanced foundation",
        spec_version_prefix="17",
        icon="③",
        colour="#2563EB",
        frozen_year="2022",
        summary=(
            "RedCap for reduced-capability devices, NTN, coverage enhancement, "
            "multi-SIM, and above-52.6 GHz operation."
        ),
        introduces=[
            "redcap", "ntn", "coverage_enhancement", "multi_sim",
            "fr2_extension", "nr_positioning_enhanced", "slicing_enhanced",
            "small_data_transmission", "conditional_handover_enhanced",
        ],
    ),
    Release.REL_18: ReleaseInfo(
        release=Release.REL_18,
        label="Release 18",
        marketing_name="5G-Advanced",
        spec_version_prefix="18",
        icon="④",
        colour="#7C3AED",
        frozen_year="2024",
        summary=(
            "The first 5G-Advanced release. AI/ML for the air interface, "
            "network energy saving, full-duplex, mobility without interruption "
            "(LTM), and XR-specific enhancements."
        ),
        introduces=[
            "ai_ml_air_interface", "network_energy_saving", "duplex_evolution",
            "ltm", "xr_enhancements", "mimo_evolution", "sidelink_evolution",
            "redcap_enhanced", "ntn_enhanced", "mobility_no_interruption",
        ],
    ),
    Release.REL_19: ReleaseInfo(
        release=Release.REL_19,
        label="Release 19",
        marketing_name="5G-Advanced Phase 2",
        spec_version_prefix="19",
        icon="⑤",
        colour="#DB2777",
        frozen_year="2025",
        summary=(
            "Continues 5G-Advanced: AI/ML air-interface expansion, ambient IoT, "
            "ISAC, further energy saving, and the on-ramp toward 6G study."
        ),
        introduces=[
            "ai_ml_expanded", "ambient_iot", "isac", "energy_saving_enhanced",
            "mimo_advanced", "ntn_phase3", "lp_wus",
        ],
    ),
}

#: Ordered list for the UI selector, oldest first.
ORDERED_RELEASES: list[Release] = [
    Release.REL_15, Release.REL_16, Release.REL_17, Release.REL_18, Release.REL_19
]

DEFAULT_RELEASE = Release.REL_18


def info(release: Release) -> ReleaseInfo:
    """Look up release metadata, defaulting to the newest for ``AUTO``."""
    if release is Release.AUTO:
        return RELEASES[DEFAULT_RELEASE]
    return RELEASES[release]


def supports(release: Release, capability: str) -> bool:
    """Is *capability* available in *release*?

    A capability is available if it was introduced in this release or any
    earlier one. This is what stops the rule engine from reporting "two-step
    RACH not attempted" against a Release 15 log, where two-step RACH does not
    exist.
    """
    target = info(release).release
    for candidate in ORDERED_RELEASES:
        if capability in RELEASES[candidate].introduces:
            return candidate.number <= target.number
    # Unknown capabilities are treated as always available rather than never,
    # so a typo degrades to a permissive check instead of a silent false alarm.
    return True


def introduced_in(capability: str) -> Release | None:
    """Which release first defined *capability*, if any."""
    for candidate in ORDERED_RELEASES:
        if capability in RELEASES[candidate].introduces:
            return candidate
    return None


def parse_release(value: str | Release | None) -> Release:
    """Coerce loose user or log input into a :class:`Release`.

    Accepts ``"18"``, ``"Rel-18"``, ``"release 18"``, ``"R18"``, ``"v18.4.0"``
    and the enum itself, because all of those appear in real vendor logs and
    in API query strings.
    """
    if value is None:
        return Release.AUTO
    if isinstance(value, Release):
        return value

    text = str(value).strip().lower()
    if not text or text in ("auto", "auto-detect", "any"):
        return Release.AUTO

    digits = "".join(ch for ch in text if ch.isdigit())
    if digits:
        # "v18.4.0" and "1840" both start with the release number.
        for candidate in ORDERED_RELEASES:
            if digits.startswith(candidate.value.split("-")[1]):
                return candidate
    for candidate in ORDERED_RELEASES:
        if candidate.value.lower() == text:
            return candidate
    return Release.AUTO


def selector_payload() -> list[dict[str, object]]:
    """Data the UI needs to render the release selector row."""
    return [
        {
            "value": r.value,
            "label": info(r).label,
            "short": f"R{info(r).release.number}",
            "icon": info(r).icon,
            "colour": info(r).colour,
            "marketing_name": info(r).marketing_name,
            "frozen": info(r).frozen_year,
            "summary": info(r).summary,
            "introduces": info(r).introduces,
        }
        for r in ORDERED_RELEASES
    ]
