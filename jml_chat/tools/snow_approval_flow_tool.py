from __future__ import annotations

import os
from typing import Any, Dict

from google.adk.tools import FunctionTool, ToolContext

from .file_store import load_request, save_request
from .ticket_description import build_ticket_description
from .request_utils import extract_request_fields
from .snow_thin_tool import snow_create_ticket, snow_create_approval, snow_wait_for_approval
from .email_tool import send_email_via_gmail
from .azure_graph_tool import aad_get_user
from .provisioning_tool import execute_plan

SNOW_APPROVAL_MAX_WAIT_SEC = int(os.environ.get("SNOW_APPROVAL_MAX_WAIT_SEC", "300"))
SNOW_APPROVAL_POLL_SEC = int(os.environ.get("SNOW_APPROVAL_POLL_SEC", "10"))
SNOW_INSTANCE_NAME = os.environ.get("SNOW_INSTANCE_NAME", "").strip()


def _pick(*vals: Any) -> str:
    for v in vals:
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def snow_approval_and_execute(
    tool_context: ToolContext,
    request_id: str,
) -> Dict[str, Any]:
    """
    Create ServiceNow approval for the Incident and wait for decision.
    If approved, execute provisioning.
    If rejected or timeout, return pending status.
    """
    req = load_request(tool_context, request_id=request_id).get("request") or {}
    if not isinstance(req, dict):
        return {"ok": False, "error": "Request not found"}

    fields = extract_request_fields(req)
    jml_type = fields.get("jml_type") or "jml"
    approver_upn = fields.get("manager_upn") or ""
    if not approver_upn:
        return {"ok": False, "error": "Missing manager_upn for approval"}

    # Create/update ServiceNow ticket if missing
    snow_ticket = req.get("snow_ticket")
    if not snow_ticket or not isinstance(snow_ticket, dict) or not snow_ticket.get("sys_id"):
        desc = build_ticket_description(request_id=request_id, jml_type=jml_type, payload=req)
        snow_ticket = snow_create_ticket(
            tool_context,
            short_description=f"JML Approval Required: {str(jml_type).title()}",
            description=desc,
            assigned_to_upn=approver_upn,
        )
        req["snow_ticket"] = snow_ticket
        save_request(tool_context, request_id=request_id, payload=req)

    if not snow_ticket.get("sys_id"):
        return {"ok": False, "error": "ServiceNow ticket creation failed", "snow_ticket": snow_ticket}

    # Resolve approver email for notifications (mail field only)
    approver_email = ""
    approver_name = approver_upn
    if os.environ.get("USE_AZURE_AD", "false").lower() == "true":
        u = aad_get_user(tool_context, approver_upn)
        if u.get("ok"):
            user = u.get("user") or {}
            disp = (user.get("displayName") or "").strip()
            if disp:
                approver_name = disp
            approver_email = (user.get("mail") or "").strip()
    if not approver_email:
        return {"ok": False, "error": "Approver email (mail) not found in Azure AD."}

    # Create approval record
    snow_appr = snow_create_approval(
        tool_context,
        incident_sys_id=str(snow_ticket.get("sys_id")),
        approver_upn=approver_upn,
    )
    req["snow_approval"] = snow_appr
    save_request(tool_context, request_id=request_id, payload=req)

    if not snow_appr.get("ok"):
        return {"ok": False, "error": "ServiceNow approval creation failed", "snow_approval": snow_appr}

    # Send approval email with ServiceNow link (one-time per request)
    if not req.get("snow_approval_email_sent") and SNOW_INSTANCE_NAME:
        incident_url = f"https://{SNOW_INSTANCE_NAME}/nav_to.do?uri=incident.do?sys_id={snow_ticket.get('sys_id')}"
        subject = f"ServiceNow Approval Required: {str(jml_type).title()} request {request_id}"
        req_type = str(jml_type or "JML").upper()
        body_lines = [
            f"Hello {approver_name},",
            "",
            "A JML access request requires your approval in ServiceNow.",
            "",
            "Request context:",
            f"- Request ID: {request_id}",
            f"- Request Type: {req_type}",
            f"- Employee: {_pick(fields.get('employee_display_name'), 'Not provided')}",
            f"- Employee UPN: {_pick(fields.get('employee_upn'), 'Not provided')}",
            f"- Summary: {str(jml_type).title()} request pending approval",
            "",
            "ServiceNow approval link:",
            incident_url,
            "",
            "From,",
            "Intelligent Virtual Assistant",
            "Ai & Automation CoE",
        ]
        body = "\n".join(body_lines).strip()
        email_res = send_email_via_gmail(to_email=approver_email, subject=subject, body_text=body)
        req["snow_approval_email_sent"] = bool(email_res.get("status") == "ok")
        req["snow_approval_email_result"] = email_res
        save_request(tool_context, request_id=request_id, payload=req)

    # Wait for approval
    wait = snow_wait_for_approval(
        tool_context,
        incident_sys_id=str(snow_ticket.get("sys_id")),
        approver_upn=approver_upn,
        max_wait_sec=SNOW_APPROVAL_MAX_WAIT_SEC,
        poll_sec=SNOW_APPROVAL_POLL_SEC,
    )
    if not wait.get("ok"):
        return {"ok": False, "status": "PENDING_APPROVAL", "snow_approval": wait, "snow_ticket": snow_ticket}
    if wait.get("state") != "approved":
        return {"ok": False, "status": "REJECTED", "snow_approval": wait, "snow_ticket": snow_ticket}

    # Approved -> execute provisioning
    exec_res = execute_plan(
        tool_context,
        request_id=request_id,
        employee_upn=fields["employee_upn"],
        jml_type=fields["jml_type"],
        employee_display_name=fields["employee_display_name"],
        first_name=fields["first_name"],
        last_name=fields["last_name"],
        role=fields["role"],
        department=fields["department"],
        location=fields["location"],
        start_date=fields.get("start_date") or "",
        effective_date=fields.get("effective_date") or "",
        end_date=fields.get("end_date") or "",
        manager_upn=fields["manager_upn"],
        current_role=fields["current_role"],
        current_department=fields["current_department"],
        confidence=fields["confidence"],
        temp_password=fields["temp_password"] or None,
        add_groups=fields["add_groups"],
        remove_groups=fields["remove_groups"],
        disable_user=fields["disable_user"],
    )
    if not exec_res.get("ok"):
        return {"ok": False, "status": "FAILED", "error": exec_res.get("error"), "execution": exec_res.get("execution")}

    return {
        "ok": True,
        "status": "EXECUTED",
        "execution": exec_res.get("execution"),
        "snow_ticket": snow_ticket,
        "snow_approval": wait,
    }


snow_approval_flow_tools = [FunctionTool(snow_approval_and_execute)]
