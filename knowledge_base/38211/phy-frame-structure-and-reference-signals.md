---
spec: "38.211"
title: "NR physical channels and modulation — frame structure, numerology, SSB and reference signals"
layer: PHY
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["numerology", "SCS", "frameStructure", "SSB", "PCI", "PRACH", "DMRS", "TDD", "slotFormat", "bandwidthPart"]
---

# TS 38.211 — Physical channels and modulation

## §4.2 Numerology

NR supports scalable subcarrier spacing `Δf = 15 × 2^µ` kHz.

| µ | SCS | Slot length | Typical use |
|---|---|---|---|
| 0 | 15 kHz | 1 ms | FR1, wide coverage, LTE coexistence |
| 1 | 30 kHz | 0.5 ms | FR1 mainstream TDD |
| 2 | 60 kHz | 0.25 ms | FR1 URLLC, FR2 |
| 3 | 120 kHz | 0.125 ms | FR2 mainstream |
| 4 | 240 kHz | 0.0625 ms | FR2 SSB only |

Higher SCS shortens the slot and therefore the latency, but shortens the cyclic
prefix and reduces the tolerable delay spread and cell radius. A cell configured
with 120 kHz SCS cannot serve the same radius as one at 15 kHz, and a
"coverage" complaint at high SCS is often a numerology choice rather than a
power problem.

## §7.4.3 Synchronisation signal block

The SSB carries PSS, SSS and PBCH. The **physical cell identity** is derived as
`PCI = 3 × N_ID^(1) + N_ID^(2)`, giving 1008 values (0–1007).

**PCI planning faults are a leading interference cause and are visible in logs:**

* **PCI collision** — two cells with the same PCI are audible at the same
  point. The UE cannot separate them; SINR collapses while RSRP stays healthy.
* **PCI confusion** — one cell has two neighbours with the same PCI. Handover
  is prepared toward the wrong one, so a measurement report is followed by a
  handover to a cell the UE cannot actually reach.
* **Mod-3 / mod-30 conflicts** — PCIs sharing `PCI mod 3` collide in PSS
  sequence and in DMRS positions, degrading channel estimation between
  neighbours even without a full collision.

A log showing good RSRP, poor SINR, and a neighbour list with a repeated or
mod-3-conflicting PCI is an interference diagnosis with a named fix.

## §6.3.3 PRACH

The preamble is generated from a Zadoff–Chu root sequence. Key parameters:

| Parameter | Effect | Failure signature when wrong |
|---|---|---|
| `prach-ConfigurationIndex` | Format and time occasions | No PRACH occasion when the UE transmits — silent failure, no RAR ever |
| `rootSequenceIndex` | Preamble set | Neighbour reuse → cross-cell preamble detection, contention resolution failures |
| `zeroCorrelationZoneConfig` | Cyclic shift, sets cell radius | Too small → distant UEs undetectable; too large → fewer preambles, collisions |
| `msg1-FrequencyStart` | Frequency position | Overlap with PUCCH → mutual destruction |

**Cell radius.** The cyclic shift derived from `zeroCorrelationZoneConfig`
bounds the round-trip delay the receiver can resolve. A UE beyond that distance
is invisible to the preamble detector no matter how much power it uses — power
ramping to maximum with no RAR at all, from UEs that are geographically distant,
is this fault and not a coverage fault.

## §4.3.2, §11 TDD frame structure

TDD cells share a slot format between uplink and downlink. Two nodes with
misaligned slot formats interfere destructively: one transmits downlink while
the other listens for uplink on the same frequency.

The signature is distinctive — **interference that follows the frame period**,
appearing in fixed slots rather than randomly. Cross-link interference between
operators on adjacent bands, or between a macro and a small cell with different
`tdd-UL-DL-ConfigurationCommon`, produces exactly this.

## §4.4.5 Bandwidth parts

A UE operates in an active bandwidth part rather than the full carrier. A BWP
switch changes numerology and bandwidth mid-connection. Two consequences worth
recognising in logs:

* A throughput drop coincident with a BWP switch is a configuration effect, not
  a radio effect.
* A default BWP narrower than the initial BWP means a UE returning from an
  inactivity timer has less bandwidth than it started with.

## §7.4.1 Demodulation reference signals

DMRS enable coherent demodulation. DMRS configuration determines channel
estimation quality; where neighbouring cells share DMRS positions and scrambling
(a consequence of PCI mod-30 relationships), estimation degrades even at good
RSRP. This is one of the few ways a link can fail with strong signal and no
obvious external emitter.

## Release notes

* **Release 15** — FR1 and FR2 baseline, µ = 0–4.
* **Release 16** — NR-U (unlicensed) with listen-before-talk; positioning
  reference signals; 2-step RACH preamble formats (msgA).
* **Release 17** — operation above 52.6 GHz with µ = 5 (480 kHz) and µ = 6
  (960 kHz); RedCap reduced-bandwidth UEs; NTN timing extensions.
* **Release 18** — enhanced duplex operation (subband full duplex studies),
  reference signals supporting L1/L2-triggered mobility.
* **Release 19** — continued evolution toward AI/ML-assisted air interface and
  further duplex enhancement.

## Diagnostic summary

| Observation | Most likely cause |
|---|---|
| Good RSRP, poor SINR, duplicate PCI in neighbour list | PCI collision |
| Handover prepared to unreachable cell | PCI confusion |
| Repeated preamble transmissions, never any RAR | PRACH configuration or cell radius (`zeroCorrelationZoneConfig`) |
| Interference periodic with the frame | TDD slot-format misalignment / cross-link interference |
| Throughput step change with no radio change | Bandwidth part switch |
