---
spec: "38.215"
title: "NR physical layer measurements — RSRP, RSRQ, SINR and their diagnostic use"
layer: PHY
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["RSRP", "RSRQ", "SINR", "RSSI", "CSI-RS", "SSB", "L1-RSRP", "measurement"]
---

# TS 38.215 — Physical layer measurements

## §5.1.1 SS-RSRP and CSI-RSRP

**RSRP** is the linear average of the power contributions of the resource
elements carrying the reference signal, in dBm. It measures *wanted signal
strength only* — it says nothing about noise or interference.

| SS-RSRP | Interpretation |
|---|---|
| > −80 dBm | Excellent, cell centre |
| −80 to −95 dBm | Good |
| −95 to −105 dBm | Fair, cell edge approaching |
| −105 to −115 dBm | Poor — coverage-limited |
| < −115 dBm | Out of coverage for most services |

**Why RSRP is the decisive metric in troubleshooting.** RSRP is the only
standard measurement that isolates wanted power from everything else.
BLER, CQI and SINR all degrade under *both* weak coverage and strong
interference, so none of them can tell those two causes apart on its own.
RSRP can:

* **Low RSRP with low SINR** → coverage limited. The wanted signal is simply
  too weak. Adding power, tilting, or adding a cell is the fix.
* **Healthy RSRP with low SINR** → interference limited. The wanted signal is
  present; something else is on top of it. Look for PCI collision or confusion,
  an external emitter, or uplink–downlink slot-format misalignment with a
  neighbouring operator.

Any diagnostic that concludes "poor coverage" from BLER or CQI alone, without
reading RSRP, is guessing.

## §5.1.3 SS-RSRQ

RSRQ is defined as `N × RSRP / RSSI`, where N is the number of resource blocks
in the RSSI measurement bandwidth. Because RSSI includes interference and
noise, RSRQ falls when interference rises *even when RSRP is unchanged*.

The pair therefore reads as a two-dimensional signature:

| RSRP | RSRQ | Diagnosis |
|---|---|---|
| Low | Low | Coverage hole |
| Low | Good | Weak but clean — isolated cell edge, often rural |
| Good | Low | **Interference** — the classic signature |
| Good | Good | Healthy |

## §5.1.5 SS-SINR

SINR is the wanted power divided by the sum of interference and noise. It is
the metric that most directly predicts throughput, because link adaptation
maps it to a modulation and coding scheme.

| SINR | Practical consequence |
|---|---|
| > 20 dB | 256QAM achievable, peak rates |
| 10–20 dB | 64QAM, good throughput |
| 0–10 dB | 16QAM/QPSK, moderate |
| −5 to 0 dB | QPSK with heavy coding, marginal |
| < −5 dB | Demodulation unreliable, HARQ failures dominate |

SINR is an *outcome*, not a cause. It is the number that tells you the link is
in trouble; RSRP is the number that tells you why.

## §5.1.2 Layer-1 RSRP and beam management

For FR2 and for beam-based FR1 deployments the UE reports **L1-RSRP** per SSB
or CSI-RS resource. A UE whose serving beam degrades while a neighbour beam is
strong is a beam-management problem, not a coverage problem — the energy is
there, it is pointed in the wrong direction. Look at the reported beam index
history before adjusting any cell parameter.

## Measurement reporting and events (TS 38.331 §5.5)

| Event | Condition | Used for |
|---|---|---|
| A1 | Serving becomes better than threshold | Stop gap-assisted measurement |
| A2 | Serving becomes worse than threshold | Trigger inter-frequency search |
| **A3** | Neighbour becomes offset better than serving | **Intra-frequency handover** |
| A4 | Neighbour becomes better than threshold | Load balancing |
| A5 | Serving worse than t1, neighbour better than t2 | Coverage-driven handover |
| B1/B2 | Inter-RAT variants | EPS fallback, redirection |

**Reading a late handover.** If RSRP falls steadily and no A3 report appears
until the link is already marginal, the cause is the configuration, not the
radio: `timeToTrigger` too long, `a3-Offset` too high, or `hysteresis` too wide.
The distinction to make in a log is between *no report was sent* (configuration)
and *a report was sent and no handover command followed* (network side —
admission control at the target, or a missing neighbour relation).

## Release notes

* **Release 16** adds NR-U measurements and enhanced positioning reference
  signal measurements.
* **Release 17** adds measurements supporting RedCap UEs with reduced
  bandwidth, and above-52.6 GHz operation.
* **Release 18** introduces measurements supporting **L1/L2-triggered mobility
  (LTM)**, where beam-level reports drive cell switching without an
  `RRCReconfiguration` per switch. An LTM-style rapid cell change in a
  Release 17 or earlier log is not possible and indicates a mislabelled
  release rather than a genuine feature.

## Diagnostic summary

| Observation | Most likely cause |
|---|---|
| RSRP < −110 dBm, SINR low | Coverage limitation |
| RSRP > −95 dBm, SINR < 0 dB | Interference — PCI collision or external emitter |
| RSRQ falling, RSRP flat | Rising interference or load in the measured bandwidth |
| L1-RSRP low on serving beam, high on neighbour beam | Beam management, not coverage |
| Steady RSRP decline with no A3 report | Measurement configuration too conservative |
