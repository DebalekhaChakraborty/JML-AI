from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from google.adk.tools import FunctionTool, ToolContext

from .access_recommender_tool import recommend_access_package
from .azure_graph_tool import (
    aad_find_user_by_display_name,
    aad_find_user_by_display_name_prefix,
    aad_get_manager,
    aad_get_user,
    aad_list_user_groups,
)

USE_AZURE_AD = os.environ.get("USE_AZURE_AD", "false").lower() == "true"


REQUIRED_BY_TYPE = {
    "joiner": ["employee_display_name", "employee_upn", "role", "department", "location", "start_date", "manager_upn"],
    "mover": ["employee_upn", "new_role", "effective_date", "manager_upn"],
    # For leavers, manager is inferred from directory when possible (not required from requester).
    "leaver": ["employee_upn", "end_date", "leaver_reason"],
}


def validate_jml_request(tool_context: ToolContext, jml_type: str, request: Dict[str, Any]) -> Dict[str, Any]:
    """
    Validate a sample JML payload.

    Returns:
      {
        ok: True,
        valid: bool,
        missing_fields: [...],
        questions: [...],
        normalized: {...}
      }
    """
    t = (jml_type or "").strip().lower()
    orig_req = dict(request or {})
    req = dict(request or {})
    required = REQUIRED_BY_TYPE.get(t, [])

    # Normalize a few common fields
    if "employee_upn" in req and isinstance(req["employee_upn"], str):
        req["employee_upn"] = req["employee_upn"].strip()
    if "manager_upn" in req and isinstance(req["manager_upn"], str):
        req["manager_upn"] = req["manager_upn"].strip()

    # If manager_upn looks like a name, treat it as a name hint
    mgr_upn = str(req.get("manager_upn") or "").strip()
    if mgr_upn and "@" not in mgr_upn:
        req["manager_name"] = mgr_upn
        req.pop("manager_upn", None)

    # Heuristic: infer department/location for joiners using access package signals
    if t == "joiner":
        role = str(req.get("role") or "").strip()
        dept = str(req.get("department") or "").strip()
        loc = str(req.get("location") or "").strip()
        if role and (not dept or not loc):
            rec = recommend_access_package(
                tool_context,
                role=role,
                department=dept,
                location=loc,
                employment_type=str(req.get("employment_type") or "fte"),
                top_k=2,
            )
            top = rec.get("top") or {}
            if not dept and top.get("department"):
                req["department"] = top.get("department")
            if not loc and top.get("location"):
                req["location"] = top.get("location")

    # Joiner: replicate another user's profile if requested
    template_resolution_note = None
    if t == "joiner" and USE_AZURE_AD and (
        req.get("replicate_profile") or req.get("template_employee_name") or req.get("template_upn")
    ):
        template_upn = str(req.get("template_upn") or req.get("template_employee_upn") or "").strip()
        template_name = str(req.get("template_employee_name") or req.get("template_name") or "").strip()
        if not template_upn and template_name:
            res = aad_find_user_by_display_name(tool_context, display_name=template_name)
            if res.get("ok"):
                matches = res.get("matches") or []
                if not matches and len(template_name.split()) == 1:
                    res = aad_find_user_by_display_name_prefix(tool_context, prefix=template_name)
                    if res.get("ok"):
                        matches = res.get("matches") or []
                if len(matches) == 1 and matches[0].get("userPrincipalName"):
                    template_upn = matches[0]["userPrincipalName"]
                    req["template_upn"] = template_upn
                    req["template_display_name"] = matches[0].get("displayName") or template_name
                elif len(matches) > 1:
                    req["template_candidates"] = [
                        {"display_name": u.get("displayName"), "upn": u.get("userPrincipalName")}
                        for u in matches
                    ]
                    top = req["template_candidates"][:5]
                    choices = "; ".join(
                        [f"{c.get('display_name') or 'Unknown'} <{c.get('upn') or 'n/a'}>" for c in top]
                    )
                    template_resolution_note = (
                        f"Multiple users found for template '{template_name}'. Please reply with the correct UPN. "
                        f"Candidates: {choices}"
                    )
            else:
                template_resolution_note = "Unable to resolve template user by name; please provide the template user's UPN."

        if template_upn:
            req["replicate_profile"] = True
            req["template_upn"] = template_upn
            # Pull profile fields
            u = aad_get_user(tool_context, upn=template_upn)
            if u.get("ok"):
                user = u.get("user") or {}
                if not str(orig_req.get("role") or "").strip():
                    req["role"] = user.get("jobTitle") or req.get("role") or ""
                if not str(orig_req.get("department") or "").strip():
                    req["department"] = user.get("department") or req.get("department") or ""
                if not str(orig_req.get("location") or "").strip():
                    req["location"] = user.get("officeLocation") or req.get("location") or ""
                req.setdefault("template_display_name", user.get("displayName") or template_name)
            # Pull groups
            g = aad_list_user_groups(tool_context, user_upn=template_upn)
            if g.get("ok"):
                groups = g.get("groups") or []
                if groups:
                    if not orig_req.get("requested_groups"):
                        req["requested_groups"] = groups
                    req["replicated_groups"] = groups
                    req.setdefault("recommendation_confidence", 0.9)

    # Mover: if role provided but new_role missing, map it
    if t == "mover" and not req.get("new_role") and req.get("role"):
        req["new_role"] = req.get("role")

    # Heuristic: infer department/location for movers using new_role if missing
    if t == "mover":
        role = str(req.get("new_role") or "").strip()
        dept = str(req.get("department") or "").strip()
        loc = str(req.get("location") or "").strip()
        if role and (not dept or not loc):
            rec = recommend_access_package(
                tool_context,
                role=role,
                department=dept,
                location=loc,
                employment_type=str(req.get("employment_type") or "fte"),
                top_k=2,
            )
            top = rec.get("top") or {}
            if not dept and top.get("department"):
                req["department"] = top.get("department")
            if not loc and top.get("location"):
                req["location"] = top.get("location")

    # Try resolving employee UPN by display name if provided (Azure AD mode)
    employee_resolution_note = None
    if t != "joiner" and not req.get("employee_upn") and USE_AZURE_AD:
        emp_name = str(req.get("employee_display_name") or "").strip()
        if emp_name:
            res = aad_find_user_by_display_name(tool_context, display_name=emp_name)
            if res.get("ok"):
                matches = res.get("matches") or []
                if not matches and len(emp_name.split()) == 1:
                    res = aad_find_user_by_display_name_prefix(tool_context, prefix=emp_name)
                    if res.get("ok"):
                        matches = res.get("matches") or []
                if len(matches) == 1 and matches[0].get("userPrincipalName"):
                    req["employee_upn"] = matches[0]["userPrincipalName"]
                    req["employee_display_name"] = matches[0].get("displayName") or req.get("employee_display_name")
                elif len(matches) > 1:
                    req["employee_candidates"] = [
                        {"display_name": u.get("displayName"), "upn": u.get("userPrincipalName")}
                        for u in matches
                    ]
                    top = req["employee_candidates"][:5]
                    choices = "; ".join(
                        [f"{c.get('display_name') or 'Unknown'} <{c.get('upn') or 'n/a'}>" for c in top]
                    )
                    employee_resolution_note = (
                        f"Multiple users found for '{emp_name}'. Please reply with the correct UPN. "
                        f"Candidates: {choices}"
                    )
            else:
                employee_resolution_note = "Unable to resolve employee by name; please provide the employee UPN."

    # Try resolving manager UPN by display name if provided (Azure AD mode)
    manager_name = str(req.get("manager_name") or "").strip()
    manager_resolution_note = None
    if not req.get("manager_upn") and manager_name and USE_AZURE_AD:
        res = aad_find_user_by_display_name(tool_context, display_name=manager_name)
        if res.get("ok"):
            matches = res.get("matches") or []
            if len(matches) == 1 and matches[0].get("userPrincipalName"):
                req["manager_upn"] = matches[0]["userPrincipalName"]
                req["manager_display_name"] = matches[0].get("displayName")
            elif len(matches) > 1:
                req["manager_candidates"] = [
                    {"display_name": u.get("displayName"), "upn": u.get("userPrincipalName")}
                    for u in matches
                ]
                top = req["manager_candidates"][:5]
                choices = "; ".join(
                    [f"{c.get('display_name') or 'Unknown'} <{c.get('upn') or 'n/a'}>" for c in top]
                )
                manager_resolution_note = (
                    f"Multiple managers found for '{manager_name}'. Please reply with the correct UPN. "
                    f"Candidates: {choices}"
                )
        else:
            manager_resolution_note = "Unable to resolve manager by name; please provide manager UPN."

    # For leaver: infer manager from directory if missing
    if t == "leaver" and not req.get("manager_upn") and USE_AZURE_AD:
        emp_upn = str(req.get("employee_upn") or "").strip()
        if emp_upn:
            mgr = aad_get_manager(tool_context, upn=emp_upn)
            if mgr.get("ok"):
                m = mgr.get("manager") or {}
                upn = m.get("userPrincipalName")
                if upn:
                    req["manager_upn"] = upn
                    req["manager_display_name"] = m.get("displayName")

    confirmation_questions: List[str] = []
    # Ask for confirmation when dates are inferred from relative phrases
    for field, label in (
        ("start_date", "start date"),
        ("effective_date", "effective date"),
        ("end_date", "end date"),
    ):
        inferred_from = req.get(f"{field}_inferred_from")
        if inferred_from and req.get(field):
            confirmation_questions.append(
                f"I inferred the {label} as {req.get(field)} from \"{inferred_from}\". Please confirm or correct."
            )

    missing: List[str] = []
    for k in required:
        v = req.get(k)
        if v is None or (isinstance(v, str) and not v.strip()):
            missing.append(k)

    if t == "joiner" and req.get("replicate_profile") and not req.get("template_upn"):
        if "template_upn" not in missing:
            missing.append("template_upn")

    preliminary: Dict[str, Any] = {}
    if missing:
        role_hint = str(req.get("new_role") or req.get("role") or "").strip()
        dept_hint = str(req.get("department") or "").strip()
        loc_hint = str(req.get("location") or "").strip()
        if role_hint:
            rec = recommend_access_package(
                tool_context,
                role=role_hint,
                department=dept_hint,
                location=loc_hint,
                employment_type=str(req.get("employment_type") or "fte"),
                top_k=1,
            )
            top = rec.get("top") or {}
            groups = top.get("groups") or []
            preliminary["recommended_package"] = top
            preliminary["recommended_groups"] = groups
            preliminary["recommendation_confidence"] = rec.get("confidence")
            if groups:
                try:
                    from .sod_risk_tool import sod_and_risk_check

                    preliminary["risk"] = sod_and_risk_check(
                        tool_context,
                        requested_groups=groups,
                        employment_type=str(req.get("employment_type") or "fte"),
                    )
                except Exception:
                    pass

    questions = []
    for k in missing:
        if k == "employee_upn":
            if employee_resolution_note:
                questions.append(employee_resolution_note)
            else:
                questions.append("What is the employee UPN/email (e.g., user@example.onmicrosoft.com)?")
        elif k == "template_upn":
            if template_resolution_note:
                questions.append(template_resolution_note)
            else:
                questions.append("Please provide the template user's UPN to replicate their profile.")
        elif k == "manager_upn":
            if manager_resolution_note:
                questions.append(manager_resolution_note)
            else:
                questions.append("What is the manager UPN/email for approval routing?")
        elif k in ("start_date", "effective_date", "end_date"):
            questions.append(
                f"Please provide {k.replace('_', ' ')} (you can say 'today', 'tomorrow', 'next Monday', or a date)."
            )
        elif k == "leaver_reason":
            questions.append("What is the leaver reason (resignation / termination / contract end)?")
        else:
            questions.append(f"Please provide {k.replace('_', ' ')}.")

    return {
        "ok": True,
        "type": t,
        "valid": len(missing) == 0,
        "needs_confirmation": len(confirmation_questions) > 0,
        "missing_fields": missing,
        "questions": questions,
        "confirmation_questions": confirmation_questions,
        "normalized": req,
        "preliminary": preliminary,
    }


validator_tools = [FunctionTool(validate_jml_request)]
