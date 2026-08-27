"""nr-copilot — 5G NR gNodeB AI Log Analyzer and Troubleshooting Copilot.

An evidence-backed troubleshooting system for the NR radio stack. Vendor logs
are normalised into a Common Event Model, checked by a deterministic rule
engine, correlated across RRC/SDAP/PDCP/RLC/MAC/PHY, scored by ML, grounded in
release-aware 3GPP retrieval, and finally explained by a replaceable LLM.

Modules
-------
cem           The Common Event Model and the 3GPP release registry.
synth         Synthetic multi-vendor gNB log generation.
ingestion     Vendor detection, parsing and sessionisation.
rules         Deterministic telecom rule engine (reasoning layer 2).
correlation   Cross-layer causality and layer health.
rag           Release-aware 3GPP clause retrieval.
ml            Anomaly detection and root-cause classification.
llm           Pluggable LLM providers and prompts (reasoning layer 3).
orchestrator  The agentic pipeline that ties it all together.
features      Procedure conformance checking ("Analyze Feature").
api           FastAPI service.
ui            Zero-build single-page operator console.
"""

__version__ = "1.0.0"
__all__ = ["__version__"]
