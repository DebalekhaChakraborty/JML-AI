from __future__ import annotations

import os
import requests
import msal  # type: ignore
from typing import Any, Dict, List, Optional
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from google.adk.tools import FunctionTool, ToolContext

AAD_TENANT_ID = os.getenv("AAD_TENANT_ID", "")
AAD_CLIENT_ID = os.getenv("AAD_CLIENT_ID", "")
AAD_CLIENT_SECRET = os.getenv("AAD_CLIENT_SECRET", "")
GRAPH_BASE_URL = os.getenv("GRAPH_BASE_URL", "https://graph.microsoft.com/v1.0")
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
GRAPH_TIMEOUT_SEC = float(os.getenv("GRAPH_TIMEOUT_SEC", "30"))
GRAPH_RETRIES = int(os.getenv("GRAPH_RETRIES", "3"))
GRAPH_BACKOFF_SEC = float(os.getenv("GRAPH_BACKOFF_SEC", "0.5"))

_SESSION: Optional[requests.Session] = None


def _session() -> requests.Session:
    global _SESSION
    if _SESSION is not None:
        return _SESSION

    retry = Retry(
        total=GRAPH_RETRIES,
        connect=GRAPH_RETRIES,
        read=GRAPH_RETRIES,
        status=GRAPH_RETRIES,
        backoff_factor=GRAPH_BACKOFF_SEC,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST", "PATCH", "DELETE", "PUT"),
        raise_on_status=False,
    )
    sess = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    _SESSION = sess
    return sess

def _escape_odata(value: str) -> str:
    # Basic escaping for OData single quotes
    return value.replace("'", "''")


def _configured() -> bool:
    return bool(AAD_TENANT_ID and AAD_CLIENT_ID and AAD_CLIENT_SECRET)


def _token() -> str:
    if not _configured():
        raise RuntimeError("CONFIG_MISSING: Set AAD_TENANT_ID, AAD_CLIENT_ID, AAD_CLIENT_SECRET in .env")
    authority = f"https://login.microsoftonline.com/{AAD_TENANT_ID}"
    app = msal.ConfidentialClientApplication(
        client_id=AAD_CLIENT_ID,
        client_credential=AAD_CLIENT_SECRET,
        authority=authority,
    )
    result = app.acquire_token_silent(scopes=[GRAPH_SCOPE], account=None)
    if not result:
        result = app.acquire_token_for_client(scopes=[GRAPH_SCOPE])
    if not result or "access_token" not in result:
        raise RuntimeError(f"MSAL_ERROR: {result.get('error')} - {result.get('error_description')}")
    return str(result["access_token"])


def _headers() -> Dict[str, str]:
    return {"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"}


def graph_get(path: str, params: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None) -> requests.Response:
    url = f"{GRAPH_BASE_URL.rstrip('/')}/{path.lstrip('/')}"
    merged_headers = _headers()
    if headers:
        merged_headers.update(headers)
    return _session().get(url, headers=merged_headers, params=params, timeout=GRAPH_TIMEOUT_SEC)


def graph_post(path: str, body: Dict[str, Any]) -> requests.Response:
    url = f"{GRAPH_BASE_URL.rstrip('/')}/{path.lstrip('/')}"
    return _session().post(url, headers=_headers(), json=body, timeout=GRAPH_TIMEOUT_SEC)


def graph_delete(path: str) -> requests.Response:
    url = f"{GRAPH_BASE_URL.rstrip('/')}/{path.lstrip('/')}"
    return _session().delete(url, headers=_headers(), timeout=GRAPH_TIMEOUT_SEC)


def graph_patch(path: str, body: Dict[str, Any]) -> requests.Response:
    url = f"{GRAPH_BASE_URL.rstrip('/')}/{path.lstrip('/')}"
    return _session().patch(url, headers=_headers(), json=body, timeout=GRAPH_TIMEOUT_SEC)


