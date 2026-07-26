from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Tuple

from google.adk.tools import FunctionTool, ToolContext

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.abspath(os.path.join(HERE, ".."))
KNOW_DIR = os.path.join(APP_DIR, "data", "knowledge")

PACKAGES_PATH = os.path.join(KNOW_DIR, "access_packages.json")


def _load_packages() -> List[Dict[str, Any]]:
    if not os.path.isfile(PACKAGES_PATH):
        return []
    with open(PACKAGES_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and "packages" in data:
        return list(data["packages"] or [])
    if isinstance(data, list):
        return data
    return []


def _score(pkg: Dict[str, Any], role: str, department: str, location: str, employment_type: str) -> Tuple[int, List[str]]:
    """Simple deterministic scorer for demo."""
    reasons: List[str] = []
    s = 0

    def match(field: str, val: str) -> None:
        nonlocal s
        want = (pkg.get(field) or "").strip().lower()
        if not want:
            return
        if want == val:
            s += 3
            reasons.append(f"{field} match ({val})")
        elif want in val or val in want:
            s += 1
            reasons.append(f"{field} partial match ({val} vs {want})")

    match("role", role)
    match("department", department)
    match("location", location)
    match("employment_type", employment_type)

    # boost if tags overlap
    tags = [t.strip().lower() for t in (pkg.get("tags") or []) if isinstance(t, str)]
    ctx = " ".join([role, department, location]).lower()
    for t in tags:
        if t and t in ctx:
            s += 1
            reasons.append(f"tag match ({t})")
    return s, reasons


def recommend_access_package(
    tool_context: ToolContext,
    role: str,
    department: str = "",
    location: str = "",
    employment_type: str = "fte",
    top_k: int = 3,
) -> Dict[str, Any]:
    """
    Recommend access packages (groups + optional license bundle) based on role/department/location.

    Returns:
      {
        ok: True,
        top: {package...},
        candidates: [...],
        confidence: 0.0-1.0
      }
    """
    role_n = (role or "").strip().lower()
    dept_n = (department or "").strip().lower()
    loc_n = (location or "").strip().lower()
    emp_n = (employment_type or "fte").strip().lower()

    packages = _load_packages()
    scored = []
    for pkg in packages:
        sc, reasons = _score(pkg, role_n, dept_n, loc_n, emp_n)
        if sc > 0:
            scored.append((sc, reasons, pkg))
    scored.sort(key=lambda x: x[0], reverse=True)

    candidates = []
    for sc, reasons, pkg in scored[: max(1, top_k)]:
        item = dict(pkg)
        item["_score"] = sc
        item["_reasons"] = reasons
        candidates.append(item)

    top = candidates[0] if candidates else None
    # simple confidence: normalized by max possible (roughly)
    conf = 0.2
    if top:
        conf = min(0.95, 0.2 + (float(top.get("_score", 0)) / 12.0))
    return {
        "ok": True,
        "input": {"role": role, "department": department, "location": location, "employment_type": employment_type},
        "top": top,
        "candidates": candidates,
        "confidence": round(float(conf), 2),
    }


access_recommender_tools = [FunctionTool(recommend_access_package)]
