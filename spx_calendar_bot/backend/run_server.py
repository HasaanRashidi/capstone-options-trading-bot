"""
Start the backend: API for the React frontend (+ serves the built frontend).

    python run_server.py               # http://127.0.0.1:8000
    python run_server.py --port 8080
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from spx_bot.api.server import serve       # noqa: E402
from spx_bot.app import setup_console_logging  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--quiet", action="store_true", help="do not print bot events in the terminal")
    a = ap.parse_args()
    setup_console_logging()
    if a.quiet:
        logging.getLogger("spx_bot").setLevel(logging.WARNING)
    serve(port=a.port)
