---
spec: "38.323"
title: "NR PDCP — sequencing, reordering, duplication, ciphering and integrity"
layer: PDCP
releases: ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
topics: ["SN", "COUNT", "t-Reordering", "duplication", "discardTimer", "integrity", "ciphering", "splitBearer"]
---

# TS 38.323 — NR PDCP

## §5.1 Sequence numbering and COUNT

Each PDCP entity maintains a sequence number and a **COUNT**, formed from a
hyper-frame number and the SN. COUNT feeds both ciphering and integrity
protection, so **COUNT desynchronisation between UE and gNB breaks security
processing** even when the radio is perfect. This is the usual explanation for
integrity failures that appear immediately after a handover or a
re-establishment.

## §5.2.2 Reordering and in-order delivery

PDCP delivers SDUs to upper layers in order. When a PDU arrives out of
sequence, the entity starts **t-Reordering**. If the gap closes before expiry,
delivery continues normally. If t-Reordering expires, PDCP delivers what it has
and advances past the gap — the missing packet is lost to the application.

**Split bearers.** With dual connectivity a bearer can be split across two
legs. Different latency on the two legs produces out-of-order arrival as a
matter of course, so t-Reordering must be dimensioned to cover the skew. When
reordering expiry appears on a split bearer, compare the legs before touching
anything else — the timer is usually correct and the skew is the fault.

`ul-DataSplitThreshold` governs when uplink traffic uses both legs. A threshold
low enough to split small volumes maximises reordering pressure for little
throughput gain.

## §5.3 SDU discard

**discardTimer** starts when an SDU arrives from upper layers. If the SDU has
not been transmitted when it expires, it is discarded. Discard is therefore the
user-visible packet loss produced by sustained transmission delay — it is a
*symptom of scheduling starvation or radio failure*, not an independent fault.
Look downstream at MAC grants and PHY conditions before treating it as a PDCP
problem.

## §5.8, §5.9 Ciphering and integrity

Integrity protection is mandatory for signalling radio bearers and optional per
data radio bearer. The sender appends a **MAC-I** computed over the PDU and the
COUNT; the receiver recomputes and compares.

**On mismatch the PDU is discarded (§5.9).** The severity depends on the bearer:

* **On an SRB** — treat as a security event until ruled out. Repeated failures
  cause the connection to be released.
* **On a DRB** — more often a COUNT desynchronisation or a key-change race than
  an attack, but the check is the same.

Three explanations to work through, in order of likelihood: COUNT
desynchronisation after handover or re-establishment; a key set identifier
mismatch after a security mode command; and, only when neither fits, a genuine
security incident such as a false base station.

## §5.11 PDCP duplication

Duplication transmits the same PDCP PDU on multiple legs to raise reliability
for URLLC. The receiver discards duplicates by sequence number.

**Release note.** Basic duplication is available from Release 15; **Release 16**
enhances it with support for more legs and dynamic control. A Release 15 log
will not show the enhanced behaviour and should not be assessed against it.

## Diagnostic summary

| Observation | Most likely cause |
|---|---|
| t-Reordering expiry on a split bearer | Latency skew between the legs |
| t-Reordering expiry on a single leg | RLC out-of-order delivery below — check t-Reassembly |
| discardTimer expiry | Transmission delay — look at MAC scheduling and PHY |
| Integrity failure on DRB | COUNT desynchronisation, usually post-handover |
| Integrity failure on SRB | Security event until ruled out |
