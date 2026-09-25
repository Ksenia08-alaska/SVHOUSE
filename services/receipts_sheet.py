import os
import gspread
from google.oauth2.service_account import Credentials
from django.utils import timezone

SHEET_NAME = "Чеки и расходы SV House"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]

RECEIPTS_TAB = "Чеки"
INVOICES_TAB = "Счета"

RECEIPTS_HEADERS = ["Дата", "Объект", "Материал/расход", "Сумма (BYN)", "Кто внёс", "Фото/ссылка чека"]
INVOICES_HEADERS = ["Дата", "Объект", "Поставщик", "Номер документа", "Сумма (BYN)", "Статус", "Кто внёс", "Фото/ссылка счёта"]


def _get_spreadsheet():
    creds_path = os.path.join(os.getcwd(), "credentials.json")
    if not os.path.exists(creds_path):
        raise FileNotFoundError("credentials.json не найден")

    creds = Credentials.from_service_account_file(creds_path, scopes=SCOPES)
    client = gspread.authorize(creds)
    return client.open(SHEET_NAME)


def _get_or_create_tab(spreadsheet, tab_name, headers):
    try:
        sheet = spreadsheet.worksheet(tab_name)
    except gspread.WorksheetNotFound:
        sheet = spreadsheet.add_worksheet(title=tab_name, rows=1000, cols=len(headers))
        sheet.append_row(headers)
        return sheet

    existing = sheet.get_all_values()
    if not existing:
        sheet.append_row(headers)
    return sheet


def append_receipt_row(project_name: str, material_name: str, amount: float, entered_by: str, file_url: str | None, is_image: bool = False):
    spreadsheet = _get_spreadsheet()
    sheet = _get_or_create_tab(spreadsheet, RECEIPTS_TAB, RECEIPTS_HEADERS)
    now = timezone.localtime(timezone.now()).strftime("%d.%m.%Y %H:%M")
    file_cell = f'=IMAGE("{file_url}")' if (file_url and is_image) else (file_url or "")
    sheet.append_row([
        now,
        project_name,
        material_name,
        amount,
        entered_by,
        file_cell,
    ], value_input_option="USER_ENTERED")
    print(f"[ReceiptsSheet] Добавлена строка чека: {material_name} — {amount} BYN ({project_name})")


def append_invoice_row(project_name: str, supplier_name: str, doc_no: str, amount: float, status: str, entered_by: str, file_url: str | None, is_image: bool = False):
    spreadsheet = _get_spreadsheet()
    sheet = _get_or_create_tab(spreadsheet, INVOICES_TAB, INVOICES_HEADERS)
    now = timezone.localtime(timezone.now()).strftime("%d.%m.%Y %H:%M")
    file_cell = f'=IMAGE("{file_url}")' if (file_url and is_image) else (file_url or "")
    sheet.append_row([
        now,
        project_name,
        supplier_name,
        doc_no or "",
        amount,
        status,
        entered_by,
        file_cell,
    ], value_input_option="USER_ENTERED")
    print(f"[ReceiptsSheet] Добавлена строка счёта: {supplier_name} — {amount} BYN ({project_name})")
