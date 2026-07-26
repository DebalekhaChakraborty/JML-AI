from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

from google.adk.tools import FunctionTool, ToolContext

from .file_store import new_request_id, save_request
from .jml_validator_tool import validate_jml_request
from .access_recommender_tool import recommend_access_package
from .sod_risk_tool import sod_and_risk_check
from .approval_tool import create_approval_request
from .provisioning_tool import execute_plan
from ..planner.reasoning_composer import build_jml_plan
from ..config import get_low_confidence_threshold

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.abspath(os.path.join(HERE, ".."))
TEST_DIR = os.path.join(APP_DIR, "test_cases")


def run_test_case(tool_context: ToolContext, name: str) -> Dict[str, Any]:
    """
    Run a predefined test case end-to-end.
    - Saves request artifact
    - Creates approval if required
    - Executes if no approval required
    """
    safe = os.path.basename(name).replace("..", "_")
    path = os.path.join(TEST_DIR, f"{safe}.json")
    if not os.path.isfile(path):
        return {"ok": False, "error": f"Test case not found: {safe}", "path": path}

    with open(path, "r", encoding="utf-8") as f:
        tc = json.load(f)

    jml_type = (tc.get("jml_type") or "").lower()
    req = tc.get("request") or {}

    rid = new_request_id(tool_context)["request_id"]

    v = validate_jml_request(tool_context, jml_type=jml_type, request=req)
    if not v.get("valid") or v.get("needs_confirmation"):
        # Save partial request for demo visibility
        save_request(tool_context, request_id=rid, payload={"type": jml_type, "input": req, "validation": v})
        return {
            "ok": True,
            "request_id": rid,
            "status": "NEEDS_INFO",
            "validation": v,
        }

    norm = v.get("normalized") or {}

    # determine groups:
    requested_groups = norm.get("requested_groups") or []
    if not requested_groups:
        rec = recommend_access_package(
            tool_context,
            role=str(norm.get("role") or norm.get("new_role") or ""),
            department=str(norm.get("department") or ""),
            location=str(norm.get("location") or ""),
            employment_type=str(norm.get("employment_type") or "fte"),
        )
        top = rec.get("top") or {}
        requested_groups = top.get("groups") or []
        norm["recommended_package"] = top
        norm["recommendation_confidence"] = rec.get("confidence")
    else:
        if norm.get("recommendation_confidence") is None:
            norm["recommendation_confidence"] = 0.55

    risk = sod_and_risk_check(
        tool_context,
        requested_groups=requested_groups,
        employment_type=str(norm.get("employment_type") or "fte"),
    )

    conf = float(norm.get("recommendation_confidence") or 0.55)
    if risk.get("risk_level") == "HIGH":
        conf = min(conf, 0.75)
    if risk.get("sod_conflicts"):
        conf = min(conf, 0.65)

    low_conf_threshold = get_low_confidence_threshold()
    low_confidence = conf < low_conf_threshold
    if low_confidence:
        risk.setdefault("flags", [])
        risk["flags"].append(f"Low confidence ({conf:.2f} < {low_conf_threshold:.2f})")
        risk["approval_required"] = True

    employee_upn = str(norm.get("employee_upn") or "")

    plan = build_jml_plan(
        jml_type=jml_type,
        employee_upn=employee_upn,
        recommended_groups=list(requested_groups),
        risk=risk,
        confidence=round(conf, 2),
    )

    payload = {
        "type": jml_type,
        "created_at": int(time.time()),
        "input": norm,
        "requested_groups": requested_groups,
        "risk": risk,
        "plan": plan,
        "confidence": round(conf, 2),
        "test_case": safe,
    }

    save_request(tool_context, request_id=rid, payload=payload)

    if risk.get("approval_required"):
        approver_upn = str(norm.get("manager_upn") or "approver@example.com")
        create_approval_request(
            tool_context,
            request_id=rid,
            approver_upn=approver_upn,
            summary=f"{jml_type.title()} request for {employee_upn}: {len(requested_groups)} groups",
            risk_level=str(risk.get("risk_level") or "MEDIUM"),
            risk_score=int(risk.get("risk_score") or 0),
            force=low_confidence,
        )
        return {
            "ok": True,
            "request_id": rid,
            "status": "PENDING_APPROVAL",
            "confidence": round(conf, 2),
            "requested_groups": requested_groups,
            "risk": risk,
        }

    # Execute right away
    remove_groups = norm.get("remove_groups") or []
    disable = True if jml_type == "leaver" else False
    temp_password = str(norm.get("employee_password") or "").strip() or None
    exec_res = execute_plan(
        tool_context,
        request_id=rid,
        employee_upn=employee_upn,
        jml_type=jml_type,
        employee_display_name=str(norm.get("employee_display_name") or ""),
        first_name=str(norm.get("first_name") or ""),
        last_name=str(norm.get("last_name") or ""),
        role=str(norm.get("new_role") or norm.get("role") or ""),
        department=str(norm.get("department") or ""),
        location=str(norm.get("location") or ""),
        start_date=str(norm.get("start_date") or ""),
        effective_date=str(norm.get("effective_date") or ""),
        end_date=str(norm.get("end_date") or ""),
        manager_upn=str(norm.get("manager_upn") or ""),
        current_role=str(norm.get("current_role") or norm.get("old_role") or ""),
        current_department=str(norm.get("current_department") or norm.get("old_department") or ""),
        confidence=conf,
        temp_password=temp_password,
        add_groups=requested_groups,
        remove_groups=remove_groups,
        disable_user=disable,
    )
    exec_ok = bool(exec_res.get("ok", True))
    exec_error = exec_res.get("error")
    provisioning_message = "Provisioning completed." if exec_ok else f"Provisioning failed: {exec_error}"
    return {
        "ok": exec_ok,
        "request_id": rid,
        "status": "EXECUTED" if exec_ok else "FAILED",
        "execution": exec_res.get("execution"),
        "risk": risk,
        "confidence": round(conf, 2),
        "provisioning_message": provisioning_message,
    }


pipeline_tools = [FunctionTool(run_test_case)]
