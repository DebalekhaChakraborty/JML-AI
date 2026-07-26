#!/usr/bin/env python3
"""
ServiceNow approval debug script.
Creates an Incident, resolves approver in ServiceNow by UPN, then creates an approval record.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import requests

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    load_dotenv = None

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if load_dotenv:
    load_dotenv(dotenv_path=APP_DIR / ".env")

# Hardcoded defaults (override via env if desired)
SNOW_INSTANCE_NAME = os.getenv("SNOW_INSTANCE_NAME", "devXXXXX.service-now.com")
SNOW_USER = os.getenv("SNOW_USER", "api_user")
SNOW_PASSWORD = os.getenv("SNOW_PASSWORD", "api_password")
APPROVER_UPN = "jml.approver@example.com"
SHORT_DESCRIPTION = os.getenv("SNOW_SHORT_DESC", "JML Approval Debug")
DESCRIPTION = os.getenv(
    "SNOW_DESC",
    "Debug approval creation for JML flow. Created by snow_approval_debug.py",
)


def _base() -> str:
    return f"https://{SNOW_INSTANCE_NAME}"


def _auth():
    return (SNOW_USER, SNOW_PASSWORD)


def _lookup_user_sys_id(identifier: str) -> Optional[str]:
    if not identifier:
        return None
    local_part = identifier.split("@", 1)[0].strip() if "@" in identifier else ""
    query = f"email={identifier}^ORuser_name={identifier}"
    if local_part:
        query += f"^ORuser_name={local_part}"
    url = _base() + "/api/now/table/sys_user"
    params = {
        "sysparm_query": query,
        "sysparm_fields": "sys_id,email,user_name",
        "sysparm_limit": "1",
    }
    r = requests.get(url, auth=_auth(), params=params, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code != 200:
        return None
    result = (r.json() or {}).get("result") or []
    if not result:
        return None
    return result[0].get("sys_id")


def create_incident() -> Dict[str, Any]:
    url = _base() + "/api/now/table/incident"
    payload = {"short_description": SHORT_DESCRIPTION, "description": DESCRIPTION}
    r = requests.post(url, auth=_auth(), json=payload, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code not in (200, 201):
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") or {}
    return {"ok": True, "sys_id": result.get("sys_id"), "number": result.get("number"), "result": result}


def get_api_user_sys_id() -> Dict[str, Any]:
    url = _base() + "/api/now/table/sys_user"
    params = {
        "sysparm_query": f"user_name={SNOW_USER}",
        "sysparm_fields": "sys_id,user_name,email",
        "sysparm_limit": "1",
    }
    r = requests.get(url, auth=_auth(), params=params, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") or []
    if not result:
        return {"ok": False, "error": f"API user not found in ServiceNow: {SNOW_USER}"}
    return {"ok": True, "user": result[0]}


def get_api_user_roles(user_sys_id: str) -> Dict[str, Any]:
    if not user_sys_id:
        return {"ok": False, "error": "Missing user_sys_id"}
    url = _base() + "/api/now/table/sys_user_has_role"
    params = {
        "sysparm_query": f"user={user_sys_id}",
        "sysparm_fields": "role.name,role.sys_id",
        "sysparm_limit": "200",
    }
    r = requests.get(url, auth=_auth(), params=params, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") or []
    roles = []
    for row in result:
        role = row.get("role") or {}
        name = role.get("name")
        if name:
            roles.append(name)
    roles = sorted(set(roles))
    return {"ok": True, "roles": roles, "count": len(roles), "result": result}


def create_approval(incident_sys_id: str, approver_upn: str) -> Dict[str, Any]:
    if not incident_sys_id:
        return {"ok": False, "error": "Missing incident sys_id"}
    approver_sys_id = _lookup_user_sys_id(approver_upn)
    if not approver_sys_id:
        return {"ok": False, "error": f"Approver not found in ServiceNow: {approver_upn}"}
    url = _base() + "/api/now/table/sysapproval_approver"
    payload = {"sysapproval": incident_sys_id, "approver": approver_sys_id, "state": "requested"}
    print("Approval payload:")
    print(json.dumps(payload, indent=2))
    r = requests.post(url, auth=_auth(), json=payload, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code not in (200, 201):
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") or {}
    return {"ok": True, "sys_id": result.get("sys_id"), "state": result.get("state"), "result": result}


def get_approval_state(incident_sys_id: str, approver_upn: str) -> Dict[str, Any]:
    query = f"sysapproval={incident_sys_id}"
    approver_sys_id = _lookup_user_sys_id(approver_upn)
    if approver_sys_id:
        query += f"^approver={approver_sys_id}"
    url = _base() + "/api/now/table/sysapproval_approver"
    params = {
        "sysparm_query": query,
        "sysparm_fields": "sys_id,state,approver,sysapproval",
        "sysparm_limit": "5",
    }
    r = requests.get(url, auth=_auth(), params=params, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") or []
    if not result:
        return {"ok": False, "error": "No approval records found"}
    state = (result[0].get("state") or "").lower()
    return {"ok": True, "state": state, "result": result}


def get_approval_state_no_filter(incident_sys_id: str) -> Dict[str, Any]:
    query = f"sysapproval={incident_sys_id}"
    url = _base() + "/api/now/table/sysapproval_approver"
    params = {
        "sysparm_query": query,
        "sysparm_fields": "sys_id,state,approver,sysapproval",
        "sysparm_limit": "5",
    }
    r = requests.get(url, auth=_auth(), params=params, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") or []
    if not result:
        return {"ok": False, "error": "No approval records found"}
    state = (result[0].get("state") or "").lower()
    return {"ok": True, "state": state, "result": result}


def get_approval_by_sys_id(approval_sys_id: str) -> Dict[str, Any]:
    if not approval_sys_id:
        return {"ok": False, "error": "Missing approval sys_id"}
    url = _base() + f"/api/now/table/sysapproval_approver/{approval_sys_id}"
    r = requests.get(url, auth=_auth(), headers={"Accept": "application/json"}, timeout=20)
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") or {}
    return {"ok": True, "result": result}


def main() -> int:
    missing = [k for k, v in [("SNOW_INSTANCE_NAME", SNOW_INSTANCE_NAME), ("SNOW_USER", SNOW_USER), ("SNOW_PASSWORD", SNOW_PASSWORD)] if not v]
    if missing:
        print(f"Missing ServiceNow config: {', '.join(missing)}")
        return 2

    print("ServiceNow approval debug")
    print(f"- Instance: {SNOW_INSTANCE_NAME}")
    print(f"- Approver UPN: {APPROVER_UPN}")
    print("")

    user_res = get_api_user_sys_id()
    if user_res.get("ok"):
        user = user_res.get("user") or {}
        print(f"API user: {user.get('user_name')} ({user.get('sys_id')})")
        roles_res = get_api_user_roles(str(user.get("sys_id") or ""))
        if roles_res.get("ok"):
            roles = roles_res.get("roles") or []
            print(f"API user roles ({roles_res.get('count')}): {', '.join(roles) if roles else 'none'}")
        else:
            print("Failed to fetch API user roles:")
            print(json.dumps(roles_res, indent=2))
    else:
        print("Failed to resolve API user:")
        print(json.dumps(user_res, indent=2))
    print("")

    incident = create_incident()
    if not incident.get("ok"):
        print("Incident creation failed:")
        print(json.dumps(incident, indent=2))
        return 1
    print(f"Incident created: {incident.get('number')} ({incident.get('sys_id')})")

    approval = create_approval(str(incident.get("sys_id")), APPROVER_UPN)
    if not approval.get("ok"):
        print("Approval creation failed:")
        print(json.dumps(approval, indent=2))
        return 1
    print(f"Approval created: {approval.get('sys_id')} state={approval.get('state')}")

    state = get_approval_state(str(incident.get("sys_id")), APPROVER_UPN)
    print("Approval state lookup:")
    print(json.dumps(state, indent=2))
    print("")
    state_nf = get_approval_state_no_filter(str(incident.get("sys_id")))
    print("Approval state lookup (no approver filter):")
    print(json.dumps(state_nf, indent=2))
    print("")
    direct = get_approval_by_sys_id(str(approval.get("sys_id") or ""))
    print("Approval direct fetch by sys_id:")
    print(json.dumps(direct, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
