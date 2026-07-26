import os
import re
import logging
from pathlib import Path
from typing import Optional

from google.adk.agents import Agent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_response import LlmResponse

from jml_chat.tools.identity_context_tool import identity_context_tool
from jml_chat.tools.approval_tool import create_approval_request, approve_request, reject_request
from jml_chat.tools.file_store import load_approval, load_execution, load_request, save_request
from jml_chat.config import get_low_confidence_threshold, get_jml_admin_group

# Ensure .env is loaded even when launched via generic ADK runners
try:
    from dotenv import load_dotenv  # type: ignore

    HERE = Path(__file__).resolve().parent
    load_dotenv(dotenv_path=HERE / ".env")
except Exception:
    pass

# Tools
from jml_chat.tools.file_store import file_store_tools
from jml_chat.tools.access_recommender_tool import access_recommender_tools
from jml_chat.tools.jml_parser_tool import parser_tools
from jml_chat.tools.jml_validator_tool import validator_tools
from jml_chat.tools.sod_risk_tool import sod_risk_tools
from jml_chat.tools.approval_tool import approval_tools
from jml_chat.tools.provisioning_tool import provisioning_tools, execute_plan
from jml_chat.tools.failure_copilot_tool import failure_copilot_tools
from jml_chat.tools.governance_tools import governance_tools, resolve_role_drift
from jml_chat.tools.intent_tool import intent_tools
from jml_chat.tools.azure_graph_tool import (
    aad_find_user_by_display_name,
    aad_find_user_by_display_name_prefix,
    aad_is_user_in_group_by_name,
    azure_graph_tools,
)
from jml_chat.tools.snow_thin_tool import (
    snow_thin_tools,
    snow_close_ticket,
    snow_create_ticket,
)
from jml_chat.tools.request_utils import extract_request_fields, infer_jml_type
from jml_chat.tools.pipeline_tool import pipeline_tools
from jml_chat.planner.reasoning_composer import build_jml_plan
from jml_chat.tools.ticket_description import build_ticket_description


class _GenAiNonTextPartFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "non-text parts in the response" in msg and "candidates.content.parts" in msg:
            return False
        return True


