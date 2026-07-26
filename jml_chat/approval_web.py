from __future__ import annotations

import html
import os
from typing import Any, Dict, Optional, Tuple

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse

from .tools.file_store import load_approval, load_request, save_approval
from .tools.provisioning_tool import execute_plan
from .tools.snow_thin_tool import snow_close_ticket
from .tools.ticket_description import build_ticket_description
from .tools.request_utils import extract_request_fields

HERE = os.path.dirname(os.path.abspath(__file__))
APP = FastAPI(title="JML Approval")


def _find_approval_by_token(token: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    approvals_dir = os.path.join(HERE, "data", "approvals")
    if not os.path.isdir(approvals_dir):
        return None
    for name in os.listdir(approvals_dir):
        if not name.endswith(".json"):
            continue
        req_id = name.replace(".json", "")
        obj = load_approval(None, request_id=req_id).get("approval") or {}
        if obj.get("approval_token") == token:
            return req_id, obj
    return None




def _render_page(title: str, body_html: str) -> HTMLResponse:
    html_page = f"""
    <html>
      <head>
        <title>{html.escape(title)}</title>
        <style>
          body {{ font-family: Arial, sans-serif; margin: 32px; }}
          .card {{ max-width: 900px; border: 1px solid #ddd; padding: 24px; border-radius: 8px; }}
          pre {{ background: #f6f8fa; padding: 12px; border-radius: 6px; overflow-x: auto; }}
          button {{ padding: 10px 16px; margin-right: 8px; }}
        </style>
      </head>
      <body>
        <div class="card">
          {body_html}
        </div>
      </body>
    </html>
    """
    return HTMLResponse(html_page)


def _fallback_request_field(req_obj: Dict[str, Any], key: str) -> str:
    def _pick(*vals: object) -> str:
        for v in vals:
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""
    inp = req_obj.get("input") if isinstance(req_obj.get("input"), dict) else {}
    inputs = req_obj.get("inputs") if isinstance(req_obj.get("inputs"), dict) else {}
    req_nested = req_obj.get("request") if isinstance(req_obj.get("request"), dict) else {}
    jml_req = req_obj.get("jml_request") if isinstance(req_obj.get("jml_request"), dict) else {}
    validated = req_obj.get("validated_request") if isinstance(req_obj.get("validated_request"), dict) else {}
    normalized = req_obj.get("normalized_request") if isinstance(req_obj.get("normalized_request"), dict) else {}
    validation_results = req_obj.get("validation_results") if isinstance(req_obj.get("validation_results"), dict) else {}
    validation_norm = validation_results.get("normalized") if isinstance(validation_results.get("normalized"), dict) else {}
    plan = req_obj.get("plan") if isinstance(req_obj.get("plan"), dict) else {}
    jml_plan = req_obj.get("jml_plan") if isinstance(req_obj.get("jml_plan"), dict) else {}
    return _pick(
        req_obj.get(key),
        req_nested.get(key),
        jml_req.get(key),
        inp.get(key),
        inputs.get(key),
        validated.get(key),
        normalized.get(key),
        validation_results.get(key),
        validation_norm.get(key),
        plan.get(key),
        jml_plan.get(key),
    )


@APP.get("/approval/{token}", response_class=HTMLResponse)
def approval_view(token: str):
    found = _find_approval_by_token(token)
    if not found:
        return _render_page("Approval", "<h3>Invalid or expired approval link.</h3>")

    request_id, approval = found
    if approval.get("approval_token_used"):
        return _render_page("Approval", "<h3>This approval link has already been used.</h3>")

    payload = load_request(None, request_id=request_id).get("request") or {}
    summary = build_ticket_description(request_id=request_id, jml_type=str(payload.get("jml_type") or payload.get("type") or ""), payload=payload)

    body = f"""
    <h2>Approval Required</h2>
    <p>Request ID: <b>{html.escape(request_id)}</b></p>
    <pre>{html.escape(summary)}</pre>
    <form method="post">
      <input type="hidden" name="action" value="approve" />
      <button type="submit">Approve</button>
    </form>
    <form method="post" style="margin-top: 8px;">
      <input type="hidden" name="action" value="reject" />
      <button type="submit">Reject</button>
    </form>
    """
    return _render_page("Approval", body)


@APP.post("/approval/{token}", response_class=HTMLResponse)
def approval_action(token: str, action: str = Form(...)):
    found = _find_approval_by_token(token)
    if not found:
        return _render_page("Approval", "<h3>Invalid or expired approval link.</h3>")

    request_id, approval = found
    if approval.get("approval_token_used"):
        return _render_page("Approval", "<h3>This approval link has already been used.</h3>")

    if action not in ("approve", "reject"):
        return _render_page("Approval", "<h3>Invalid action.</h3>")

    # Mark token used
    approval["approval_token_used"] = True
    approval["status"] = "APPROVED" if action == "approve" else "REJECTED"
    approval["decision_by"] = approval.get("approver_upn") or "email_link"
    approval["decision_comment"] = "Approved via email link" if action == "approve" else "Rejected via email link"
    approval["decided_at"] = int(__import__("time").time())
    save_approval(None, request_id=request_id, approval=approval)

    if action == "reject":
        payload = load_request(None, request_id=request_id).get("request") or {}
        snow = payload.get("snow_ticket") or {}
        sys_id = snow.get("sys_id")
        if sys_id:
            snow_close_ticket(None, sys_id=sys_id, close_notes="Closed unsuccessful. Request rejected by approver.")
        return _render_page("Rejected", "<h3>Request rejected.</h3>")

    # Approve: execute provisioning
    payload = load_request(None, request_id=request_id).get("request") or {}
    fields = extract_request_fields(payload)
    if not str(fields.get("employee_upn") or "").strip():
        fields["employee_upn"] = _fallback_request_field(payload, "employee_upn")
    if not str(fields.get("jml_type") or "").strip():
        fields["jml_type"] = _fallback_request_field(payload, "jml_type") or _fallback_request_field(payload, "type")
    if not str(fields.get("employee_display_name") or "").strip():
        fields["employee_display_name"] = _fallback_request_field(payload, "employee_display_name")
    if not str(fields.get("role") or "").strip():
        fields["role"] = _fallback_request_field(payload, "new_role") or _fallback_request_field(payload, "role")
    if not str(fields.get("department") or "").strip():
        fields["department"] = _fallback_request_field(payload, "department")
    if not str(fields.get("manager_upn") or "").strip():
        fields["manager_upn"] = _fallback_request_field(payload, "manager_upn")
    if not str(fields.get("current_role") or "").strip():
        fields["current_role"] = _fallback_request_field(payload, "current_role") or _fallback_request_field(payload, "old_role")
    if not str(fields.get("current_department") or "").strip():
        fields["current_department"] = _fallback_request_field(payload, "current_department") or _fallback_request_field(payload, "old_department")

    if not str(fields.get("employee_upn") or "").strip():
        return _render_page("Failed", "<h3>Provisioning failed: Missing user UPN in request payload.</h3>")

    exec_res = execute_plan(
        None,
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

    if exec_res.get("ok"):
        # Close ServiceNow ticket if present
        snow = payload.get("snow_ticket") or {}
        sys_id = snow.get("sys_id")
        if sys_id:
            snow_close_ticket(None, sys_id=sys_id, close_notes="Closed successful.")
        return _render_page("Approved", "<h3>Provisioning completed successfully.</h3>")

    err = exec_res.get("error") or "Provisioning failed"
    return _render_page("Failed", f"<h3>Provisioning failed: {html.escape(str(err))}</h3>")


app = APP
