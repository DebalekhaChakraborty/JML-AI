#!/usr/bin/env python3
"""
Bootstrap Entra ID demo users & groups for the ADK JML repo.

Creates:
- Security groups needed by access_packages.json
- Demo users (cloud-only) with known UPNs/password
- Optionally assigns demo users to groups
- Optionally sets a manager for demo users

Auth:
- Uses client credentials flow against Microsoft Graph.
- Reads env vars: AAD_TENANT_ID, AAD_CLIENT_ID, AAD_CLIENT_SECRET

Usage:
  python bootstrap_entra.py --domain example.onmicrosoft.com --password '<strong-temp-password>' --create --assign --manager-upn 'ashok.giri@example.onmicrosoft.com'
  python bootstrap_entra.py --domain example.onmicrosoft.com --password '<strong-temp-password>' --dry-run

Notes:
- Users are created as cloud-only accounts in Entra ID.
- Groups are loaded from access_packages.json (plus DEFAULT_GROUPS).
- You may need to ensure your tenant allows user creation via Graph (and proper permissions/admin consent is granted).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, List, Tuple

import requests

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TOKEN_URL_TEMPLATE = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"

# Load .env from repo if present (so running from repo root works)
try:
    from dotenv import load_dotenv  # type: ignore

    HERE = Path(__file__).resolve().parent
    load_dotenv(dotenv_path=HERE.parent / ".env")
except Exception:
    # OK if dotenv isn't available; env vars may already be set.
    pass

# ---- Customize defaults to match the JML repo setup ----
# NOTE: Access packages are the source of truth for groups.
DEFAULT_GROUPS: List[str] = []

# Demo users you can refer from test cases; adjust as needed.
DEFAULT_USERS = [
    # (local_part, display_name, job_title, department)
    ("asha.tester", "Asha Tester", "Finance Analyst", "Finance"),
    ("ravi.mover", "Ravi Mover", "Analyst", "Payments"),
    ("mani.leaver", "Mani Leaver", "Support Engineer", "IT"),
]

# Optional group assignment plan (displayName -> list of user local_parts)
DEFAULT_ASSIGNMENTS = {
    "FIN-ANALYST-READ": ["asha.tester"],
    "SHAREPOINT-FIN": ["asha.tester"],
    "POWERBI-CONSUMERS": ["asha.tester"],
    "PAYMENTS-INITIATOR": ["ravi.mover"],
    # Leave "PAYMENTS-APPROVER" unassigned for SoD demos unless you want to demonstrate conflict
    "IT-L2-SUPPORT": ["mani.leaver"],
    "SERVICEDESK-TOOLS": ["mani.leaver"],
}

APP_DIR = Path(__file__).resolve().parent.parent
ACCESS_PACKAGES_PATH = APP_DIR / "data" / "knowledge" / "access_packages.json"


def load_groups_from_access_packages() -> List[str]:
    if not ACCESS_PACKAGES_PATH.exists():
        return []
    try:
        with ACCESS_PACKAGES_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []

    packages = []
    if isinstance(data, dict) and "packages" in data:
        packages = data.get("packages") or []
    elif isinstance(data, list):
        packages = data

    groups: List[str] = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        for g in (pkg.get("groups") or []):
            if isinstance(g, str) and g.strip():
                groups.append(g.strip())
    return groups


class GraphClient:
    def __init__(self, tenant_id: str, client_id: str, client_secret: str, timeout: int = 30):
        self.tenant_id = tenant_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self._token: Optional[str] = None

    def get_token(self) -> str:
        if self._token:
            return self._token

        url = TOKEN_URL_TEMPLATE.format(tenant_id=self.tenant_id)
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "client_credentials",
            "scope": "https://graph.microsoft.com/.default",
        }
        resp = requests.post(url, data=data, timeout=self.timeout)
        if resp.status_code != 200:
            raise RuntimeError(f"Token request failed ({resp.status_code}): {resp.text}")
        self._token = resp.json()["access_token"]
        return self._token

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.get_token()}",
            "Content-Type": "application/json",
        }

    def get(self, path: str, params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        resp = requests.get(f"{GRAPH_BASE}{path}", headers=self._headers(), params=params, timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"GET {path} failed ({resp.status_code}): {resp.text}")
        return resp.json()

    def post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        resp = requests.post(f"{GRAPH_BASE}{path}", headers=self._headers(), data=json.dumps(payload), timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"POST {path} failed ({resp.status_code}): {resp.text}")
        return resp.json()

    def patch(self, path: str, payload: Dict[str, Any]) -> None:
        resp = requests.patch(f"{GRAPH_BASE}{path}", headers=self._headers(), data=json.dumps(payload), timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"PATCH {path} failed ({resp.status_code}): {resp.text}")


def env_or_fail(name: str) -> str:
    val = os.getenv(name)
    if not val:
        raise SystemExit(f"Missing env var: {name}")
    return val


def graph_escape_odata(value: str) -> str:
    # Basic escaping for OData single quotes
    return value.replace("'", "''")


def find_group_by_display_name(gc: GraphClient, display_name: str) -> Optional[Dict[str, Any]]:
    dn = graph_escape_odata(display_name)
    data = gc.get("/groups", params={"$filter": f"displayName eq '{dn}'", "$select": "id,displayName"})
    items = data.get("value", [])
    return items[0] if items else None


def create_security_group(gc: GraphClient, display_name: str, dry_run: bool) -> Dict[str, Any]:
    existing = find_group_by_display_name(gc, display_name)
    if existing:
        return existing

    payload = {
        "displayName": display_name,
        "mailEnabled": False,
        "mailNickname": display_name.lower().replace(" ", "-").replace("_", "-"),
        "securityEnabled": True,
        "description": f"Demo group for ADK JML ({display_name})",
    }

    if dry_run:
        print(f"[DRY-RUN] Would create group: {display_name}")
        return {"id": "dry-run", "displayName": display_name}

    created = gc.post("/groups", payload)
    print(f"[OK] Created group: {display_name} (id={created.get('id')})")
    return {"id": created["id"], "displayName": created.get("displayName", display_name)}


def find_user_by_upn(gc: GraphClient, user_principal_name: str) -> Optional[Dict[str, Any]]:
    upn = graph_escape_odata(user_principal_name)
    data = gc.get("/users", params={"$filter": f"userPrincipalName eq '{upn}'", "$select": "id,displayName,userPrincipalName"})
    items = data.get("value", [])
    return items[0] if items else None


def create_user(
    gc: GraphClient,
    upn: str,
    display_name: str,
    password: str,
    job_title: str,
    department: str,
    dry_run: bool,
) -> Dict[str, Any]:
    existing = find_user_by_upn(gc, upn)
    if existing:
        return existing

    payload = {
        "accountEnabled": True,
        "displayName": display_name,
        "mailNickname": upn.split("@")[0],
        "userPrincipalName": upn,
        "passwordProfile": {
            "forceChangePasswordNextSignIn": False,
            "password": password,
        },
        "jobTitle": job_title,
        "department": department,
    }

    if dry_run:
        print(f"[DRY-RUN] Would create user: {upn} ({display_name})")
        return {"id": "dry-run", "userPrincipalName": upn, "displayName": display_name}

    created = gc.post("/users", payload)
    print(f"[OK] Created user: {upn} (id={created.get('id')})")
    return {"id": created["id"], "userPrincipalName": upn, "displayName": created.get("displayName", display_name)}


def add_user_to_group(gc: GraphClient, user_id: str, group_id: str, dry_run: bool) -> None:
    # POST /groups/{id}/members/$ref
    payload = {
        "@odata.id": f"{GRAPH_BASE}/directoryObjects/{user_id}"
    }
    if dry_run:
        print(f"[DRY-RUN] Would add user {user_id} to group {group_id}")
        return

    resp = requests.post(
        f"{GRAPH_BASE}/groups/{group_id}/members/$ref",
        headers=gc._headers(),
        data=json.dumps(payload),
        timeout=gc.timeout,
    )
    # 204 is success, 400 may indicate already exists
    if resp.status_code in (204, 200):
        print(f"[OK] Added user {user_id} to group {group_id}")
        return
    if resp.status_code == 400 and "added object references already exist" in resp.text.lower():
        print(f"[SKIP] User already in group (user={user_id}, group={group_id})")
        return
    if resp.status_code >= 400:
        raise RuntimeError(f"Add member failed ({resp.status_code}): {resp.text}")


def set_user_manager(gc: GraphClient, user_id: str, manager_id: str, dry_run: bool) -> None:
    payload = {"@odata.id": f"{GRAPH_BASE}/users/{manager_id}"}
    if dry_run:
        print(f"[DRY-RUN] Would set manager {manager_id} for user {user_id}")
        return

    resp = requests.put(
        f"{GRAPH_BASE}/users/{user_id}/manager/$ref",
        headers=gc._headers(),
        data=json.dumps(payload),
        timeout=gc.timeout,
    )
    if resp.status_code in (204, 200):
        print(f"[OK] Set manager for user {user_id}")
        return
    raise RuntimeError(f"Set manager failed ({resp.status_code}): {resp.text}")


def main():
    parser = argparse.ArgumentParser(description="Bootstrap Entra demo users & groups for ADK JML.")
    parser.add_argument("--domain", required=True, help="Tenant domain for UPNs, e.g. yourtenant.onmicrosoft.com")
    parser.add_argument("--password", required=True, help="Password for created users (use a strong one).")
    parser.add_argument("--create", action="store_true", help="Actually create groups/users.")
    parser.add_argument("--assign", action="store_true", help="Assign users to groups per DEFAULT_ASSIGNMENTS.")
    parser.add_argument("--manager-upn", help="Set this manager for all demo users (UPN).")
    parser.add_argument("--dry-run", action="store_true", help="Print actions without calling Graph.")
    parser.add_argument("--sleep", type=float, default=0.2, help="Sleep between Graph calls (seconds).")
    args = parser.parse_args()

    dry_run = args.dry_run or (not args.create)
    domain = args.domain.strip()

    tenant_id = env_or_fail("AAD_TENANT_ID")
    client_id = env_or_fail("AAD_CLIENT_ID")
    client_secret = env_or_fail("AAD_CLIENT_SECRET")

    gc = GraphClient(tenant_id, client_id, client_secret)

    manager_upn = (args.manager_upn or "").strip()
    manager_id: Optional[str] = None
    if manager_upn and not dry_run:
        found_mgr = find_user_by_upn(gc, manager_upn)
        if not found_mgr:
            raise RuntimeError(f"Manager user not found: {manager_upn}")
        manager_id = found_mgr["id"]

    # 1) Groups
    print("\n== Creating/Ensuring Groups ==")
    group_ids: Dict[str, str] = {}
    pkg_groups = load_groups_from_access_packages()
    all_groups = sorted(set(pkg_groups))
    if pkg_groups:
        print(f"[INFO] Loaded {len(pkg_groups)} groups from access_packages.json")
    elif DEFAULT_GROUPS:
        print("[WARN] access_packages.json missing or empty; falling back to DEFAULT_GROUPS")
        all_groups = sorted(set(DEFAULT_GROUPS))
    for g in all_groups:
        grp = create_security_group(gc, g, dry_run=dry_run)
        if grp.get("id") and grp["id"] != "dry-run":
            group_ids[g] = grp["id"]
        time.sleep(args.sleep)

    # 2) Users
    print("\n== Creating/Ensuring Users ==")
    user_ids: Dict[str, str] = {}
    for local_part, display_name, job_title, department in DEFAULT_USERS:
        upn = f"{local_part}@{domain}"
        usr = create_user(
            gc,
            upn=upn,
            display_name=display_name,
            password=args.password,
            job_title=job_title,
            department=department,
            dry_run=dry_run,
        )
        if usr.get("id") and usr["id"] != "dry-run":
            user_ids[local_part] = usr["id"]
        time.sleep(args.sleep)

    # 3) Manager assignment
    if manager_upn:
        print("\n== Setting Managers ==")
        if dry_run:
            print(f"[DRY-RUN] Would set manager {manager_upn} for demo users.")
        for local_part, _display_name, _job_title, _department in DEFAULT_USERS:
            upn = f"{local_part}@{domain}"
            if upn.lower() == manager_upn.lower():
                print(f"[SKIP] Manager is same as user: {upn}")
                continue

            if dry_run:
                print(f"[DRY-RUN] Would set manager {manager_upn} for {upn}")
                continue

            user_id = user_ids.get(local_part)
            if not user_id and not dry_run:
                found_u = find_user_by_upn(gc, upn)
                if not found_u:
                    print(f"[WARN] User not found: {upn}")
                    continue
                user_id = found_u["id"]

            if not user_id or not manager_id:
                print(f"[WARN] Missing IDs for manager assignment: user={upn}, manager={manager_upn}")
                continue

            set_user_manager(gc, user_id=user_id, manager_id=manager_id, dry_run=dry_run)
            time.sleep(args.sleep)

    # 4) Assignments
    if args.assign:
        print("\n== Assigning Users to Groups ==")
        if dry_run:
            print("[DRY-RUN] Assignment mode enabled; no changes will be applied.")
        for group_name, members in DEFAULT_ASSIGNMENTS.items():
            group_id = group_ids.get(group_name)
            if not group_id and not dry_run:
                # group may have existed already but we didn't capture ID if created earlier
                found = find_group_by_display_name(gc, group_name)
                if not found:
                    print(f"[WARN] Group not found: {group_name}")
                    continue
                group_id = found["id"]

            for local_part in members:
                user_id = user_ids.get(local_part)
                if not user_id and not dry_run:
                    # user may have existed already but we didn't capture ID if created earlier
                    upn = f"{local_part}@{domain}"
                    found_u = find_user_by_upn(gc, upn)
                    if not found_u:
                        print(f"[WARN] User not found: {upn}")
                        continue
                    user_id = found_u["id"]

                if not group_id or not user_id:
                    print(f"[WARN] Missing IDs for assignment: group={group_name}, user={local_part}")
                    continue

                add_user_to_group(gc, user_id=user_id, group_id=group_id, dry_run=dry_run)
                time.sleep(args.sleep)

    print("\n== Done ==")
    if dry_run:
        print("NOTE: Ran in DRY-RUN mode. Use --create to apply changes.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(1)
