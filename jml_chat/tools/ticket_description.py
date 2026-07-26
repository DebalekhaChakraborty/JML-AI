from __future__ import annotations

from typing import Any, Dict, List, Optional


def _coalesce(*vals: Any) -> str:
    for v in vals:
        if v is None:
            continue
        if isinstance(v, bool):
            return "Yes" if v else "No"
        if isinstance(v, (int, float)):
            s = str(v)
        else:
            s = str(v).strip()
        if s:
            return s
    return ""


def _list_coalesce(*vals: Any) -> List[str]:
    for v in vals:
        if isinstance(v, list):
            out = []
            for item in v:
                if item is None:
                    continue
                s = str(item).strip()
                if s:
                    out.append(s)
            if out:
                return out
    return []


def _fmt_bool(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "Yes" if val else "No"
    s = str(val).strip()
    if not s:
        return ""
    if s.lower() in ("true", "false"):
        return "Yes" if s.lower() == "true" else "No"
    return s


def _fmt_confidence(val: Any) -> str:
    try:
        return f"{float(val):.2f}"
    except Exception:
        return _coalesce(val)


def _extract_pkg_name(val: Any) -> str:
    if isinstance(val, dict):
        return _coalesce(val.get("name"), val.get("package"), val.get("title"), val.get("id"))
    return ""


def build_ticket_description(
    request_id: str = "",
    jml_type: str = "",
    payload: Optional[Dict[str, Any]] = None,
    confidence: Optional[float] = None,
    requested_groups: Optional[List[str]] = None,
    risk: Optional[Dict[str, Any]] = None,
) -> str:
    payload = payload if isinstance(payload, dict) else {}
    inp = payload.get("input") if isinstance(payload.get("input"), dict) else {}
    plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}

    risk_obj = {}
    if isinstance(risk, dict):
        risk_obj = risk
    elif isinstance(payload.get("risk"), dict):
        risk_obj = payload.get("risk") or {}
    elif isinstance(plan.get("risk"), dict):
        risk_obj = plan.get("risk") or {}

    req_id = _coalesce(request_id, payload.get("request_id"))
    jml = _coalesce(jml_type, payload.get("jml_type"), payload.get("type"), inp.get("jml_type"))

    employee_name = _coalesce(
        payload.get("employee_display_name"),
        payload.get("employee_name"),
        inp.get("employee_display_name"),
        inp.get("employee_name"),
        inp.get("full_name"),
        inp.get("display_name"),
    )
    employee_upn = _coalesce(payload.get("employee_upn"), inp.get("employee_upn"))
    manager_upn = _coalesce(payload.get("manager_upn"), inp.get("manager_upn"))
    role = _coalesce(payload.get("role"), payload.get("new_role"), inp.get("role"), inp.get("new_role"))
    department = _coalesce(payload.get("department"), inp.get("department"))
    location = _coalesce(payload.get("location"), inp.get("location"))
    start_date = _coalesce(payload.get("start_date"), inp.get("start_date"))
    end_date = _coalesce(payload.get("end_date"), inp.get("end_date"))
    effective_date = _coalesce(payload.get("effective_date"), inp.get("effective_date"))
    employment_type = _coalesce(payload.get("employment_type"), inp.get("employment_type"))

    groups = _list_coalesce(
        requested_groups,
        payload.get("requested_groups"),
        payload.get("recommended_groups"),
        inp.get("requested_groups"),
        plan.get("recommended_groups"),
        risk_obj.get("requested_groups"),
    )
    remove_groups = _list_coalesce(payload.get("remove_groups"), inp.get("remove_groups"))

    rec_pkg = _coalesce(
        _extract_pkg_name(payload.get("recommended_package")),
        _extract_pkg_name(inp.get("recommended_package")),
        _extract_pkg_name(payload.get("access_recommendation")),
        _extract_pkg_name(inp.get("access_recommendation")),
        payload.get("recommended_package_name"),
        inp.get("recommended_package_name"),
    )

    conf_val = confidence
    if conf_val is None:
        conf_val = _coalesce(
            payload.get("confidence"),
            payload.get("recommendation_confidence"),
            inp.get("recommendation_confidence"),
            risk_obj.get("confidence"),
        )

    risk_level = _coalesce(risk_obj.get("risk_level"), payload.get("risk_level"))
    risk_score = _coalesce(risk_obj.get("risk_score"), payload.get("risk_score"))
    approval_required = _fmt_bool(_coalesce(risk_obj.get("approval_required"), payload.get("approval_required")))
    flags = _list_coalesce(risk_obj.get("flags"))
    sod_conflicts = _list_coalesce(risk_obj.get("sod_conflicts"))

    lines = ["JML Request Details"]
    if req_id:
        lines.append(f"Request ID: {req_id}")
    if jml:
        lines.append(f"Type: {jml}")
    if employee_name:
        lines.append(f"Employee Name: {employee_name}")
    if employee_upn:
        lines.append(f"Employee UPN: {employee_upn}")
    if role:
        lines.append(f"Role: {role}")
    if department:
        lines.append(f"Department: {department}")
    if location:
        lines.append(f"Location: {location}")
    if employment_type:
        lines.append(f"Employment Type: {employment_type}")
    if start_date:
        lines.append(f"Start Date: {start_date}")
    if effective_date:
        lines.append(f"Effective Date: {effective_date}")
    if end_date:
        lines.append(f"End Date: {end_date}")
    if manager_upn:
        lines.append(f"Manager UPN: {manager_upn}")
    if rec_pkg:
        lines.append(f"Recommended Access Package: {rec_pkg}")
    if groups:
        lines.append(f"Groups: {', '.join(groups)}")
    if remove_groups:
        lines.append(f"Groups to remove: {', '.join(remove_groups)}")
    if conf_val not in ("", None):
        lines.append(f"Confidence: {_fmt_confidence(conf_val)}")
    if risk_level:
        lines.append(f"Risk Level: {risk_level}")
    if risk_score:
        lines.append(f"Risk Score: {risk_score}")
    if approval_required:
        lines.append(f"Approval Required: {approval_required}")
    if flags:
        lines.append(f"Risk Flags: {', '.join(flags)}")
    if sod_conflicts:
        lines.append(f"SoD Conflicts: {', '.join(sod_conflicts)}")

    return "\n".join(lines).strip()
