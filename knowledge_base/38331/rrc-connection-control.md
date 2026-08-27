---
spec: "38.331"
title: "NR RRC — connection control, reconfiguration and failure handling"
layer: RRC
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["RRCSetup", "RRCReconfiguration", "RRCReestablishment", "RadioLinkFailure", "T310", "T300", "T304", "T311"]
---

# TS 38.331 — RRC connection control

## §5.3.3 RRC connection establishment

The UE initiates RRC connection establishment by sending `RRCSetupRequest` on
SRB0 and starting timer **T300**. The gNB answers with `RRCSetup`, and the UE
replies `RRCSetupComplete` on SRB1, which stops T300.

**T300 expiry (§5.3.3.7).** On expiry the UE resets MAC, releases the MAC
configuration, and re-establishes RLC for SRB0. It then informs upper layers of
the failure. Repeated T300 expiry with no `RRCSetup` and no `RRCReject` means
the network is not answering at all — distinct from an explicit rejection,
because the network made no decision. Investigate gNB processing latency and
the NG interface state rather than admission policy.

**Release note.** From Release 17, small data transmission allows a UE in
INACTIVE to send data without a full connection establishment, so a Release 17
or later log may legitimately show data activity with no preceding
`RRCSetupRequest`.

## §5.3.5 RRC reconfiguration

`RRCReconfiguration` carries the configuration of cell groups, radio bearers,
measurement configuration and, where applicable, the handover command. The UE
answers `RRCReconfigurationComplete` on success.

**Reconfiguration failure (§5.3.5.8).** If the UE cannot comply, it does not
send a Complete message. Instead it initiates re-establishment with cause
`reconfigurationFailure`. The distinction that matters when reading a log:

* The lower layers were healthy → a **configuration compatibility** problem.
  The gNB asked for something this UE cannot do, and the UE capability
  information needed to avoid that was already available.
* The lower layers were degraded → the reconfiguration probably never arrived
  intact. Fix the radio problem first; the reconfiguration failure is downstream.

**Reconfiguration with sync (handover).** When `reconfigurationWithSync` is
present the UE starts **T304**, performs random access on the target cell, and
sends `RRCReconfigurationComplete` there. T304 expiry means the target access
failed, and the UE reverts to re-establishment.

## §5.3.10 Radio link failure

The UE declares RLF when any of the following occur:

* **T310 expiry** — physical layer problem. T310 starts on N310 consecutive
  out-of-sync indications and stops on N311 consecutive in-sync indications.
* **Random access problem** indicated from MAC — see TS 38.321 §5.1.4.
* **RLC maximum retransmissions reached** — see TS 38.322 §5.3.2.

The critical reading point: **RLF is a symptom, and the cause is written in
which of these three triggers fired.** A log showing RLF alone answers nothing.
The useful question is which layer reported the problem that led to it, and the
`rlf-Cause` field records exactly that when the node logs at full verbosity.

On RLF the UE starts **T311** and attempts re-establishment. If T311 expires
before a suitable cell is found, the UE moves to RRC_IDLE and the connection is
lost outright.

## §5.3.7 RRC re-establishment

Re-establishment is the recovery path after RLF, handover failure,
reconfiguration failure or integrity check failure. The `reestablishmentCause`
therefore identifies which of those happened, and is the single most useful
field in the message.

The target cell must have a valid UE context. `RRCReestablishmentReject` with
"UE context not found" means the UE selected a cell that was never prepared —
usually a missing Xn relation or a stale context after a failed handover.

## §7.1 Timers

| Timer | Typical value | Started when | On expiry |
|---|---|---|---|
| T300 | 100–2000 ms | `RRCSetupRequest` sent | Reset MAC, inform upper layers |
| T301 | 100–2000 ms | `RRCReestablishmentRequest` sent | Go to RRC_IDLE |
| T304 | 50–2000 ms | `reconfigurationWithSync` received | Handover failure, re-establish |
| T310 | 0–2000 ms | N310 out-of-sync indications | Declare radio link failure |
| T311 | 1000–30000 ms | RLF or handover failure | Go to RRC_IDLE |
| T319 | 100–1000 ms | `RRCResumeRequest` sent | Resume failure |

## §5.6.1 UE capability transfer

The gNB requests capabilities with `UECapabilityEnquiry` and the UE answers
`UECapabilityInformation`. Any configuration the gNB subsequently sends must
respect what was reported. A reconfiguration rejected as unsupported after a
successful capability exchange is a gNB-side defect: the information required
to avoid it had already been received.
