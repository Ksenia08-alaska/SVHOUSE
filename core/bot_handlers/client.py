import asyncio
from aiogram import Router, F, types
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton

from core.models import User, ProjectMember, SmetaUpload
from core.bot_keyboards import webapp_menu_keyboard, client_main_keyboard
from services.ai_service import clean_for_telegram

router = Router()


class SmetaCheck(StatesGroup):
    waiting_for_file = State()
    chatting = State()  # НОВОЕ: продолжение диалога после первого анализа


def _cancel_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Отмена")]], resize_keyboard=True)


def _smeta_chat_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="🔙 Назад")]], resize_keyboard=True)


def _split_telegram_message(text: str, max_len: int = 3900) -> list:
    """
    У Telegram жёсткий лимит — 4096 символов на одно сообщение. Если
    отправить текст длиннее без разбивки, Telegram просто ОТКЛОНИТ
    отправку целиком (не обрежет и не разобьёт сам). Режем по границам
    строк, чтобы не рвать слова и структуру разбора посередине; берём
    запас (3900, не 4096), чтобы точно не упереться в лимит.
    """
    if len(text) <= max_len:
        return [text]

    chunks = []
    current = ""
    for line in text.split("\n"):
        while len(line) > max_len:
            chunks.append(line[:max_len])
            line = line[max_len:]

        candidate = current + "\n" + line if current else line
        if len(candidate) > max_len:
            if current:
                chunks.append(current)
            current = line
        else:
            current = candidate

    if current:
        chunks.append(current)
    return chunks


async def _get_client(tg_id: int):
    return await User.objects.filter(
        telegram_user_id=tg_id, role="client"
    ).select_related('active_project').afirst()


async def _client_keyboard_for(user: User):
    """Пересобирает клавиатуру клиента с актуальным флагом сметы."""
    has_smeta = await ProjectMember.objects.filter(user=user, smeta_enabled=True).aexists()
    return client_main_keyboard(show_smeta_check=has_smeta)


@router.message(F.text == "\U0001F3E0 Личный кабинет")
async def client_open_cabinet(message: types.Message):
    user = await _get_client(message.from_user.id)
    if not user:
        await message.answer("Доступ ограничен. Функция только для клиента.")
        return

    await message.answer(
        "Открываю ваш личный кабинет — готовность, фото, задачи и бюджет по объекту 👇",
        reply_markup=webapp_menu_keyboard(screen="cabinet")
    )


# =========================================================================
# ПРОВЕРКА СМЕТЫ — теперь с сохранением и продолжением диалога:
# 1. Первый вход — просим файл, ИИ анализирует, сохраняем результат в базу
# 2. Повторный вход (если уже есть проанализированная смета) — сразу можно
#    спросить что угодно по ней, без повторной загрузки файла
# 3. Диалог не закрывается после одного ответа — выход по кнопке "🔙 Назад"
# =========================================================================

@router.message(StateFilter(SmetaCheck), F.text == "❌ Отмена")
async def cancel_smeta_check(message: types.Message, state: FSMContext):
    await state.clear()
    user = await _get_client(message.from_user.id)
    kb = await _client_keyboard_for(user) if user else None
    await message.answer("Отменено.", reply_markup=kb)


