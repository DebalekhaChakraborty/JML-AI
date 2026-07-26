from __future__ import annotations

from typing import Any, Dict

from google.adk.tools import FunctionTool, ToolContext


ALLOWED_INTENTS = {"CREATE_JML", "APPROVE", "STATUS", "OTHER"}


def classify_intent(
    tool_context: ToolContext,
    intent: str,
    user_text: str = "",
    request_id: str = "",
    confidence: float = 0.5,
) -> Dict[str, Any]:
    """
    Stores LLM-classified intent in state for deterministic policy gating.
    """
    state = tool_context.state or {}
    if tool_context.state is None:
        tool_context.state = state
    intent_norm = (intent or "").strip().upper()
    if intent_norm not in ALLOWED_INTENTS:
        intent_norm = "OTHER"
    state["intent"] = intent_norm
    state["intent_confidence"] = float(confidence or 0.0)
    state["intent_user_text"] = str(user_text or "").strip()
    if request_id:
        state["intent_request_id"] = str(request_id).strip()
    return {
        "ok": True,
        "intent": intent_norm,
        "confidence": state["intent_confidence"],
        "request_id": state.get("intent_request_id"),
    }


intent_tools = [FunctionTool(classify_intent)]
