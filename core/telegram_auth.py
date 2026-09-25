import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

from config import BOT_TOKEN


def verify_telegram_init_data(init_data: str, max_age_seconds: int = 86400) -> dict | None:
    """
    Проверяет initData, которую Telegram передаёт в Mini App (Telegram.WebApp.initData).
    Подделать её без BOT_TOKEN невозможно — секрет знает только наш сервер.
    Возвращает распарсенные данные (включая user), если подпись верна и не просрочена.
    Иначе — None.
    """
    if not init_data:
        return None

    try:
        parsed = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return None

    received_hash = parsed.pop('hash', None)
    if not received_hash:
        return None

    data_check_string = '\n'.join(f"{k}={v}" for k, v in sorted(parsed.items()))

    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        return None  # подпись не совпала — данные подделаны или это не Telegram

    auth_date = int(parsed.get('auth_date', 0))
    if time.time() - auth_date > max_age_seconds:
        return None  # ссылка слишком старая, просим переоткрыть через бота

    if 'user' in parsed:
        parsed['user'] = json.loads(parsed['user'])

    return parsed