@router.message(F.text == "\U0001F4CB Проверка сметы")
async def start_smeta_check(message: types.Message, state: FSMContext):
    user = await _get_client(message.from_user.id)
    if not user:
        await message.answer("Доступ ограничен. Функция только для клиента.")
        return

    has_smeta = await ProjectMember.objects.filter(user=user, smeta_enabled=True).aexists()
    if not has_smeta:
        await message.answer("Эта функция пока не открыта для вас — обратитесь к менеджеру.")
        return

    # НОВОЕ: если у клиента уже есть проанализированная смета — не просим
    # загружать заново, сразу предлагаем продолжить разговор по ней.
    existing = await SmetaUpload.objects.filter(uploaded_by=user, status="processed").order_by('-analyzed_at').afirst()
    if existing:
        await state.update_data(smeta_upload_id=existing.id)
        await state.set_state(SmetaCheck.chatting)
        await message.answer(
            f"У вас уже есть проанализированная смета «{existing.original_name or 'без названия'}» "
            f"(от {existing.analyzed_at.strftime('%d.%m.%Y')}).\n\n"
            "Можете спросить что угодно по ней — например «где лучше сэкономить, бюджет "
            "поджимает» — или пришлите новый файл, чтобы заменить её.",
            reply_markup=_smeta_chat_kb()
        )
        return

    await state.set_state(SmetaCheck.waiting_for_file)
    await message.answer(
        "📋 Проверка сметы\n\n"
        "Отправьте смету в любом удобном формате:\n"
        "• фото\n"
        "• PDF\n"
        "• Excel (.xlsx, .xls)\n"
        "• Word (.docx)\n\n"
        "ИИ разберёт вашу смету, сверит с нашими поставщиками (где есть данные) "
        "и подскажет, где могут быть переплаты и где можно купить дешевле, "
        "не теряя в качестве.",
        reply_markup=_cancel_kb()
    )


async def _safe_background_task(coro, message: types.Message):
    """
    НОВОЕ: гарантия для фоновых задач (asyncio.create_task) — если внутри
    произойдёт ЛЮБАЯ необработанная ошибка, она раньше просто "проглатывалась"
    молча (fire-and-forget без try/except снаружи означает, что исключение
    некому поймать) — пользователь не получал вообще никакого ответа, даже
    сообщения об ошибке. Теперь в любом случае приходит хотя бы уведомление,
    что что-то пошло не так, вместо полной тишины.
    """
    try:
        await coro
    except Exception as e:
        print(f"[Client] Необработанная ошибка в фоновой задаче: {e}")
        try:
            await message.answer("⚠️ Произошла ошибка при обработке — попробуйте ещё раз.")
        except Exception:
            pass


