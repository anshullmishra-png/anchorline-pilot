"""Vercel entry point: every route is served by the FastAPI app."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchorline.web import app  # noqa: E402,F401
