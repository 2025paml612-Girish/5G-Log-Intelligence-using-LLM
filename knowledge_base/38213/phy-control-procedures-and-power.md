---
spec: "38.213"
title: "NR physical layer procedures for control — cell search, RACH power, beam management, power control"
layer: PHY
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["powerControl", "PRACH", "powerRamping", "beamFailure", "BFR", "TCI", "pathloss", "PHR", "timingAdvance", "cellSearch"]
---

# TS 38.213 — Physical layer procedures for control

## §7 Uplink power control

The UE sets PUSCH transmit power as, in essence:

```
P = min( P_CMAX ,  P_O + 10·log10(2^µ · M_RB) + α·PL + Δ_TF + f(i) )
```

* `P_CMAX` — maximum UE power (23 dBm for a typical FR1 power class 3 device)
* `P_O` — target received power (`p0-NominalWithGrant`)
* `α` — fractional pathloss compensation factor
* `PL` — pathloss, estimated by the UE from downlink RSRP
* `f(i)` — accumulated closed-loop TPC corrections

**The clamp at `P_CMAX` is the interesting case.** Once the UE is at maximum
power it cannot compensate for further pathloss, and every subsequent TPC
command is ignored. The MAC power headroom report goes negative (TS 38.321
§5.4.6). At that point:

* No scheduling decision can recover the uplink.
* Downlink may still look healthy, because downlink power is not constrained
  the same way. **An uplink-only failure with healthy downlink metrics is the
  signature of an uplink coverage limit**, and is a common misdiagnosis — the
  downlink numbers in the log look fine and invite a "no radio problem"
  conclusion.

## §7.1 Pathloss estimation

The UE derives pathloss from the configured downlink reference signal. If the
`pathlossReferenceRS` points at a beam or cell the UE is no longer using, the
estimate is wrong and the resulting transmit power is systematically wrong —
too low (uplink failures) or too high (uplink interference to neighbours).
A cell producing uplink interference to its neighbours with no obvious external
emitter is worth checking here.

## §8 Random access power ramping

| Parameter | Meaning |
|---|---|
| `preambleReceivedTargetPower` | Target received power at the gNB |
| `powerRampingStep` | dB increase per unsuccessful attempt |
| `preambleTransMax` | Attempts before declaring a random access problem |
| `ra-ResponseWindow` | Window in which a RAR must arrive |

Initial preamble power = `preambleReceivedTargetPower + PL`, then ramped.

**Reading the ramp is the fastest RACH diagnosis available:**

* **Power ramps to maximum, still no RAR** → the UE is not being heard.
  Coverage limit, or a PRACH configuration fault (root sequence, occasion,
  cell radius) — the two are separated by RSRP.
* **RAR received but Msg3 fails** → preamble detection worked; the problem is
  in the uplink data channel or contention resolution. Often multiple UEs chose
  the same preamble.
* **No ramping at all, immediate failure** → the UE never found a PRACH
  occasion. Configuration, not radio.
* **RACH at a target cell during handover** → this is a T304 handover failure.
  Diagnose the handover trigger and the target cell, not the source.

## §6 Beam failure detection and recovery

The UE monitors reference signals for beam failure. When the hypothetical BLER
of all monitored beams exceeds a threshold, a **beam failure instance** is
counted; `beamFailureInstanceMaxCount` instances within `beamFailureDetectionTimer`
declare **beam failure**. The UE then searches candidate beams and, on finding
one above `rsrp-ThresholdSSB`, performs a contention-free random access on the
recovery resources.

**Distinguishing beam failure from cell-level radio failure** is essential in
FR2:

* Beam failure with a candidate beam found → recovery succeeds, brief
  interruption, no RLF. The energy is present; the pointing was wrong.
* Beam failure with **no** candidate above threshold → the whole cell is out of
  reach; this escalates to RLF and re-establishment.

A log showing repeated beam failure recoveries at the same location is a beam
planning or blockage problem (an FR2-specific concern — a hand, a vehicle, a
building corner), not a power problem.

## §6.1 TCI states and QCL

Transmission configuration indication states tell the UE which reference signal
is quasi-co-located with the channel it is about to receive, so it knows which
beam and which channel properties to assume. A **TCI state mismatch after a
reconfiguration** means the UE listens with the wrong spatial filter: reception
fails completely while every power metric looks correct. It is one of the few
faults that produces total failure with no degradation in the measurements
leading up to it.

## §4.2 Timing advance

The gNB issues a timing advance command so uplink transmissions arrive aligned
at the receiver. `timeAlignmentTimer` bounds its validity; on expiry the UE
releases uplink resources and must perform random access to regain
synchronisation. Periodic RACH from an otherwise healthy connected UE is usually
`timeAlignmentTimer` expiry rather than a fault.

## Release notes

* **Release 16** — two-step RACH power control, NR-U channel access procedures,
  cross-carrier scheduling enhancements.
* **Release 17** — enhanced beam management for above 52.6 GHz, RedCap power
  handling, NTN timing advance pre-compensation.
* **Release 18** — unified TCI framework, L1/L2-triggered mobility beam
  reporting.

## Diagnostic summary

| Observation | Most likely cause |
|---|---|
| Uplink fails, downlink metrics healthy | Uplink power limit — check PHR and `P_CMAX` clamp |
| Ramp to maximum power, no RAR, low RSRP | Coverage limit |
| Ramp to maximum power, no RAR, good RSRP | PRACH configuration or cell radius |
| RAR received, Msg3 fails | Contention or uplink data channel |
| Beam failure recoveries repeating at one location | FR2 blockage or beam planning |
| Total reception failure with healthy measurements | TCI/QCL mismatch after reconfiguration |
| Periodic RACH from a connected UE | `timeAlignmentTimer` expiry |