async def _process_smeta_file(message: types.Message, state: FSMContext, user):
    """Общая логика разбора и сохранения файла — используется и при первой
    загрузке, и когда клиент присылает новый файл прямо из чата (заменяя
    старую смету)."""
    from services.file_parser import extract_text_excel, extract_text_docx, extract_text_pdf
    from services.ai_service import analyze_smeta_document

    if message.photo:
        file_id = message.photo[-1].file_id
        kind = "photo"
        filename = "photo.jpg"
    else:
        doc = message.document
        file_id = doc.file_id
        filename = doc.file_name or ""
        lower = filename.lower()
        if lower.endswith((".xlsx", ".xls")):
            kind = "excel"
        elif lower.endswith(".docx"):
            kind = "docx"
        elif lower.endswith(".pdf"):
            kind = "pdf"
        elif lower.endswith((".jpg", ".jpeg", ".png")):
            kind = "photo"
        else:
            await message.answer(
                "Такой формат не подходит 😔 Пришлите, пожалуйста, фото, PDF, "
                "Excel (.xlsx/.xls) или Word (.docx)."
            )
            return False

    tg_file = await message.bot.get_file(file_id)
    file_bytes_io = await message.bot.download_file(tg_file.file_path)
    file_bytes = file_bytes_io.read()

    await message.answer("⏳ ИИ анализирует смету, это может занять минуту...")

    raw_text = None
    if kind == "excel":
        raw_text = extract_text_excel(file_bytes)
        summary = await analyze_smeta_document(raw_text=raw_text)
    elif kind == "docx":
        raw_text = extract_text_docx(file_bytes)
        summary = await analyze_smeta_document(raw_text=raw_text)
    elif kind == "pdf":
        pdf_result = extract_text_pdf(file_bytes)
        if pdf_result["status"] == "text":
            raw_text = pdf_result["text"]
            summary = await analyze_smeta_document(raw_text=raw_text)
        else:
            kb = await _client_keyboard_for(user)
            await state.clear()
            await message.answer(
                "Похоже, это скан без текстового слоя. Пришлите, пожалуйста, "
                "фото страниц вместо PDF.",
                reply_markup=kb
            )
            return False
    else:  # photo
        raw_text = "[смета прислана фото/сканом — исходный текст недоступен для последующих вопросов]"
        summary = await analyze_smeta_document(file_bytes=file_bytes, mime_type="image/jpeg")

    if summary is None:
        kb = await _client_keyboard_for(user)
        await state.clear()
        await message.answer(
            "⚠️ ИИ временно недоступен, попробуйте прислать смету ещё раз чуть позже.",
            reply_markup=kb
        )
        return False

    # НОВОЕ: реально сохраняем — файл, исходный текст и разбор — чтобы
    # можно было вернуться и спросить ещё раз позже, без повторной загрузки.
    from django.utils import timezone
    from services.telegram_files import download_telegram_photo

    upload = await SmetaUpload.objects.acreate(
        project=user.active_project,
        uploaded_by=user,
        original_name=filename,
        status="processed",
        analysis_summary=summary,
        raw_extracted_text=raw_text,
        analyzed_at=timezone.now(),
    )
    try:
        upload.file = await download_telegram_photo(message.bot, file_id, filename_prefix=f"smeta_{upload.id}")
        await upload.asave()
    except Exception as e:
        print(f"[Client] Не удалось скачать файл сметы в постоянное хранилище: {e}")

    await state.update_data(smeta_upload_id=upload.id)
    await state.set_state(SmetaCheck.chatting)

    kb = _smeta_chat_kb()
    full_text = f"📋 РАЗБОР СМЕТЫ\n\n{clean_for_telegram(summary)}"
    chunks = _split_telegram_message(full_text)
    for i, chunk in enumerate(chunks):
        is_last = (i == len(chunks) - 1)
        await message.answer(chunk, reply_markup=kb if is_last else None)

    # НОВОЕ: предложение "составить идеальную смету" теперь вплетено прямо
    # в текст разбора от ИИ (см. промпт) — естественным вопросом в конце,
    # не отдельным сообщением с кнопкой. Здесь просто запоминаем, что
    # предложение было сделано, чтобы согласие свободным текстом ("да",
    # "составь мне смету") сработало даже спустя время.
    upload.ideal_smeta_offered = True
    await upload.asave()

    await message.answer(
        "Можете задать уточняющий вопрос по этой смете, или ответить на вопрос выше — "
        "или нажмите «🔙 Назад», чтобы выйти.",
        reply_markup=kb
    )
    return True


@router.message(SmetaCheck.waiting_for_file, F.photo | F.document)
async def process_smeta_check_file(message: types.Message, state: FSMContext):
    user = await _get_client(message.from_user.id)
    # НОВОЕ: запускаем как фоновую задачу, не дожидаясь её здесь — иначе
    # пока идёт долгий реальный поиск цен, бот не мог обработать даже
    # "Назад"/"Отмена" от того же человека (Telegram обрабатывает
    # сообщения одного человека по очереди, а не параллельно).
    asyncio.create_task(_safe_background_task(_process_smeta_file(message, state, user), message))


@router.message(SmetaCheck.waiting_for_file)
async def process_smeta_check_wrong_type(message: types.Message, state: FSMContext):
    await message.answer(
        "Пришлите, пожалуйста, файл — фото, PDF, Excel или Word, не текст.",
        reply_markup=_cancel_kb()
    )


# ── Режим диалога после первого анализа ──

@router.message(SmetaCheck.chatting, F.text == "🔙 Назад")
async def exit_smeta_chat(message: types.Message, state: FSMContext):
    await state.clear()
    user = await _get_client(message.from_user.id)
    kb = await _client_keyboard_for(user) if user else None
    await message.answer("Вышли из проверки сметы.", reply_markup=kb)


