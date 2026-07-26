
## We had to create app-specific directory extensions because schemaExtension creation
# isn't available in all tenant setups. This script creates required extensionProperties
# if they do not exist. Run once per app/tenant.

import os
import json
import base64
import requests

TENANT_ID = os.getenv("AAD_TENANT_ID", "8bd45b04-aa1e-4de5-b83c-68ab45726aa5")
CLIENT_ID = os.getenv("AAD_CLIENT_ID", "5ca28a4c-3120-4a46-8d6d-404890a68998")
CLIENT_SECRET = os.getenv("AAD_CLIENT_SECRET", "").strip()

if not CLIENT_SECRET:
    raise SystemExit("Missing AAD_CLIENT_SECRET in env/.env")

TOKEN_URL = f"https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/token"
GRAPH = "https://graph.microsoft.com/v1.0"

# The extension properties you want on User
EXT_FIELDS = [
    ("employmentStartDate", "String"),
    ("employmentEndDate", "String"),
    ("moverHistory", "String"),
]

def b64url_decode(s: str) -> bytes:
    s += "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s.encode())

def dump_roles(token: str):
    payload = json.loads(b64url_decode(token.split(".")[1]))
    print("\n=== TOKEN CHECK ===")
    print("tid:", payload.get("tid"))
    print("appid:", payload.get("appid"))
    print("roles:", payload.get("roles"))
    print("===================\n")

def get_token() -> str:
    r = requests.post(
        TOKEN_URL,
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "grant_type": "client_credentials",
            "scope": "https://graph.microsoft.com/.default",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]

def graph_get(path: str, headers: dict, params=None):
    r = requests.get(GRAPH + path, headers=headers, params=params, timeout=30)
    return r

def graph_post(path: str, headers: dict, body: dict):
    r = requests.post(GRAPH + path, headers=headers, json=body, timeout=30)
    return r

def main():
    token = get_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # Optional: verify token has roles
    dump_roles(token)

    # Sanity check call
    org = graph_get("/organization", headers)
    print("ORG:", org.status_code)
    if org.status_code >= 400:
        print(org.text)
        raise SystemExit("Token/tenant issue. Cannot call /organization.")

    # 1) Find this application's *object id* (NOT client_id)
    apps = graph_get(
        "/applications",
        headers,
        params={"$filter": f"appId eq '{CLIENT_ID}'", "$select": "id,appId,displayName"},
    )
    if apps.status_code >= 400:
        print(apps.text)
        raise SystemExit("Failed to query applications. Check Application permissions/admin consent.")
    vals = apps.json().get("value", [])
    if not vals:
        raise SystemExit("No application found for CLIENT_ID. Are you using the correct tenant/client_id?")
    app_obj = vals[0]
    app_object_id = app_obj["id"]
    app_id = app_obj["appId"]
    app_id_nodash = app_id.replace("-", "")
    print(f"App: {app_obj.get('displayName')} | appId={app_id} | objectId={app_object_id}")

    # 2) Read existing extension properties for this app
    existing_resp = graph_get(f"/applications/{app_object_id}/extensionProperties", headers)
    if existing_resp.status_code >= 400:
        print(existing_resp.text)
        raise SystemExit("Failed to read extensionProperties. Ensure Application permissions allow it.")
    existing = existing_resp.json().get("value", [])

    existing_names = {p["name"] for p in existing if "name" in p}
    print("Existing extensionProperties:", len(existing_names))

    # 3) Create missing extension properties
    created_any = False
    for field_name, dtype in EXT_FIELDS:
        full_name = f"extension_{app_id_nodash}_{field_name}"
        if full_name in existing_names:
            print(f"[SKIP] Exists: {full_name}")
            continue

        # Graph expects unqualified property name in create payload.
        # It returns full key as extension_<appIdNoDash>_<name>.
        body = {"name": field_name, "dataType": dtype, "targetObjects": ["User"]}
        r = graph_post(f"/applications/{app_object_id}/extensionProperties", headers, body)
        print(f"[CREATE] {full_name} -> {r.status_code}")
        if r.status_code >= 400:
            print(r.text)
            raise SystemExit("Create failed. Check permissions (Directory.ReadWrite.All + Application.*) and admin consent.")
        created_any = True

    if created_any:
        print("\n✅ Created missing extension properties.")
        print("Note: It may take a short time to propagate before PATCHing users.")
    else:
        print("\n✅ All extension properties already present.")

    # Print the exact names your provisioning should PATCH
    print("\nUse these fields when PATCHing a user:")
    for field_name, _ in EXT_FIELDS:
        print(f"  extension_{app_id_nodash}_{field_name}")

if __name__ == "__main__":
    main()
