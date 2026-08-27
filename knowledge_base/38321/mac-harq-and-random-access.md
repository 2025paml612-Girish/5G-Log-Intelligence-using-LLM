---
spec: "38.321"
title: "NR MAC — HARQ, random access, scheduling and DRX"
layer: MAC
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["HARQ", "RandomAccess", "PRACH", "BSR", "SR", "PHR", "DRX", "LCP", "TimingAdvance"]
---

# TS 38.321 — NR MAC

## §5.1 Random access procedure

### Four-step contention-based RACH

1. **Msg1** — the UE selects a preamble and transmits on PRACH.
2. **Msg2 (RAR)** — the gNB answers within the RAR window with a timing
   advance, an uplink grant and a temporary C-RNTI.
3. **Msg3** — the UE transmits using the granted resources, carrying its
   identity.
4. **Msg4** — contention resolution confirms which UE won.

### Failure handling (§5.1.4, §5.1.5)

If no RAR arrives within `ra-ResponseWindow`, the UE increments the preamble
transmission counter, applies power ramping by `powerRampingStep`, waits a
backoff and retries. When the counter reaches **`preambleTransMax`** the UE
indicates a **random access problem** to upper layers, which RRC treats as a
trigger for radio link failure.

**Reading a RACH failure.** Because PRACH is the first uplink transmission,
nothing above MAC can proceed until it succeeds. An RRC failure that follows a
RACH failure is therefore always downstream. The questions worth asking are:

* Was there any response at all? No response across every attempt points at
  PRACH configuration, root-sequence collision, or a cell radius smaller than
  the UE's actual distance.
* Was the power adequate? Check the ramping sequence against
  `preambleReceivedTargetPower`.
* Is this a handover? A RACH failure at a *target* cell is a handover failure
  (T304), and the fix belongs to the target cell or the handover trigger, not
  to the source.

**Release note.** Two-step RACH (msgA/msgB) is introduced in **Release 16**.
It halves the access latency, and its absence in a Release 16 or later
deployment with repeated four-step retries is worth flagging. On Release 15 it
does not exist and must not be expected.

## §5.4.2 HARQ operation

Downlink and uplink each use a set of parallel HARQ processes with
asynchronous, adaptive retransmission. Each process holds a soft buffer that
combines retransmissions with the original transmission.

Link adaptation normally targets around 10 % first-transmission BLER, so a low
level of HARQ retransmission is expected and healthy. What matters is the
pattern:

* **Retransmissions spread across HARQ process IDs, with poor SINR/CQI** —
  radio-driven. Fix the radio; the HARQ behaviour is correct.
* **Retransmissions concentrated on one process ID, with healthy radio
  metrics** — the radio is not the cause. Suspect soft-buffer corruption or a
  scheduler defect. This distinction cannot be made without reading MAC and PHY
  together, which is why cross-layer correlation matters.
* **`maxHARQ-Tx` reached** — MAC abandons the transport block and leaves
  recovery to RLC ARQ, which is slower and adds latency and reordering
  pressure at PDCP.

## §5.4.4 Scheduling request and §5.4.5 buffer status reporting

A UE with uplink data and no grant sends a **scheduling request** on PUCCH. Once
granted, it reports its buffer occupancy with a **BSR**.

Repeated scheduling requests with a growing buffer and no grant is the
signature of **scheduling starvation**. Distinguish two causes:

* PRB utilisation at the admission ceiling → genuine capacity shortage.
* PRB utilisation normal but this bearer starved → logical channel
  prioritisation or QoS weighting is deprioritising it.

## §5.4.6 Power headroom reporting

The PHR tells the gNB how much transmit power the UE has left. A **negative
power headroom** means the UE is already at maximum power and cannot
compensate for further pathloss or interference — uplink link adaptation has
run out of room, and no scheduling decision can recover it.

## §5.7 Discontinuous reception

DRX lets the UE sleep between scheduled occasions. Misconfigured DRX shows up
as latency rather than loss: grants arrive, but only at the next on-duration.
When diagnosing latency complaints, check the DRX cycle before concluding
congestion.
