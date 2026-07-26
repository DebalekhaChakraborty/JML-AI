from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from google.adk.tools import FunctionTool, ToolContext

from .access_recommender_tool import recommend_access_package, _load_packages  # type: ignore


EMAIL_PATTERN = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
EMAIL_RE = re.compile(EMAIL_PATTERN)
MANAGER_EMAIL_RE = re.compile(r"manager[^\w@]*(" + EMAIL_PATTERN + r")", re.IGNORECASE)
MANAGER_NAME_RE = re.compile(r"manager(?:\s*(?:is|:|-)\s*)?([A-Za-z][A-Za-z .'-]+)", re.IGNORECASE)
NAME_RE = re.compile(r"(?:full\s+name|name)\s*(?:is|:)\s*([A-Za-z][A-Za-z .'-]+)", re.IGNORECASE)
DATE_YMD_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
DATE_DMY_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b")
RELATIVE_DAY_RE = re.compile(r"\b(today|tomorrow|yesterday)\b", re.IGNORECASE)
RELATIVE_WEEKDAY_RE = re.compile(
    r"\b(?:(next|this)\s+)?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.IGNORECASE,
)
INTENT_RE = re.compile(r"\b(new|create|start|process|raise|submit)\s+(?:a\s+)?(joiner|mover|leaver)\b", re.IGNORECASE)
REQUEST_RE = re.compile(r"\b(joiner|mover|leaver)\s+request\b", re.IGNORECASE)
FOR_INTENT_RE = re.compile(r"\b(joiner|mover|leaver)\s+for\b", re.IGNORECASE)
LEAVER_NAME_RE = re.compile(
    r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\s+has\s+(resigned|left|quit|terminated|been\s+terminated)\b",
    re.IGNORECASE,
)
EMPLOYEE_ACTION_NAME_RE = re.compile(
    r"\b(?:move|transfer|promote|offboard|terminate|disable|leaver|mover)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\b",
    re.IGNORECASE,
)
REPLICATE_PROFILE_RE = re.compile(
    r"\b(?:replicate|copy|clone)\s+([A-Za-z][A-Za-z .'-]+?)(?:'s)?\s+profile\s+for\s+([A-Za-z][A-Za-z .'-]+)",
    re.IGNORECASE,
)
MOVER_HINT_RE = re.compile(r"\b(move|moving|mover|transfer|transferring|promote|promotion)\b", re.IGNORECASE)
JOINER_HINT_RE = re.compile(r"\b(joiner|joinee|new hire|onboard|joining)\b", re.IGNORECASE)
LEAVER_HINT_RE = re.compile(r"\b(leaver|offboard|terminate|termination|resign|resignation)\b", re.IGNORECASE)


def _clean_name(val: str) -> str:
    return val.strip().strip(",. ")


def _find_best_match(text_l: str, options: List[str]) -> str:
    best = ""
    best_score = 0
    for opt in options:
        if not opt:
            continue
        opt_l = opt.strip().lower()
        if not opt_l:
            continue
        score = 0
        if opt_l in text_l:
            score = len(opt_l) + 5
        else:
            words = opt_l.split()
            if all(w in text_l for w in words):
                score = len(words)
        if score > best_score:
            best_score = score
            best = opt
    return best


def _resolve_relative_date(text_l: str) -> Optional[Dict[str, str]]:
    today = date.today()

    m = RELATIVE_DAY_RE.search(text_l)
    if m:
        term = m.group(1).lower()
        if term == "today":
            d = today
        elif term == "tomorrow":
            d = today + timedelta(days=1)
        else:
            d = today - timedelta(days=1)
        return {"date": d.isoformat(), "phrase": term}

    m = RELATIVE_WEEKDAY_RE.search(text_l)
    if m:
        prefix = (m.group(1) or "").lower()
        weekday_name = m.group(2).lower()
        weekdays = {
            "monday": 0,
            "tuesday": 1,
            "wednesday": 2,
            "thursday": 3,
            "friday": 4,
            "saturday": 5,
            "sunday": 6,
        }
        target = weekdays[weekday_name]
        today_wd = today.weekday()
        if prefix == "next":
            days_ahead = (target - today_wd + 7) % 7
            days_ahead = 7 if days_ahead == 0 else days_ahead
        elif prefix == "this":
            days_ahead = (target - today_wd + 7) % 7
        else:
            days_ahead = (target - today_wd + 7) % 7
        d = today + timedelta(days=days_ahead)
        phrase = f"{prefix + ' ' if prefix else ''}{weekday_name}"
        return {"date": d.isoformat(), "phrase": phrase}

    return None


