---
spec: "38.212"
title: "NR multiplexing and channel coding — LDPC, Polar, DCI and UCI"
layer: PHY
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["LDPC", "Polar", "DCI", "UCI", "CRC", "rateMatching", "redundancyVersion", "RNTI", "PDCCH"]
---

# TS 38.212 — Multiplexing and channel coding

## §5.3, §6.3 Coding schemes

| Channel | Code | Rationale |
|---|---|---|
| PDSCH / PUSCH (data) | **LDPC** | High throughput, efficient at large block sizes |
| PDCCH / PBCH / PUCCH (control) | **Polar** | Strong performance at short block lengths |
| Very small UCI (1–11 bits) | Reed–Muller / repetition | Below the useful range of Polar |

## §7.3 Downlink control information

DCI is carried on PDCCH and scrambled with an **RNTI** that identifies both the
addressee and the purpose. Reading the RNTI is often the fastest way to
understand what phase of a procedure a log is in.

| RNTI | Purpose |
|---|---|
| **C-RNTI** | Normal scheduling for a connected UE |
| **TC-RNTI** | Temporary, between Msg2 and contention resolution |
| **RA-RNTI** | Addresses the random access response |
| **P-RNTI** | Paging |
| **SI-RNTI** | System information |
| **SFI-RNTI** | Slot format indication |
| **INT-RNTI** | Pre-emption indication |
| **TPC-\*-RNTI** | Power control commands |
| **MCS-C-RNTI** | Alternative MCS table (URLLC) |
| **CS-RNTI** | Configured grant / SPS |

**Diagnostic use.** A UE that receives RA-RNTI-addressed DCI but never
C-RNTI-addressed DCI got as far as Msg2 and no further — the failure is in
Msg3 or contention resolution, not in preamble detection. That single
distinction narrows a RACH failure by half without any other evidence.

### Common DCI formats

| Format | Use |
|---|---|
| 0_0 / 0_1 / 0_2 | Uplink grant (fallback / normal / URLLC-compact) |
| 1_0 / 1_1 / 1_2 | Downlink assignment |
| 2_0 | Slot format indication |
| 2_1 | Pre-emption indication |
| 2_2 / 2_3 | Power control |

A UE that only ever receives fallback formats (0_0 / 1_0) while a full
configuration is in place has not applied that configuration — usually a
reconfiguration that failed or was never completed.

## §7.3.2 PDCCH decoding and blind search

The UE blind-decodes candidates in configured search spaces at several
aggregation levels. **CORESET** defines the time-frequency region; the search
space set defines the monitoring occasions.

Two failure shapes matter:

* **PDCCH decode failure at poor SINR** — control channel lost before data. All
  scheduling stops, so the log goes quiet rather than showing errors. Silence
  after a SINR collapse is a PDCCH failure, and it is easily mistaken for a UE
  that stopped transmitting.
* **Blocking at high load** — insufficient CCE capacity when many UEs are
  scheduled. Aggregation level rises with load and cell-edge UEs are dropped
  from the candidate set first, so the symptom appears as cell-edge-only
  scheduling gaps at busy hour.

## §5.4.2 Rate matching and redundancy versions

Retransmissions use redundancy versions in the order 0, 2, 3, 1. RV0 is
self-decodable; the others are meaningful only when soft-combined with an
earlier transmission.

**Soft buffer corruption** shows as repeated retransmissions that never converge
even though each individual transmission is received at adequate SINR — the
combining is failing rather than the reception. In logs this appears as HARQ
retransmissions concentrated on one process ID with healthy radio metrics, and
it is a node defect rather than a radio problem.

## §6.3.1 Uplink control information

UCI carries HARQ-ACK, scheduling requests and CSI. It rides on PUCCH, or is
multiplexed onto PUSCH when the UE has a grant.

**Diagnostic consequence.** If PUCCH is lost, the gNB never learns whether the
downlink succeeded. The gNB then retransmits by timeout rather than by NACK,
which looks like a downlink problem in the log while the actual failure is
uplink control. Confirm with the power headroom report: a UE at maximum power
cannot reach the gNB on PUCCH regardless of downlink quality.

## Release notes

* **Release 16** — DCI formats 0_2 / 1_2 for URLLC with compact fields;
  pre-emption and cancellation indications.
* **Release 17** — DCI extensions for multi-PDSCH scheduling above 52.6 GHz,
  RedCap reduced capability signalling.
* **Release 18** — unified TCI framework signalling, LTM cell-switch commands.

## Diagnostic summary

| Observation | Most likely cause |
|---|---|
| RA-RNTI DCI present, C-RNTI DCI absent | Failure at Msg3 or contention resolution |
| Log goes silent after SINR collapse | PDCCH decode failure — control lost before data |
| Cell-edge scheduling gaps at busy hour only | PDCCH CCE blocking under load |
| HARQ retransmissions never converge at good SINR | Soft-buffer / combining defect |
| Downlink retransmission by timeout, not NACK | PUCCH loss — check power headroom |
| Only fallback DCI formats in use | Configuration never applied |
