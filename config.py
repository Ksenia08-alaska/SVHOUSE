import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
OPENROUTER_API_KEY_MAIN = os.getenv("OPENROUTER_API_KEY_MAIN")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID")
WEB_APP_URL = os.getenv("WEB_APP_URL", "https://app.svhouse-api.by")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# ADMIN_ID может содержать один ID или несколько через запятую (например: 123456,987654)
_admin_raw = os.getenv("ADMIN_ID", "")
ADMIN_IDS = [x.strip() for x in _admin_raw.split(",") if x.strip()]

DATABASE_URL = os.getenv("DATABASE_URL")


if not BOT_TOKEN or not OPENROUTER_API_KEY or not GOOGLE_SHEET_ID:
    raise ValueError("Не хватает переменных в .env файле.")
