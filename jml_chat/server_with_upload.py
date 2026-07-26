import os
import uvicorn
from google.adk.cli.fast_api import get_fast_api_app

# Load .env from this folder
try:
    from dotenv import load_dotenv  # type: ignore
    HERE = os.path.dirname(os.path.abspath(__file__))
    load_dotenv(os.path.join(HERE, ".env"))
    print("[server] Loaded .env from:", os.path.join(HERE, ".env"))
except Exception as e:
    print("[server] dotenv not loaded (ok if env already set):", e)

HERE = os.path.dirname(os.path.abspath(__file__))
AGENTS_DIR = os.getenv("ADK_AGENTS_DIR") or os.path.abspath(os.path.join(HERE, ".."))

app = get_fast_api_app(
    agents_dir=AGENTS_DIR,
    web=False,
)

if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
