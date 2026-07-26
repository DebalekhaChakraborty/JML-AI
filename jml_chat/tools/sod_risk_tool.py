from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Set, Tuple

from google.adk.tools import FunctionTool, ToolContext

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.abspath(os.path.join(HERE, ".."))
KNOW_DIR = os.path.join(APP_DIR, "data", "knowledge")

RULES_PATH = os.path.join(KNOW_DIR, "sod_rules.json")


def _load_rules() -> Dict[str, Any]:
    if not os.path.isfile(RULES_PATH):
        return {"privileged_groups": [], "conflicts": [], "policy_notes": []}
    with open(RULES_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {"privileged_groups": [], "conflicts": [], "policy_notes": []}


def sod_and_risk_check(
    tool_context: ToolContext,
    requested_groups: List[str],
    employment_type: str = "fte",
) -> Dict[str, Any]:
    """
    Run a sample SoD + risk check.

    Returns:
      {
        ok: True,
        risk_score: 0-100,
        risk_level: LOW|MEDIUM|HIGH,
        flags: [...],
        sod_conflicts: [...],
        approval_required: bool
      }
    """
    rules = _load_rules()
    priv = {g.lower() for g in (rules.get("privileged_groups") or []) if isinstance(g, str)}
    conflicts = rules.get("conflicts") or []

    groups = [g.strip() for g in (requested_groups or []) if isinstance(g, str) and g.strip()]
    gl = {g.lower() for g in groups}

    flags: List[str] = []
    sod_conf: List[Dict[str, Any]] = []

    priv_hit = sorted([g for g in groups if g.lower() in priv])
    if priv_hit:
        flags.append(f"Privileged groups requested: {', '.join(priv_hit)}")

    if employment_type.strip().lower() in ("contractor", "vendor", "intern") and priv_hit:
        flags.append("Employment type is non-FTE and privileged access was requested (stricter approval recommended).")

    for c in conflicts:
        if not isinstance(c, dict):
            continue
        a = {x.lower() for x in (c.get("set_a") or []) if isinstance(x, str)}
        b = {x.lower() for x in (c.get("set_b") or []) if isinstance(x, str)}
        if a and b and (gl & a) and (gl & b):
            sod_conf.append({
                "name": c.get("name") or "SoD conflict",
                "set_a": sorted(list(a)),
                "set_b": sorted(list(b)),
                "detected": sorted(list((gl & a) | (gl & b))),
            })

    score = 10
    score += 40 if priv_hit else 0
    score += 35 if sod_conf else 0
    score = min(100, score)

    level = "LOW"
    if score >= 70:
        level = "HIGH"
    elif score >= 35:
        level = "MEDIUM"

    approval_required = bool(priv_hit or sod_conf or score >= 35)

    return {
        "ok": True,
        "requested_groups": groups,
        "risk_score": score,
        "risk_level": level,
        "flags": flags,
        "sod_conflicts": sod_conf,
        "approval_required": approval_required,
        "policy_notes": rules.get("policy_notes") or [],
    }


sod_risk_tools = [FunctionTool(sod_and_risk_check)]
