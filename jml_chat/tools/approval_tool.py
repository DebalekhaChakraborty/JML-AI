from __future__ import annotations

import secrets
import os
import time
import re
from typing import Any, Dict, Optional

from google.adk.tools import FunctionTool, ToolContext

from .file_store import save_approval, load_approval, load_request, save_request
from .email_tool import send_email_via_gmail
from .azure_graph_tool import (
    aad_get_user,
    aad_find_user_by_display_name,
    aad_find_user_by_display_name_prefix,
)
from .request_utils import infer_jml_type, extract_request_fields


def _pick(*vals: Any) -> str:
    for v in vals:
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def _resolve_actor_upn(tool_context: ToolContext) -> str:
    state = tool_context.state or {}
    identity = state.get("identity_context") or {}
    if isinstance(identity, dict):
        upn = identity.get("upn") or (identity.get("persona") or {}).get("user_principal_name")
        if upn:
            return str(upn).strip()
    persona = state.get("user:persona") if isinstance(state.get("user:persona"), dict) else {}
    upn = (persona or {}).get("user_principal_name") or (persona or {}).get("upn") or (persona or {}).get("primary_email")
    if upn:
        return str(upn).strip()
    return ""


def create_approval_request(
    tool_context: ToolContext,
    request_id: str,
    approver_upn: str,
    summary: str,
    risk_level: str,
    risk_score: int,
    force: bool = False,
) -> Dict[str, Any]:
    # Guard: avoid approvals for low-risk requests
    try:
        if not force and str(risk_level or "").strip().lower() == "low" and int(risk_score or 0) < 35:
            return {
                "ok": False,
                "skipped": True,
                "error": "Approval not required for LOW risk",
                "request_id": request_id,
            }
    except Exception:
        pass
    req_load = load_request(tool_context, request_id=request_id)
    req_obj = req_load.get("request")
    req_exists = bool(isinstance(req_obj, dict) and req_obj)
    req = req_obj if isinstance(req_obj, dict) else {}
    canonical_type = infer_jml_type(req).upper()
    summary_text = str(summary or "").strip()
    if canonical_type and summary_text:
        summary_text = re.sub(
            r"(?i)^\s*(joiner|mover|leaver)(\s+request\b)",
            f"{canonical_type.title()}\\2",
            summary_text,
            count=1,
        )

    def _persist_email_audit(
        *,
        sent_to_upn: str,
        sent_to_email: str,
        subject_line: str,
        sent: bool,
        result: Dict[str, Any],
    ) -> None:
        if not req_exists or not isinstance(req, dict):
            return
        req["approval_email_sent_to_upn"] = sent_to_upn
        req["approval_email_sent_to_email"] = sent_to_email
        req["approval_email_subject"] = subject_line
        req["approval_email_sent"] = sent
        req["approval_email_result"] = result
        req["approval_email_last_attempt_at"] = int(time.time())
        save_request(tool_context, request_id=request_id, payload=req)
    # If approver_upn is missing or placeholder, try to resolve from request payload
    try:
        if not approver_upn or approver_upn.strip().lower() == "approver@example.com":
            mgr = ""
            if isinstance(req, dict):
                mgr = str(req.get("manager_upn") or "").strip()
                if not mgr and isinstance(req.get("input"), dict):
                    mgr = str((req.get("input") or {}).get("manager_upn") or "").strip()
                if not mgr and isinstance(req.get("inputs"), dict):
                    mgr = str((req.get("inputs") or {}).get("manager_upn") or "").strip()
                if not mgr and isinstance(req.get("normalized_request"), dict):
                    mgr = str((req.get("normalized_request") or {}).get("manager_upn") or "").strip()
                if not mgr and isinstance(req.get("template_user_info"), dict):
                    mgr = str((req.get("template_user_info") or {}).get("manager_upn") or "").strip()
            if mgr:
                approver_upn = mgr
    except Exception:
        pass

    existing = load_approval(tool_context, request_id=request_id).get("approval") or {}
    token = existing.get("approval_token")
    if not token:
        token = secrets.token_urlsafe(24)

    approval = {
        "request_id": request_id,
        "approver_upn": approver_upn,
        "summary": summary_text or summary,
        "risk_level": risk_level,
        "risk_score": risk_score,
        "status": "PENDING",
        "created_at": int(time.time()),
        "approval_token": token,
        "approval_token_used": False,
        "email_sent": existing.get("email_sent") if isinstance(existing, dict) else False,
    }
    saved = save_approval(tool_context, request_id=request_id, approval=approval)

    # Send approval email if possible (ServiceNow link only)
    approver_email = ""
    approver_name = approver_upn
    resolved_approver_upn = approver_upn
    if os.environ.get("USE_AZURE_AD", "false").lower() == "true" and approver_upn:
        def _resolve_user_contact(upn: str) -> bool:
            nonlocal approver_email, approver_name, resolved_approver_upn
            if not upn:
                return False
            try:
                u = aad_get_user(tool_context, upn)
                if not u.get("ok"):
                    return False
                user = u.get("user") or {}
                disp = (user.get("displayName") or "").strip()
                if disp:
                    approver_name = disp
                mail = (user.get("mail") or "").strip()
                if not mail:
                    other = user.get("otherMails") if isinstance(user.get("otherMails"), list) else []
                    if other:
                        mail = str(other[0] or "").strip()
                if mail:
                    approver_email = mail
                    resolved_approver_upn = str(user.get("userPrincipalName") or upn).strip()
                    return True
                return False
            except Exception:
                return False

        try:
            _resolve_user_contact(approver_upn)
            if not approver_email:
                # Fallback: resolve by manager display name when UPN is malformed.
                fields = extract_request_fields(req) if isinstance(req, dict) else {}
                mgr_name = _pick(
                    req.get("manager_display_name"),
                    req.get("manager_name"),
                    (req.get("input") or {}).get("manager_display_name") if isinstance(req.get("input"), dict) else "",
                    (req.get("input") or {}).get("manager_name") if isinstance(req.get("input"), dict) else "",
                    (req.get("inputs") or {}).get("manager_display_name") if isinstance(req.get("inputs"), dict) else "",
                    (req.get("inputs") or {}).get("manager_name") if isinstance(req.get("inputs"), dict) else "",
                )
                if not mgr_name:
                    # Extract "reporting to <name>" from summary text if available.
                    m = re.search(r"(?i)reporting to\s+([A-Za-z][A-Za-z .'-]+)", summary_text or summary or "")
                    if m:
                        mgr_name = str(m.group(1) or "").strip()
                if not mgr_name:
                    mgr_name = _pick(fields.get("manager_upn"))  # no-op for name, keeps branch deterministic
                if mgr_name and "@" not in mgr_name:
                    res = aad_find_user_by_display_name(tool_context, display_name=mgr_name)
                    matches = res.get("matches") if res.get("ok") else []
                    if not matches and len(mgr_name.split()) == 1:
                        res = aad_find_user_by_display_name_prefix(tool_context, prefix=mgr_name)
                        matches = res.get("matches") if res.get("ok") else []
                    if len(matches) == 1:
                        candidate_upn = str(matches[0].get("userPrincipalName") or "").strip()
                        if candidate_upn:
                            _resolve_user_contact(candidate_upn)
        except Exception:
            pass
    if resolved_approver_upn and resolved_approver_upn != approver_upn:
        approver_upn = resolved_approver_upn
        approval["approver_upn"] = approver_upn
        save_approval(tool_context, request_id=request_id, approval=approval)

    if not approval.get("email_sent"):
        if not approver_email and approver_upn:
            approval["email_sent"] = False
            approval["email_result"] = {"status": "error", "error": "Approver email (mail) not found in Azure AD."}
            save_approval(tool_context, request_id=request_id, approval=approval)
            _persist_email_audit(
                sent_to_upn=approver_upn,
                sent_to_email="",
                subject_line=f"Approval Required: {summary_text or summary}",
                sent=False,
                result=approval["email_result"],
            )
        else:
            snow_link = ""
            try:
                if isinstance(req, dict):
                    snow = req.get("snow_ticket") or {}
                    sys_id = snow.get("sys_id")
                    inst = os.environ.get("SNOW_INSTANCE_NAME", "").strip()
                    if inst and sys_id:
                        snow_link = f"https://{inst}/nav_to.do?uri=incident.do?sys_id={sys_id}"
            except Exception:
                snow_link = ""

            subject = f"Approval Required: {summary_text or summary}"
            fields = extract_request_fields(req) if isinstance(req, dict) else {}

            req_type = canonical_type or str(fields.get("jml_type") or "JML").upper()
            employee_name = str(fields.get("employee_display_name") or "").strip()
            employee_upn = str(fields.get("employee_upn") or "").strip()
            role = str(fields.get("role") or "").strip()
            department = str(fields.get("department") or "").strip()
            location = str(fields.get("location") or "").strip()
            manager_upn_ctx = str(fields.get("manager_upn") or "").strip()
            start_date = str(fields.get("start_date") or "").strip()
            effective_date = str(fields.get("effective_date") or "").strip()
            end_date = str(fields.get("end_date") or "").strip()
            has_context = bool(
                employee_upn
                or employee_name
                or role
                or department
                or location
                or manager_upn_ctx
                or start_date
                or effective_date
                or end_date
            )
            if not has_context:
                approval["email_sent"] = False
                approval["email_result"] = {
                    "status": "deferred",
                    "error": "Approval email deferred until request details are available.",
                }
                save_approval(tool_context, request_id=request_id, approval=approval)
                _persist_email_audit(
                    sent_to_upn=approver_upn,
                    sent_to_email=approver_email,
                    subject_line=subject,
                    sent=False,
                    result=approval["email_result"],
                )
                return saved

            body_lines = [
                f"Hello {approver_name},",
                "",
                "A JML access request requires your approval.",
                "",
                "Request context:",
                f"- Request ID: {request_id}",
                f"- Request Type: {req_type or 'JML'}",
                f"- Employee: {employee_name or 'Not provided'}",
                f"- Employee UPN: {employee_upn or 'Not provided'}",
            ]
            if manager_upn_ctx:
                body_lines.append(f"- Manager UPN: {manager_upn_ctx}")
            if role:
                body_lines.append(f"- Role: {role}")
            if department:
                body_lines.append(f"- Department: {department}")
            if location:
                body_lines.append(f"- Location: {location}")
            if start_date:
                body_lines.append(f"- Start Date: {start_date}")
            if effective_date:
                body_lines.append(f"- Effective Date: {effective_date}")
            if end_date:
                body_lines.append(f"- End Date: {end_date}")
            body_lines.extend(
                [
                    f"- Summary: {summary_text or summary}",
                    f"- Risk: {risk_level} (Score {risk_score})",
                    "",
                ]
            )
            if snow_link:
                body_lines.append("ServiceNow:")
                body_lines.append(snow_link)
                body_lines.append("")
            body_lines.append("Approval in JML chatbot:")
            body_lines.append(f"- Approve: approve {request_id}")
            body_lines.append(f"- Reject: reject {request_id}")
            body_lines.extend(
                [
                    "",
                    "From,",
                    "Intelligent Virtual Assistant",
                    "Ai & Automation CoE",
                ]
            )
            body = "\n".join(body_lines).strip()

            if subject and body:
                res = send_email_via_gmail(to_email=approver_email, subject=subject, body_text=body)
                approval["email_sent"] = bool(res.get("status") == "ok")
                approval["email_result"] = res
                approval["approver_email"] = approver_email
                save_approval(tool_context, request_id=request_id, approval=approval)
                _persist_email_audit(
                    sent_to_upn=approver_upn,
                    sent_to_email=approver_email,
                    subject_line=subject,
                    sent=bool(res.get("status") == "ok"),
                    result=res if isinstance(res, dict) else {"status": "error", "error": "Unknown send result"},
                )

    return saved


