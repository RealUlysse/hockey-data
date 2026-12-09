"""Configuration and paths."""

import os
from pathlib import Path

# Project root (src/hockey_data -> src -> repo)
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

# Data directories
DATA_DIR = Path(os.environ.get("HOCKEY_DATA_DIR", PROJECT_ROOT / "data"))
COOKIES_DIR = DATA_DIR / "cookies"
EXPORTS_DIR = DATA_DIR / "exports"
CACHE_DIR = DATA_DIR / "cache"
MODELS_DIR = DATA_DIR / "models"

# Storage
DB_PATH = Path(os.environ.get("HOCKEY_DB", DATA_DIR / "hockey.db"))

# Ensure directories exist
COOKIES_DIR.mkdir(parents=True, exist_ok=True)
EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)
MODELS_DIR.mkdir(parents=True, exist_ok=True)

# Cookie files
YAHOO_COOKIES = COOKIES_DIR / "yahoo.json"

# Yahoo URLs
YAHOO_FANTASY_BASE = "https://hockey.fantasysports.yahoo.com"
YAHOO_LOGIN_URL = "https://login.yahoo.com"
