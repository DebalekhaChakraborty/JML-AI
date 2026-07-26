from __future__ import annotations

import os
import requests
import time
from typing import Any, Dict, Optional

from google.adk.tools import FunctionTool, ToolContext

SNOW_INSTANCE_NAME = os.getenv("SNOW_INSTANCE_NAME", "")
SNOW_USER = os.getenv("SNOW_USER", "")
SNOW_PASSWORD = os.getenv("SNOW_PASSWORD", "")

def _configured() -> bool:
    return bool(SNOW_INSTANCE_NAME and SNOW_USER and SNOW_PASSWORD)

def _base() -> str:
    return f"https://{SNOW_INSTANCE_NAME}"

def _auth():
    return (SNOW_USER, SNOW_PASSWORD)

def _lookup_user_sys_id(identifier: str) -> Optional[str]:
    if not identifier:
        return None
    local_part = identifier.split("@", 1)[0].strip() if "@" in identifier else ""
    url = _base() + "/api/now/table/sys_user"
    query = f"email={identifier}^ORuser_name={identifier}"
    if local_part:
        query += f"^ORuser_name={local_part}"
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


def _lookup_group_sys_id(group_name: str) -> Optional[str]:
    if not group_name:
        return None
    url = _base() + "/api/now/table/sys_user_group"
    params = {
        "sysparm_query": f"name={group_name}",
        "sysparm_fields": "sys_id,name",
        "sysparm_limit": "1",
    }
    r = requests.get(url, auth=_auth(), params=params, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code != 200:
        return None
    result = (r.json() or {}).get("result") or []
    if not result:
        return None
    return result[0].get("sys_id")

def _update_incident_description(sys_id: str, description: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "ServiceNow not configured in env."}
    if not sys_id:
        return {"ok": False, "error": "Missing incident sys_id."}
    url = _base() + f"/api/now/table/incident/{sys_id}"
    payload = {"description": description}
    r = requests.patch(url, auth=_auth(), json=payload, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code not in (200, 204):
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") if r.status_code == 200 else None
    return {"ok": True, "result": result}


def snow_create_ticket(
    tool_context: ToolContext,
    short_description: str,
    description: str,
    assigned_to_upn: str = "",
    assignment_group_name: str = "",
) -> Dict[str, Any]:
    """
    Creates a minimal Incident in ServiceNow (thin ITSM usage).
    """
    if not _configured():
        return {"ok": False, "error": "ServiceNow not configured in env (SNOW_INSTANCE_NAME/SNOW_USER/SNOW_PASSWORD)."}
    url = _base() + "/api/now/table/incident"
    payload = {"short_description": short_description, "description": description}
    assign_note = None
    if assigned_to_upn:
        sys_id = _lookup_user_sys_id(assigned_to_upn)
        if sys_id:
            payload["assigned_to"] = sys_id
        else:
            assign_note = f"Unable to resolve assigned_to user by email: {assigned_to_upn}"
    if assignment_group_name:
        group_sys_id = _lookup_group_sys_id(assignment_group_name)
        if group_sys_id:
            payload["assignment_group"] = group_sys_id
        else:
            note = f"Unable to resolve assignment_group by name: {assignment_group_name}"
            assign_note = f"{assign_note}; {note}" if assign_note else note
    r = requests.post(url, auth=_auth(), json=payload, headers={"Accept":"application/json"}, timeout=20)
    if r.status_code not in (200, 201):
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") or {}
    desc_written = bool(str(result.get("description") or "").strip())
    desc_update = None
    if not desc_written and str(description or "").strip():
        desc_update = _update_incident_description(result.get("sys_id"), description)
        if desc_update.get("ok"):
            desc_written = True
    return {
        "ok": True,
        "number": result.get("number"),
        "sys_id": result.get("sys_id"),
        "result": result,
        "ticket_description": description,
        "assigned_to_upn": assigned_to_upn or None,
        "assignment_group_name": assignment_group_name or None,
        "assigned_to_resolved": bool(payload.get("assigned_to")),
        "assigned_to_note": assign_note,
        "description_written": desc_written,
        "description_update": desc_update,
    }

def snow_add_worknote(tool_context: ToolContext, sys_id: str, note: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "ServiceNow not configured in env."}
    url = _base() + f"/api/now/table/incident/{sys_id}"
    payload = {"work_notes": note}
    r = requests.patch(url, auth=_auth(), json=payload, headers={"Accept":"application/json"}, timeout=20)
    if r.status_code not in (200, 204):
        return {"ok": False, "status": r.status_code, "error": r.text}
    return {"ok": True}

def snow_close_ticket(tool_context: ToolContext, sys_id: str, close_notes: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "ServiceNow not configured in env."}
    url = _base() + f"/api/now/table/incident/{sys_id}"
    payload = {"state": "7", "close_code": "Closed/Resolved by Caller", "close_notes": close_notes}
    r = requests.patch(url, auth=_auth(), json=payload, headers={"Accept":"application/json"}, timeout=20)
    if r.status_code not in (200, 204):
        return {"ok": False, "status": r.status_code, "error": r.text}
    return {"ok": True}


def snow_create_approval(
    tool_context: ToolContext,
    incident_sys_id: str,
    approver_upn: str,
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "ServiceNow not configured in env."}
    if not incident_sys_id:
        return {"ok": False, "error": "Missing incident_sys_id"}
    if not approver_upn:
        return {"ok": False, "error": "Missing approver_upn"}
    approver_sys_id = _lookup_user_sys_id(approver_upn)
    if not approver_sys_id:
        return {"ok": False, "error": f"Approver not found in ServiceNow: {approver_upn}"}
    url = _base() + "/api/now/table/sysapproval_approver"
    payload = {
        "sysapproval": incident_sys_id,
        "approver": approver_sys_id,
        "state": "requested",
    }
    r = requests.post(url, auth=_auth(), json=payload, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code not in (200, 201):
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") or {}
    return {"ok": True, "sys_id": result.get("sys_id"), "state": result.get("state"), "result": result}


def snow_get_approval_state(
    tool_context: ToolContext,
    incident_sys_id: str,
    approver_upn: str = "",
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "ServiceNow not configured in env."}
    if not incident_sys_id:
        return {"ok": False, "error": "Missing incident_sys_id"}
    query = f"sysapproval={incident_sys_id}"
    if approver_upn:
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
    # Use the first match
    state = (result[0].get("state") or "").lower()
    return {"ok": True, "state": state, "result": result}


def snow_update_approval_state(
    tool_context: ToolContext,
    approval_sys_id: str,
    state: str,
    comment: str = "",
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "ServiceNow not configured in env."}
    if not approval_sys_id:
        return {"ok": False, "error": "Missing approval_sys_id"}
    state_val = str(state or "").strip().lower()
    if state_val not in ("approved", "rejected", "requested", "cancelled"):
        return {"ok": False, "error": f"Invalid approval state: {state}"}
    url = _base() + f"/api/now/table/sysapproval_approver/{approval_sys_id}"
    payload: Dict[str, Any] = {"state": state_val}
    if comment:
        payload["comments"] = comment
    r = requests.patch(url, auth=_auth(), json=payload, headers={"Accept": "application/json"}, timeout=20)
    if r.status_code not in (200, 204):
        return {"ok": False, "status": r.status_code, "error": r.text}
    result = (r.json() or {}).get("result") if r.status_code == 200 else None
    return {"ok": True, "result": result, "state": state_val}


def snow_update_approval_by_incident(
    tool_context: ToolContext,
    incident_sys_id: str,
    approver_upn: str,
    state: str,
    comment: str = "",
) -> Dict[str, Any]:
    if not incident_sys_id:
        return {"ok": False, "error": "Missing incident_sys_id"}
    res = snow_get_approval_state(
        tool_context,
        incident_sys_id=incident_sys_id,
        approver_upn=approver_upn,
    )
    if not res.get("ok"):
        return res
    result = res.get("result") or []
    approval = result[0] if isinstance(result, list) and result else (result or {})
    sys_id = approval.get("sys_id") if isinstance(approval, dict) else None
    if not sys_id:
        return {"ok": False, "error": "Approval record not found for incident"}
    return snow_update_approval_state(
        tool_context,
        approval_sys_id=str(sys_id),
        state=state,
        comment=comment,
    )


def snow_wait_for_approval(
    tool_context: ToolContext,
    incident_sys_id: str,
    approver_upn: str,
    max_wait_sec: int = 300,
    poll_sec: int = 10,
) -> Dict[str, Any]:
    if max_wait_sec <= 0:
        return {"ok": False, "error": "Invalid max_wait_sec"}
    start = time.time()
    while True:
        res = snow_get_approval_state(tool_context, incident_sys_id=incident_sys_id, approver_upn=approver_upn)
        if res.get("ok"):
            st = (res.get("state") or "").lower()
            if st in ("approved", "rejected"):
                return {"ok": True, "state": st, "approval": res.get("result")}
        if time.time() - start >= max_wait_sec:
            return {"ok": False, "error": "Approval wait timeout", "state": "timeout"}
        time.sleep(poll_sec)

snow_thin_tools = [
    FunctionTool(snow_create_ticket),
    FunctionTool(snow_add_worknote),
    FunctionTool(snow_close_ticket),
    FunctionTool(snow_create_approval),
    FunctionTool(snow_get_approval_state),
    FunctionTool(snow_update_approval_state),
    FunctionTool(snow_update_approval_by_incident),
    FunctionTool(snow_wait_for_approval),
]
