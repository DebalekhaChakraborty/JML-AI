from __future__ import annotations

from typing import Any, Dict, List, Optional


def build_jml_plan(
    jml_type: str,
    employee_upn: str,
    recommended_groups: List[str],
    risk: Dict[str, Any],
    confidence: float,
) -> Dict[str, Any]:
    """
    Build a deterministic plan object. The Agent can present this plan + confidence in chat,
    and then call execute_plan(...) with the derived actions.

    Plan format kept simple for demo.
    """
    jt = (jml_type or "").strip().lower()
    steps: List[str] = []

    steps.append("Validate request fields and normalize identity.")
    steps.append("Recommend access package and confirm requested groups.")
    steps.append("Run risk + SoD checks and generate approval summary.")

    if risk.get("approval_required"):
        steps.append("Create approval request and wait for approver decision.")
    else:
        steps.append("No approval required; proceed to provisioning.")

    if jt == "joiner":
        steps.append("Create joiner user (if missing) before group assignments.")
        steps.append("Add user to recommended groups (least privilege).")
    elif jt == "mover":
        steps.append("Update job title and department on the user profile.")
        steps.append("Add new role groups and remove old role groups (if provided or inferred).")
    elif jt == "leaver":
        steps.append("Disable account and remove user from access-package groups.")
    else:
        steps.append("Provisioning actions based on request type.")

    steps.append("Write audit trail and (optional) update ITSM ticket.")
    steps.append("Close request as completed or hand off to IT support if any step fails.")

    return {
        "type": jt,
        "employee_upn": employee_upn,
        "recommended_groups": recommended_groups,
        "risk": risk,
        "confidence": confidence,
        "steps": steps,
    }
