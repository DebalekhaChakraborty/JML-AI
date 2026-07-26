import os
import json
from typing import Any, Dict, Optional

try:
    from dotenv import load_dotenv  # type: ignore
    load_dotenv()
except Exception:
    # OK in prod where env vars are already set
    pass

# Vertex / Gemini via Vertex settings
PROJECT_ID = os.environ.get("GOOGLE_CLOUD_PROJECT")
LOCATION = os.environ.get("GOOGLE_CLOUD_LOCATION")

# Local repo data store
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")

DEV_MODE = os.environ.get("DEV_MODE", "false").lower() == "true"

def get_low_confidence_threshold() -> float:
    """
    Read LOW_CONFIDENCE_THRESHOLD from env. Defaults to 0.7.
    Note: This reads os.environ at call time.
    """
    val = os.environ.get("LOW_CONFIDENCE_THRESHOLD", "0.7")
    try:
        return float(val)
    except Exception:
        return 0.7

def get_jml_admin_group() -> str:
    """
    Read JML_ADMIN_GROUP from env. Defaults to "JML Admin".
    """
    return os.environ.get("JML_ADMIN_GROUP", "JML Admin").strip() or "JML Admin"


def get_leaver_end_date_extension_key() -> str:
    """
    Read LEAVER_END_DATE_EXTENSION_KEY from env.
    Example:
      extension_<appIdWithoutDashes>_employmentEndDate
    Returns empty string when not configured.
    """
    return os.environ.get("LEAVER_END_DATE_EXTENSION_KEY", "").strip()


def get_joiner_start_date_extension_key() -> str:
    """
    Read JOINER_START_DATE_EXTENSION_KEY from env.
    Example:
      extension_<appIdWithoutDashes>_employmentStartDate
    Returns empty string when not configured.
    """
    return os.environ.get("JOINER_START_DATE_EXTENSION_KEY", "").strip()


def get_mover_history_extension_key() -> str:
    """
    Read MOVER_HISTORY_EXTENSION_KEY from env.
    Example:
      extension_<appIdWithoutDashes>_moverHistory
    Returns empty string when not configured.
    """
    return os.environ.get("MOVER_HISTORY_EXTENSION_KEY", "").strip()


def use_leaver_anomaly_utc() -> bool:
    """
    Read LEAVER_ANOMALY_USE_UTC from env. Defaults to true.
    """
    return os.environ.get("LEAVER_ANOMALY_USE_UTC", "true").strip().lower() == "true"



def get_env_fallback_persona() -> Optional[Dict[str, Any]]:
    """
    Returns a persona dict from DEV_DEFAULT_PERSONA_JSON if configured and valid.
    Used as a fallback when no persona is provided by the frontend.
    """
    raw = os.environ.get("DEV_DEFAULT_PERSONA_JSON", "").strip()
    if not raw:
        return None

    try:
        persona = json.loads(raw)
        if isinstance(persona, dict):
            return persona
        print("[config] DEV_DEFAULT_PERSONA_JSON is not a JSON object; ignoring.")
        return None
    except Exception as e:
        print("[config] DEV_DEFAULT_PERSONA_JSON is not valid JSON; ignoring.", e)
        return None
