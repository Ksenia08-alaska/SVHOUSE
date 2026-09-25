import os
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime
 
# Название листа в Google Таблице
SHEET_NAME = "Пользователи SV House"
 
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]
 
# Заголовки столбцов
HEADERS = ["Telegram ID", "Username", "Имя", "Телефон", "Адрес объекта", "Дата регистрации", "Дата обновления"]
 
 
def _get_sheet():
    """Подключается к Google Sheets и возвращает лист пользователей."""
    creds_path = os.path.join(os.getcwd(), "credentials.json")
    if not os.path.exists(creds_path):
        raise FileNotFoundError("credentials.json не найден")
 
    creds = Credentials.from_service_account_file(creds_path, scopes=SCOPES)
    client = gspread.authorize(creds)
 
    try:
        spreadsheet = client.open(SHEET_NAME)
    except gspread.SpreadsheetNotFound:
        # Создаём таблицу если не существует
        spreadsheet = client.create(SHEET_NAME)
        print(f"[UserManager] Создана новая таблица: '{SHEET_NAME}'")
 
    sheet = spreadsheet.sheet1
 
    # Если таблица пустая — добавляем заголовки
    existing = sheet.get_all_values()
    if not existing:
        sheet.append_row(HEADERS)
        print("[UserManager] Добавлены заголовки в таблицу")
 
    return sheet
 
 
def save_or_update_user(tg_id: str, username: str, name: str, phone: str, address: str) -> str:
    """
    Сохраняет нового пользователя или обновляет данные существующего.
    Поиск по Telegram ID.
    Возвращает 'created' или 'updated'.
    """
    try:
        sheet = _get_sheet()
        all_rows = sheet.get_all_values()
 
        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        tg_id_str = str(tg_id)
 
        # Ищем строку с этим Telegram ID (первый столбец, пропускаем заголовок)
        for i, row in enumerate(all_rows[1:], start=2):  # i — номер строки в таблице (с 1)
            if row and str(row[0]) == tg_id_str:
                # Пользователь найден — обновляем его данные
                sheet.update(f"A{i}:G{i}", [[
                    tg_id_str,
                    username or "",
                    name,
                    phone,
                    address,
                    row[5] if len(row) > 5 else now,  # дата регистрации не меняется
                    now  # дата обновления
                ]])
                print(f"[UserManager] Обновлён пользователь tg_id={tg_id_str}, имя={name}")
                return "updated"
 
        # Пользователь не найден — добавляем новую строку
        sheet.append_row([tg_id_str, username or "", name, phone, address, now, now])
        print(f"[UserManager] Добавлен новый пользователь tg_id={tg_id_str}, имя={name}")
        return "created"
 
    except Exception as e:
        print(f"[UserManager] Ошибка при сохранении пользователя: {e}")
        raise
 
 
def get_user(tg_id: str) -> dict | None:
    """
    Загружает данные пользователя по Telegram ID.
    Возвращает словарь с данными или None если не найден.
    """
    try:
        sheet = _get_sheet()
        all_rows = sheet.get_all_values()
        tg_id_str = str(tg_id)
 
        for row in all_rows[1:]:
            if row and str(row[0]) == tg_id_str:
                return {
                    "tg_id": row[0] if len(row) > 0 else "",
                    "username": row[1] if len(row) > 1 else "",
                    "name": row[2] if len(row) > 2 else "",
                    "phone": row[3] if len(row) > 3 else "",
                    "address": row[4] if len(row) > 4 else "",
                    "registered_at": row[5] if len(row) > 5 else "",
                    "updated_at": row[6] if len(row) > 6 else "",
                }
 
        return None
 
    except Exception as e:
        print(f"[UserManager] Ошибка при загрузке пользователя: {e}")
        return None