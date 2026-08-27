---
spec: "38.322"
title: "NR RLC — AM/UM/TM, ARQ, segmentation and timers"
layer: RLC
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["AM", "UM", "TM", "STATUS_PDU", "maxRetxThreshold", "t-PollRetransmit", "t-Reassembly", "t-StatusProhibit", "segmentation"]
---

# TS 38.322 — NR RLC

## §4.2 Transmission modes

| Mode | ARQ | Segmentation | Ordering | Typical use |
|---|---|---|---|---|
| **TM** | No | No | No | BCCH, PCCH, CCCH |
| **UM** | No | Yes | Optional reordering | Latency-sensitive traffic (voice, some URLLC) |
| **AM** | Yes | Yes | In-order delivery | Reliable data |

Only AM retransmits. A log showing retransmission activity is by definition an
AM bearer, and the diagnostic vocabulary below applies only to AM.

## §5.2.3 ARQ operation

The transmitting entity polls for a status report by setting the **P bit** and
starting **t-PollRetransmit**. The receiver answers with a **STATUS PDU** listing
ACK_SN and any NACK_SN ranges. The transmitter retransmits the NACKed PDUs and
increments their retransmission counter.

### §5.3.2 maxRetxThreshold — the decisive limit

When any RLC SDU's retransmission count reaches **maxRetxThreshold**, the
entity indicates the failure to upper layers. RRC treats that indication as a
radio link failure trigger (TS 38.331 §5.3.10), so the connection cannot
continue on that bearer.

**Reading it.** Look at what the layers *below* RLC were doing:

* **HARQ also failing, poor SINR** — RLC is doing its job; the radio is the
  problem. RLC retransmission is the visible consequence, not the cause.
* **HARQ healthy, radio metrics normal** — the retransmissions are not
  radio-driven. Suspect the poll/status loop itself: a **t-StatusProhibit longer
  than t-PollRetransmit** stalls the ARQ exchange, because the receiver is
  forbidden from answering the poll it just received.

### §5.2.3.2 t-Reassembly and segmentation

An RLC SDU larger than the available grant is segmented, each segment carrying
a segment offset (SO). The receiver starts **t-Reassembly** when a gap appears
in the sequence. On expiry it gives up: the partial SDU is discarded and the
receive window advances past it.

The loss then surfaces at PDCP as a sequence-number gap. Two configuration
relationships matter:

* **t-Reassembly must exceed the retransmission round-trip time**, otherwise
  reassembly gives up before ARQ can deliver the missing segment.
* **PDCP t-Reordering must exceed RLC t-Reassembly**, otherwise PDCP abandons
  the sequence while RLC is still trying to complete it — the two timers fight
  each other and the packet is lost even though the radio would have recovered
  it.

## §7.3 Timer summary

| Timer | Purpose | On expiry |
|---|---|---|
| **t-PollRetransmit** | Await a status report after polling | Retransmit the poll |
| **t-Reassembly** | Await missing segments | Discard the partial SDU, advance the window |
| **t-StatusProhibit** | Rate-limit status reporting | Permit the next STATUS PDU |

## Diagnostic summary

| Observation | Most likely cause |
|---|---|
| High RLC retransmission, poor SINR/CQI, HARQ retx high | Radio — fix PHY, RLC recovers |
| High RLC retransmission, radio healthy | Poll/status loop or asymmetric transport loss |
| maxRetxThreshold reached | Bearer is lost; RRC re-establishment follows |
| t-Reassembly expiry with segments missing | Timer shorter than the recovery cycle, or persistent one-way loss |
| t-PollRetransmit expiry repeatedly | Status reports not returning — check t-StatusProhibit |
