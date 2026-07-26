from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List

from google.adk.tools import FunctionTool, ToolContext

from .file_store import new_request_id, save_request
from .azure_graph_tool import (
    aad_list_users_by_filter,
    aad_list_user_groups,
    aad_find_group,
    aad_add_user_to_group,
    aad_remove_user_from_group,
    aad_list_disabled_users,
    aad_delete_user,
)
from ..config import get_leaver_end_date_extension_key, use_leaver_anomaly_utc

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.abspath(os.path.join(HERE, ".."))
KNOW_DIR = os.path.join(APP_DIR, "data", "knowledge")

ACCESS_PACKAGES_PATH = os.path.join(KNOW_DIR, "access_packages.json")
SOD_RULES_PATH = os.path.join(KNOW_DIR, "sod_rules.json")


def _load_access_packages() -> Dict[str, Any]:
    if not os.path.isfile(ACCESS_PACKAGES_PATH):
        return {"packages": []}
    with open(ACCESS_PACKAGES_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _load_sod_rules() -> Dict[str, Any]:
    if not os.path.isfile(SOD_RULES_PATH):
        return {}
    with open(SOD_RULES_PATH, "r", encoding="utf-8") as f:
        import json

        return json.load(f)


def _match_package(
    packages: List[Dict[str, Any]],
    role: str,
    department: str,
    location: str,
) -> Dict[str, Any] | None:
    role_l = role.strip().lower()
    dept_l = department.strip().lower()
    loc_l = location.strip().lower()
    for pkg in packages:
        pkg_role = str(pkg.get("role") or "").strip().lower()
        pkg_dept = str(pkg.get("department") or "").strip().lower()
        pkg_loc = str(pkg.get("location") or "").strip().lower()
        if not pkg_role or not pkg_dept:
            continue
        if pkg_role != role_l or pkg_dept != dept_l:
            continue
        if pkg_loc and pkg_loc != loc_l:
            continue
        return pkg
    return None


def _match_package_for_user(
    packages: List[Dict[str, Any]],
    role: str,
    department: str,
    location: str,
) -> Dict[str, Any] | None:
    role_l = role.strip().lower()
    dept_l = department.strip().lower()
    loc_l = location.strip().lower()
    candidates = []
    for pkg in packages:
        pkg_role = str(pkg.get("role") or "").strip().lower()
        pkg_dept = str(pkg.get("department") or "").strip().lower()
        if pkg_role == role_l and pkg_dept == dept_l:
            candidates.append(pkg)
    if not candidates:
        return None
    if loc_l:
        exact = [p for p in candidates if str(p.get("location") or "").strip().lower() == loc_l]
        if exact:
            return exact[0]
        wildcard = [p for p in candidates if not str(p.get("location") or "").strip()]
        if wildcard:
            return wildcard[0]
        if len(candidates) == 1:
            return candidates[0]
        return None
    # No user location: if only one candidate, use it; else prefer a wildcard package
    if len(candidates) == 1:
        return candidates[0]
    wildcard = [p for p in candidates if not str(p.get("location") or "").strip()]
    if len(wildcard) == 1:
        return wildcard[0]
    return None


def mover_anomaly_detection(tool_context: ToolContext) -> Dict[str, Any]:
    """
    Anomaly detection for Movers (Azure AD):
    - Flags users with privileged groups OR group_count beyond threshold.
    - Creates a review request artifact in repo storage.
    """
    if os.getenv("USE_AZURE_AD", "false").lower() != "true":
        return {"ok": False, "error": "Azure AD integration disabled; enable USE_AZURE_AD to run this check."}
    rules = _load_sod_rules()
    privileged = {g.lower() for g in (rules.get("privileged_groups") or []) if isinstance(g, str)}
    threshold = int(os.getenv("ANOMALY_GROUP_COUNT_THRESHOLD", "8"))
    packages = (_load_access_packages().get("packages") or [])
    findings = []
    errors = []
    seen: Dict[str, Dict[str, Any]] = {}
    role_dept_keys = set()
    for pkg in packages:
        role = str(pkg.get("role") or "").strip()
        department = str(pkg.get("department") or "").strip()
        if role and department:
            role_dept_keys.add((role, department))
    for role, department in role_dept_keys:
        res = aad_list_users_by_filter(
            tool_context,
            department=department,
            job_title=role,
            office_location="",
            limit=200,
        )
        if not res.get("ok"):
            errors.append({
                "role": role,
                "department": department,
                "location": "",
                "error": res.get("error") or res.get("status"),
            })
            continue
        for u in res.get("users") or []:
            upn = str(u.get("userPrincipalName") or "").strip().lower()
            if not upn or upn in seen:
                continue
            user_loc = str(u.get("officeLocation") or "").strip()
            pkg = _match_package_for_user(packages, role, department, user_loc)
            expected = [g for g in (pkg.get("groups") or []) if isinstance(g, str)] if pkg else []
            seen[upn] = {"user": u, "expected_groups": expected, "package": pkg}
    for upn, item in seen.items():
        u = item.get("user") or {}
        expected = [g for g in (item.get("expected_groups") or []) if isinstance(g, str)]
        expected_l = {g.lower() for g in expected}
        gr = aad_list_user_groups(tool_context, user_upn=upn)
        if not gr.get("ok"):
            errors.append({"employee_upn": upn, "error": gr.get("error") or gr.get("status")})
            continue
        groups = [g for g in (gr.get("groups") or []) if isinstance(g, str)]
        extras = sorted([g for g in groups if g.lower() not in expected_l]) if expected else []
        missing = sorted([g for g in expected if g.lower() not in {x.lower() for x in groups}]) if expected else []
        priv_hit = sorted([g for g in groups if g.lower() in privileged])
        if priv_hit or len(groups) >= threshold or extras or missing:
            findings.append({
                "employee_upn": upn,
                "display_name": u.get("displayName"),
                "group_count": len(groups),
                "expected_groups": expected,
                "extra_groups": extras,
                "missing_groups": missing,
                "privileged_groups": priv_hit,
                "recommendation": "Review access; align groups to the role package and remove non-essential privileged/outlier groups.",
            })

    rid = new_request_id(tool_context)["request_id"]
    offer = None
    if any((f.get("extra_groups") or f.get("missing_groups")) for f in findings):
        offer = "I can fix the access drift now. Do you want me to apply the changes?"
    payload = {
        "type": "governance_mover_anomaly",
        "created_at": int(time.time()),
        "findings": findings,
        "summary": f"{len(findings)} users flagged for access anomaly",
        "errors": errors,
        "resolution_offer": offer,
    }
    save_request(tool_context, request_id=rid, payload=payload)
    return {
        "ok": True,
        "request_id": rid,
        "summary": payload["summary"],
        "findings": findings,
        "errors": errors,
        "resolution_offer": offer,
    }


def role_access_drift_detection(tool_context: ToolContext) -> Dict[str, Any]:
    """
    Detect users with extra groups compared to their role package.
    Uses access_packages.json as the source of truth.
    """
    packages = (_load_access_packages().get("packages") or [])
    use_ad = os.getenv("USE_AZURE_AD", "false").lower() == "true"

    findings = []
    errors = []
    if use_ad:
        seen = {}
        role_dept_keys = set()
        for pkg in packages:
            role = str(pkg.get("role") or "").strip()
            department = str(pkg.get("department") or "").strip()
            if role and department:
                role_dept_keys.add((role, department))
        for role, department in role_dept_keys:
            res = aad_list_users_by_filter(
                tool_context,
                department=department,
                job_title=role,
                office_location="",
                limit=200,
            )
            if not res.get("ok"):
                errors.append({
                    "role": role,
                    "department": department,
                    "location": "",
                    "error": res.get("error") or res.get("status"),
                })
                continue
            for u in res.get("users") or []:
                upn = str(u.get("userPrincipalName") or "").strip().lower()
                if not upn or upn in seen:
                    continue
                user_loc = str(u.get("officeLocation") or "").strip()
                pkg = _match_package_for_user(packages, role, department, user_loc)
                expected = [g for g in (pkg.get("groups") or []) if isinstance(g, str)] if pkg else []
                seen[upn] = {"user": u, "expected_groups": expected, "package": pkg}
        for upn, item in seen.items():
            u = item["user"]
            expected = [g for g in (item.get("expected_groups") or []) if isinstance(g, str)]
            expected_l = {g.lower() for g in expected}
            gr = aad_list_user_groups(tool_context, user_upn=upn)
            if not gr.get("ok"):
                errors.append({"employee_upn": upn, "error": gr.get("error") or gr.get("status")})
                continue
            groups = [g for g in (gr.get("groups") or []) if isinstance(g, str)]
            extras = sorted([g for g in groups if g.lower() not in expected_l])
            missing = sorted([g for g in expected if g.lower() not in {x.lower() for x in groups}])
            if extras or missing:
                findings.append({
                    "employee_upn": upn,
                    "display_name": u.get("displayName"),
                    "role": u.get("jobTitle"),
                    "department": u.get("department"),
                    "location": u.get("officeLocation") or "",
                    "expected_groups": expected,
                    "extra_groups": extras,
                    "missing_groups": missing,
                    "recommendation": "Remove extra groups and add any missing role groups.",
                })
    else:
        return {"ok": False, "error": "Azure AD integration disabled; enable USE_AZURE_AD to run this check."}

    rid = new_request_id(tool_context)["request_id"]
    payload = {
        "type": "governance_role_drift",
        "created_at": int(time.time()),
        "findings": findings,
        "summary": f"{len(findings)} users with extra groups vs role package",
        "resolution_offer": "I can fix the access drift now. Do you want me to apply the changes?",
        "errors": errors,
    }
    save_request(tool_context, request_id=rid, payload=payload)
    return {
        "ok": True,
        "request_id": rid,
        "summary": payload["summary"],
        "findings": findings,
        "resolution_offer": payload["resolution_offer"],
        "errors": errors,
    }


def resolve_role_drift(tool_context: ToolContext, request_id: str, dry_run: bool = False) -> Dict[str, Any]:
    """
    Remove extra groups listed in a governance_role_drift request.
    """
    from .file_store import load_request

    req = load_request(tool_context, request_id=request_id).get("request") or {}
    if not isinstance(req, dict) or req.get("type") not in ("governance_role_drift", "governance_mover_anomaly"):
        return {"ok": False, "error": "Request not found or not a role drift artifact."}
    findings = req.get("findings") or []
    if not isinstance(findings, list) or not findings:
        return {"ok": False, "error": "No findings to remediate."}

    use_ad = os.getenv("USE_AZURE_AD", "false").lower() == "true"
    removed = {}
    added = {}
    changes = {}
    errors = {}
    if use_ad:
        for f in findings:
            upn = str((f or {}).get("employee_upn") or "").strip()
            extras = [g for g in (f.get("extra_groups") or []) if isinstance(g, str)]
            missing = [g for g in (f.get("missing_groups") or []) if isinstance(g, str)]
            if not upn:
                continue
            if not extras and not missing:
                continue
            removed[upn] = []
            added[upn] = []
            for g in extras:
                if dry_run:
                    removed[upn].append(g)
                    continue
                gm = aad_find_group(tool_context, display_name=g)
                matches = gm.get("matches") if gm.get("ok") else []
                gid = matches[0].get("id") if matches else None
                if not gid:
                    errors.setdefault(upn, []).append(f"Group not found: {g}")
                    continue
                res = aad_remove_user_from_group(tool_context, user_id_or_upn=upn, group_id=gid)
                if res.get("ok"):
                    removed[upn].append(g)
                else:
                    errors.setdefault(upn, []).append(res.get("error") or res.get("status"))
            for g in missing:
                if dry_run:
                    added[upn].append(g)
                    continue
                gm = aad_find_group(tool_context, display_name=g)
                matches = gm.get("matches") if gm.get("ok") else []
                gid = matches[0].get("id") if matches else None
                if not gid:
                    errors.setdefault(upn, []).append(f"Group not found: {g}")
                    continue
                res = aad_add_user_to_group(tool_context, user_id_or_upn=upn, group_id=gid)
                if res.get("ok"):
                    added[upn].append(g)
                else:
                    errors.setdefault(upn, []).append(res.get("error") or res.get("status"))
    else:
        return {"ok": False, "error": "Azure AD integration disabled; enable USE_AZURE_AD to remediate."}

    for upn in set(list(removed.keys()) + list(added.keys())):
        changes[upn] = {
            "removed": removed.get(upn, []),
            "added": added.get(upn, []),
        }
    return {
        "ok": True,
        "dry_run": dry_run,
        "changes": changes,
        "removed": removed,
        "added": added,
        "errors": errors,
    }


def leaver_compliance_monitor(tool_context: ToolContext) -> Dict[str, Any]:
    """
    Compliance monitor for Leavers:
    - Flags disabled users where Employment_End_Date is in the past.
    - Reads Employment_End_Date from configured Graph extension field.
    """
    if os.getenv("USE_AZURE_AD", "false").lower() != "true":
        return {"ok": False, "error": "Azure AD integration disabled; enable USE_AZURE_AD to run this check."}

    extension_key = get_leaver_end_date_extension_key()
    if not extension_key:
        return {
            "ok": False,
            "error": "LEAVER_END_DATE_EXTENSION_KEY is not configured.",
        }

    limit = int(os.getenv("LEAVER_ANOMALY_SCAN_LIMIT", "1000"))
    res = aad_list_disabled_users(tool_context, extension_key=extension_key, limit=limit)
    if not res.get("ok"):
        return {
            "ok": False,
            "error": res.get("error") or "Unable to list disabled users.",
            "status": res.get("status"),
        }

    users = [u for u in (res.get("users") or []) if isinstance(u, dict)]
    now_dt = datetime.now(timezone.utc) if use_leaver_anomaly_utc() else datetime.now()
    today = now_dt.date()

    findings = []
    missing_end_date = []
    parse_errors = []
    group_lookup_errors = []
    past_end_cleanup_candidates = 0
    early_disabled_with_access = 0

    for u in users:
        upn = str(u.get("userPrincipalName") or "").strip().lower()
        if not upn:
            continue
        raw_end = str(u.get(extension_key) or "").strip()
        if not raw_end:
            missing_end_date.append(upn)
            continue
        end_text = raw_end.replace("Z", "+00:00")
        end_date = None
        try:
            # Accept YYYY-MM-DD and full ISO timestamps.
            if "T" in end_text:
                end_date = datetime.fromisoformat(end_text).date()
            else:
                end_date = datetime.fromisoformat(f"{end_text}T00:00:00").date()
        except Exception:
            parse_errors.append({"employee_upn": upn, "raw_end_date": raw_end})
            continue
        group_check = aad_list_user_groups(tool_context, user_upn=upn)
        if not group_check.get("ok"):
            group_lookup_errors.append(
                {
                    "employee_upn": upn,
                    "error": group_check.get("error") or group_check.get("status"),
                }
            )
            continue
        groups = [g for g in (group_check.get("groups") or []) if isinstance(g, str)]

        if end_date < today:
            # Candidate is past end date: eligible for full account deletion during remediation.
            delta_days = (today - end_date).days
            findings.append(
                {
                    "employee_upn": upn,
                    "display_name": u.get("displayName"),
                    "employment_end_date": end_date.isoformat(),
                    "days_since_end_date": delta_days,
                    "account_enabled": bool(u.get("accountEnabled")),
                    "current_groups": groups,
                    "finding_type": "past_end_date",
                    "eligible_for_group_cleanup": True,
                    "recommendation": "User is past end date. Delete user account from Entra ID.",
                }
            )
            past_end_cleanup_candidates += 1
        elif groups:
            # Disabled before end date: flag if access still exists, but do not treat as cleanup candidate.
            days_to_end = (end_date - today).days
            findings.append(
                {
                    "employee_upn": upn,
                    "display_name": u.get("displayName"),
                    "employment_end_date": end_date.isoformat(),
                    "days_to_end_date": days_to_end,
                    "account_enabled": bool(u.get("accountEnabled")),
                    "current_groups": groups,
                    "finding_type": "disabled_before_end_date_with_access",
                    "eligible_for_group_cleanup": False,
                    "recommendation": "User is disabled before end date and still has access. Review only; do not remove profile.",
                }
            )
            early_disabled_with_access += 1

    rid = new_request_id(tool_context)["request_id"]
    offer = None
    if past_end_cleanup_candidates:
        offer = "I can delete users who are past end date. Do you want me to apply it?"
    payload = {
        "type": "governance_leaver_compliance",
        "created_at": int(time.time()),
        "extension_key": extension_key,
        "today": today.isoformat(),
        "scanned_disabled_users": len(users),
        "findings": findings,
        "missing_end_date": missing_end_date,
        "parse_errors": parse_errors,
        "group_lookup_errors": group_lookup_errors,
        "past_end_cleanup_candidates": past_end_cleanup_candidates,
        "early_disabled_with_access": early_disabled_with_access,
        "summary": (
            f"{len(findings)} users flagged "
            f"({past_end_cleanup_candidates} past end date cleanup candidates, "
            f"{early_disabled_with_access} disabled-before-end-date with access)"
        ),
        "resolution_offer": offer,
    }
    save_request(tool_context, request_id=rid, payload=payload)
    return {
        "ok": True,
        "request_id": rid,
        "summary": payload["summary"],
        "extension_key": extension_key,
        "scanned_disabled_users": len(users),
        "findings": findings,
        "missing_end_date_count": len(missing_end_date),
        "parse_error_count": len(parse_errors),
        "group_lookup_error_count": len(group_lookup_errors),
        "past_end_cleanup_candidates": past_end_cleanup_candidates,
        "early_disabled_with_access": early_disabled_with_access,
        "resolution_offer": offer,
    }


def resolve_leaver_compliance(tool_context: ToolContext, request_id: str, dry_run: bool = False) -> Dict[str, Any]:
    """
    Resolve leaver compliance findings.
    - past_end_date: delete user account from Entra ID
    - disabled_before_end_date_with_access: review only (skipped)
    """
    from .file_store import load_request

    if os.getenv("USE_AZURE_AD", "false").lower() != "true":
        return {"ok": False, "error": "Azure AD integration disabled; enable USE_AZURE_AD to remediate."}

    req = load_request(tool_context, request_id=request_id).get("request") or {}
    if not isinstance(req, dict) or req.get("type") != "governance_leaver_compliance":
        return {"ok": False, "error": "Request not found or not a leaver compliance artifact."}

    findings = req.get("findings") or []
    if not isinstance(findings, list) or not findings:
        return {"ok": False, "error": "No findings to remediate."}

    changes = {}
    errors = {}
    skipped = {}
    for f in findings:
        upn = str((f or {}).get("employee_upn") or "").strip()
        ftype = str((f or {}).get("finding_type") or "").strip().lower()
        if not upn:
            continue
        if ftype != "past_end_date":
            skipped[upn] = "Not a past-end-date cleanup candidate."
            continue
        if dry_run:
            changes[upn] = {"action": "delete_user", "deleted": False}
            continue
        r = aad_delete_user(tool_context, upn=upn)
        if r.get("ok"):
            changes[upn] = {"action": "delete_user", "deleted": True}
        else:
            errors.setdefault(upn, []).append(r.get("error") or r.get("status"))

    return {
        "ok": True,
        "dry_run": dry_run,
        "request_id": request_id,
        "changes": changes,
        "skipped": skipped,
        "errors": errors,
    }


def sop_generator(tool_context: ToolContext, request_id: str) -> Dict[str, Any]:
    """
    Generate a sample SOP markdown from a request artifact.
    Writes to data/knowledge/kb/generated_<request_id>.md
    """
    from .file_store import load_request
    req = load_request(tool_context, request_id=request_id).get("request") or {}
    t = req.get("type") or "jml"
    kb_dir = os.path.join(APP_DIR, "data", "knowledge", "kb")
    os.makedirs(kb_dir, exist_ok=True)
    out_path = os.path.join(kb_dir, f"generated_{request_id}.md")

    lines = []
    lines.append(f"# SOP: Auto-generated from {t} request {request_id}")
    lines.append("")
    lines.append("## Overview")
    lines.append(f"This SOP was auto-generated from an execution/request artifact.")
    lines.append("")
    lines.append("## Steps")
    plan = req.get("plan") or {}
    steps = plan.get("steps") or []
    if isinstance(steps, list) and steps:
        for i, s in enumerate(steps, start=1):
            lines.append(f"{i}. {s}")
    else:
        lines.append("1. Validate input fields.")
        lines.append("2. Recommend access package.")
        lines.append("3. Run SoD/risk check.")
        lines.append("4. Obtain approval (if required).")
        lines.append("5. Execute provisioning actions and capture audit logs.")
    lines.append("")
    lines.append("## Notes")
    lines.append("- Ensure Microsoft Graph permissions are granted for execution mode.")
    lines.append("- For demo mode, run with USE_AZURE_AD=false.")

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\\n".join(lines) + "\\n")

    return {"ok": True, "generated_path": out_path, "request_id": request_id}


governance_tools = [
    FunctionTool(mover_anomaly_detection),
    FunctionTool(role_access_drift_detection),
    FunctionTool(resolve_role_drift),
    FunctionTool(leaver_compliance_monitor),
    FunctionTool(resolve_leaver_compliance),
    FunctionTool(sop_generator),
]
