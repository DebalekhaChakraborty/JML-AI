from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional

from google.adk.tools import FunctionTool, ToolContext

from .azure_graph_tool import (
    aad_add_user_to_group,
    aad_is_user_in_group,
    aad_create_user,
    aad_disable_user,
    aad_find_group,
    aad_get_user,
    aad_set_manager,
    aad_remove_user_from_group,
    aad_update_user,
    aad_list_user_groups,
    aad_set_user_extension,
)
from .file_store import save_execution, load_execution, load_request, save_request, load_approval
from .approval_tool import create_approval_request
from .snow_thin_tool import snow_create_ticket
from ..config import get_low_confidence_threshold
from ..config import get_leaver_end_date_extension_key
from ..config import get_joiner_start_date_extension_key
from ..config import get_mover_history_extension_key
from .access_recommender_tool import _load_packages  # type: ignore
from .ticket_description import build_ticket_description
from .access_recommender_tool import recommend_access_package
from .request_utils import infer_jml_type

USE_AZURE_AD = os.environ.get("USE_AZURE_AD", "false").lower() == "true"
JOINER_DEFAULT_PASSWORD = os.environ.get("JOINER_DEFAULT_PASSWORD", "").strip()
JOINER_GROUP_ADD_RETRIES = int(os.environ.get("JOINER_GROUP_ADD_RETRIES", "3"))
JOINER_GROUP_ADD_DELAY_SEC = float(os.environ.get("JOINER_GROUP_ADD_DELAY_SEC", "2"))
JOINER_POST_CREATE_DELAY_SEC = float(os.environ.get("JOINER_POST_CREATE_DELAY_SEC", "2"))
JOINER_GROUP_VERIFY_DELAY_SEC = float(os.environ.get("JOINER_GROUP_VERIFY_DELAY_SEC", "2"))
JOINER_MANAGER_SET_RETRIES = int(os.environ.get("JOINER_MANAGER_SET_RETRIES", "3"))
JOINER_MANAGER_SET_DELAY_SEC = float(os.environ.get("JOINER_MANAGER_SET_DELAY_SEC", "2"))
USER_EXTENSION_SET_RETRIES = int(os.environ.get("USER_EXTENSION_SET_RETRIES", "4"))
USER_EXTENSION_SET_DELAY_SEC = float(os.environ.get("USER_EXTENSION_SET_DELAY_SEC", "2"))


def _extract_confidence(req: Dict[str, Any]) -> Optional[float]:
    if not isinstance(req, dict):
        return None
    for key in ("confidence",):
        if key in req:
            try:
                return float(req.get(key))
            except Exception:
                pass
    # common nested locations
    nested = req.get("input") or {}
    if isinstance(nested, dict):
        try:
            if "recommendation_confidence" in nested:
                return float(nested.get("recommendation_confidence"))
        except Exception:
            pass
    nested = req.get("recommendations") or {}
    if isinstance(nested, dict):
        try:
            if "confidence" in nested:
                return float(nested.get("confidence"))
        except Exception:
            pass
    nested = req.get("access_recommendation") or {}
    if isinstance(nested, dict):
        try:
            if "confidence" in nested:
                return float(nested.get("confidence"))
        except Exception:
            pass
    return None


def _enforce_low_confidence_gate(
    tool_context: ToolContext,
    request_id: str,
    confidence: Optional[float],
    employee_upn: str,
    manager_upn: str,
    jml_type: str,
    requested_groups: List[str],
) -> Optional[Dict[str, Any]]:
    try:
        req_obj = load_request(tool_context, request_id=request_id).get("request") or {}
    except Exception:
        req_obj = {}

    conf = confidence if confidence is not None else _extract_confidence(req_obj)
    threshold = get_low_confidence_threshold()
    if conf is None or conf >= threshold:
        return None

    approval = load_approval(tool_context, request_id=request_id).get("approval") or {}
    if approval.get("status") == "APPROVED":
        return None

    # Create approval if missing/pending
    if not approval or approval.get("status") != "PENDING":
        approver = ""
        if isinstance(req_obj, dict):
            approver = str((req_obj.get("input") or {}).get("manager_upn") or "")
        if not approver:
            approver = manager_upn or "approver@example.com"
        create_approval_request(
            tool_context,
            request_id=request_id,
            approver_upn=approver,
            summary=f"{jml_type.title()} request for {employee_upn}: {len(requested_groups)} groups",
            risk_level="LOW",
            risk_score=10,
            force=True,
        )

    return {
        "ok": False,
        "error": "APPROVAL_REQUIRED_LOW_CONFIDENCE",
        "approval_required": True,
        "confidence": conf,
    }


