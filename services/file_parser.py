"""
Извлечение СЫРОГО текста из файла сметы (Excel/Word/PDF).

ВАЖНО: этот модуль больше НЕ пытается угадывать структуру (где название,
где количество, где цена) — такие эвристики оказались хрупкими (например,
путали название материала "Цемент М500" с числом из-за цифр в названии).
Разбор структуры теперь делает ИИ (см. services/ai_service.py —
analyze_smeta_text / analyze_smeta_image_bytes) — он справляется с этим
надёжнее любых самописных правил.

Код здесь отвечает только за то, что ИИ не может сделать сам: физически
прочитать байты Excel/Word/PDF и вытащить из них текст. Дальше текст (или
сам файл, если это фото/скан) уходит на разбор в ИИ.
"""
import io


def extract_text_excel(file_bytes: bytes) -> str:
    """Простая построчная выгрузка содержимого таблицы — без интерпретации,
    что где означает. Формат каждой строки: 'ячейка1 | ячейка2 | ...'."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    lines = []
    for sheet in wb.worksheets:
        for row in sheet.iter_rows(values_only=True):
            cells = [str(c).strip() for c in row if c is not None and str(c).strip() != ""]
            if cells:
                lines.append(" | ".join(cells))
    return "\n".join(lines)


def extract_text_docx(file_bytes: bytes) -> str:
    """Построчная выгрузка текста из таблиц Word, плюс обычные абзацы —
    на случай, если смета оформлена не таблицей, а просто текстом."""
    import docx
    document = docx.Document(io.BytesIO(file_bytes))
    lines = []
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                lines.append(" | ".join(cells))
    for para in document.paragraphs:
        if para.text.strip():
            lines.append(para.text.strip())
    return "\n".join(lines)


def extract_text_pdf(file_bytes: bytes) -> dict:
    """
    Пробуем вытащить текст напрямую (если PDF "живой", не скан).

    Возвращает:
        {"status": "text", "text": "..."} — текст успешно извлечён
        {"status": "needs_vision"} — текста почти нет, вероятно это скан;
            вызывающий код должен попросить прислать вместо PDF фото
            (сканы мы через Claude не обрабатываем, только настоящие фото)
    """
    try:
        import pdfplumber
        text_chunks = []
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for page in pdf.pages:
                text_chunks.append(page.extract_text() or "")
    except Exception as e:
        return {"status": "needs_vision", "error": str(e)}

    full_text = "\n".join(text_chunks).strip()
    if len(full_text) < 30:
        return {"status": "needs_vision"}
    return {"status": "text", "text": full_text}
