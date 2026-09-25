TRANSLATIONS = {
    "choose_language": {
        "ru": "Выберите язык / Choose language:",
        "en": "Выберите язык / Choose language:",
    },
    "welcome": {
        "ru": (
            "Привет, {name}!\n\n"
            "Добро пожаловать в систему SV House. 🏗️\n\n"
            "Подтвердите свой номер телефона, нажав на кнопку ниже:"
        ),
        "en": (
            "Hi, {name}!\n\n"
            "Welcome to the SV House system. 🏗️\n\n"
            "Please confirm your phone number by tapping the button below:"
        ),
    },
    "share_phone_btn": {
        "ru": "📱 Поделиться номером",
        "en": "📱 Share phone number",
    },
    "language_saved": {
        "ru": "Язык сохранён — русский.",
        "en": "Language saved — English.",
    },
}


def t(key: str, lang: str = "ru", **kwargs) -> str:
    entry = TRANSLATIONS.get(key)
    if not entry:
        return key
    text = entry.get(lang) or entry.get("ru") or key
    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text