def _looks_like_name(text: str, allow_keywords: bool = False) -> bool:
    words = re.findall(r"[A-Za-z][A-Za-z'.-]*", text.strip())
    if not (1 < len(words) <= 4):
        return False
    # Avoid single words like "resigned"
    forbidden = {"resigned", "resignation", "termination", "terminated"}
    if not allow_keywords:
        forbidden.update({"joiner", "mover", "leaver"})
    if any(w.lower() in forbidden for w in words):
        return False
    # Require each word to start with a capital letter
    return all(w[0].isupper() for w in words)


def parse_jml_request_text(
    tool_context: ToolContext,
    text: str,
    jml_type: str = "",
) -> Dict[str, Any]:
    """
    Deterministic extractor for free-form JML requests.
    - Extracts role/department/location using access_packages.json hints.
    - Extracts names, emails, and dates if present.
    - Returns extracted + inferred fields to merge before validation.
    """
    raw = text or ""
    text_l = raw.lower()

    extracted: Dict[str, Any] = {}
    inferred: Dict[str, Any] = {}
    notes: List[str] = []

    jt = (jml_type or "").strip().lower()
    state = tool_context.state or {}
    if tool_context.state is None:
        tool_context.state = state

    if not jt:
        m = INTENT_RE.search(text_l)
        if m:
            jt = m.group(2).lower()
        else:
            m = REQUEST_RE.search(text_l)
            if m:
                jt = m.group(1).lower()
            else:
                m = FOR_INTENT_RE.search(text_l)
                if m:
                    jt = m.group(1).lower()

    # Leaver reason heuristics
    leaver_reason = None
    if any(k in text_l for k in ("resignation", "resigned", "quit", "left the company")):
        leaver_reason = "resignation"
    elif any(k in text_l for k in ("termination", "terminated", "fired", "layoff", "laid off")):
        leaver_reason = "termination"
    elif any(k in text_l for k in ("contract end", "contract ended", "end of contract", "contract complete", "contract completed")):
        leaver_reason = "contract end"

    if leaver_reason:
        extracted["leaver_reason"] = leaver_reason
        if not jt:
            jt = "leaver"

    # Intent hints from natural language verbs ("moving", "joining", etc.).
    if not jt:
        if LEAVER_HINT_RE.search(text_l):
            jt = "leaver"
        elif MOVER_HINT_RE.search(text_l):
            jt = "mover"
        elif JOINER_HINT_RE.search(text_l):
            jt = "joiner"

    # Replicate profile intent (e.g., "replicate Asha's profile for Aarav")
    m_rep = REPLICATE_PROFILE_RE.search(raw)
    if m_rep:
        template_name = _clean_name(m_rep.group(1))
        target_name = _clean_name(m_rep.group(2))
        if target_name and " as " in target_name.lower():
            target_name = target_name.split(" as ", 1)[0].strip()
        if template_name:
            extracted["template_employee_name"] = template_name
        if target_name:
            extracted.setdefault("employee_display_name", target_name)
        extracted["replicate_profile"] = True
        if not jt:
            jt = "joiner"

    # If still unknown, keep current JML type from state (continuation)
    if not jt and state.get("current_jml_type"):
        jt = str(state.get("current_jml_type")).strip().lower()

    if not jt and any(k in text_l for k in ("joinee", "new joiner", "new joinee", "new hire")):
        jt = "joiner"
    if jt:
        state["current_jml_type"] = jt

    # Manager email if explicitly provided
    m = MANAGER_EMAIL_RE.search(raw)
    if m:
        extracted["manager_upn"] = m.group(1).strip()

    # Any email present: treat as employee UPN if manager UPN already extracted
    emails = EMAIL_RE.findall(raw)
    if emails:
        for e in emails:
            if extracted.get("manager_upn") and e.lower() == str(extracted.get("manager_upn")).lower():
                continue
            extracted.setdefault("employee_upn", e)
            break

    # Manager name if only name provided
    if not extracted.get("manager_upn"):
        m = MANAGER_NAME_RE.search(raw)
        if m:
            extracted["manager_name"] = _clean_name(m.group(1))

    # Employee display name
    m = NAME_RE.search(raw)
    if m:
        extracted["employee_display_name"] = _clean_name(m.group(1))
    else:
        m = LEAVER_NAME_RE.search(raw)
        if m:
            extracted["employee_display_name"] = _clean_name(m.group(1))
        else:
            m = EMPLOYEE_ACTION_NAME_RE.search(raw)
            if m:
                extracted["employee_display_name"] = _clean_name(m.group(1))
    allow_kw_name = bool(state.get("current_jml_type"))
    if _looks_like_name(raw, allow_keywords=allow_kw_name) and not extracted.get("employee_upn") and not extracted.get("employee_display_name"):
        extracted["employee_display_name"] = _clean_name(raw)
        if allow_kw_name and any(w.lower() in ("joiner", "mover", "leaver") for w in raw.split()):
            notes.append("Detected name containing JML keyword; keeping current request type.")

    # Date: YYYY-MM-DD or DD-MM-YYYY (mapped by JML type)
    m = DATE_YMD_RE.search(raw)
    if m:
        date_val = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    else:
        m = DATE_DMY_RE.search(raw)
        if m:
            day = int(m.group(1))
            month = int(m.group(2))
            year = int(m.group(3))
            date_val = f"{year:04d}-{month:02d}-{day:02d}"
        else:
            date_val = ""

    date_inferred_from = ""
    if not date_val:
        rel = _resolve_relative_date(text_l)
        if rel:
            date_val = rel["date"]
            date_inferred_from = rel["phrase"]

    if date_val:
        if jt == "leaver":
            extracted["end_date"] = date_val
            if date_inferred_from:
                extracted["end_date_inferred_from"] = date_inferred_from
        elif jt == "mover":
            extracted["effective_date"] = date_val
            if date_inferred_from:
                extracted["effective_date_inferred_from"] = date_inferred_from
        else:
            extracted["start_date"] = date_val
            if date_inferred_from:
                extracted["start_date_inferred_from"] = date_inferred_from

    # Role/department/location from packages
    packages = _load_packages()
    roles = [p.get("role", "") for p in packages if p.get("role")]
    depts = [p.get("department", "") for p in packages if p.get("department")]
    locs = [p.get("location", "") for p in packages if p.get("location")]

    role = _find_best_match(text_l, roles)
    dept = _find_best_match(text_l, depts)
    loc = _find_best_match(text_l, locs)

    if role:
        extracted["role"] = role
    if dept:
        extracted["department"] = dept
    if loc:
        extracted["location"] = loc

    # Infer missing dept/location from package if role found
    role_val = extracted.get("role") or ""
    dept_val = extracted.get("department") or ""
    loc_val = extracted.get("location") or ""
    if role_val and (not dept_val or not loc_val):
        rec = recommend_access_package(
            tool_context,
            role=str(role_val),
            department=str(dept_val),
            location=str(loc_val),
            employment_type="fte",
            top_k=1,
        )
        top = rec.get("top") or {}
        if not dept_val and top.get("department"):
            inferred["department"] = top.get("department")
        if not loc_val and top.get("location"):
            inferred["location"] = top.get("location")
        if top.get("name"):
            inferred["access_package"] = top.get("name")
        inferred["recommendation_confidence"] = rec.get("confidence")

    fields = dict(extracted)
    for k, v in inferred.items():
        if k not in fields or not fields.get(k):
            fields[k] = v

    return {
        "ok": True,
        "jml_type": jt,
        "fields": fields,
        "extracted": extracted,
        "inferred": inferred,
        "notes": notes,
    }


parser_tools = [FunctionTool(parse_jml_request_text)]
