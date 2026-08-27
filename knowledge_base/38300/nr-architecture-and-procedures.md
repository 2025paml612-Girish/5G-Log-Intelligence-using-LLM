---
spec: "38.300"
title: "NR overall description — architecture, protocol stack, states and mobility"
layer: RRC
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["architecture", "protocolStack", "RRCStates", "handover", "registration", "PDUSession", "QoS", "5QI", "CUCP", "CUUP", "DU"]
---

# TS 38.300 — NR overall description

## §4 Architecture

The NG-RAN consists of gNBs connected to the 5GC over **NG** (NG-C to the AMF,
NG-U to the UPF) and to each other over **Xn**. A gNB may be split:

| Node | Hosts | Interfaces |
|---|---|---|
| **gNB-CU-CP** | RRC, PDCP (control plane) | E1 to CU-UP, F1-C to DU, NG-C to AMF |
| **gNB-CU-UP** | SDAP, PDCP (user plane) | E1 to CU-CP, F1-U to DU |
| **gNB-DU** | RLC, MAC, PHY | F1 to CU |

**Why the split matters when reading logs.** A single "gNB failure" may be an
interface failure between components. The layer at which the log stops tells
you which:

* RRC present, nothing below → F1-C or DU problem.
* RRC and RLC present, no user data → F1-U or CU-UP problem.
* Nothing at all → the DU or the cell itself.

## §4.4 User plane protocol stack

```
        ┌──────────┐
        │   SDAP   │  TS 37.324 — QoS flow ↔ DRB mapping
        ├──────────┤
        │   PDCP   │  TS 38.323 — sequencing, ciphering, integrity
        ├──────────┤
        │   RLC    │  TS 38.322 — ARQ, segmentation
        ├──────────┤
        │   MAC    │  TS 38.321 — HARQ, scheduling, random access
        ├──────────┤
        │   PHY    │  TS 38.211–215 — the radio itself
        └──────────┘
```

**The direction of causation is upward.** A fault at PHY propagates to MAC as
HARQ failures, to RLC as retransmissions, to PDCP as reordering pressure, and
to RRC as radio link failure. The reverse does not happen: RRC cannot cause a
PHY problem. Therefore, in any cross-layer log, **the earliest anomaly at the
lowest layer is the origin, and everything above it is consequence.** RRC
failures are almost always symptoms, and reporting one as a root cause is the
most common diagnostic error.

The two exceptions to reading strictly bottom-up:

1. **Configuration faults** enter at the layer that was configured, regardless
   of depth — a rejected `RRCReconfiguration` with healthy lower layers is an
   RRC-layer cause.
2. **Procedural context dominates.** A RACH failure during a handover is a
   handover failure (T304), and the fix belongs to the handover decision, not
   to the RACH procedure in isolation.

## §9.2 RRC states

| State | Context stored | Mobility | Wake-up cost |
|---|---|---|---|
| **RRC_IDLE** | Core network only | Cell reselection | Full establishment |
| **RRC_INACTIVE** | RAN retains context | Cell reselection within RNA | Resume — fast |
| **RRC_CONNECTED** | Full | Network-controlled handover | — |

RRC_INACTIVE exists to avoid repeated full establishment for bursty traffic.
A UE cycling rapidly between CONNECTED and IDLE, never using INACTIVE, is
paying full establishment cost on every burst — a configuration finding
(inactivity timers, RNA configuration) rather than a fault.

**Release note.** From **Release 17**, small data transmission lets an INACTIVE
UE send data without transitioning to CONNECTED. Data activity with no
preceding `RRCSetupRequest` is legitimate on Release 17+ and anomalous before it.

## §9.2.3 Registration and PDU session establishment

The end-to-end sequence a "why did registration fail?" question traverses:

