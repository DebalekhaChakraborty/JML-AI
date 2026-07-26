from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

from google.adk.tools import FunctionTool, ToolContext
from jml_chat.config import get_env_fallback_persona, get_jml_admin_group
from jml_chat.tools.azure_graph_tool import aad_is_user_in_group_by_name

USE_AZURE_AD = os.environ.get("USE_AZURE_AD", "false").lower() == "true"


def _extract_persona_from_state(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for key in ("user:persona", "persona", "user_persona", "user"):
        v = state.get(key)
        if isinstance(v, dict):
            return v
        if isinstance(v, str):
            try:
                obj = json.loads(v)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                continue
    return None


def identity_context_tool(tool_context: ToolContext) -> Dict[str, Any]:
    """
    Returns a normalized identity object.
    - Reads persona from frontend state if present
    - Else uses DEV_DEFAULT_PERSONA_JSON from .env (for local testing)
    """
    state: Dict[str, Any] = tool_context.state or {}
    if tool_context.state is None:
        tool_context.state = state

    persona = _extract_persona_from_state(state) or get_env_fallback_persona() or {}
    display_name = persona.get("name") or persona.get("display_name")
    upn = persona.get("user_principal_name") or persona.get("upn") or persona.get("primary_email")

    is_admin = False
    allowed = False
    admin_error = None
    admin_group = get_jml_admin_group()
    if not upn:
        admin_error = "Missing user UPN; cannot verify JML Admin membership."
    elif not USE_AZURE_AD:
        admin_error = "Azure AD integration disabled; cannot verify JML Admin membership."
    else:
        res = aad_is_user_in_group_by_name(tool_context, user_upn=str(upn), group_display_name=admin_group)
        if res.get("ok") and res.get("in_group"):
            is_admin = True
            allowed = True
        else:
            admin_error = res.get("error") or f"User is not a member of '{admin_group}'."

    identity = {
        "display_name": display_name,
        "upn": upn,
        "persona": persona,
        "is_jml_admin": is_admin,
        "jml_admin_allowed": allowed,
        "jml_admin_group": admin_group,
        "jml_admin_check_error": admin_error,
    }

    state["identity_context"] = identity
    state["user:persona"] = persona
    state["is_jml_admin"] = is_admin
    state["jml_admin_allowed"] = allowed
    state["jml_admin_group"] = admin_group
    if admin_error:
        state["jml_admin_check_error"] = admin_error
    else:
        try:
            if "jml_admin_check_error" in state:
                del state["jml_admin_check_error"]
        except Exception:
            pass
    return {"ok": True, "identity": identity}


identity_tools = [FunctionTool(identity_context_tool)]