def aad_get_user(tool_context: ToolContext, upn: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    try:
        resp = graph_get(
            f"users/{upn}",
            params={
                "$select": "id,displayName,userPrincipalName,accountEnabled,department,jobTitle,mail,otherMails,officeLocation",
            },
        )
        if resp.status_code != 200:
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        u = resp.json()
        return {"ok": True, "user": u}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_find_group(tool_context: ToolContext, display_name: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    # Basic eq search by displayName (demo-friendly). For production, improve escaping.
    try:
        filt = f"displayName eq '{_escape_odata(display_name)}'"
        resp = graph_get("groups", params={"$filter": filt, "$select": "id,displayName"})
        if resp.status_code != 200:
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        vals = (resp.json() or {}).get("value") or []
        return {"ok": True, "matches": vals}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}

def aad_find_user_by_display_name(tool_context: ToolContext, display_name: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    try:
        filt = f"displayName eq '{_escape_odata(display_name)}'"
        resp = graph_get(
            "users",
            params={
                "$filter": filt,
                "$select": "id,displayName,userPrincipalName,accountEnabled,department,jobTitle",
            },
        )
        if resp.status_code != 200:
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        vals = (resp.json() or {}).get("value") or []
        return {"ok": True, "matches": vals}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_find_user_by_display_name_prefix(tool_context: ToolContext, prefix: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    try:
        filt = f"startswith(displayName,'{_escape_odata(prefix)}')"
        resp = graph_get(
            "users",
            params={
                "$filter": filt,
                "$select": "id,displayName,userPrincipalName,accountEnabled,department,jobTitle",
            },
        )
        if resp.status_code != 200:
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        vals = (resp.json() or {}).get("value") or []
        return {"ok": True, "matches": vals}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_list_user_groups(tool_context: ToolContext, user_upn: str, limit: int = 200) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    if not user_upn:
        return {"ok": False, "error": "Missing user_upn"}
    try:
        url = f"{GRAPH_BASE_URL.rstrip('/')}/users/{user_upn}/memberOf"
        params = {"$select": "id,displayName", "$top": str(limit)}
        groups: List[Dict[str, Any]] = []
        next_url: Optional[str] = None
        while True:
            if next_url:
                resp = _session().get(next_url, headers=_headers(), timeout=GRAPH_TIMEOUT_SEC)
            else:
                resp = _session().get(url, headers=_headers(), params=params, timeout=GRAPH_TIMEOUT_SEC)
            if resp.status_code != 200:
                return {"ok": False, "status": resp.status_code, "error": resp.text}
            data = resp.json() or {}
            vals = data.get("value") or []
            for v in vals:
                otype = str(v.get("@odata.type") or "")
                if "group" in otype.lower():
                    groups.append({"id": v.get("id"), "displayName": v.get("displayName")})
            next_url = data.get("@odata.nextLink")
            if not next_url:
                break
            # safety cap
            if len(groups) >= limit:
                break
        names = [g.get("displayName") for g in groups if g.get("displayName")]
        ids = [g.get("id") for g in groups if g.get("id")]
        return {"ok": True, "groups": names, "group_ids": ids, "count": len(names)}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_list_users_by_filter(
    tool_context: ToolContext,
    department: str = "",
    job_title: str = "",
    office_location: str = "",
    limit: int = 200,
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    try:
        filters: List[str] = []
        if department:
            filters.append(f"tolower(department) eq '{_escape_odata(department.lower())}'")
        if job_title:
            filters.append(f"tolower(jobTitle) eq '{_escape_odata(job_title.lower())}'")
        if office_location:
            filters.append(f"tolower(officeLocation) eq '{_escape_odata(office_location.lower())}'")
        filt = " and ".join(filters) if filters else None
        url_path = "users"
        params: Dict[str, Any] = {
            "$select": "id,displayName,userPrincipalName,accountEnabled,department,jobTitle,officeLocation,mail",
            "$top": str(min(limit, 999)),
        }
        if filt:
            params["$filter"] = filt
            params["$count"] = "true"
        headers = {"ConsistencyLevel": "eventual"} if filt else None
        users: List[Dict[str, Any]] = []
        next_url: Optional[str] = None
        while True:
            if next_url:
                resp = _session().get(next_url, headers=_headers(), timeout=GRAPH_TIMEOUT_SEC)
            else:
                resp = graph_get(url_path, params=params, headers=headers)
            if resp.status_code != 200:
                # Fallback to case-sensitive filter if tolower isn't supported
                if filt and resp.status_code in (400, 403):
                    fallback_filters: List[str] = []
                    if department:
                        fallback_filters.append(f"department eq '{_escape_odata(department)}'")
                    if job_title:
                        fallback_filters.append(f"jobTitle eq '{_escape_odata(job_title)}'")
                    if office_location:
                        fallback_filters.append(f"officeLocation eq '{_escape_odata(office_location)}'")
                    fallback = " and ".join(fallback_filters) if fallback_filters else None
                    params.pop("$count", None)
                    if fallback:
                        params["$filter"] = fallback
                    else:
                        params.pop("$filter", None)
                    resp = graph_get(url_path, params=params, headers=None)
                    if resp.status_code != 200:
                        return {"ok": False, "status": resp.status_code, "error": resp.text}
                else:
                    return {"ok": False, "status": resp.status_code, "error": resp.text}
            data = resp.json() or {}
            vals = data.get("value") or []
            for v in vals:
                if not isinstance(v, dict):
                    continue
                users.append(v)
            next_url = data.get("@odata.nextLink")
            if not next_url:
                break
            if len(users) >= limit:
                break
        # If filter was too strict, fallback to client-side matching
        if filt and len(users) == 0 and (department or job_title):
            loose_filters: List[str] = []
            if department:
                loose_filters.append(f"tolower(department) eq '{_escape_odata(department.lower())}'")
            elif job_title:
                loose_filters.append(f"tolower(jobTitle) eq '{_escape_odata(job_title.lower())}'")
            params.pop("$filter", None)
            params.pop("$count", None)
            if loose_filters:
                params["$filter"] = " and ".join(loose_filters)
                params["$count"] = "true"
                resp = graph_get(url_path, params=params, headers={"ConsistencyLevel": "eventual"})
            else:
                resp = graph_get(url_path, params=params, headers=None)
            if resp.status_code != 200:
                return {"ok": True, "users": users[:limit], "count": len(users[:limit])}
            data = resp.json() or {}
            vals = data.get("value") or []
            matched: List[Dict[str, Any]] = []
            for v in vals:
                if not isinstance(v, dict):
                    continue
                if department and str(v.get("department") or "").strip().lower() != department.strip().lower():
                    continue
                if job_title and str(v.get("jobTitle") or "").strip().lower() != job_title.strip().lower():
                    continue
                if office_location and str(v.get("officeLocation") or "").strip().lower() != office_location.strip().lower():
                    continue
                matched.append(v)
                if len(matched) >= limit:
                    break
            users = matched
        return {"ok": True, "users": users[:limit], "count": len(users[:limit])}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_create_user(
    tool_context: ToolContext,
    user_principal_name: str,
    display_name: str,
    password: str,
    given_name: Optional[str] = None,
    surname: Optional[str] = None,
    job_title: str = "",
    department: str = "",
    force_change_password: bool = True,
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    if not user_principal_name or not display_name or not password:
        return {"ok": False, "error": "Missing required fields for user creation"}

    payload: Dict[str, Any] = {
        "accountEnabled": True,
        "displayName": display_name,
        "mailNickname": user_principal_name.split("@")[0],
        "userPrincipalName": user_principal_name,
        "passwordProfile": {
            "forceChangePasswordNextSignIn": bool(force_change_password),
            "password": password,
        },
    }
    if given_name:
        payload["givenName"] = given_name
    if surname:
        payload["surname"] = surname
    if job_title:
        payload["jobTitle"] = job_title
    if department:
        payload["department"] = department

    try:
        resp = graph_post("users", payload)
        if resp.status_code not in (200, 201):
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        return {"ok": True, "user": resp.json()}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_add_user_to_group(tool_context: ToolContext, user_id_or_upn: str, group_id: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    # Resolve user id if UPN passed
    uid = user_id_or_upn
    if "@" in user_id_or_upn:
        u = aad_get_user(tool_context, user_id_or_upn)
        if not u.get("ok"):
            return u
        uid = u["user"]["id"]
    body = {"@odata.id": f"{GRAPH_BASE_URL.rstrip('/')}/directoryObjects/{uid}"}
    try:
        resp = graph_post(f"groups/{group_id}/members/$ref", body)
        if resp.status_code in (204, 200):
            return {"ok": True, "user": uid, "group_id": group_id}
        if resp.status_code == 400 and "added object references already exist" in resp.text.lower():
            return {"ok": True, "user": uid, "group_id": group_id, "note": "User already in group"}
        return {"ok": False, "status": resp.status_code, "error": resp.text}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_is_user_in_group(tool_context: ToolContext, user_id_or_upn: str, group_id: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    uid = user_id_or_upn
    if "@" in user_id_or_upn:
        u = aad_get_user(tool_context, user_id_or_upn)
        if not u.get("ok"):
            return u
        uid = u["user"]["id"]
    url = f"{GRAPH_BASE_URL.rstrip('/')}/users/{uid}/memberOf/$ref"
    try:
        resp = _session().get(url, headers=_headers(), timeout=GRAPH_TIMEOUT_SEC)
        if resp.status_code != 200:
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        items = resp.json().get("value", []) if isinstance(resp.json(), dict) else []
        in_group = any(str(it.get("@odata.id") or "").endswith(group_id) for it in items if isinstance(it, dict))
        return {"ok": True, "in_group": in_group, "group_id": group_id, "user": uid}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_check_member_groups(
    tool_context: ToolContext,
    user_upn: str,
    group_ids: List[str],
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    if not user_upn or not group_ids:
        return {"ok": False, "error": "Missing user_upn or group_ids"}
    u = aad_get_user(tool_context, user_upn)
    if not u.get("ok"):
        return u
    uid = u["user"]["id"]
    body = {"groupIds": group_ids}
    try:
        resp = graph_post(f"users/{uid}/checkMemberGroups", body)
        if resp.status_code != 200:
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        vals = resp.json().get("value", []) if isinstance(resp.json(), dict) else []
        in_group = any(gid in vals for gid in group_ids)
        return {"ok": True, "in_group": in_group, "matched": vals, "user": uid}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_remove_user_from_group(tool_context: ToolContext, user_id_or_upn: str, group_id: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    uid = user_id_or_upn
    if "@" in user_id_or_upn:
        u = aad_get_user(tool_context, user_id_or_upn)
        if not u.get("ok"):
            return u
        uid = u["user"]["id"]
    try:
        resp = graph_delete(f"groups/{group_id}/members/{uid}/$ref")
        if resp.status_code not in (204, 200):
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        return {"ok": True, "user": uid, "group_id": group_id}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_disable_user(tool_context: ToolContext, upn: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    try:
        resp = graph_patch(f"users/{upn}", {"accountEnabled": False})
        if resp.status_code not in (204, 200):
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        return {"ok": True, "upn": upn, "accountEnabled": False}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_delete_user(tool_context: ToolContext, upn: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    if not upn:
        return {"ok": False, "error": "Missing user UPN"}
    try:
        resp = graph_delete(f"users/{upn}")
        if resp.status_code not in (204, 200):
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        return {"ok": True, "upn": upn, "deleted": True}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_update_user(
    tool_context: ToolContext,
    upn: str,
    job_title: Optional[str] = None,
    department: Optional[str] = None,
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    if not upn:
        return {"ok": False, "error": "Missing user UPN"}
    body: Dict[str, Any] = {}
    if job_title is not None and str(job_title).strip():
        body["jobTitle"] = str(job_title).strip()
    if department is not None and str(department).strip():
        body["department"] = str(department).strip()
    if not body:
        return {"ok": False, "error": "No updates provided"}
    try:
        resp = graph_patch(f"users/{upn}", body)
        if resp.status_code not in (204, 200):
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        return {"ok": True, "upn": upn, "updated": body}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_set_user_extension(
    tool_context: ToolContext,
    upn: str,
    extension_key: str,
    extension_value: str,
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    if not upn:
        return {"ok": False, "error": "Missing user UPN"}
    key = str(extension_key or "").strip()
    if not key:
        return {"ok": False, "error": "Missing extension_key"}
    body = {key: extension_value}
    try:
        resp = graph_patch(f"users/{upn}", body)
        if resp.status_code not in (204, 200):
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        return {"ok": True, "upn": upn, "updated": body}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_list_disabled_users(
    tool_context: ToolContext,
    extension_key: str = "",
    limit: int = 999,
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    key = str(extension_key or "").strip()
    try:
        select_fields = [
            "id",
            "displayName",
            "userPrincipalName",
            "accountEnabled",
            "department",
            "jobTitle",
            "mail",
            "otherMails",
            "officeLocation",
        ]
        if key:
            select_fields.append(key)
        params = {
            "$filter": "accountEnabled eq false",
            "$select": ",".join(select_fields),
            "$top": str(min(limit, 999)),
            "$count": "true",
        }
        headers = {"ConsistencyLevel": "eventual"}
        users: List[Dict[str, Any]] = []
        next_url: Optional[str] = None
        while True:
            if next_url:
                resp = _session().get(next_url, headers=_headers(), timeout=GRAPH_TIMEOUT_SEC)
            else:
                resp = graph_get("users", params=params, headers=headers)
            if resp.status_code != 200:
                return {"ok": False, "status": resp.status_code, "error": resp.text}
            data = resp.json() or {}
            vals = data.get("value") or []
            for v in vals:
                if isinstance(v, dict):
                    users.append(v)
            next_url = data.get("@odata.nextLink")
            if not next_url:
                break
            if len(users) >= limit:
                break
        return {"ok": True, "users": users[:limit], "count": len(users[:limit])}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_get_manager(tool_context: ToolContext, upn: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    try:
        resp = graph_get(
            f"users/{upn}/manager",
            params={"$select": "id,displayName,userPrincipalName"},
        )
        if resp.status_code == 404:
            return {"ok": False, "status": 404, "error": "Manager not found"}
        if resp.status_code != 200:
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        return {"ok": True, "manager": resp.json()}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_set_manager(tool_context: ToolContext, employee_upn: str, manager_upn: str) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    if not employee_upn or not manager_upn:
        return {"ok": False, "error": "Missing employee_upn or manager_upn"}
    try:
        emp = aad_get_user(tool_context, employee_upn)
        if not emp.get("ok"):
            return emp
        mgr = aad_get_user(tool_context, manager_upn)
        if not mgr.get("ok"):
            return mgr
        emp_id = emp["user"]["id"]
        mgr_id = mgr["user"]["id"]
        body = {"@odata.id": f"{GRAPH_BASE_URL.rstrip('/')}/users/{mgr_id}"}
        resp = _session().put(
            f"{GRAPH_BASE_URL.rstrip('/')}/users/{emp_id}/manager/$ref",
            headers=_headers(),
            json=body,
            timeout=GRAPH_TIMEOUT_SEC,
        )
        if resp.status_code not in (204, 200):
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        return {"ok": True, "employee_upn": employee_upn, "manager_upn": manager_upn}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"GRAPH_REQUEST_FAILED: {e}"}


def aad_is_user_in_group_by_name(
    tool_context: ToolContext,
    user_upn: str,
    group_display_name: str,
) -> Dict[str, Any]:
    if not _configured():
        return {"ok": False, "error": "Graph not configured"}
    if not user_upn or not group_display_name:
        return {"ok": False, "error": "Missing user_upn or group_display_name"}
    g = aad_find_group(tool_context, display_name=group_display_name)
    matches = g.get("matches") if g.get("ok") else []
    if not matches:
        return {"ok": False, "error": f"Group not found: {group_display_name}"}
    gid = matches[0].get("id")
    if not gid:
        return {"ok": False, "error": f"Group id missing for: {group_display_name}"}
    res = aad_check_member_groups(tool_context, user_upn=user_upn, group_ids=[gid])
    if res.get("ok"):
        return {"ok": True, "in_group": bool(res.get("in_group")), "group_id": gid, "user": res.get("user")}
    # fallback to memberOf check
    fallback = aad_is_user_in_group(tool_context, user_id_or_upn=user_upn, group_id=gid)
    if fallback.get("ok"):
        return {"ok": True, "in_group": bool(fallback.get("in_group")), "group_id": gid, "user": fallback.get("user")}
    return {"ok": False, "error": res.get("error") or fallback.get("error"), "status": res.get("status") or fallback.get("status")}


azure_graph_tools = [
    FunctionTool(aad_get_user),
    FunctionTool(aad_find_group),
    FunctionTool(aad_find_user_by_display_name),
    FunctionTool(aad_find_user_by_display_name_prefix),
    FunctionTool(aad_list_users_by_filter),
    FunctionTool(aad_list_user_groups),
    FunctionTool(aad_create_user),
    FunctionTool(aad_add_user_to_group),
    FunctionTool(aad_is_user_in_group),
    FunctionTool(aad_check_member_groups),
    FunctionTool(aad_remove_user_from_group),
    FunctionTool(aad_disable_user),
    FunctionTool(aad_delete_user),
    FunctionTool(aad_get_manager),
    FunctionTool(aad_set_manager),
    FunctionTool(aad_update_user),
    FunctionTool(aad_set_user_extension),
    FunctionTool(aad_list_disabled_users),
    FunctionTool(aad_is_user_in_group_by_name),
]
