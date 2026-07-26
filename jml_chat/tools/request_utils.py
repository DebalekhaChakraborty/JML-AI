from __future__ import annotations

import re
from typing import Any, Dict, List


def _nested_dict(payload: Dict[str, Any], key: str) -> Dict[str, Any]:
    v = payload.get(key)
    return v if isinstance(v, dict) else {}


def _non_empty_list(value: Any) -> bool:
    return isinstance(value, list) and any(str(x).strip() for x in value if x is not None)


def infer_jml_type(payload: Dict[str, Any], fallback: str = "") -> str:
    """
    Infer canonical JML type from payload + nested request objects.
    This protects execution when a stale/incorrect `type` was saved.
    """
    if not isinstance(payload, dict):
        return (fallback or "").strip().lower()

    input_obj = _nested_dict(payload, "input")
    inputs_obj = _nested_dict(payload, "inputs")
    request_obj = _nested_dict(payload, "request")
    jml_request_obj = _nested_dict(payload, "jml_request")
    plan_obj = _nested_dict(payload, "plan")
    jml_plan_obj = _nested_dict(payload, "jml_plan")
    normalized_obj = _nested_dict(payload, "normalized_request")
    validated_obj = _nested_dict(payload, "validated_request")
    validation_results_obj = _nested_dict(payload, "validation_results")
    validation_norm_obj = validation_results_obj.get("normalized") if isinstance(validation_results_obj.get("normalized"), dict) else {}

    base = (
        str(payload.get("jml_type") or "")
        or str(payload.get("type") or "")
        or str(request_obj.get("jml_type") or "")
        or str(request_obj.get("type") or "")
        or str(jml_request_obj.get("jml_type") or "")
        or str(jml_request_obj.get("type") or "")
        or str(plan_obj.get("type") or "")
        or str(jml_plan_obj.get("type") or "")
        or str(validated_obj.get("jml_type") or "")
        or str(validation_results_obj.get("type") or "")
        or str(validation_norm_obj.get("jml_type") or "")
        or str(input_obj.get("jml_type") or "")
        or str(inputs_obj.get("jml_type") or "")
        or str(normalized_obj.get("jml_type") or "")
    ).strip().lower()

    candidates = (
        payload,
        input_obj,
        inputs_obj,
        request_obj,
        jml_request_obj,
        normalized_obj,
        validated_obj,
        validation_results_obj,
        validation_norm_obj,
        plan_obj,
        jml_plan_obj,
    )

    def _has_any(*keys: str) -> bool:
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            for k in keys:
                v = obj.get(k)
                if isinstance(v, str) and v.strip():
                    return True
                if isinstance(v, bool) and v:
                    return True
                if _non_empty_list(v):
                    return True
        return False

    has_leaver = _has_any("end_date", "leaver_reason")
    has_disable = _has_any("disable_user")
    has_mover = _has_any("effective_date", "new_role", "current_role", "current_department", "old_role", "old_department", "remove_groups")
    has_joiner = _has_any("start_date", "employee_password", "replicate_profile", "template_upn")
    input_text = str(payload.get("input_request") or payload.get("request_text") or payload.get("text") or "").lower()
    text_has_mover = bool(re.search(r"\b(move|moving|mover|transfer|transferring|promote|promotion)\b", input_text))

    if has_leaver or has_disable:
        return "leaver"
    if text_has_mover and base == "joiner":
        return "mover"
    if has_mover and base == "joiner":
        # Guard stale mislabels like type=joiner for mover requests.
        return "mover"
    if base in ("joiner", "mover", "leaver"):
        return base
    if has_mover:
        return "mover"
    if has_joiner:
        return "joiner"
    return (fallback or "").strip().lower()


def extract_request_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    input_obj = payload.get("input") if isinstance(payload.get("input"), dict) else {}
    inputs_obj = payload.get("inputs") if isinstance(payload.get("inputs"), dict) else {}
    request_obj = payload.get("request") if isinstance(payload.get("request"), dict) else {}
    jml_request_obj = payload.get("jml_request") if isinstance(payload.get("jml_request"), dict) else {}
    plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
    jml_plan = payload.get("jml_plan") if isinstance(payload.get("jml_plan"), dict) else {}
    validated = payload.get("validated_request") if isinstance(payload.get("validated_request"), dict) else {}
    normalized = payload.get("normalized_request") if isinstance(payload.get("normalized_request"), dict) else {}
    validation_results = payload.get("validation_results") if isinstance(payload.get("validation_results"), dict) else {}
    validation_norm = validation_results.get("normalized") if isinstance(validation_results.get("normalized"), dict) else {}

    def _get(*keys: str, default: str = "") -> str:
        for obj in (
            payload,
            request_obj,
            jml_request_obj,
            input_obj,
            inputs_obj,
            validated,
            normalized,
            validation_results,
            validation_norm,
            plan,
            jml_plan,
        ):
            if not isinstance(obj, dict):
                continue
            for k in keys:
                v = obj.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        return default

    def _get_list(*keys: str) -> List[str]:
        for obj in (
            payload,
            request_obj,
            jml_request_obj,
            input_obj,
            inputs_obj,
            validated,
            normalized,
            validation_results,
            validation_norm,
            plan,
            jml_plan,
        ):
            if not isinstance(obj, dict):
                continue
            for k in keys:
                v = obj.get(k)
                if isinstance(v, list):
                    return v
        return []

    jml_type = infer_jml_type(payload)

    return {
        "jml_type": jml_type,
        "employee_upn": _get("employee_upn"),
        "employee_display_name": _get("employee_display_name", "employee_name", "full_name", "display_name"),
        "first_name": _get("first_name"),
        "last_name": _get("last_name"),
        "role": _get("new_role", "role", "job_title"),
        "department": _get("department"),
        "location": _get("location"),
        "manager_upn": _get("manager_upn"),
        "current_role": _get("current_role", "old_role"),
        "current_department": _get("current_department", "old_department"),
        "confidence": payload.get("confidence") or input_obj.get("recommendation_confidence"),
        "start_date": _get("start_date"),
        "effective_date": _get("effective_date"),
        "end_date": _get("end_date"),
        "add_groups": _get_list("requested_groups", "recommended_groups"),
        "remove_groups": _get_list("remove_groups"),
        "temp_password": _get("employee_password"),
        "disable_user": jml_type == "leaver",
    }