def approve_request(tool_context: ToolContext, request_id: str, approver_upn: str, comment: str = "") -> Dict[str, Any]:
    cur = load_approval(tool_context, request_id=request_id).get("approval") or {}
    actor_upn = _resolve_actor_upn(tool_context)
    required_upn = str(cur.get("approver_upn") or "").strip()
    if not actor_upn:
        return {
            "ok": False,
            "error": "Unable to resolve current user identity for approval. Ensure identity_context_tool ran and user persona is set.",
        }
    if required_upn and actor_upn.lower() != required_upn.lower():
        return {
            "ok": False,
            "error": "Not authorized to approve this request.",
            "required_approver": required_upn or None,
            "actor_upn": actor_upn,
        }
    cur.update({
        "status": "APPROVED",
        "decision_by": actor_upn,
        "decision_comment": comment,
        "decided_at": int(time.time()),
    })
    return save_approval(tool_context, request_id=request_id, approval=cur)


def reject_request(tool_context: ToolContext, request_id: str, approver_upn: str, comment: str = "") -> Dict[str, Any]:
    cur = load_approval(tool_context, request_id=request_id).get("approval") or {}
    actor_upn = _resolve_actor_upn(tool_context)
    required_upn = str(cur.get("approver_upn") or "").strip()
    if not actor_upn:
        return {
            "ok": False,
            "error": "Unable to resolve current user identity for rejection. Ensure identity_context_tool ran and user persona is set.",
        }
    if required_upn and actor_upn.lower() != required_upn.lower():
        return {
            "ok": False,
            "error": "Not authorized to reject this request.",
            "required_approver": required_upn or None,
            "actor_upn": actor_upn,
        }
    cur.update({
        "status": "REJECTED",
        "decision_by": actor_upn,
        "decision_comment": comment,
        "decided_at": int(time.time()),
    })
    return save_approval(tool_context, request_id=request_id, approval=cur)


approval_tools = [
    FunctionTool(create_approval_request),
    FunctionTool(approve_request),
    FunctionTool(reject_request),
]