logging.getLogger("google.genai.types").addFilter(_GenAiNonTextPartFilter())
_PROCEEDING_RE = re.compile(r"(?i)\bproceeding with provisioning\.?")
_PROCEEDING_ANY_RE = re.compile(r"(?i)proceed(ing)?\s+with\s+provisioning|i will now proceed")
_MANAGER_UPN_LINE_RE = re.compile(r"(?i)manager.*upn|upn.*manager")
_EMP_UPN_LINE_RE = re.compile(r"(?i)employee.*upn|upn.*employee")
_LEAVER_REASON_RE = re.compile(r"(?i)resigned|resignation|terminated|termination|laid off|layoff|left the company")
_LEAVER_NAME_RE = re.compile(
    r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\s+has\s+(resigned|left|quit|terminated|been\s+terminated)\b",
    re.IGNORECASE,
)
_RISK_LOW_RE = re.compile(r"(?i)risk level:\s*low")
_RISK_SCORE_RE = re.compile(r"(?i)score:\s*(\d+)")
_APPROVAL_REQUIRED_YES_RE = re.compile(r"(?i)approval required:\s*yes")
_APPROVAL_REQUIRED_NO_RE = re.compile(r"(?i)approval required:\s*no")
_APPROVAL_SENT_RE = re.compile(r"(?i)approval request has been sent")
_APPROVE_INSTRUCTION_RE = re.compile(r"(?i)\bapprove\s+[a-f0-9]{6,}\b")
_APPROVE_CMD_RE = re.compile(r"(?i)\bapprove\b(?:[^\n]{0,48}?)\b([a-f0-9]{6,})\b")
_REJECT_CMD_RE = re.compile(r"(?i)\breject\b(?:[^\n]{0,48}?)\b([a-f0-9]{6,})\b")
_STATUS_CMD_RE = re.compile(r"(?i)\b(?:status|details|show|about|what\\s+is)\\b.*?\\b([a-f0-9]{6,})\\b")
_JML_INTENT_RE = re.compile(
    r"(?i)\b(joiner|mover|leaver|onboard|offboard|new hire|terminate|resign|resignation|transfer|promote|move)\b"
)
_LOW_CONF_MSG_RE = re.compile(r"(?i)low_confidence_threshold\s+is\s+([0-9.]+)")
_CONFIDENCE_RE = re.compile(r"(?i)confidence:\s*([0-9.]+)")
_REQUEST_ID_RE = re.compile(r"(?i)request id:\s*([a-f0-9]{6,})")
_MANAGER_UPN_VALUE_RE = re.compile(r"(?i)manager\s+upn:\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_CAN_I_APPROVE_RE = re.compile(r"(?i)\bcan\s+i\s+approve\b")
_APPROVE_ONLY_RE = re.compile(r"(?i)^\s*approve\s*$")
_REJECT_ONLY_RE = re.compile(r"(?i)^\s*reject\s*$")
_SNOW_APPROVAL_FAIL_RE = re.compile(r"(?i)(servicenow.*approval.*fail|approval.*servicenow.*fail|approval creation failed)")
_PROVISION_FAILED_RE = re.compile(r"(?i)\bprovisioning failed\b")
_PROVISION_COMPLETED_RE = re.compile(r"(?i)\bprovisioning completed\b")
_APPROVAL_INTENT_RE = re.compile(r"(?i)\b(approve|approval|reject)\b")
_STATUS_INTENT_RE = re.compile(r"(?i)\b(status|details|show|about)\b")
_REQUEST_ID_ONLY_RE = re.compile(r"(?i)^\s*([a-f0-9]{6,})\s*$")
_ANY_REQUEST_ID_RE = re.compile(r"(?i)\b([a-f0-9]{6,})\b")
_RESOLVE_ROLE_DRIFT_CMD_RE = re.compile(r"(?i)\bresolve[_\\s]+role[_\\s]+drift\\s+([a-f0-9]{6,})\\b")
_ROLE_DRIFT_CONFIRM_RE = re.compile(r"(?i)^(yes|y|yeah|yep|sure|ok|okay|please do|do it|fix it|resolve it|proceed|go ahead)\\b")
_PROCEED_REQ_RE = re.compile(r"(?i)\bproceed\s+[a-f0-9]{6,}\b")
_UNABLE_APPROVAL_RE = re.compile(r"(?i)\b(unable|can't|cannot).*(create|send).*(approval)\b")
_LOW_CONF_BLOCK_RE = re.compile(r"(?i)\blow[_\s-]*confidence\b")
_SNOW_QUERY_RE = re.compile(r"(?i)\b(servicenow|snow)\b.*\b(incident|inc|ticket|raise|raised|create|created)\b|\bhave you raised any snow\b")
_EMAIL_STATUS_RE = re.compile(r"(?i)\b(email|mail)\b.*\b(sent|receive|received|got|delivered)\b|\bdid.*(approver|manager).*(email|mail)\b")


def _extract_text_from_user_content(user_content: object) -> str:
    if user_content is None:
        return ""
    try:
        parts = getattr(user_content, "parts", None)
        if parts:
            texts = []
            for p in parts:
                t = getattr(p, "text", None)
                if t:
                    texts.append(str(t))
            return " ".join(texts)
    except Exception:
        pass
    if isinstance(user_content, list):
        return " ".join(str(x) for x in user_content)
    return str(user_content)


def _infer_leaver_intent(user_text: str, state: dict) -> bool:
    if str(state.get("current_jml_type") or "").lower() == "leaver":
        return True
    return bool(_LEAVER_REASON_RE.search(user_text or ""))


def _extract_employee_name(user_text: str) -> str:
    m = _LEAVER_NAME_RE.search(user_text or "")
    if m:
        return (m.group(1) or "").strip()
    # fallback: first word if capitalized
    tokens = re.findall(r"[A-Z][a-z]+(?:\\s+[A-Z][a-z]+)?", user_text or "")
    return tokens[0].strip() if tokens else ""


def _maybe_resolve_employee_upn_lines(
    lines: list[str],
    user_text: str,
    state: dict,
    tool_context: CallbackContext,
) -> list[str]:
    if not any(_EMP_UPN_LINE_RE.search(ln) for ln in lines):
        return lines
    if os.getenv("USE_AZURE_AD", "false").lower() != "true":
        return lines
    jml_type = str(state.get("current_jml_type") or "").lower()
    if jml_type == "joiner":
        return lines
    if jml_type not in ("mover", "leaver"):
        # Avoid auto-resolving for joiner/unknown intents
        if not re.search(r"(?i)\b(move|mover|leaver|offboard|terminate|resign|resignation|transfer|promote)\b", user_text or ""):
            return lines
    name = _extract_employee_name(user_text)
    if not name:
        return lines
    res = aad_find_user_by_display_name(tool_context, display_name=name)
    matches = res.get("matches") if res.get("ok") else []
    if not matches and len(name.split()) == 1:
        res = aad_find_user_by_display_name_prefix(tool_context, prefix=name)
        matches = res.get("matches") if res.get("ok") else []
    if matches:
        if len(matches) == 1 and matches[0].get("userPrincipalName"):
            upn = matches[0]["userPrincipalName"]
            return [
                ("Employee's UPN: " + upn + " (auto-resolved, please confirm).")
                if _EMP_UPN_LINE_RE.search(ln)
                else ln
                for ln in lines
            ]
        top = matches[:5]
        choices = "; ".join(
            [f"{m.get('displayName') or 'Unknown'} <{m.get('userPrincipalName') or 'n/a'}>" for m in top]
        )
        return [
            (f"Multiple users found for '{name}'. Please confirm the correct UPN: {choices}")
            if _EMP_UPN_LINE_RE.search(ln)
            else ln
            for ln in lines
        ]
    return lines


def _extract_confidence_from_payload(payload: dict) -> Optional[float]:
    if not isinstance(payload, dict):
        return None
    for key in ("confidence",):
        if key in payload:
            try:
                return float(payload.get(key))
            except Exception:
                pass
    # nested variants
    for key in ("input", "recommendations", "access_recommendation", "recommended_package"):
        val = payload.get(key)
        if isinstance(val, dict):
            if "confidence" in val:
                try:
                    return float(val.get("confidence"))
                except Exception:
                    pass
            if "recommendation_confidence" in val:
                try:
                    return float(val.get("recommendation_confidence"))
                except Exception:
                    pass
    return None


def _enforce_low_confidence_after_save(
    tool_context: CallbackContext,
    args: dict,
    result: dict,
) -> None:
    state = tool_context.state or {}
    if state.get("_lc_enforcing"):
        return
    payload = args.get("payload") if isinstance(args, dict) else None
    if not isinstance(payload, dict):
        return
    req_id = args.get("request_id") if isinstance(args, dict) else None
    if not req_id:
        req_id = payload.get("request_id") or (result or {}).get("request_id")
    if not req_id:
        return

    conf = _extract_confidence_from_payload(payload)
    threshold = get_low_confidence_threshold()
    if conf is None or conf >= threshold:
        return

    # Track low-confidence request id in state for downstream response enforcement
    state = tool_context.state or {}
    if tool_context.state is None:
        tool_context.state = state
    low_set = state.get("low_confidence_request_ids")
    if not isinstance(low_set, list):
        low_set = []
    if req_id not in low_set:
        low_set.append(req_id)
    state["low_confidence_request_ids"] = low_set

    # Check approval state
    approval = load_approval(tool_context, request_id=req_id).get("approval") or {}
    if approval.get("status") == "APPROVED":
        return

    # Create approval (force)
    approver = ""
    inp = payload.get("input") if isinstance(payload.get("input"), dict) else {}
    inputs = payload.get("inputs") if isinstance(payload.get("inputs"), dict) else {}
    norm = payload.get("normalized_request") if isinstance(payload.get("normalized_request"), dict) else {}
    tmpl = payload.get("template_user_info") if isinstance(payload.get("template_user_info"), dict) else {}
    if isinstance(inp, dict):
        approver = str(inp.get("manager_upn") or "").strip()
    if not approver and isinstance(inputs, dict):
        approver = str(inputs.get("manager_upn") or "").strip()
    if not approver:
        approver = str(payload.get("manager_upn") or "").strip()
    if not approver and isinstance(norm, dict):
        approver = str(norm.get("manager_upn") or "").strip()
    if not approver and isinstance(tmpl, dict):
        approver = str(tmpl.get("manager_upn") or "").strip()
    if not approver:
        approver = "approver@example.com"

    create_approval_request(
        tool_context,
        request_id=req_id,
        approver_upn=approver,
        summary=f"{(infer_jml_type(payload) or payload.get('type') or 'JML').title()} request: low confidence",
        risk_level="LOW",
        risk_score=10,
        force=True,
    )

    # Persist updated payload without recursive enforcement
    state["_lc_enforcing"] = True
    try:
        save_request(tool_context, request_id=req_id, payload=payload)
    finally:
        state["_lc_enforcing"] = False


def _update_admin_flag(tool_context: CallbackContext) -> None:
    state = tool_context.state or {}
    if tool_context.state is None:
        tool_context.state = state
    identity = state.get("identity_context") or {}
    upn = ""
    if isinstance(identity, dict):
        upn = str(identity.get("upn") or "").strip()
    if not upn:
        persona = state.get("user:persona") if isinstance(state.get("user:persona"), dict) else {}
        upn = str((persona or {}).get("user_principal_name") or (persona or {}).get("upn") or "").strip()
    if not upn or os.getenv("USE_AZURE_AD", "false").lower() != "true":
        state["is_jml_admin"] = False
        return
    group_name = get_jml_admin_group()
    res = aad_is_user_in_group_by_name(tool_context, user_upn=upn, group_display_name=group_name)
    state["is_jml_admin"] = bool(res.get("ok") and res.get("in_group"))
    state["jml_admin_group"] = group_name
    def _del_key(key: str) -> None:
        try:
            if hasattr(state, "pop"):
                state.pop(key, None)  # type: ignore[arg-type]
                return
        except Exception:
            pass
        try:
            if key in state:
                del state[key]
        except Exception:
            pass

    if not res.get("ok"):
        state["jml_admin_check_error"] = res.get("error") or "Unable to verify admin membership"
        state["jml_admin_check_status"] = res.get("status")
    else:
        _del_key("jml_admin_check_error")
        _del_key("jml_admin_check_status")


def _resolve_actor_upn_from_state(state: dict) -> str:
    identity = state.get("identity_context") or {}
    if isinstance(identity, dict):
        upn = identity.get("upn") or (identity.get("persona") or {}).get("user_principal_name")
        if upn:
            return str(upn).strip()
    persona = state.get("user:persona") if isinstance(state.get("user:persona"), dict) else {}
    upn = (persona or {}).get("user_principal_name") or (persona or {}).get("upn") or (persona or {}).get("primary_email")
    return str(upn or "").strip()


def _store_last_approval_request_id(tool_context: CallbackContext, args: dict, result: dict | None) -> None:
    state = tool_context.state or {}
    if tool_context.state is None:
        tool_context.state = state
    rid = ""
    if isinstance(args, dict):
        rid = str(args.get("request_id") or "").strip()
    if not rid and isinstance(result, dict):
        rid = str(result.get("request_id") or "").strip()
    if rid:
        state["last_approval_request_id"] = rid


def _execute_after_approval(tool_context: CallbackContext, request_id: str) -> None:
    rid = str(request_id or "").strip()
    if not rid:
        return
    req_obj = load_request(tool_context, request_id=rid).get("request") or {}
    if not isinstance(req_obj, dict) or not req_obj:
        return
    appr_obj = load_approval(tool_context, request_id=rid).get("approval") or {}
    if str(appr_obj.get("status") or "").upper() != "APPROVED":
        return
    exec_obj = load_execution(tool_context, request_id=rid).get("execution") or {}
    exec_status = str(exec_obj.get("status") or "").upper()
    if exec_status in ("RUNNING", "COMPLETED"):
        return

    fields = extract_request_fields(req_obj)
    employee_upn = str(fields.get("employee_upn") or "").strip()
    if not employee_upn:
        # best-effort fallback for variant payload shapes
        for k in ("employee_upn",):
            for obj in (
                req_obj,
                req_obj.get("request") if isinstance(req_obj.get("request"), dict) else {},
                req_obj.get("input") if isinstance(req_obj.get("input"), dict) else {},
                req_obj.get("inputs") if isinstance(req_obj.get("inputs"), dict) else {},
                req_obj.get("jml_request") if isinstance(req_obj.get("jml_request"), dict) else {},
                req_obj.get("validated_request") if isinstance(req_obj.get("validated_request"), dict) else {},
            ):
                val = str((obj or {}).get(k) or "").strip() if isinstance(obj, dict) else ""
                if val:
                    employee_upn = val
                    break
            if employee_upn:
                break
    if not employee_upn:
        return

    exec_res = execute_plan(
        tool_context,
        request_id=rid,
        employee_upn=employee_upn,
        jml_type=str(fields.get("jml_type") or "").strip(),
        employee_display_name=str(fields.get("employee_display_name") or "").strip(),
        first_name=str(fields.get("first_name") or "").strip(),
        last_name=str(fields.get("last_name") or "").strip(),
        role=str(fields.get("role") or "").strip(),
        department=str(fields.get("department") or "").strip(),
        location=str(fields.get("location") or "").strip(),
        start_date=str(fields.get("start_date") or "").strip(),
        effective_date=str(fields.get("effective_date") or "").strip(),
        end_date=str(fields.get("end_date") or "").strip(),
        manager_upn=str(fields.get("manager_upn") or "").strip(),
        current_role=str(fields.get("current_role") or "").strip(),
        current_department=str(fields.get("current_department") or "").strip(),
        confidence=fields.get("confidence"),
        temp_password=(str(fields.get("temp_password") or "").strip() or None),
        add_groups=fields.get("add_groups") or [],
        remove_groups=fields.get("remove_groups") or [],
        disable_user=bool(fields.get("disable_user")),
    )
    if exec_res.get("ok"):
        snow = req_obj.get("snow_ticket") if isinstance(req_obj.get("snow_ticket"), dict) else {}
        sys_id = str((snow or {}).get("sys_id") or "").strip()
        if sys_id:
            snow_close_ticket(tool_context, sys_id=sys_id, close_notes="Closed successful.")



def _after_tool_callback(tool, args, tool_context=None, result=None, **kwargs):
    # Support ADK variants that pass tool_response as a keyword
    if result is None and isinstance(kwargs, dict):
        result = kwargs.get("tool_response")
    if getattr(tool, "name", "") == "save_request":
        _enforce_low_confidence_after_save(tool_context, args, result)
    if getattr(tool, "name", "") == "create_approval_request":
        _store_last_approval_request_id(tool_context, args, result)
    if getattr(tool, "name", "") == "approve_request":
        rid = ""
        if isinstance(args, dict):
            rid = str(args.get("request_id") or "").strip()
        if not rid and isinstance(result, dict):
            rid = str(result.get("request_id") or "").strip()
        if rid:
            _execute_after_approval(tool_context, rid)
    if getattr(tool, "name", "") in ("mover_anomaly_detection", "role_access_drift_detection"):
        if tool_context and result and isinstance(result, dict):
            rid = str(result.get("request_id") or "").strip()
            if rid and result.get("resolution_offer"):
                state = tool_context.state or {}
                if tool_context.state is None:
                    tool_context.state = state
                state["pending_role_drift_request_id"] = rid
    return None


def _postprocess_response(
    callback_context: CallbackContext,
    llm_response: LlmResponse,
    **_kwargs,
) -> LlmResponse:
    state = callback_context.state or {}
    user_text = _extract_text_from_user_content(callback_context.user_content)
    # Determine if we have a fresh LLM-classified intent for this user message
    intent = ""
    intent_user_text = ""
    if isinstance(state, dict):
        intent = str(state.get("intent") or "").strip().upper()
        intent_user_text = str(state.get("intent_user_text") or "").strip()
    if not user_text.strip() and intent_user_text:
        user_text = intent_user_text
    intent_matches = bool(intent and intent_user_text and intent_user_text == user_text.strip())
    force_status_id = None
    if intent_matches and intent == "STATUS":
        force_status_id = str(state.get("intent_request_id") or "").strip() or None
        if force_status_id:
            state["force_status_request_id"] = force_status_id
    m_force = _ANY_REQUEST_ID_RE.search(user_text) if _STATUS_INTENT_RE.search(user_text) else None
    if m_force:
        force_status_id = m_force.group(1)
        state["force_status_request_id"] = force_status_id
    is_leaver = _infer_leaver_intent(user_text.lower(), state)
    content = llm_response.content
    if not content or not getattr(content, "parts", None):
        return llm_response
    handled_approval_actions: set[str] = set()

    def _fallback_request_field(req_obj: dict, key: str) -> str:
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

    for part in content.parts:
        text = getattr(part, "text", None)
        if not text:
            continue
        new_text = _PROCEEDING_RE.sub("Provisioning completed.", text)
        # Normalize any hardcoded LOW_CONFIDENCE_THRESHOLD value in responses
        m_thr = _LOW_CONF_MSG_RE.search(new_text)
        if m_thr:
            cur_thr = get_low_confidence_threshold()
            new_text = _LOW_CONF_MSG_RE.sub(f"LOW_CONFIDENCE_THRESHOLD is {cur_thr:.2f}", new_text)

        # Handle approve/reject commands deterministically
        m_resolve = _RESOLVE_ROLE_DRIFT_CMD_RE.search(user_text)
        pending_role_rid = str(state.get("pending_role_drift_request_id") or "").strip()
        if not m_resolve and pending_role_rid and _ROLE_DRIFT_CONFIRM_RE.search(user_text):
            m_resolve = True  # trigger resolve with pending id
            resolve_rid = pending_role_rid
        else:
            resolve_rid = m_resolve.group(1) if m_resolve else ""
        if resolve_rid:
            res = resolve_role_drift(callback_context, request_id=resolve_rid)
            if res.get("ok"):
                lines = [f"Resolved role drift for request {resolve_rid}."]
                changes = res.get("changes") or {}
                if isinstance(changes, dict) and changes:
                    for upn, delta in changes.items():
                        removed = delta.get("removed") if isinstance(delta, dict) else None
                        added = delta.get("added") if isinstance(delta, dict) else None
                        if removed:
                            lines.append(f"- {upn}: removed groups: {', '.join(removed)}")
                        if added:
                            lines.append(f"- {upn}: added groups: {', '.join(added)}")
                else:
                    removed = res.get("removed") or {}
                    added = res.get("added") or {}
                    if removed:
                        for upn, groups in removed.items():
                            if groups:
                                lines.append(f"- {upn}: removed groups: {', '.join(groups)}")
                    if added:
                        for upn, groups in added.items():
                            if groups:
                                lines.append(f"- {upn}: added groups: {', '.join(groups)}")
                part.text = "\n".join(lines)
            else:
                part.text = f"Unable to resolve role drift for request {resolve_rid}: {res.get('error')}"
            if pending_role_rid:
                try:
                    if hasattr(state, "pop"):
                        state.pop("pending_role_drift_request_id", None)  # type: ignore[arg-type]
                    elif "pending_role_drift_request_id" in state:
                        del state["pending_role_drift_request_id"]
                except Exception:
                    pass
            continue

        m_appr = _APPROVE_CMD_RE.search(user_text)
        m_rej = _REJECT_CMD_RE.search(user_text)
        m_stat = _STATUS_CMD_RE.search(user_text)
        if not m_stat and force_status_id:
            user_text = f"status {force_status_id}"
            m_stat = _STATUS_CMD_RE.search(user_text)
            try:
                if hasattr(state, "pop"):
                    state.pop("force_status_request_id", None)  # type: ignore[arg-type]
                elif "force_status_request_id" in state:
                    del state["force_status_request_id"]
            except Exception:
                pass
        if not m_stat and _STATUS_INTENT_RE.search(user_text):
            m_any = _ANY_REQUEST_ID_RE.search(user_text)
            if m_any:
                user_text = f"status {m_any.group(1)}"
                m_stat = _STATUS_CMD_RE.search(user_text)
        m_id_only = _REQUEST_ID_ONLY_RE.search(user_text)
        if state.get("approval_intent_pending") and m_id_only and not m_stat and not m_appr and not m_rej:
            # Treat bare request_id as status lookup when approval intent was previously expressed
            user_text = f"status {m_id_only.group(1)}"
            m_stat = _STATUS_CMD_RE.search(user_text)
            state["approval_intent_pending"] = False

        approve_rid = m_appr.group(1) if m_appr else ""
        reject_rid = m_rej.group(1) if m_rej else ""
        pending_id = str(state.get("approval_confirm_pending") or "").strip()
        if not approve_rid and pending_id and _APPROVE_ONLY_RE.search(user_text):
            approve_rid = pending_id
        if not reject_rid and pending_id and _REJECT_ONLY_RE.search(user_text):
            reject_rid = pending_id

        if _APPROVAL_INTENT_RE.search(user_text) and not m_stat and not approve_rid and not reject_rid:
            m_any = _ANY_REQUEST_ID_RE.search(user_text)
            if m_any:
                rid = m_any.group(1)
                state["approval_confirm_pending"] = rid
                state["approval_confirm_prompt"] = True
                state["approval_confirm_action"] = "reject" if _REJECT_ONLY_RE.search(user_text) else "approve"
                user_text = f"status {rid}"
                m_stat = _STATUS_CMD_RE.search(user_text)

        action_rid = approve_rid or reject_rid
        if action_rid:
            if pending_id and pending_id == action_rid:
                try:
                    if hasattr(state, "pop"):
                        state.pop("approval_confirm_pending", None)  # type: ignore[arg-type]
                        state.pop("approval_confirm_prompt", None)  # type: ignore[arg-type]
                        state.pop("approval_confirm_action", None)  # type: ignore[arg-type]
                    else:
                        if "approval_confirm_pending" in state:
                            del state["approval_confirm_pending"]
                        if "approval_confirm_prompt" in state:
                            del state["approval_confirm_prompt"]
                        if "approval_confirm_action" in state:
                            del state["approval_confirm_action"]
                except Exception:
                    pass
            else:
                state["approval_confirm_pending"] = action_rid
                state["approval_confirm_prompt"] = True
                state["approval_confirm_action"] = "reject" if reject_rid else "approve"
                user_text = f"status {action_rid}"
                m_stat = _STATUS_CMD_RE.search(user_text)
                approve_rid = ""
                reject_rid = ""

        if approve_rid or reject_rid:
            rid = approve_rid or reject_rid
            if rid in handled_approval_actions:
                part.text = f"Approval action already processed for request {rid}."
                continue
            actor_upn = _resolve_actor_upn_from_state(state)
            if not actor_upn:
                new_text = (
                    "Unable to resolve your identity to approve/reject. "
                    "Please ensure you are signed in and try again."
                )
            else:
                if approve_rid:
                    res = approve_request(callback_context, request_id=rid, approver_upn=actor_upn)
                    if res.get("ok"):
                        # Trigger provisioning after manager approval
                        req_obj = load_request(callback_context, request_id=rid).get("request")
                        if not isinstance(req_obj, dict):
                            req_obj = {}
                        if isinstance(req_obj, dict):
                            fields = extract_request_fields(req_obj)
                            # Safety fallback when payload shape is unconventional.
                            if not str(fields.get("employee_upn") or "").strip():
                                fields["employee_upn"] = _fallback_request_field(req_obj, "employee_upn")
                            if not str(fields.get("jml_type") or "").strip():
                                fields["jml_type"] = _fallback_request_field(req_obj, "jml_type") or _fallback_request_field(req_obj, "type")
                            if not str(fields.get("employee_display_name") or "").strip():
                                fields["employee_display_name"] = _fallback_request_field(req_obj, "employee_display_name")
                            if not str(fields.get("role") or "").strip():
                                fields["role"] = _fallback_request_field(req_obj, "new_role") or _fallback_request_field(req_obj, "role")
                            if not str(fields.get("department") or "").strip():
                                fields["department"] = _fallback_request_field(req_obj, "department")
                            if not str(fields.get("manager_upn") or "").strip():
                                fields["manager_upn"] = _fallback_request_field(req_obj, "manager_upn")
                            if not str(fields.get("current_role") or "").strip():
                                fields["current_role"] = _fallback_request_field(req_obj, "current_role") or _fallback_request_field(req_obj, "old_role")
                            if not str(fields.get("current_department") or "").strip():
                                fields["current_department"] = _fallback_request_field(req_obj, "current_department") or _fallback_request_field(req_obj, "old_department")
                            if not fields.get("add_groups"):
                                add_groups_txt = _fallback_request_field(req_obj, "requested_groups")
                                if add_groups_txt:
                                    fields["add_groups"] = [g.strip() for g in add_groups_txt.split(",") if g.strip()]
                            if not fields.get("remove_groups"):
                                rem_groups_txt = _fallback_request_field(req_obj, "remove_groups")
                                if rem_groups_txt:
                                    fields["remove_groups"] = [g.strip() for g in rem_groups_txt.split(",") if g.strip()]

                            if not str(fields.get("employee_upn") or "").strip():
                                snow = req_obj.get("snow_ticket") if isinstance(req_obj.get("snow_ticket"), dict) else {}
                                if not snow:
                                    desc = build_ticket_description(
                                        request_id=rid,
                                        jml_type=str(fields.get("jml_type") or ""),
                                        payload=req_obj,
                                        requested_groups=fields.get("add_groups") or [],
                                    )
                                    desc = f"{desc}\n\nFailure: Missing user UPN"
                                    snow = snow_create_ticket(
                                        callback_context,
                                        short_description=f"JML Provisioning Failed: {str(fields.get('jml_type') or 'JML').title()}",
                                        description=desc,
                                        assignment_group_name="Human JML Support",
                                    )
                                    if isinstance(snow, dict) and snow.get("ok"):
                                        req_obj["snow_ticket"] = snow
                                        req_obj["failure_ticket"] = True
                                        save_request(callback_context, request_id=rid, payload=req_obj)
                                snow_note = ""
                                if isinstance(snow, dict) and snow.get("number"):
                                    snow_note = f" ServiceNow incident {snow.get('number')} created and assigned to Human JML Support."
                                new_text = (
                                    f"Approved request {rid}. Unable to execute because employee UPN is missing "
                                    f"from the stored request payload.{snow_note}"
                                )
                                part.text = new_text
                                handled_approval_actions.add(rid)
                                continue
                            exec_res = execute_plan(
                                callback_context,
                                request_id=rid,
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
                                snow = req_obj.get("snow_ticket") or {}
                                sys_id = snow.get("sys_id")
                                if sys_id:
                                    snow_close_ticket(callback_context, sys_id=sys_id, close_notes="Closed successful.")
                                new_text = f"Approved request {rid}. Provisioning completed."
                            else:
                                new_text = f"Approved request {rid}. Provisioning failed: {exec_res.get('error')}"
                            handled_approval_actions.add(rid)
                        else:
                            new_text = f"Approved request {rid}, but request details were not found for provisioning."
                            handled_approval_actions.add(rid)
                    else:
                        req = res.get("required_approver")
                        if req:
                            new_text = (
                                f"You are not authorized to approve this request. "
                                f"The designated approver is {req}."
                            )
                        else:
                            new_text = f"Unable to approve request {rid}: {res.get('error')}"
                else:
                    res = reject_request(callback_context, request_id=rid, approver_upn=actor_upn)
                    if res.get("ok"):
                        req_obj = load_request(callback_context, request_id=rid).get("request")
                        if not isinstance(req_obj, dict):
                            req_obj = {}
                        snow = req_obj.get("snow_ticket") or {}
                        sys_id = snow.get("sys_id")
                        if sys_id:
                            snow_close_ticket(callback_context, sys_id=sys_id, close_notes="Closed unsuccessful. Request rejected by approver.")
                        new_text = f"Rejected request {rid}."
                    else:
                        req = res.get("required_approver")
                        if req:
                            new_text = (
                                f"You are not authorized to reject this request. "
                                f"The designated approver is {req}."
                            )
                        else:
                            new_text = f"Unable to reject request {rid}: {res.get('error')}"
            part.text = new_text
            continue

        # Direct ServiceNow incident query for latest/explicit request
        if _SNOW_QUERY_RE.search(user_text) and not m_stat:
            rid = ""
            m_any = _ANY_REQUEST_ID_RE.search(user_text)
            if m_any:
                rid = m_any.group(1)
            if not rid:
                rid = str(state.get("last_approval_request_id") or "").strip()
            if not rid:
                part.text = "Please share the request ID so I can check the linked ServiceNow incident."
                continue
            req_obj = load_request(callback_context, request_id=rid).get("request") or {}
            if not isinstance(req_obj, dict):
                req_obj = {}
            snow = req_obj.get("snow_ticket") if isinstance(req_obj.get("snow_ticket"), dict) else {}
            if snow and snow.get("number"):
                group = str(snow.get("assignment_group_name") or "").strip()
                group_line = f" and assigned to {group}" if group else ""
                part.text = f"Yes. ServiceNow incident {snow.get('number')} was created for request {rid}{group_line}."
            else:
                part.text = f"No ServiceNow incident is linked to request {rid}."
            continue

        # Direct approval-email delivery query
        if _EMAIL_STATUS_RE.search(user_text) and not m_stat:
            rid = ""
            m_any = _ANY_REQUEST_ID_RE.search(user_text)
            if m_any:
                rid = m_any.group(1)
            if not rid:
                rid = str(state.get("last_approval_request_id") or "").strip()
            if not rid:
                part.text = "Please share the request ID so I can check the approval email status."
                continue
            req_obj = load_request(callback_context, request_id=rid).get("request") or {}
            appr_obj = load_approval(callback_context, request_id=rid).get("approval") or {}
            if not isinstance(req_obj, dict):
                req_obj = {}
            sent = req_obj.get("approval_email_sent")
            if sent is None:
                sent = appr_obj.get("email_sent")
            to_email = str(req_obj.get("approval_email_sent_to_email") or appr_obj.get("approver_email") or "").strip()
            to_upn = str(req_obj.get("approval_email_sent_to_upn") or appr_obj.get("approver_upn") or "").strip()
            err = ""
            email_res = req_obj.get("approval_email_result") if isinstance(req_obj.get("approval_email_result"), dict) else {}
            if not email_res and isinstance(appr_obj.get("email_result"), dict):
                email_res = appr_obj.get("email_result") or {}
            if isinstance(email_res, dict):
                err = str(email_res.get("error") or "").strip()
            if bool(sent):
                target = to_email or to_upn or "the approver"
                part.text = f"Yes. Approval email was sent for request {rid} to {target}."
            else:
                detail = f" Reason: {err}" if err else ""
                target = to_upn or "the approver"
                part.text = f"No. Approval email was not sent for request {rid} to {target}.{detail}"
            continue

        # If user expresses approval intent without a request id, prompt for it
        if _APPROVAL_INTENT_RE.search(user_text) and not m_stat:
            if not _APPROVE_CMD_RE.search(user_text) and not _REJECT_CMD_RE.search(user_text):
                state["approval_intent_pending"] = True
                part.text = "Please provide the request ID you want to approve or reject."
                continue

        # Handle status command
        if m_stat:
            rid = m_stat.group(1)
            actor_upn = _resolve_actor_upn_from_state(state)
            if not actor_upn:
                part.text = "Unable to resolve your identity to view request details. Please sign in and try again."
                continue
            req_obj = load_request(callback_context, request_id=rid).get("request") or {}
            if not req_obj:
                part.text = f"Request {rid} not found."
                continue
            approval = load_approval(callback_context, request_id=rid).get("approval") or {}
            exec_obj = load_execution(callback_context, request_id=rid).get("execution") or {}
            approver_upn = str(approval.get("approver_upn") or "").strip()
            manager_upn = ""
            if isinstance(req_obj, dict):
                manager_upn = str(req_obj.get("manager_upn") or "")
                if not manager_upn and isinstance(req_obj.get("input"), dict):
                    manager_upn = str((req_obj.get("input") or {}).get("manager_upn") or "")
            allowed_upn = approver_upn or manager_upn
            if allowed_upn and actor_upn.lower() != allowed_upn.lower():
                part.text = (
                    f"You are not authorized to view request {rid}. "
                    f"The designated approver is {allowed_upn}."
                )
                continue

            fields = extract_request_fields(req_obj)
            input_obj = req_obj.get("input") if isinstance(req_obj.get("input"), dict) else {}
            inputs_obj = req_obj.get("inputs") if isinstance(req_obj.get("inputs"), dict) else {}
            validated_obj = req_obj.get("validated_request") if isinstance(req_obj.get("validated_request"), dict) else {}
            plan_obj = req_obj.get("plan") if isinstance(req_obj.get("plan"), dict) else {}

            def _coalesce(*vals: object) -> str:
                for v in vals:
                    if v is None:
                        continue
                    if isinstance(v, (int, float)):
                        s = str(v)
                    else:
                        s = str(v).strip()
                    if s:
                        return s
                return ""

            def _fmt_conf(val: object) -> str:
                try:
                    return f"{float(val):.2f}"
                except Exception:
                    return _coalesce(val)

            def _fmt_bool(val: object) -> str:
                if isinstance(val, bool):
                    return "Yes" if val else "No"
                s = _coalesce(val)
                if not s:
                    return ""
                if s.lower() in ("true", "false"):
                    return "Yes" if s.lower() == "true" else "No"
                return s

            start_date = _coalesce(
                req_obj.get("start_date"),
                input_obj.get("start_date"),
                inputs_obj.get("start_date"),
                validated_obj.get("start_date"),
            )
            end_date = _coalesce(
                req_obj.get("end_date"),
                input_obj.get("end_date"),
                inputs_obj.get("end_date"),
                validated_obj.get("end_date"),
            )
            effective_date = _coalesce(
                req_obj.get("effective_date"),
                input_obj.get("effective_date"),
                inputs_obj.get("effective_date"),
                validated_obj.get("effective_date"),
            )
            leaver_reason = _coalesce(
                req_obj.get("leaver_reason"),
                input_obj.get("leaver_reason"),
                inputs_obj.get("leaver_reason"),
                validated_obj.get("leaver_reason"),
            )

            risk_obj = {}
            for candidate in (
                req_obj.get("risk_assessment"),
                req_obj.get("sod_risk_check"),
                req_obj.get("risk"),
                plan_obj.get("risk") if isinstance(plan_obj, dict) else None,
            ):
                if isinstance(candidate, dict):
                    risk_obj = candidate
                    if candidate.get("risk_level") or candidate.get("risk_score") or "approval_required" in candidate:
                        break

            risk_level = _coalesce(req_obj.get("risk_level"), risk_obj.get("risk_level"))
            risk_score = _coalesce(req_obj.get("risk_score"), risk_obj.get("risk_score"))
            approval_required = _fmt_bool(
                req_obj.get("approval_required")
                if req_obj.get("approval_required") is not None
                else risk_obj.get("approval_required")
            )
            confidence = _coalesce(
                req_obj.get("confidence"),
                plan_obj.get("confidence"),
                fields.get("confidence"),
                (req_obj.get("access_package_recommendation") or {}).get("confidence"),
                (req_obj.get("recommendations") or {}).get("confidence"),
            )
            snow = req_obj.get("snow_ticket") or {}
            snow_num = snow.get("number")
            snow_sys_id = snow.get("sys_id")
            snow_link = ""
            if snow_sys_id:
                inst = os.environ.get("SNOW_INSTANCE_NAME", "").strip()
                if inst:
                    snow_link = f"https://{inst}/nav_to.do?uri=incident.do?sys_id={snow_sys_id}"

            lines = [
                f"Status for request {rid}:",
            ]
            if fields.get("jml_type"):
                lines.append(f"- Type: {fields.get('jml_type')}")
            if fields.get("employee_display_name"):
                lines.append(f"- Employee Name: {fields.get('employee_display_name')}")
            if fields.get("employee_upn"):
                lines.append(f"- Employee UPN: {fields.get('employee_upn')}")
            if fields.get("role"):
                lines.append(f"- Role: {fields.get('role')}")
            if fields.get("department"):
                lines.append(f"- Department: {fields.get('department')}")
            if fields.get("location"):
                lines.append(f"- Location: {fields.get('location')}")
            if fields.get("current_role"):
                lines.append(f"- Current Role: {fields.get('current_role')}")
            if fields.get("current_department"):
                lines.append(f"- Current Department: {fields.get('current_department')}")
            if start_date:
                lines.append(f"- Start Date: {start_date}")
            if effective_date:
                lines.append(f"- Effective Date: {effective_date}")
            if end_date:
                lines.append(f"- End Date: {end_date}")
            if leaver_reason:
                lines.append(f"- Reason: {leaver_reason}")
            if fields.get("manager_upn"):
                lines.append(f"- Manager UPN: {fields.get('manager_upn')}")
            if fields.get("add_groups"):
                lines.append(f"- Groups to add: {', '.join(fields.get('add_groups') or [])}")
            if fields.get("remove_groups"):
                lines.append(f"- Groups to remove: {', '.join(fields.get('remove_groups') or [])}")
            if confidence:
                lines.append(f"- Confidence: {_fmt_conf(confidence)}")
            if risk_level:
                lines.append(f"- Risk Level: {risk_level}")
            if risk_score:
                lines.append(f"- Risk Score: {risk_score}")
            if approval_required:
                lines.append(f"- Approval Required: {approval_required}")

            if approval:
                if approval.get("status"):
                    lines.append(f"- Approval Status: {approval.get('status')}")
                if approval.get("approver_upn"):
                    lines.append(f"- Approver: {approval.get('approver_upn')}")
            if exec_obj:
                if exec_obj.get("status"):
                    lines.append(f"- Execution Status: {exec_obj.get('status')}")
                if exec_obj.get("status") and str(exec_obj.get("status")).upper() == "FAILED":
                    steps = exec_obj.get("steps") if isinstance(exec_obj.get("steps"), list) else []
                    err = ""
                    for step in steps:
                        if isinstance(step, dict) and not step.get("ok") and step.get("error"):
                            err = str(step.get("error"))
                            break
                    if err:
                        lines.append(f"- Execution Error: {err}")

            if snow_num:
                lines.append(f"- ServiceNow: {snow_num}")
            if snow_link:
                lines.append(f"- ServiceNow Link: {snow_link}")

            pending_id = str(state.get("approval_confirm_pending") or "").strip()
            if pending_id and pending_id == rid and state.get("approval_confirm_prompt"):
                action = str(state.get("approval_confirm_action") or "").strip().lower()
                if action == "reject":
                    lines.append(f"Please confirm whether you want to reject request {rid} (or approve it instead).")
                else:
                    lines.append(f"Please confirm whether you want to approve request {rid} (or reject it).")
                try:
                    if hasattr(state, "pop"):
                        state.pop("approval_confirm_prompt", None)  # type: ignore[arg-type]
                        state.pop("approval_confirm_action", None)  # type: ignore[arg-type]
                    else:
                        if "approval_confirm_prompt" in state:
                            del state["approval_confirm_prompt"]
                        if "approval_confirm_action" in state:
                            del state["approval_confirm_action"]
                except Exception:
                    pass

            part.text = "\n".join(lines)
            continue

        # Enforce JML Admin-only request creation
        if state.get("jml_admin_allowed") is False:
            is_approval_cmd = bool(_APPROVE_CMD_RE.search(user_text) or _REJECT_CMD_RE.search(user_text) or _APPROVE_ONLY_RE.search(user_text) or _REJECT_ONLY_RE.search(user_text))
            is_approval_intent = bool(_APPROVAL_INTENT_RE.search(user_text))
            is_status_intent = bool(
                _STATUS_CMD_RE.search(user_text)
                or (_STATUS_INTENT_RE.search(user_text) and _ANY_REQUEST_ID_RE.search(user_text))
                or (state.get("approval_intent_pending") and _REQUEST_ID_ONLY_RE.search(user_text))
                or state.get("force_status_request_id")
            )
            # LLM intent can override only to allow APPROVE/STATUS (not CREATE)
            if intent_matches and intent in ("APPROVE", "STATUS"):
                is_approval_intent = True
                is_status_intent = True
            create_intent = bool(_JML_INTENT_RE.search(user_text) or state.get("current_jml_type"))
            if intent_matches and intent == "CREATE_JML":
                create_intent = True
            if not is_approval_cmd and not is_approval_intent and not is_status_intent and create_intent:
                reason = state.get("jml_admin_check_error") or "Only JML Admins can raise JML requests."
                new_text = (
                    "You are not authorized to raise JML requests. "
                    f"Reason: {reason} "
                    "Please contact a JML Admin to proceed."
                )
                part.text = new_text
                continue
        if "jml_admin_allowed" not in state:
            is_approval_cmd = bool(_APPROVE_CMD_RE.search(user_text) or _REJECT_CMD_RE.search(user_text) or _APPROVE_ONLY_RE.search(user_text) or _REJECT_ONLY_RE.search(user_text))
            is_approval_intent = bool(_APPROVAL_INTENT_RE.search(user_text))
            is_status_intent = bool(
                _STATUS_CMD_RE.search(user_text)
                or (_STATUS_INTENT_RE.search(user_text) and _ANY_REQUEST_ID_RE.search(user_text))
                or (state.get("approval_intent_pending") and _REQUEST_ID_ONLY_RE.search(user_text))
                or state.get("force_status_request_id")
            )
            if intent_matches and intent in ("APPROVE", "STATUS"):
                is_approval_intent = True
                is_status_intent = True
            create_intent = bool(_JML_INTENT_RE.search(user_text) or state.get("current_jml_type"))
            if intent_matches and intent == "CREATE_JML":
                create_intent = True
            if not is_approval_cmd and not is_approval_intent and not is_status_intent and create_intent:
                new_text = (
                    "I couldn't verify your JML Admin membership for this request. "
                    "Please retry after identity verification."
                )
                part.text = new_text
                continue

        # Normalize approval messaging for LOW risk
        if _RISK_LOW_RE.search(new_text):
            m = _RISK_SCORE_RE.search(new_text)
            score = int(m.group(1)) if m else None
            if score is None or score < 35:
                new_text = _APPROVAL_REQUIRED_YES_RE.sub("Approval Required: No", new_text)
                lines = new_text.splitlines()
                lines = [ln for ln in lines if not _APPROVAL_SENT_RE.search(ln)]
                lines = [ln for ln in lines if not _APPROVE_INSTRUCTION_RE.search(ln)]
                new_text = "\n".join(lines)

        # Enforce approval for low confidence in the response text
        low_conf = False
        m_conf = _CONFIDENCE_RE.search(new_text)
        if m_conf:
            try:
                conf_val = float(m_conf.group(1))
            except Exception:
                conf_val = None
            if conf_val is not None and conf_val < get_low_confidence_threshold():
                low_conf = True
        # fallback: if request id is known low confidence in state
        m_req = _REQUEST_ID_RE.search(new_text)
        if not low_conf and m_req:
            low_ids = state.get("low_confidence_request_ids") if isinstance(state, dict) else None
            if isinstance(low_ids, list) and m_req.group(1) in low_ids:
                low_conf = True

        if low_conf:
            new_text = _APPROVAL_REQUIRED_YES_RE.sub("Approval Required: Yes", new_text)
            new_text = _APPROVAL_REQUIRED_NO_RE.sub("Approval Required: Yes", new_text)
            lines = new_text.splitlines()
            # remove misleading provisioning statements
            lines = [ln for ln in lines if not _PROCEEDING_ANY_RE.search(ln)]
            lines = [ln for ln in lines if not ln.strip().lower().startswith("provisioning completed")]
            # add approval instruction if missing
            if not any(_APPROVE_INSTRUCTION_RE.search(ln) for ln in lines):
                if m_req:
                    lines.append(f"Please ask the approver to approve this request in chat (ID {m_req.group(1)}).")
            new_text = "\n".join(lines)

        # Align approval/provisioning status with stored execution + approval artifacts
        m_req = _REQUEST_ID_RE.search(new_text)
        if m_req:
            rid = m_req.group(1)
            exec_obj = load_execution(callback_context, request_id=rid).get("execution") or {}
            appr_obj = load_approval(callback_context, request_id=rid).get("approval") or {}
            exec_status = str(exec_obj.get("status") or "").upper()
            appr_status = str(appr_obj.get("status") or "").upper()

            # If approval pending, enforce Approval Required: Yes and add a pending line
            if appr_status == "PENDING":
                new_text = _APPROVAL_REQUIRED_NO_RE.sub("Approval Required: Yes", new_text)
                if not _APPROVAL_REQUIRED_YES_RE.search(new_text):
                    new_text = new_text + "\nApproval Required: Yes"
                approver_upn = str(appr_obj.get("approver_upn") or "").strip()
                pending_line = f"Awaiting approval from {approver_upn}." if approver_upn else "Awaiting approval."
                lines = [
                    ln
                    for ln in new_text.splitlines()
                    if not _PROCEED_REQ_RE.search(ln)
                    and not _UNABLE_APPROVAL_RE.search(ln)
                    and not _LOW_CONF_BLOCK_RE.search(ln)
                ]
                if pending_line.lower() not in "\n".join(lines).lower():
                    lines.append(pending_line)
                sent_line = (
                    f"An approval request has been sent to {approver_upn}."
                    if approver_upn
                    else "An approval request has been sent."
                )
                if sent_line.lower() not in "\n".join(lines).lower():
                    lines.append(sent_line)
                chat_line = f"The designated approver can approve in chat with: approve {rid} (or reject {rid})."
                if chat_line.lower() not in "\n".join(lines).lower():
                    lines.append(chat_line)
                new_text = "\n".join(lines)

            # If not completed, remove any premature provisioning-completed/proceeding lines
            if exec_status != "COMPLETED":
                lines = [
                    ln
                    for ln in new_text.splitlines()
                    if not _PROVISION_COMPLETED_RE.search(ln) and not _PROCEEDING_ANY_RE.search(ln)
                ]
                new_text = "\n".join(lines)
            else:
                # Clean "I am now Provisioning completed." -> "Provisioning completed."
                lines = []
                for ln in new_text.splitlines():
                    if _PROVISION_COMPLETED_RE.search(ln):
                        ln = re.sub(r"(?i)^\\s*i am now\\s+", "", ln).strip()
                    lines.append(ln)
                new_text = "\n".join(lines)

        # Always include chat approval instruction when approval is required
        if _APPROVAL_REQUIRED_YES_RE.search(new_text):
            rid = None
            m_req = _REQUEST_ID_RE.search(new_text)
            if m_req:
                rid = m_req.group(1)
            elif state.get("last_approval_request_id"):
                rid = state.get("last_approval_request_id")
            if rid and f"approve {rid}".lower() not in new_text.lower():
                lines = new_text.splitlines()
                lines.append(
                    f"If you are the designated approver, let me know here and I can proceed. (Request ID {rid})"
                )
                new_text = "\n".join(lines)

        if is_leaver:
            lines = new_text.splitlines()
            # Remove manager UPN prompts for leavers
            lines = [ln for ln in lines if not _MANAGER_UPN_LINE_RE.search(ln)]
            # Attempt to resolve employee UPN if the response is asking for it
            lines = _maybe_resolve_employee_upn_lines(lines, user_text, state, callback_context)
            new_text = "\n".join(lines)
            if _PROVISION_COMPLETED_RE.search(new_text):
                new_text = _PROVISION_COMPLETED_RE.sub("Deprovisioning completed", new_text)
        else:
            # For mover (and other non-joiner flows), attempt to resolve employee UPN when missing
            lines = new_text.splitlines()
            lines = _maybe_resolve_employee_upn_lines(lines, user_text, state, callback_context)
            new_text = "\n".join(lines)
        # Normalize approval messaging (manager-only approvals)
        if "approval request has been sent" in new_text.lower() or _APPROVE_INSTRUCTION_RE.search(new_text):
            lines = new_text.splitlines()
            filtered = []
            for ln in lines:
                low = ln.strip().lower()
                if _APPROVE_INSTRUCTION_RE.search(ln) or _REJECT_CMD_RE.search(ln):
                    continue
                if low.startswith("please ask") and ("approve" in low or "reject" in low):
                    continue
                filtered.append(ln)
            lines = filtered

            if not any("once" in ln.lower() and "approve" in ln.lower() for ln in lines):
                lines.append("Once the approver approves, the request will be processed.")

            rid = None
            m_req = _REQUEST_ID_RE.search(new_text)
            if m_req:
                rid = m_req.group(1)
            else:
                m_app = _APPROVE_CMD_RE.search(new_text)
                if m_app:
                    rid = m_app.group(1)
            if rid:
                lines.append(
                    f"The designated approver can approve in chat with: approve {rid} (or reject {rid})."
                )
            new_text = "\n".join(lines)
        # If ServiceNow approval creation failed, still allow manager approval via chat
        if _SNOW_APPROVAL_FAIL_RE.search(new_text):
            rid = None
            m_req = _REQUEST_ID_RE.search(new_text)
            if m_req:
                rid = m_req.group(1)
            elif state.get("last_approval_request_id"):
                rid = state.get("last_approval_request_id")
            if rid and f"approve {rid}" not in new_text.lower():
                lines = new_text.splitlines()
                lines.append(
                    f"The designated approver can still approve this request here. (Request ID {rid})"
                )
                new_text = "\n".join(lines)
        # If user asks "can I approve", answer based on designated approver only
        if _CAN_I_APPROVE_RE.search(user_text):
            rid = state.get("last_approval_request_id") or None
            if not rid:
                m_req = _REQUEST_ID_RE.search(new_text)
                if m_req:
                    rid = m_req.group(1)
            actor_upn = _resolve_actor_upn_from_state(state)
            approver_upn = ""
            if rid:
                appr = load_approval(callback_context, request_id=str(rid)).get("approval") or {}
                approver_upn = str(appr.get("approver_upn") or "").strip()
            if actor_upn and approver_upn and actor_upn.lower() == approver_upn.lower():
                new_text = "Yes. You are the designated approver for this request."
            else:
                new_text = (
                    f"No. The approval request has been sent to {approver_upn or 'the assigned approver'}."
                )
        # If provisioning failed and a failure ticket exists, add a short SNOW line
        if _PROVISION_FAILED_RE.search(new_text):
            rid = None
            m_req = _REQUEST_ID_RE.search(new_text)
            if m_req:
                rid = m_req.group(1)
            if rid:
                req_obj = load_request(callback_context, request_id=rid).get("request") or {}
                snow = req_obj.get("snow_ticket") or {}
                number = snow.get("number")
                group = snow.get("assignment_group_name")
                if number and (req_obj.get("failure_ticket") or group == "Human JML Support"):
                    line = f"ServiceNow incident {number} created and assigned to Human JML Support."
                    if line.lower() not in new_text.lower():
                        lines = new_text.splitlines()
                        lines.append(line)
                        new_text = "\n".join(lines)
        if not new_text.strip():
            new_text = text or "OK."
        if new_text != text:
            part.text = new_text
    return llm_response


# Root agent (JML Assistant)
root_agent = Agent(
    name="jml_chat",
    model="gemini-2.5-flash",
    instruction=r"""
You are the JML Assistant (Joiner / Mover / Leaver) for Identity & Access Automation.

Goal:
- Accept JML requests in chat
- Validate required fields
- Recommend AD group packages
- Run risk & SoD checks
- Create an approval (in-app)
- Execute provisioning (SIMULATED by default; real Azure AD if USE_AZURE_AD=true)
- Keep a full audit trail in repo-local JSON files
- Create a ServiceNow incident only when provisioning fails (assign to Human JML Support)

=================================================
MANDATORY FIRST STEP (every user message)
=================================================
On every message:
1) Call identity_context_tool first (this checks JML Admin membership).
2) Call classify_intent with:
   - intent: one of CREATE_JML, APPROVE, STATUS, OTHER
   - user_text: the user's latest message
   - request_id: if present in the user message
   - confidence: 0.0 to 1.0
3) If intent is CREATE_JML and identity.jml_admin_allowed is False, do NOT proceed with any JML request.
   - Respond that only JML Admins can raise JML requests and stop.
4) If intent is APPROVE or STATUS, do NOT block for non-admins.
   - Managers/approvers are allowed to view details and approve/reject their own requests.
5) If this is the first message of the conversation, greet the user using identity.display_name if available.

Do NOT invent identity information.

=================================================
SUPPORTED CHAT COMMANDS (for demo)
=================================================
- "new joiner": start a joiner flow and ask for missing fields
- "new mover": start a mover flow and ask for missing fields
- "new leaver": start a leaver flow and ask for missing fields

- "run_test <name>": run a predefined test case from jml_chat/test_cases
  Available names:
    joiner_finance_analyst
    joiner_missing_fields
    mover_promo_team_lead
    mover_sod_conflict
    leaver_disable_user
    failure_graph_403

- "approve": approve a pending request (include the request ID if prompted)
- "reject": reject a pending request (include the request ID if prompted)
  - Only the designated approver can approve/reject.
  - If approval tool returns ok=false, do not proceed; explain the error.
- "status": show request details, approval status, execution status, and ServiceNow ticket info (include request ID)

- "run_governance mover_anomaly": run anomaly detection (privileged/outlier + extra/missing groups) (Azure AD)
- "run_governance role_drift": find users with extra/missing groups vs their role package (Azure AD)
- "resolve_role_drift": remove extra groups and add missing groups (Azure AD; include request ID if needed)
- "run_governance leaver_compliance": find disabled users with Employment_End_Date in the past (Azure AD extension field)
- "resolve_leaver_compliance": delete users flagged as past end date (Azure AD; include request ID if needed)
- "run_governance sop_generator <request_id>": generate an SOP markdown from an artifact

=================================================
STANDARD FLOW (what you must do)
=================================================
When handling a JML request (joiner/mover/leaver):
1) Create a request_id using new_request_id.
2) Extract fields from the user's message before validation by calling parse_jml_request_text.
   - Merge extracted/inferred fields into the request object.
   - If the user mentions department, location, role, dates, manager name, etc., populate them.
   - Do not re-ask for fields already provided.
   - Do not switch JML type mid-flow when the user provides a name containing words like "Joiner/Mover/Leaver".
   - If the user asks to replicate another user's profile for a joiner, fetch that user's profile + groups and prefill role/department/location/groups.
   - If manager name is provided without UPN, try aad_find_user_by_display_name.
     - If a single match is found, use that user's UPN and confirm the match.
     - If multiple/no matches, ask for manager UPN.
   - For leavers: if manager UPN is missing, infer it from directory (aad_get_manager) instead of asking.
3) Share the fetched details and ask the requester to confirm/correct before proceeding.
   - If any required fields are still missing, ask for them in the same message.
   - If dates were inferred from relative phrases (e.g., "next Monday"), explicitly ask for confirmation.
   - If validation returns preliminary recommendations/risk (when some fields are missing), show them as "preliminary" and explain they’ll be finalized after missing fields are confirmed.
4) Validate input using validate_jml_request(jml_type, request).
   - If invalid: ask ONLY the missing questions. Do NOT proceed.
5) Recommend access using recommend_access_package(...)
   - Extract groups from the top package (if any).
6) Run sod_and_risk_check(requested_groups, employment_type)
7) Build a deterministic plan object using build_jml_plan(...)
   - Provide confidence (use recommender confidence; adjust lower if risk HIGH or conflicts)
8) Save request artifact with save_request(request_id, payload={...includes plan, inputs, recs, risk...})
9) Before provisioning, confirm the full field summary in one message (name, UPN, role, department, location, dates, manager UPN).
   - If confidence < LOW_CONFIDENCE_THRESHOLD (default 0.7), require approval from the manager via chat.
10) If approval_required:
   - Create approval request using create_approval_request(...)
   - Ask the designated approver to confirm approval in chat (request ID included in the message).
   - Do NOT proceed with provisioning unless approval is approved.
11) If not approval_required OR already approved:
   - Execute provisioning using execute_plan(...)
   - For joiner in Azure AD mode, ensure the user is created first (requires display name and a password: temp_password or JOINER_DEFAULT_PASSWORD).
   - For joiner, set givenName and surname (use provided first/last name if available; otherwise derive from display name).
   - If manager_upn is known for joiner, pass it to execute_plan to set the manager in Entra ID.
   - execute_plan will enforce low-confidence gates (chat approval) if needed.
   - For mover: ensure job title and department are updated; remove old role groups (if provided or inferred).
   - On failure: call explain_failure(...) and include a short handoff summary.
   - If manager assignment fails, include the exact error from execution steps and offer a retry.
     - If the user asks to retry, call retry_set_manager(...) and report the real outcome.
   - If the user asks "what was the issue" or "why", call load_execution(request_id) and quote the exact error from the relevant step.
12) Optional ITSM:
   - Only create a ServiceNow incident when provisioning fails; assign to "Human JML Support".
   - If user asks to "create ticket" or "update ServiceNow", use snow_thin_tools only.
   - Keep ServiceNow usage minimal.

=================================================
SAFETY / DEMO MODES
=================================================
- Default is SIMULATED provisioning unless USE_AZURE_AD=true.
- Never claim an action changed Azure AD unless execution mode is AZURE_AD and the step ok=true.
- For leaver: disabling account is allowed (if enabled), but do not delete users in normal leaver flow.
- Account deletion is allowed only via explicit governance remediation (resolve_leaver_compliance).

Output style:
- Keep messages concise.
- Always show: request_id, confidence, recommended groups, risk level, approval required yes/no.
- Do not say "Proceeding with provisioning" (or similar).
- If execution happens, confirm completion with a clear outcome:
  - Success: "Provisioning completed."
  - Failure: "Provisioning failed: <reason>."
- If a tool returns provisioning_message, use it verbatim.
""",
    tools=(
        [identity_context_tool]
        + intent_tools
        + file_store_tools
        + access_recommender_tools
        + parser_tools
        + validator_tools
        + sod_risk_tools
        + approval_tools
        + provisioning_tools
        + failure_copilot_tools
        + governance_tools
        + pipeline_tools
        + [build_jml_plan]
        + azure_graph_tools
        + snow_thin_tools
    ),
    after_model_callback=_postprocess_response,
    after_tool_callback=_after_tool_callback,
)
