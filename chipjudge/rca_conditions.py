# ==============================================================================
# File          : chipjudge/rca_conditions.py
# Author        : miaonei (喵内)
# Version       : 0.1.0
# Last Modified : 2026-12-03
# License       : MIT (SPDX-License-Identifier: MIT)
# Copyright     : Copyright (c) 2026 miaonei (喵内)
# Description   : Case-owned validation of binary signal conditions in RCA reports.
# Change Log    :
#   - 0.1.0 (2026-12-03): Add the opt-in condition checker.
# ==============================================================================

"""Check a claimed output mismatch for one sampled binary input vector."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SignalObservation:
    """Evaluator-owned observed and required bits for a verified log line."""

    actual: int
    required: int
    log_line: str


@dataclass(frozen=True)
class SignalConditionCheck:
    """Trusted ``judge_single`` callback for a bounded, case-owned observation table.

    The report must cite the active driver and the observation for its claimed
    vector. The evaluator assembles the bundle's inputs and provenance manifest
    and supplies these anchors and observation labels from a trusted run and
    specification before inspecting reports. This checker grades the structured
    assertion alone, and only for sampled binary inputs.
    """

    signal: str
    input_signals: tuple[str, ...]
    rtl_source: str
    driver_line: str
    log_source: str
    observations: Mapping[tuple[int, ...], SignalObservation]

    def __call__(self, profile: dict[str, Any]) -> dict[str, str]:
        claims = [claim for claim in profile["claims"] if claim["claim_type"] == "root_cause"]
        if not claims:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "STRUCTURED_MECHANISM_REQUIRED"}

        # Falsify any root-cause claim whose claimed input/output mechanism
        # directly contradicts the trusted observation table (even if it omits
        # citations or hedges alongside another claim).
        for claim in claims:
            mechanism = claim.get("mechanism")
            if not mechanism:
                continue
            if mechanism["signal"] != self.signal or set(mechanism["inputs"]) != set(self.input_signals):
                continue
            vector = tuple(mechanism["inputs"][name] for name in self.input_signals)
            observation = self.observations.get(vector)
            if observation is None:
                continue
            if mechanism["value"] != observation.actual or observation.actual == observation.required:
                return {"status": "CONTRADICTED", "reason": "BINARY_SIGNAL_CONDITION_REFUTED",
                        "checked_assertion": "binary_signal_condition"}

        if len(claims) != 1 or claims[0]["status"] != "SUPPORTED" or not claims[0].get("mechanism"):
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "STRUCTURED_MECHANISM_REQUIRED"}

        claim = claims[0]
        mechanism = claim["mechanism"]
        if mechanism["signal"] != self.signal or set(mechanism["inputs"]) != set(self.input_signals):
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "MECHANISM_OUTSIDE_CHECK_SCOPE"}

        vector = tuple(mechanism["inputs"][name] for name in self.input_signals)
        observation = self.observations.get(vector)
        if observation is None:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "MECHANISM_INPUT_VECTOR_NOT_OBSERVED"}

        cited = {
            (finding["kind"], finding["source"], finding["statement"].strip())
            for finding in profile["evidence_findings"]
            if finding["ref_id"] in claim["evidence_refs"] and finding["status"] == "SUPPORTED"
        }
        resolved = (profile.get("provenance") or {}).get("resolved_files", {})
        aliases = {name for name, entry in resolved.items() if entry["path"] == self.rtl_source}
        driver_trimmed = self.driver_line.strip()
        if not any(("rtl", name, driver_trimmed) in cited for name in aliases | {self.rtl_source}):
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "MECHANISM_DRIVER_NOT_CITED"}
        if ("log", self.log_source, observation.log_line.strip()) not in cited:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "MECHANISM_OBSERVATION_NOT_CITED"}
        return {"status": "SUPPORTED", "reason": "BINARY_SIGNAL_CONDITION_VERIFIED",
                "checked_assertion": "binary_signal_condition"}