@router.message(SmetaCheck.chatting, F.photo | F.document)
async def process_new_smeta_in_chat(message: types.Message, state: FSMContext):
    """Клиент прислал новый файл прямо из чата — заменяем смету."""
    user = await _get_client(message.from_user.id)
    # НОВОЕ: запускаем как фоновую задачу, не дожидаясь её здесь — иначе
    # пока идёт долгий реальный поиск цен, бот не мог обработать даже
    # "Назад"/"Отмена" от того же человека (Telegram обрабатывает
    # сообщения одного человека по очереди, а не параллельно).
    asyncio.create_task(_safe_background_task(_process_smeta_file(message, state, user), message))


@router.message(SmetaCheck.chatting)
async def process_smeta_followup_question(message: types.Message, state: FSMContext):
    from services.ai_service import answer_smeta_followup_question, classify_smeta_intent

    data = await state.get_data()
    upload = await SmetaUpload.objects.filter(id=data.get("smeta_upload_id")).afirst()
    if not upload:
        await state.clear()
        user = await _get_client(message.from_user.id)
        kb = await _client_keyboard_for(user) if user else None
        await message.answer("Смета не найдена — загрузите заново через «📋 Проверка сметы».", reply_markup=kb)
        return

    # НОВОЕ: если предложение "составить идеальную смету" уже делалось
    # (даже давно) — проверяем, не является ли это сообщение согласием на
    # него, свободным текстом, прежде чем отвечать как на обычный вопрос.
    if upload.ideal_smeta_offered:
        intent = await classify_smeta_intent(message.text)
        if intent == "accept":
            await message.answer("Хорошо, это может занять около минуты...")
            asyncio.create_task(_safe_background_task(_generate_and_send_ideal_smeta(message, upload), message))
            return
        # "decline" или "other" — просто продолжаем как обычный вопрос,
        # предложение не блокирует дальнейший разговор.

    await message.answer("⏳ Анализирую...")
    answer = await answer_smeta_followup_question(
        upload.raw_extracted_text or "", upload.analysis_summary or "", message.text
    )

    kb = _smeta_chat_kb()
    if answer is None:
        await message.answer("⚠️ ИИ временно недоступен, попробуйте ещё раз чуть позже.", reply_markup=kb)
        return

    chunks = _split_telegram_message(clean_for_telegram(answer))
    for i, chunk in enumerate(chunks):
        is_last = (i == len(chunks) - 1)
        await message.answer(chunk, reply_markup=kb if is_last else None)


async def _generate_and_send_ideal_smeta(message: types.Message, upload):
    """
    ИЗМЕНЕНО: раньше сами извлекали позиции и сами ходили в свой сервис
    поиска по каждой (тяжёлый конвейер, нагружал сервер). Теперь ИИ ищет
    цены сам через встроенный веб-поиск — не наш сервер, а сторона
    OpenRouter. ИИ не создаёт сам файл (это не в его силах), только
    структурированные данные — настоящий Excel собирает код
    (services/ai_service.py:build_ideal_smeta_excel).
    """
    import os
    import tempfile
    from services.ai_service import generate_ideal_smeta, build_ideal_smeta_excel

    result = await generate_ideal_smeta(upload.raw_extracted_text or "", upload.analysis_summary or "")

    if result["status"] != "ok":
        await message.answer("⚠️ Не удалось составить идеальную смету — попробуйте ещё раз чуть позже.")
        return

    with tempfile.TemporaryDirectory() as tmp_dir:
        file_path = os.path.join(tmp_dir, "Идеальная_смета.xlsx")
        build_ideal_smeta_excel(result, file_path)

        savings = result["total_original"] - result["total_suggested"]
        caption = (
            f"Идеальная смета готова.\n\n"
            f"Было: {result['total_original']:.2f} BYN\n"
            f"Стало: {result['total_suggested']:.2f} BYN\n"
            f"Экономия: {savings:.2f} BYN"
        )
        document = types.FSInputFile(file_path)
        await message.answer_document(document, caption=caption)
