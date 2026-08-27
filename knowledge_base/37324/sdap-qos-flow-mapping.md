---
spec: "37.324"
title: "SDAP — QoS flow to DRB mapping and reflective QoS"
layer: SDAP
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["QoSFlow", "QFI", "DRB", "reflectiveQoS", "RQI", "5QI", "GBR", "mapping"]
---

# TS 37.324 — Service Data Adaptation Protocol

SDAP is the topmost user-plane layer, present only for user plane and only in
5G. It exists for one reason: the 5G core works in **QoS flows**, the radio
works in **data radio bearers**, and something must map between them.

## §5.1 QoS flow to DRB mapping

Each packet carries a **QFI** (QoS flow identifier). SDAP maps each QFI to a
DRB. The mapping may be:

* **Configured** by RRC (`sdap-Config` in the DRB configuration), or
* **Reflective**, where the UE derives the uplink mapping from the downlink
  packets it receives.

Several flows may share one DRB. Everything sharing a DRB shares its radio
treatment — the same RLC mode, the same scheduling priority, the same
retransmission behaviour.

**The default-flow trap.** When a flow has no explicit mapping it goes to the
default DRB, which is typically 5QI 9 best effort. A GBR flow that has silently
landed on the default DRB will miss its guaranteed rate under load while every
radio metric reads healthy, because the radio is doing exactly what it was told.
This is one of the few faults where the entire lower stack is nominal and the
problem is still real — it is invisible to any analysis that only reads PHY
through RRC.

## §5.2 Reflective QoS

With reflective QoS the network sets the **RQI** bit in a downlink packet, and
the UE creates the corresponding uplink mapping. The advantage is that no
signalling is required per flow; the cost is that the uplink mapping does not
exist until the first downlink packet with RQI arrives.

The observable consequence: **uplink-first traffic has no mapping yet** and uses
the default DRB until the reflective rule is established. A short burst of
misclassified uplink at the start of a session is normal reflective-QoS
behaviour, not a fault.

## §6.2 SDAP header

The header is present only when configured (`sdap-HeaderPresent`). Without it,
the DRB carries exactly one QoS flow and no QFI is needed. Configuring multiple
flows onto a DRB with the header absent is a configuration error: the receiver
cannot tell the flows apart, and the mismapping is silent.

## Diagnostic reading

SDAP faults are configuration faults, and they share a common signature —
**the radio is healthy and the service is still wrong**:

| Observation | Most likely cause |
|---|---|
| GBR flow misses target, radio metrics nominal | Flow mapped to the default / best-effort DRB |
| Uplink misclassified only at session start | Normal reflective QoS establishment |
| Traffic of different classes receiving identical treatment | Flows collapsed onto one DRB |
| Receiver cannot separate flows | Multiple flows on a DRB with `sdap-HeaderPresent` false |
| Correct 5QI signalled, wrong scheduling behaviour | Mapping present but DRB priority misconfigured in MAC |

Because SDAP sits above PDCP, it is the *last* layer to consider when a
lower-layer anomaly exists — but the *first* to consider when none does.

## Release notes

SDAP is functionally stable from **Release 15**. Later releases extend the QoS
model around it rather than the protocol itself: **Release 16** adds
delay-critical GBR resource types for URLLC and NR sidelink QoS handling;
**Release 17** adds QoS handling for RedCap and non-terrestrial access;
**Release 18** adds XR-specific traffic handling including PDU set importance,
which changes how flows should be mapped for extended-reality traffic.