def _create_failure_ticket(
    tool_context: ToolContext,
    request_id: str,
    req_obj: Dict[str, Any],
    reason: str,
    jml_type: str,
    employee_upn: str,
    manager_upn: str,
    add_groups: List[str],
    remove_groups: List[str],
) -> Dict[str, Any]:
    if not isinstance(req_obj, dict):
        req_obj = {}
    existing = req_obj.get("snow_ticket")
    if isinstance(existing, dict) and existing.get("sys_id"):
        return existing
    payload_for_desc = dict(req_obj)
    if employee_upn and not payload_for_desc.get("employee_upn"):
        payload_for_desc["employee_upn"] = employee_upn
    if manager_upn and not payload_for_desc.get("manager_upn"):
        payload_for_desc["manager_upn"] = manager_upn
    if jml_type and not payload_for_desc.get("jml_type"):
        payload_for_desc["jml_type"] = jml_type
    if add_groups and not payload_for_desc.get("requested_groups"):
        payload_for_desc["requested_groups"] = add_groups
    if remove_groups and not payload_for_desc.get("remove_groups"):
        payload_for_desc["remove_groups"] = remove_groups
    desc = build_ticket_description(
        request_id=request_id,
        jml_type=jml_type,
        payload=payload_for_desc,
        requested_groups=add_groups,
    )
    if reason:
        desc = f"{desc}\n\nFailure: {reason}"
    snow_ticket = snow_create_ticket(
        tool_context,
        short_description=f"JML Provisioning Failed: {jml_type.title()}",
        description=desc,
        assignment_group_name="Human JML Support",
    )
    if isinstance(req_obj, dict):
        req_obj["snow_ticket"] = snow_ticket
        req_obj["failure_ticket"] = True
        save_request(tool_context, request_id=request_id, payload=req_obj)
    return snow_ticket


def _all_access_package_groups() -> List[str]:
    groups = []
    try:
        for pkg in _load_packages():
            for g in (pkg.get("groups") or []):
                if isinstance(g, str) and g.strip():
                    groups.append(g.strip())
    except Exception:
        return []
    # preserve order but de-dupe
    seen = set()
    out = []
    for g in groups:
        if g not in seen:
            seen.add(g)
            out.append(g)
    return out


def _is_user_not_found_error(res: Dict[str, Any]) -> bool:
    status = str(res.get("status") or "").strip()
    err = str(res.get("error") or "").lower()
    if status in ("404",):
        return True
    return any(
        s in err
        for s in (
            "request_resourcenotfound",
            "resource not found",
            "does not exist",
            "not found",
        )
    )


def _add_group_with_retry(
    tool_context: ToolContext,
    employee_upn: str,
    group_id: str,
) -> Dict[str, Any]:
    attempt = 0
    while True:
        res = aad_add_user_to_group(tool_context, user_id_or_upn=employee_upn, group_id=group_id)
        if res.get("ok"):
            if attempt > 0:
                res["retry_count"] = attempt
            return res
        if attempt >= JOINER_GROUP_ADD_RETRIES or not _is_user_not_found_error(res):
            if attempt > 0:
                res["retry_count"] = attempt
            return res
        attempt += 1
        time.sleep(JOINER_GROUP_ADD_DELAY_SEC * (2 ** (attempt - 1)))


