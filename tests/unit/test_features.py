"""Tests for cross-layer feature extraction.

The contract these protect: the feature vector is **fixed-width, ordered,
finite and identical between training and serving**. Every bug this file
catches is one that would otherwise show up as a model that scores well and
predicts badly.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from nrcopilot.cem.model import CEMEvent, Layer, ProcedureType, Severity
from nrcopilot.features import (
    MISSING,
    extract_features,
    feature_names,
    features_to_matrix,
)

T0 = datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc)


def ev(
    offset: float,
    layer: Layer,
    message: str,
    *,
    severity: Severity = Severity.INFO,
    procedure: ProcedureType | None = None,
    **params: float,
) -> CEMEvent:
    return CEMEvent(
        timestamp=T0 + timedelta(seconds=offset),
        layer=layer,
        message=message,
        severity=severity,
        procedure=procedure,
        ue_id="ue-1",
        cell_id="cell-1",
        parameters=dict(params),
    )


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
def test_schema_is_fixed_width_regardless_of_input():
    names = feature_names()
    assert len(names) > 100
    for events in (
        [],
        [ev(0, Layer.PHY, "DL_MEASUREMENT", sinr_db=12.0)],
        [ev(i, Layer.RRC, "RRC_SETUP_REQUEST") for i in range(20)],
    ):
        assert extract_features(events).names == names


def test_feature_names_are_unique():
    names = feature_names()
    assert len(names) == len(set(names)), "duplicate feature name would silently shadow"


def test_empty_session_produces_a_valid_all_finite_vector():
    vector = extract_features([])
    arr = vector.as_array()
    assert arr.shape == (len(feature_names()),)
    assert np.isfinite(arr).all()


def test_every_value_is_finite_for_pathological_input():
    """A single event means zero duration — every rate must survive it."""
    vector = extract_features([ev(0, Layer.PHY, "DL_MEASUREMENT", sinr_db=5.0)])
    assert np.isfinite(vector.as_array()).all()


def test_extraction_is_order_independent():
    events = [
        ev(2, Layer.MAC, "HARQ_RETRANSMISSION"),
        ev(0, Layer.PHY, "DL_MEASUREMENT", sinr_db=3.0),
        ev(1, Layer.RLC, "RLC_RETRANSMISSION"),
    ]
    assert extract_features(events).values == extract_features(list(reversed(events))).values


# ---------------------------------------------------------------------------
# Missing-value handling
# ---------------------------------------------------------------------------
def test_absent_metric_uses_the_sentinel_and_clears_its_presence_flag():
    features = extract_features([ev(0, Layer.PHY, "DL_MEASUREMENT", sinr_db=8.0)]).as_dict()
    assert features["phy_sinr_db_present"] == 1.0
    assert features["phy_sinr_db_min"] == pytest.approx(8.0)
    # RSRP was never logged.
    assert features["phy_rsrp_dbm_present"] == 0.0
    assert features["phy_rsrp_dbm_min"] == MISSING


def test_sentinel_is_distinguishable_from_a_real_low_reading():
    """A real −120 dBm reading must not be confused with 'never logged'."""
    logged = extract_features([ev(0, Layer.PHY, "DL_MEASUREMENT", rsrp_dbm=-120.0)]).as_dict()
    absent = extract_features([ev(0, Layer.PHY, "DL_MEASUREMENT")]).as_dict()
    assert logged["phy_rsrp_dbm_min"] != absent["phy_rsrp_dbm_min"]
    assert logged["phy_rsrp_dbm_present"] != absent["phy_rsrp_dbm_present"]


# ---------------------------------------------------------------------------
# The cross-layer signal
# ---------------------------------------------------------------------------
def test_earliest_error_depth_identifies_a_phy_origin():
    """PHY breaks first, RRC fails later — the origin is PHY (depth 6)."""
    events = [
        ev(0.0, Layer.PHY, "PDSCH_DECODE_FAIL", severity=Severity.HIGH),
        ev(0.5, Layer.MAC, "HARQ_RETRANSMISSION"),
        ev(1.0, Layer.RLC, "RLC_RETRANSMISSION"),
        ev(2.0, Layer.RRC, "RADIO_LINK_FAILURE", severity=Severity.CRITICAL),
    ]
    features = extract_features(events).as_dict()
    assert features["xlayer_earliest_error_depth"] == float(Layer.PHY.depth)
    assert features["xlayer_n_layers_with_errors"] >= 3


def test_earliest_error_depth_identifies_an_rrc_origin():
    """A configuration rejection with healthy lower layers originates at RRC."""
    events = [
        ev(0.0, Layer.PHY, "DL_MEASUREMENT", sinr_db=20.0, rsrp_dbm=-80.0),
        ev(0.5, Layer.MAC, "MAC_PDU"),
        ev(1.0, Layer.RRC, "RRC_RECONFIGURATION_FAILURE", severity=Severity.HIGH),
    ]
    features = extract_features(events).as_dict()
    assert features["xlayer_earliest_error_depth"] == float(Layer.RRC.depth)
    assert features["xlayer_n_layers_with_errors"] == 1.0


def test_simultaneous_errors_break_the_tie_toward_the_deeper_layer():
    """Causation runs upward, so a tie resolves to the lower layer."""
    events = [
        ev(0.0, Layer.RRC, "RADIO_LINK_FAILURE", severity=Severity.CRITICAL),
        ev(0.0, Layer.PHY, "PDSCH_DECODE_FAIL", severity=Severity.HIGH),
    ]
    features = extract_features(events).as_dict()
    assert features["xlayer_earliest_error_depth"] == float(Layer.PHY.depth)


def test_first_error_fraction_is_normalised_across_session_lengths():
    short = [ev(0, Layer.PHY, "DL_MEASUREMENT"), ev(5, Layer.PHY, "PDSCH_DECODE_FAIL"),
             ev(10, Layer.PHY, "DL_MEASUREMENT")]
    long = [ev(0, Layer.PHY, "DL_MEASUREMENT"), ev(50, Layer.PHY, "PDSCH_DECODE_FAIL"),
            ev(100, Layer.PHY, "DL_MEASUREMENT")]
    a = extract_features(short).as_dict()["phy_first_error_frac"]
    b = extract_features(long).as_dict()["phy_first_error_frac"]
    assert a == pytest.approx(b, abs=0.01)
    assert 0.0 <= a <= 1.0


def test_slope_distinguishes_a_falling_metric_from_a_steadily_low_one():
    falling = [ev(i, Layer.PHY, "DL_MEASUREMENT", sinr_db=20.0 - 2 * i) for i in range(8)]
    flat = [ev(i, Layer.PHY, "DL_MEASUREMENT", sinr_db=6.0) for i in range(8)]
    assert extract_features(falling).as_dict()["phy_sinr_db_slope"] < -1.0
    assert extract_features(flat).as_dict()["phy_sinr_db_slope"] == pytest.approx(0.0, abs=1e-6)


# ---------------------------------------------------------------------------
# Layer-specific signals
# ---------------------------------------------------------------------------
def test_harq_process_concentration_separates_a_node_defect_from_radio():
    """Retransmissions on one process ID at good radio is a node defect."""
    concentrated = [ev(i, Layer.MAC, "HARQ_RETRANSMISSION", harq_process_id=3) for i in range(10)]
    spread = [ev(i, Layer.MAC, "HARQ_RETRANSMISSION", harq_process_id=i % 8) for i in range(10)]
    a = extract_features(concentrated).as_dict()
    b = extract_features(spread).as_dict()
    assert a["mac_harq_process_concentration"] > b["mac_harq_process_concentration"]
    assert a["mac_harq_distinct_processes"] < b["mac_harq_distinct_processes"]


def test_rach_progress_markers_pinpoint_where_the_procedure_stopped():
    stalled = [
        ev(0, Layer.MAC, "RA_PREAMBLE_SENT"),
        ev(1, Layer.MAC, "RAR_RECEIVED"),
        ev(2, Layer.MAC, "MSG3_TRANSMITTED"),
    ]
    features = extract_features(stalled).as_dict()
    assert features["mac_rar_received"] == 1.0
    assert features["mac_msg3_sent"] == 1.0
    # Never got to contention resolution — the failure is at Msg4.
    assert features["mac_contention_resolved"] == 0.0


def test_sdap_flows_per_drb_detects_collapsed_qos_mapping():
    collapsed = [ev(i, Layer.SDAP, "QFI_TO_DRB_MAPPED", qfi=i + 1, drb_id=1) for i in range(4)]
    healthy = [ev(i, Layer.SDAP, "QFI_TO_DRB_MAPPED", qfi=i + 1, drb_id=i + 1) for i in range(4)]
    assert extract_features(collapsed).as_dict()["sdap_flows_per_drb"] == pytest.approx(4.0)
    assert extract_features(healthy).as_dict()["sdap_flows_per_drb"] == pytest.approx(1.0)


def test_timer_expiry_flags_are_set_per_timer():
    features = extract_features([ev(0, Layer.RRC, "T304_EXPIRY", severity=Severity.HIGH)]).as_dict()
    assert features["timer_t304_expiry"] == 1.0
    assert features["timer_t310_expiry"] == 0.0


def test_procedure_one_hot_reflects_the_events():
    events = [ev(0, Layer.RRC, "RRC_SETUP_REQUEST", procedure=ProcedureType.RRC_SETUP)]
    features = extract_features(events).as_dict()
    assert features["proc_rrc_setup"] == 1.0
    assert features["proc_handover"] == 0.0


# ---------------------------------------------------------------------------
# Matrix assembly
# ---------------------------------------------------------------------------
def test_matrix_assembly_is_rectangular_and_finite():
    sessions = [
        [ev(0, Layer.PHY, "DL_MEASUREMENT", sinr_db=10.0)],
        [ev(0, Layer.RRC, "RRC_SETUP_REQUEST"), ev(1, Layer.MAC, "RA_PREAMBLE_SENT")],
        [],
    ]
    X, names = features_to_matrix(sessions)
    assert X.shape == (3, len(names))
    assert np.isfinite(X).all()
    assert X.dtype == np.float32


def test_empty_batch_still_returns_the_schema():
    X, names = features_to_matrix([])
    assert X.shape == (0, len(feature_names()))
    assert names == feature_names()
