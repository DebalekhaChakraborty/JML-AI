from __future__ import annotations

from typing import Any, Dict, Optional

from google.adk.tools import FunctionTool, ToolContext


def explain_failure(
    tool_context: ToolContext,
    error: str,
    context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Lightweight failure copilot tool.
    The agent can call this and then summarize the output to the user / IT support.
    """
    err = (error or "").strip()
    ctx = context or {}

    hints = []
    lower = err.lower()
    if "config_missing" in lower or "aad_tenant_id" in lower or "client_secret" in lower:
        hints.append("Azure AD (Microsoft Graph) credentials are missing or not loaded. Verify AAD_TENANT_ID / AAD_CLIENT_ID / AAD_CLIENT_SECRET in jml_chat/.env and restart the server.")
    if "msal_error" in lower:
        hints.append("Token acquisition failed. Check if admin consent was granted for the app and the client secret is valid (not expired).")
    if "403" in lower or "forbidden" in lower or "insufficient privileges" in lower:
        hints.append("The app likely lacks required Microsoft Graph permissions or admin consent. Grant Group.ReadWrite.All and User.ReadWrite.All at minimum.")
    if "group not found" in lower:
        hints.append("The requested group display name was not found. Ensure the group exists in Entra ID and the name matches exactly.")
    if not hints:
        hints.append("Check logs and request context; retry once; if persistent, route to IT support with the captured details.")

    return {
        "ok": True,
        "error": err,
        "context_keys": sorted(list(ctx.keys())),
        "likely_cause": hints[0],
        "recommended_next_steps": hints,
        "handoff_summary": {
            "error": err,
            "request_id": ctx.get("request_id"),
            "employee_upn": ctx.get("employee_upn"),
            "action": ctx.get("action"),
        },
    }


failure_copilot_tools = [FunctionTool(explain_failure)]