def _set_manager_with_retry(
    tool_context: ToolContext,
    employee_upn: str,
    manager_upn: str,
    retries: int,
    delay_sec: float,
) -> Dict[str, Any]:
    attempt = 0
    while True:
        res = aad_set_manager(tool_context, employee_upn=employee_upn, manager_upn=manager_upn)
        if res.get("ok"):
            if attempt > 0:
                res["retry_count"] = attempt
            return res
        if attempt >= retries or not _is_user_not_found_error(res):
            if attempt > 0:
                res["retry_count"] = attempt
            return res
        attempt += 1
        time.sleep(delay_sec * (2 ** (attempt - 1)))


def _is_extension_not_available_error(res: Dict[str, Any]) -> bool:
    err = str(res.get("error") or "").lower()
    return "extension properties are not available" in err or "property does not exist" in err


def _set_extension_with_retry(
    tool_context: ToolContext,
    upn: str,
    extension_key: str,
    extension_value: str,
    retries: int,
    delay_sec: float,
) -> Dict[str, Any]:
    attempt = 0
    while True:
        res = aad_set_user_extension(
            tool_context,
            upn=upn,
            extension_key=extension_key,
            extension_value=extension_value,
        )
        if res.get("ok"):
            if attempt > 0:
                res["retry_count"] = attempt
            return res
        retryable = _is_user_not_found_error(res) or _is_extension_not_available_error(res)
        if attempt >= retries or not retryable:
            if attempt > 0:
                res["retry_count"] = attempt
            return res
        attempt += 1
        time.sleep(delay_sec * (2 ** (attempt - 1)))


def _verify_group_membership(
    tool_context: ToolContext,
    employee_upn: str,
    group_id: str,
) -> Dict[str, Any]:
    time.sleep(JOINER_GROUP_VERIFY_DELAY_SEC)
    return aad_is_user_in_group(tool_context, user_id_or_upn=employee_upn, group_id=group_id)


def _infer_old_groups_for_mover(
    tool_context: ToolContext,
    employee_upn: str,
    location: str,
    fallback_role: str,
    fallback_department: str,
) -> List[str]:
    role = (fallback_role or "").strip()
    dept = (fallback_department or "").strip()
    if USE_AZURE_AD and employee_upn:
        res = aad_get_user(tool_context, upn=employee_upn)
        if res.get("ok"):
            user = res.get("user") or {}
            role = str(user.get("jobTitle") or role).strip()
            dept = str(user.get("department") or dept).strip()
    if not role and not dept:
        return []
    rec = recommend_access_package(
        tool_context,
        role=role,
        department=dept,
        location=location or "",
        employment_type="fte",
        top_k=1,
    )
    top = rec.get("top") or {}
    groups = top.get("groups") or []
    out = []
    for g in groups:
        if isinstance(g, str) and g.strip():
            out.append(g.strip())
    return out


def _ensure_exec(tool_context: ToolContext, request_id: str) -> Dict[str, Any]:
    cur = load_execution(tool_context, request_id).get("execution") or {}
    cur.setdefault("request_id", request_id)
    cur.setdefault("status", "PENDING")
    cur.setdefault("steps", [])
    return cur


