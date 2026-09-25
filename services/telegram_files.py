"""
Общая утилита: скачивает фото с серверов Telegram и возвращает готовый
Django-файл для сохранения в ImageField/FileField.

ЗАЧЕМ: хранить только telegram_file_id недостаточно надёжно для важных
данных (паспорт мастера, фото отчётов) — Telegram не даёт официальной
гарантии, что file_id будет действовать вечно. Эта функция скачивает
реальные байты один раз при получении и сохраняет их у нас на сервере —
дальше файл не зависит от Telegram вообще.
"""
from django.core.files.base import ContentFile


async def download_telegram_photo(bot, file_id: str, filename_prefix: str = "photo") -> ContentFile:
    """
    Скачивает фото по telegram_file_id и возвращает ContentFile, готовый
    для присвоения полю ImageField (например: `obj.image = await
    download_telegram_photo(bot, file_id); await obj.asave()`).

    Поднимает исключение, если не удалось скачать — вызывающий код должен
    сам решить, что делать при сбое (обычно: сохранить хотя бы
    telegram_file_id и продолжить, не блокируя основной сценарий).
    """
    tg_file = await bot.get_file(file_id)
    file_bytes_io = await bot.download_file(tg_file.file_path)
    file_bytes = file_bytes_io.read()

    ext = tg_file.file_path.rsplit(".", 1)[-1] if "." in tg_file.file_path else "jpg"
    filename = f"{filename_prefix}.{ext}"

    return ContentFile(file_bytes, name=filename)
