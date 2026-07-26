from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Optional

from google.adk.tools import FunctionTool, ToolContext

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.abspath(os.path.join(HERE, ".."))
DATA_DIR = os.path.join(APP_DIR, "data")

REQ_DIR = os.path.join(DATA_DIR, "requests")
APPROVAL_DIR = os.path.join(DATA_DIR, "approvals")
EXEC_DIR = os.path.join(DATA_DIR, "executions")
AUDIT_DIR = os.path.join(DATA_DIR, "audit")

for d in (REQ_DIR, APPROVAL_DIR, EXEC_DIR, AUDIT_DIR):
    os.makedirs(d, exist_ok=True)


def _path(kind: str, request_id: str) -> str:
    safe = os.path.basename(request_id).replace("..", "_")
    if kind == "request":
        return os.path.join(REQ_DIR, f"{safe}.json")
    if kind == "approval":
        return os.path.join(APPROVAL_DIR, f"{safe}.json")
    if kind == "execution":
        return os.path.join(EXEC_DIR, f"{safe}.json")
    if kind == "audit":
        return os.path.join(AUDIT_DIR, f"{safe}.jsonl")
    raise ValueError("unknown kind")


def _read_json(path: str) -> Optional[Dict[str, Any]]:
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_json(path: str, obj: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _append_jsonl(path: str, obj: Dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def new_request_id(tool_context: ToolContext) -> Dict[str, Any]:
    import uuid
    rid = uuid.uuid4().hex[:12]
    return {"ok": True, "request_id": rid}


def save_request(tool_context: ToolContext, request_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    p = _path("request", request_id)
    payload = dict(payload or {})
    payload.setdefault("request_id", request_id)
    payload.setdefault("updated_at", int(time.time()))
    _write_json(p, payload)
    _append_jsonl(_path("audit", request_id), {"ts": int(time.time()), "event": "save_request", "payload": payload})
    return {"ok": True, "request_id": request_id, "path": p}


def load_request(tool_context: ToolContext, request_id: str) -> Dict[str, Any]:
    p = _path("request", request_id)
    obj = _read_json(p)
    return {"ok": bool(obj), "request_id": request_id, "path": p, "request": obj}


def save_execution(tool_context: ToolContext, request_id: str, execution: Dict[str, Any]) -> Dict[str, Any]:
    p = _path("execution", request_id)
    execution = dict(execution or {})
    execution.setdefault("request_id", request_id)
    execution.setdefault("updated_at", int(time.time()))
    _write_json(p, execution)
    _append_jsonl(_path("audit", request_id), {"ts": int(time.time()), "event": "save_execution", "payload": execution})
    return {"ok": True, "request_id": request_id, "path": p}


def load_execution(tool_context: ToolContext, request_id: str) -> Dict[str, Any]:
    p = _path("execution", request_id)
    obj = _read_json(p)
    return {"ok": bool(obj), "request_id": request_id, "path": p, "execution": obj}


def save_approval(tool_context: ToolContext, request_id: str, approval: Dict[str, Any]) -> Dict[str, Any]:
    p = _path("approval", request_id)
    approval = dict(approval or {})
    approval.setdefault("request_id", request_id)
    approval.setdefault("updated_at", int(time.time()))
    _write_json(p, approval)
    _append_jsonl(_path("audit", request_id), {"ts": int(time.time()), "event": "save_approval", "payload": approval})
    return {"ok": True, "request_id": request_id, "path": p}


def load_approval(tool_context: ToolContext, request_id: str) -> Dict[str, Any]:
    p = _path("approval", request_id)
    obj = _read_json(p)
    return {"ok": bool(obj), "request_id": request_id, "path": p, "approval": obj}


file_store_tools = [
    FunctionTool(new_request_id),
    FunctionTool(save_request),
    FunctionTool(load_request),
    FunctionTool(save_execution),
    FunctionTool(load_execution),
    FunctionTool(save_approval),
    FunctionTool(load_approval),
]