def execute_plan(
    tool_context: ToolContext,
    request_id: str,
    employee_upn: str,
    jml_type: str = "",
    employee_display_name: str = "",
    first_name: str = "",
    last_name: str = "",
    role: str = "",
    department: str = "",
    location: str = "",
    start_date: str = "",
    effective_date: str = "",
    end_date: str = "",
    manager_upn: str = "",
    current_role: str = "",
    current_department: str = "",
    confidence: Optional[float] = None,
    temp_password: Optional[str] = None,
    force_change_password: bool = True,
    create_user_if_missing: bool = True,
    add_groups: Optional[List[str]] = None,
    remove_groups: Optional[List[str]] = None,
    disable_user: bool = False,
    simulate_delay_sec: float = 0.3,
) -> Dict[str, Any]:
    """
    Execute the provisioning plan.
    - If USE_AZURE_AD=false: simulates the execution, but logs all steps.
    - If USE_AZURE_AD=true: performs Graph API calls (group membership + disable user).
    """
    add_groups = add_groups or []
    remove_groups = remove_groups or []
    jt = (jml_type or "").strip().lower()
    req_obj = load_request(tool_context, request_id=request_id).get("request") or {}
    if isinstance(req_obj, dict) and req_obj:
        inferred_type = infer_jml_type(req_obj, fallback=jt)
        if inferred_type:
            jt = inferred_type

    if jt == "leaver" and not remove_groups:
        if USE_AZURE_AD:
            gr = aad_list_user_groups(tool_context, user_upn=employee_upn)
            if gr.get("ok"):
                remove_groups = [g for g in (gr.get("groups") or []) if isinstance(g, str)]
            else:
                remove_groups = []
        else:
            remove_groups = []
    if jt == "mover" and not remove_groups:
        inferred_old = _infer_old_groups_for_mover(
            tool_context,
            employee_upn=employee_upn,
            location=location,
            fallback_role=current_role,
            fallback_department=current_department,
        )
        if inferred_old:
            remove_groups = [g for g in inferred_old if g not in add_groups]

    resolved_end_date = (end_date or "").strip()
    resolved_start_date = (start_date or "").strip()
    resolved_effective_date = (effective_date or "").strip()
    if not resolved_start_date and isinstance(req_obj, dict):
        for obj in (
            req_obj,
            req_obj.get("input") if isinstance(req_obj.get("input"), dict) else {},
            req_obj.get("inputs") if isinstance(req_obj.get("inputs"), dict) else {},
            req_obj.get("request") if isinstance(req_obj.get("request"), dict) else {},
            req_obj.get("validated_request") if isinstance(req_obj.get("validated_request"), dict) else {},
            req_obj.get("normalized_request") if isinstance(req_obj.get("normalized_request"), dict) else {},
        ):
            val = str((obj or {}).get("start_date") or "").strip() if isinstance(obj, dict) else ""
            if val:
                resolved_start_date = val
                break
    if not resolved_end_date and isinstance(req_obj, dict):
        for obj in (
            req_obj,
            req_obj.get("input") if isinstance(req_obj.get("input"), dict) else {},
            req_obj.get("inputs") if isinstance(req_obj.get("inputs"), dict) else {},
            req_obj.get("request") if isinstance(req_obj.get("request"), dict) else {},
            req_obj.get("validated_request") if isinstance(req_obj.get("validated_request"), dict) else {},
            req_obj.get("normalized_request") if isinstance(req_obj.get("normalized_request"), dict) else {},
        ):
            val = str((obj or {}).get("end_date") or "").strip() if isinstance(obj, dict) else ""
            if val:
                resolved_end_date = val
                break
    if not resolved_effective_date and isinstance(req_obj, dict):
        for obj in (
            req_obj,
            req_obj.get("input") if isinstance(req_obj.get("input"), dict) else {},
            req_obj.get("inputs") if isinstance(req_obj.get("inputs"), dict) else {},
            req_obj.get("request") if isinstance(req_obj.get("request"), dict) else {},
            req_obj.get("validated_request") if isinstance(req_obj.get("validated_request"), dict) else {},
            req_obj.get("normalized_request") if isinstance(req_obj.get("normalized_request"), dict) else {},
        ):
            val = str((obj or {}).get("effective_date") or "").strip() if isinstance(obj, dict) else ""
            if val:
                resolved_effective_date = val
                break

    gate = _enforce_low_confidence_gate(
        tool_context,
        request_id=request_id,
        confidence=confidence,
        employee_upn=employee_upn,
        manager_upn=manager_upn,
        jml_type=jt or "jml",
        requested_groups=add_groups or [],
    )
    if gate:
        return gate

    exec_obj = _ensure_exec(tool_context, request_id)
    exec_obj["status"] = "RUNNING"
    exec_obj["started_at"] = int(time.time())

    steps = exec_obj["steps"]

    def record(step: Dict[str, Any]) -> None:
        steps.append(step)
        save_execution(tool_context, request_id=request_id, execution=exec_obj)

    def fail_with(error: str) -> Dict[str, Any]:
        exec_obj["status"] = "FAILED"
        exec_obj["ended_at"] = int(time.time())
        save_execution(tool_context, request_id=request_id, execution=exec_obj)
        ticket = _create_failure_ticket(
            tool_context,
            request_id=request_id,
            req_obj=req_obj if isinstance(req_obj, dict) else {},
            reason=str(error),
            jml_type=jt or "jml",
            employee_upn=employee_upn,
            manager_upn=manager_upn,
            add_groups=add_groups or [],
            remove_groups=remove_groups or [],
        )
        out = {"ok": False, "error": error, "execution": exec_obj}
        if ticket:
            out["snow_ticket"] = ticket
        return out

    record({"ts": int(time.time()), "action": "start", "ok": True})

    # Joiner: create user first (if needed) before group adds
    created_user = False
    if jt == "joiner":
        given_name = (first_name or "").strip()
        surname = (last_name or "").strip()
        if not given_name or not surname:
            parts = [p for p in (employee_display_name or "").strip().split() if p]
            if parts and not given_name:
                given_name = parts[0]
            if parts and not surname and len(parts) > 1:
                surname = parts[-1]
        step = {
            "ts": int(time.time()),
            "action": "create_user",
            "upn": employee_upn,
            "ok": True,
            "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD",
        }
        if USE_AZURE_AD:
            existing = aad_get_user(tool_context, upn=employee_upn)
            if existing.get("ok"):
                step["note"] = "User already exists"
            else:
                status = existing.get("status")
                if status and str(status) not in ("404", "NotFound"):
                    step.update({"ok": False, "error": existing.get("error") or existing})
                elif not create_user_if_missing:
                    step.update({"ok": False, "error": "User not found and create_user_if_missing=false"})
                else:
                    pwd = (temp_password or JOINER_DEFAULT_PASSWORD).strip()
                    if not pwd:
                        step.update({"ok": False, "error": "Missing joiner password. Set JOINER_DEFAULT_PASSWORD or pass temp_password."})
                    else:
                        display = employee_display_name or employee_upn
                        res = aad_create_user(
                            tool_context,
                            user_principal_name=employee_upn,
                            display_name=display,
                            password=pwd,
                            given_name=given_name or None,
                            surname=surname or None,
                            job_title=role,
                            department=department,
                            force_change_password=force_change_password,
                        )
                        if not res.get("ok"):
                            step.update({"ok": False, "error": res.get("error") or res})
                        else:
                            created_user = True
        record(step)
        if not step.get("ok"):
            return fail_with(step.get("error"))
        if USE_AZURE_AD and created_user:
            time.sleep(JOINER_POST_CREATE_DELAY_SEC)

        # Joiner: persist Employment_Start_Date extension attribute when configured.
        if resolved_start_date:
            s_step = {
                "ts": int(time.time()),
                "action": "set_employment_start_date",
                "upn": employee_upn,
                "start_date": resolved_start_date,
                "extension_key": get_joiner_start_date_extension_key() or "(not configured)",
                "ok": True,
                "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD",
            }
            if USE_AZURE_AD:
                extension_key = get_joiner_start_date_extension_key()
                if extension_key:
                    r = _set_extension_with_retry(
                        tool_context=tool_context,
                        upn=employee_upn,
                        extension_key=extension_key,
                        extension_value=resolved_start_date,
                        retries=USER_EXTENSION_SET_RETRIES,
                        delay_sec=USER_EXTENSION_SET_DELAY_SEC,
                    )
                    if not r.get("ok"):
                        s_step.update({"ok": False, "error": r.get("error") or r})
                    if r.get("retry_count"):
                        s_step["retry_count"] = r.get("retry_count")
                else:
                    s_step["note"] = "JOINER_START_DATE_EXTENSION_KEY not configured; skipped"
            record(s_step)
            if not s_step.get("ok"):
                return fail_with(s_step.get("error"))
            if isinstance(req_obj, dict):
                req_obj["employment_start_date"] = resolved_start_date
                req_obj["employment_start_date_extension_key"] = get_joiner_start_date_extension_key()
                save_request(tool_context, request_id=request_id, payload=req_obj)

        # Joiner: keep Employment_End_Date blank unless explicitly provided.
        # If an end date is provided in joiner input, persist that value.
        end_key = get_leaver_end_date_extension_key()
        joiner_end_value = resolved_end_date if resolved_end_date else ""
        e_step = {
            "ts": int(time.time()),
            "action": "set_employment_end_date_for_joiner",
            "upn": employee_upn,
            "end_date": joiner_end_value,
            "extension_key": end_key or "(not configured)",
            "ok": True,
            "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD",
        }
        if USE_AZURE_AD:
            if end_key:
                r = _set_extension_with_retry(
                    tool_context=tool_context,
                    upn=employee_upn,
                    extension_key=end_key,
                    extension_value=joiner_end_value,
                    retries=USER_EXTENSION_SET_RETRIES,
                    delay_sec=USER_EXTENSION_SET_DELAY_SEC,
                )
                if not r.get("ok"):
                    e_step.update({"ok": False, "error": r.get("error") or r})
                if r.get("retry_count"):
                    e_step["retry_count"] = r.get("retry_count")
            else:
                e_step["note"] = "LEAVER_END_DATE_EXTENSION_KEY not configured; skipped"
        record(e_step)
        if isinstance(req_obj, dict):
            req_obj["employment_end_date"] = joiner_end_value
            req_obj["employment_end_date_extension_key"] = end_key
            save_request(tool_context, request_id=request_id, payload=req_obj)
        if not e_step.get("ok"):
            exec_obj.setdefault("warnings", []).append(
                {
                    "action": "set_employment_end_date_for_joiner",
                    "employee_upn": employee_upn,
                    "error": e_step.get("error"),
                }
            )

        # Set manager (if provided)
        if manager_upn:
            m_step = {
                "ts": int(time.time()),
                "action": "set_manager",
                "employee_upn": employee_upn,
                "manager_upn": manager_upn,
                "ok": True,
                "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD",
            }
            if USE_AZURE_AD:
                res = _set_manager_with_retry(
                    tool_context,
                    employee_upn=employee_upn,
                    manager_upn=manager_upn,
                    retries=JOINER_MANAGER_SET_RETRIES,
                    delay_sec=JOINER_MANAGER_SET_DELAY_SEC,
                )
                if not res.get("ok"):
                    m_step.update({"ok": False, "error": res.get("error") or res})
                if res.get("retry_count"):
                    m_step["retry_count"] = res.get("retry_count")
                if not m_step.get("ok"):
                    exec_obj.setdefault("warnings", []).append(
                        {
                            "action": "set_manager",
                            "employee_upn": employee_upn,
                            "manager_upn": manager_upn,
                            "error": m_step.get("error"),
                        }
                    )
            record(m_step)

    # Mover: update job title / department
    if jt == "mover":
        new_title = (role or "").strip()
        m_step = {
            "ts": int(time.time()),
            "action": "update_user_profile",
            "employee_upn": employee_upn,
            "job_title": new_title,
            "department": department,
            "ok": True,
            "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD",
        }
        if USE_AZURE_AD:
            res = aad_update_user(tool_context, upn=employee_upn, job_title=new_title, department=department)
            if not res.get("ok"):
                m_step.update({"ok": False, "error": res.get("error") or res})
        record(m_step)
        if not m_step.get("ok"):
            return fail_with(m_step.get("error"))

        # Mover: persist movement history extension attribute when configured.
        old_role = (current_role or "").strip()
        old_dept = (current_department or "").strip()
        new_role = (role or "").strip()
        new_dept = (department or "").strip()
        src = " / ".join([x for x in (old_dept, old_role) if x]) or "Unknown"
        dst = " / ".join([x for x in (new_dept, new_role) if x]) or "Unknown"
        history_entry = f"{src} -> {dst}"
        if resolved_effective_date:
            history_entry = f"{history_entry} @ {resolved_effective_date}"

        h_step = {
            "ts": int(time.time()),
            "action": "set_mover_history",
            "upn": employee_upn,
            "mover_history": history_entry,
            "extension_key": get_mover_history_extension_key() or "(not configured)",
            "ok": True,
            "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD",
        }
        if USE_AZURE_AD:
            extension_key = get_mover_history_extension_key()
            if extension_key:
                r = _set_extension_with_retry(
                    tool_context=tool_context,
                    upn=employee_upn,
                    extension_key=extension_key,
                    extension_value=history_entry,
                    retries=USER_EXTENSION_SET_RETRIES,
                    delay_sec=USER_EXTENSION_SET_DELAY_SEC,
                )
                if not r.get("ok"):
                    h_step.update({"ok": False, "error": r.get("error") or r})
                if r.get("retry_count"):
                    h_step["retry_count"] = r.get("retry_count")
            else:
                h_step["note"] = "MOVER_HISTORY_EXTENSION_KEY not configured; skipped"
        record(h_step)
        if not h_step.get("ok"):
            return fail_with(h_step.get("error"))
        if isinstance(req_obj, dict):
            req_obj["mover_history_last"] = history_entry
            req_obj["mover_history_extension_key"] = get_mover_history_extension_key()
            save_request(tool_context, request_id=request_id, payload=req_obj)

    # Add groups
    for g in add_groups:
        step = {"ts": int(time.time()), "action": "add_group", "group": g, "ok": True, "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD"}
        if USE_AZURE_AD:
            # Find group id by display name
            m = aad_find_group(tool_context, display_name=g)
            if not m.get("ok") or not (m.get("matches") or []):
                step.update({"ok": False, "error": f"Group not found: {g}"})
                record(step)
                return fail_with(step.get("error"))
            gid = m["matches"][0]["id"]
            if jt == "joiner":
                r = _add_group_with_retry(tool_context, employee_upn=employee_upn, group_id=gid)
            else:
                r = aad_add_user_to_group(tool_context, user_id_or_upn=employee_upn, group_id=gid)
            if not r.get("ok"):
                step.update({"ok": False, "error": r.get("error") or r})
            if r.get("retry_count"):
                step["retry_count"] = r.get("retry_count")
            # Final verification (helps with eventual consistency)
            if jt == "joiner":
                verify = _verify_group_membership(tool_context, employee_upn=employee_upn, group_id=gid)
                step["verified_membership"] = verify.get("in_group")
                if not verify.get("ok"):
                    step["verify_error"] = verify.get("error") or verify
        record(step)
        time.sleep(simulate_delay_sec)

    # Remove groups
    for g in remove_groups:
        step = {"ts": int(time.time()), "action": "remove_group", "group": g, "ok": True, "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD"}
        if USE_AZURE_AD:
            m = aad_find_group(tool_context, display_name=g)
            if not m.get("ok") or not (m.get("matches") or []):
                step.update({"ok": False, "error": f"Group not found: {g}"})
                record(step)
                return fail_with(step.get("error"))
            gid = m["matches"][0]["id"]
            r = aad_remove_user_from_group(tool_context, user_id_or_upn=employee_upn, group_id=gid)
            if not r.get("ok"):
                step.update({"ok": False, "error": r.get("error") or r})
        record(step)
        time.sleep(simulate_delay_sec)

    # Leaver: persist Employment_End_Date extension attribute for compliance monitoring.
    if jt == "leaver":
        extension_key = get_leaver_end_date_extension_key()
        if resolved_end_date:
            s_step = {
                "ts": int(time.time()),
                "action": "set_employment_end_date",
                "upn": employee_upn,
                "end_date": resolved_end_date,
                "extension_key": extension_key or "(not configured)",
                "ok": True,
                "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD",
            }
            if USE_AZURE_AD:
                if not extension_key:
                    s_step.update({"ok": False, "error": "Missing LEAVER_END_DATE_EXTENSION_KEY"})
                else:
                    r = _set_extension_with_retry(
                        tool_context=tool_context,
                        upn=employee_upn,
                        extension_key=extension_key,
                        extension_value=resolved_end_date,
                        retries=USER_EXTENSION_SET_RETRIES,
                        delay_sec=USER_EXTENSION_SET_DELAY_SEC,
                    )
                    if not r.get("ok"):
                        s_step.update({"ok": False, "error": r.get("error") or r})
                    if r.get("retry_count"):
                        s_step["retry_count"] = r.get("retry_count")
            record(s_step)
            if not s_step.get("ok"):
                return fail_with(s_step.get("error"))
            if isinstance(req_obj, dict):
                req_obj["employment_end_date"] = resolved_end_date
                req_obj["employment_end_date_extension_key"] = extension_key
                save_request(tool_context, request_id=request_id, payload=req_obj)
        else:
            exec_obj.setdefault("warnings", []).append(
                {
                    "action": "set_employment_end_date",
                    "employee_upn": employee_upn,
                    "warning": "Leaver end_date missing; Employment_End_Date extension not written.",
                }
            )

    # Mover history should only be populated by mover flow.
    # For joiner/leaver flows, clear it.
    if jt in ("joiner", "leaver"):
        mover_key = get_mover_history_extension_key()
        mh_step = {
            "ts": int(time.time()),
            "action": "clear_mover_history",
            "upn": employee_upn,
            "extension_key": mover_key or "(not configured)",
            "ok": True,
            "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD",
        }
        if USE_AZURE_AD:
            if mover_key:
                r = _set_extension_with_retry(
                    tool_context=tool_context,
                    upn=employee_upn,
                    extension_key=mover_key,
                    extension_value="",
                    retries=USER_EXTENSION_SET_RETRIES,
                    delay_sec=USER_EXTENSION_SET_DELAY_SEC,
                )
                if not r.get("ok"):
                    mh_step.update({"ok": False, "error": r.get("error") or r})
                if r.get("retry_count"):
                    mh_step["retry_count"] = r.get("retry_count")
            else:
                mh_step["note"] = "MOVER_HISTORY_EXTENSION_KEY not configured; skipped"
        record(mh_step)
        if isinstance(req_obj, dict):
            req_obj["mover_history_last"] = ""
            req_obj["mover_history_extension_key"] = mover_key
            save_request(tool_context, request_id=request_id, payload=req_obj)
        if not mh_step.get("ok"):
            exec_obj.setdefault("warnings", []).append(
                {
                    "action": "clear_mover_history",
                    "employee_upn": employee_upn,
                    "error": mh_step.get("error"),
                }
            )

    if disable_user:
        step = {"ts": int(time.time()), "action": "disable_user", "upn": employee_upn, "ok": True, "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD"}
        if USE_AZURE_AD:
            r = aad_disable_user(tool_context, upn=employee_upn)
            if not r.get("ok"):
                step.update({"ok": False, "error": r.get("error") or r})
        record(step)

    exec_obj["status"] = "COMPLETED"
    exec_obj["ended_at"] = int(time.time())
    save_execution(tool_context, request_id=request_id, execution=exec_obj)
    return {"ok": True, "execution": exec_obj}