1. Cell search and system information acquisition (PHY / RRC)
2. Random access (MAC)
3. RRC connection establishment — `RRCSetupRequest` / `RRCSetup` / `RRCSetupComplete`
4. NAS **Registration Request** carried in `RRCSetupComplete` to the AMF
5. Authentication and security mode (NAS, then AS security mode command)
6. **Registration Accept**
7. PDU session establishment — QoS flows, DRB setup via `RRCReconfiguration`

**Where a registration failure actually lives.** The NAS layers are the last
step, so a registration failure caused by any of steps 1–3 is a radio failure
wearing a NAS label. Read downward before accepting a core-network explanation:
if RACH never completed, the Registration Request was never sent, and no amount
of AMF investigation will find anything.

## §12 Mobility

**Handover** in the baseline form: measurement report (A3/A5) → the source gNB
decides → Handover Request over Xn → target admission control → Handover Request
Acknowledge carrying the target configuration → source sends
`RRCReconfiguration` with `reconfigurationWithSync` → UE starts **T304** →
random access at the target → `RRCReconfigurationComplete` at the target.

Failure points, each with a distinct signature:

| Failure | Signature |
|---|---|
| **Too late** | RLF before the handover command; measurement configuration too conservative |
| **Too early** | Handover completes, then immediate failure or return to source; target coverage does not hold |
| **To wrong cell** | Handover succeeds then fails; PCI confusion or a wrong neighbour relation |
| **Target admission reject** | Handover Request Acknowledge never arrives; target capacity or admission policy |
| **T304 expiry** | Command sent, target RACH failed; target cell or timing |

**Release notes.** Conditional handover (CHO), where the UE is given the target
configuration in advance and executes when a condition is met, arrives in
**Release 16**. Dual active protocol stack (DAPS) handover, which keeps the
source link until the target is established, also arrives in **Release 16**.
**Release 18** adds **L1/L2-triggered mobility (LTM)**, executing cell switches
from lower-layer signalling without an `RRCReconfiguration` each time. Assessing
a Release 15 log for CHO, or a Release 17 log for LTM, is a category error the
release-aware retrieval is designed to prevent.

## §12.4 QoS model

The 5G QoS model is flow-based. The SMF assigns a **QoS flow** with a **5QI**;
SDAP maps flows to data radio bearers.

| 5QI | Type | Typical service |
|---|---|---|
| 1 | GBR | Conversational voice |
| 2 | GBR | Conversational video |
| 5 | Non-GBR | IMS signalling |
| 9 | Non-GBR | Default best effort |
| 82–85 | Delay-critical GBR | URLLC / discrete automation |

A flow whose 5QI implies a guaranteed bit rate but which is mapped to a bearer
receiving best-effort scheduling weight will miss its target under load while
every radio metric looks healthy. That is a configuration finding at SDAP/MAC,
not a radio finding.

## Release summary

| Release | Frozen | Headline additions |
|---|---|---|
| **Rel-15** | 2018 | NR baseline, NSA and SA, eMBB |
| **Rel-16** | 2020 | URLLC, NR-U, V2X sidelink, CHO, DAPS, 2-step RACH, positioning |
| **Rel-17** | 2022 | RedCap, NTN, >52.6 GHz, small data transmission, coverage enhancement |
| **Rel-18** | 2024 | 5G-Advanced: AI/ML for air interface and RAN, LTM, network energy saving, duplex evolution |
| **Rel-19** | 2025 | AI/ML expansion, further MIMO and duplex evolution, ambient IoT study |

## Diagnostic summary

| Observation | Most likely cause |
|---|---|
| RRC failure with a lower-layer anomaly preceding it | The lower layer is the origin; RRC is the symptom |
| Registration failure with no completed RACH | Radio access, not the core network |
| RRC signalling present, no user data | F1-U / CU-UP interface |
| Handover succeeds then immediately fails | Too-early handover or wrong target |
| Handover command never sent despite falling RSRP | Measurement configuration too conservative |
| GBR flow missing target with healthy radio | QoS mapping / scheduling weight |
