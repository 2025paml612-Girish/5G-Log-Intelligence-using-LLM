---
spec: "38.214"
title: "NR physical layer procedures for data — link adaptation, CSI, MIMO and scheduling"
layer: PHY
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["CQI", "MCS", "BLER", "CSI", "RI", "PMI", "MIMO", "rank", "throughput", "PRB", "linkAdaptation"]
---

# TS 38.214 — Physical layer procedures for data

## §5.2 Channel state information

The UE reports CSI comprising:

| Field | Meaning |
|---|---|
| **CQI** | Recommended modulation and coding, 0–15 |
| **RI** | Rank indicator — how many spatial layers the channel supports |
| **PMI** | Preferred precoding matrix |
| **LI / CRI** | Layer and CSI-RS resource indicators |

CQI is *derived from measured SINR* and is defined as the highest MCS the UE
believes will keep first-transmission BLER at or below 10 %. It is therefore a
restatement of SINR in scheduling terms, not an independent measurement.

**Consequence for diagnosis.** CQI and BLER cannot distinguish coverage from
interference, because both degrade under either. Only RSRP separates them (TS
38.215 §5.1.1). A CQI-based finding should report *that the link is degraded*
and defer the attribution of cause to a metric that can actually discriminate.

## §5.1.3 Link adaptation and MCS

The scheduler maps reported CQI to an MCS index and a transport block size.
The outer loop then adjusts by an offset driven by actual ACK/NACK feedback.

| Observation | Reading |
|---|---|
| BLER around 10 % on first transmission | Normal — this is the target |
| BLER above 20 % sustained | Link adaptation is behind the channel |
| BLER near 0 % with low MCS | Over-conservative — throughput is being left on the table |
| BLER high with high MCS at good SINR | Stale CSI, or a fast-fading channel the reporting period cannot track |

**CSI ageing.** In high mobility the channel changes between measurement and
use. The reported CQI describes a channel that no longer exists, and the
scheduler transmits at an MCS the current channel cannot support. The signature
is high BLER *with good instantaneous SINR* — the numbers disagree because they
describe different moments. A shorter CSI reporting period is the fix; more
power is not.

## §5.1.6 MIMO and rank adaptation

Rank is limited by antenna configuration and by channel richness. Reported rank
falls when the channel becomes correlated — typically at cell edge, in line of
sight, or under interference.

**Throughput scales with rank.** A UE reporting rank 1 achieves roughly half the
throughput of the same UE at rank 2 with the same SINR. A throughput complaint
where SINR is adequate and rank has collapsed to 1 is a spatial-channel problem
(antenna configuration, correlation, blockage), not a power problem, and adding
power will not fix it.

## §5.1.2 Resource allocation and PRB utilisation

The scheduler assigns physical resource blocks per slot. Utilisation
distinguishes the two throughput complaints that look identical to a user:

* **PRB utilisation at the ceiling** → capacity. Every UE is being served as
  much as the cell has. Add carrier or cell.
* **PRB utilisation moderate but one bearer starved** → prioritisation. Look at
  QoS weighting and logical channel prioritisation in MAC.
* **PRB utilisation low and throughput low** → not the cell. The limit is the
  link (MCS, rank) or the source (TCP behaviour, application).

## §6.1 Uplink data procedures

Uplink transmission follows a dynamic grant, or a **configured grant** where
resources are pre-allocated for latency-sensitive traffic. Configured-grant
traffic appears in logs without a preceding scheduling request, which is normal
for URLLC and should not be read as an anomaly.

## Release notes

* **Release 15** — up to 256QAM downlink, 4-layer uplink MIMO.
* **Release 16** — multi-TRP transmission, enhanced URLLC with new MCS tables
  targeting lower BLER, configured grant enhancements.
* **Release 17** — multi-PDSCH scheduling above 52.6 GHz, coverage enhancement
  with PUSCH repetition, RedCap 1-2 layer operation.
* **Release 18** — AI/ML-assisted CSI feedback study items, unified TCI in
  operation, network energy saving features.
* **Release 19** — continued AI/ML air interface work, further MIMO evolution.

## Diagnostic summary

| Observation | Most likely cause |
|---|---|
| BLER ~10 % | Healthy — the link adaptation target |
| BLER > 20 % sustained, SINR also poor | Radio degradation — determine cause from RSRP |
| BLER high, instantaneous SINR good | CSI ageing under mobility |
| Rank collapsed to 1, SINR adequate | Spatial correlation or blockage — power will not help |
| PRB utilisation at ceiling | Capacity limit |
| PRB moderate, one bearer starved | QoS / logical channel prioritisation |
| PRB low, throughput low | Link or application limited, not the cell |