def retry_set_manager(
    tool_context: ToolContext,
    request_id: str,
    employee_upn: str,
    manager_upn: str,
    retries: Optional[int] = None,
    delay_sec: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Retry setting a user's manager. Useful when Azure AD needs time to recognize a newly created user.
    """
    if not employee_upn or not manager_upn:
        return {"ok": False, "error": "Missing employee_upn or manager_upn"}
    exec_obj = _ensure_exec(tool_context, request_id)
    steps = exec_obj["steps"]

    def record(step: Dict[str, Any]) -> None:
        steps.append(step)
        save_execution(tool_context, request_id=request_id, execution=exec_obj)

    step = {
        "ts": int(time.time()),
        "action": "set_manager_retry",
        "employee_upn": employee_upn,
        "manager_upn": manager_upn,
        "ok": True,
        "mode": "SIMULATED" if not USE_AZURE_AD else "AZURE_AD",
    }
    if USE_AZURE_AD:
        res = _set_manager_with_retry(
            tool_context,
            employee_upn=employee_upn,
            manager_upn=manager_upn,
            retries=retries if retries is not None else JOINER_MANAGER_SET_RETRIES,
            delay_sec=delay_sec if delay_sec is not None else JOINER_MANAGER_SET_DELAY_SEC,
        )
        if not res.get("ok"):
            step.update({"ok": False, "error": res.get("error") or res})
        if res.get("retry_count"):
            step["retry_count"] = res.get("retry_count")
    record(step)
    return {"ok": bool(step.get("ok")), "execution": exec_obj, "error": step.get("error")}


provisioning_tools = [FunctionTool(execute_plan), FunctionTool(retry_set_manager)]
