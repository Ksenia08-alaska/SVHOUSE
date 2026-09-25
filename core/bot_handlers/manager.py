import asyncio
from aiogram import Router, F, types
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton
from django.db.models import Sum

from core.models import User, Project, Task, Invoice, Alert, ClientMessage, SmetaUpload, Phase, ProjectMember
from core.bot_keyboards import manager_webapp_keyboard, manager_main_keyboard
from services.ai_service import generate_project_summary, clean_for_telegram

router = Router()


async def _get_manager(tg_id: int):
    user = await User.objects.filter(telegram_user_id=tg_id).afirst()
    if not user or user.role != "manager":
        return None, "Доступ ограничен. Функция только для менеджеров и владельца."
    return user, None


@router.message(F.text == "\U0001F4B0 Финансы")
async def show_finance_summary(message: types.Message):
    user, error = await _get_manager(message.from_user.id)
    if error:
        await message.answer(error)
        return

    lines = []
    async for project in Project.objects.filter(status="active"):
        spent_agg = await Invoice.objects.filter(
            project=project, status__in=["verified", "approved_for_payment", "paid"]
        ).aaggregate(Sum("total_amount"))
        spent = float(spent_agg["total_amount__sum"] or 0)
        budget = float(project.budget_total or 0)
        pct = round(spent / budget * 100, 1) if budget else 0
        over_label = " ⚠️ превышение!" if pct > 100 else ""
        lines.append(
            f"\U0001F3D7 {project.name}\n"
            f"Смета: {budget:,.0f} BYN · Факт: {spent:,.0f} BYN ({pct}%){over_label}"
        )

    if not lines:
        await message.answer("Активных объектов пока нет.")
        return

    await message.answer("\U0001F4B0 ФИНАНСЫ ПО ОБЪЕКТАМ\n\n" + "\n\n".join(lines))


# =========================================================================
# ОТКРЫТЬ MINI APP — раньше кнопка была в клавиатуре, но обработчика для
# неё не существовало вообще, поэтому нажатие ничего не делало.
# =========================================================================

@router.message(F.text == "\U0001F5A5 Кабинет менеджера")
async def open_manager_webapp(message: types.Message):
    user, error = await _get_manager(message.from_user.id)
    if error:
        await message.answer(error)
        return

    await message.answer(
        "Открывайте кабинет менеджера — объекты, алерты, команда, финансы, фото и чат с ИИ:",
        reply_markup=manager_webapp_keyboard()
    )


# =========================================================================
# СВОДКА ПО ВСЕМ ОБЪЕКТАМ — менеджер видит ВСЕ объекты компании сразу
# (не только свои — у менеджера нет персональной привязки к объекту, как
# у рабочего/бригадира, это уже так решено в common.py).
# =========================================================================

@router.message(F.text == "\U0001F4C8 Сводка по всем объектам")
async def show_portfolio_summary(message: types.Message):
    user, error = await _get_manager(message.from_user.id)
    if error:
        await message.answer(error)
        return

    projects = []
    async for p in Project.objects.filter(status="active"):
        projects.append(p)

    if not projects:
        await message.answer("Активных объектов пока нет.")
        return

    await message.answer("⏳ Формирую сводку по всем объектам...")

    blocks = []
    for project in projects:
        total = await Task.objects.filter(project=project).acount()
        done = await Task.objects.filter(project=project, status="done").acount()
        spent_agg = await Invoice.objects.filter(
            project=project, status__in=["verified", "approved_for_payment", "paid"]
        ).aaggregate(Sum("total_amount"))
        spent = float(spent_agg["total_amount__sum"] or 0)
        active_problems = await Alert.objects.filter(project=project, status="active").acount()

        stats = {
            "project_name": project.name,
            "readiness_pct": int(done / total * 100) if total else 0,
            "tasks_done": done,
            "tasks_total": total,
            "budget_total": float(project.budget_total or 0),
            "spent": spent,
            "active_problems": active_problems,
        }

        summary = clean_for_telegram(await generate_project_summary(stats))
        if summary is None:
            summary = (
                f"• Готовность: {stats['readiness_pct']}%\n"
                f"• Потрачено: {spent:.0f} из {stats['budget_total']:.0f} BYN\n"
                f"• Активных проблем: {active_problems}"
            )
        blocks.append(f"\U0001F3D7 {project.name}\n{summary}")

    full_text = "\n\n".join(blocks)
    await message.answer(f"\U0001F4C8 СВОДКА ПО ВСЕМ ОБЪЕКТАМ\n\n{full_text}")


# =========================================================================
# АКТИВНЫЕ АЛЕРТЫ — структурировано (счётчики → объекты с бейджами → детали),
# а не плоский список, чтобы не превращаться в кашу при большом числе проблем.
# =========================================================================

@router.message(F.text == "\U0001F514 Активные алерты")
async def show_alerts_overview(message: types.Message):
    user, error = await _get_manager(message.from_user.id)
    if error:
        await message.answer(error)
        return

    critical_count = await Alert.objects.filter(status="active", level__gte=2).acount()
    other_count = await Alert.objects.filter(status="active", level=1).acount()

    if critical_count == 0 and other_count == 0:
        await message.answer("\U0001F514 Активных алертов нет. Всё спокойно!")
        return

    # Группируем по объектам с количеством
    project_counts = {}
    async for alert in Alert.objects.filter(status="active").select_related('project'):
        project_counts.setdefault(alert.project, 0)
        project_counts[alert.project] += 1

    summary_line = f"\U0001F534 Критично: {critical_count} · \U0001F7E1 Важно: {other_count}"
    buttons = [
        [InlineKeyboardButton(text=f"{project.name} ({count})", callback_data=f"mgr_alerts_for:{project.id}")]
        for project, count in project_counts.items()
    ]
    await message.answer(
        f"\U0001F514 АКТИВНЫЕ АЛЕРТЫ\n\n{summary_line}\n\nПо каким объектам:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@router.callback_query(F.data.startswith("mgr_alerts_for:"))
async def show_project_alerts(callback: types.CallbackQuery):
    project_id = int(callback.data.split(":")[1])
    user, error = await _get_manager(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return

    project = await Project.objects.filter(id=project_id).afirst()
    if not project:
        await callback.answer("Объект не найден", show_alert=True)
        return

    await callback.answer()

    level_labels = {1: "\U0001F7E1 Важно", 2: "\U0001F534 Критично", 3: "\U0001F534 Критично"}
    lines = []
    async for alert in Alert.objects.filter(project=project, status="active").order_by('-level'):
        lines.append(f"{level_labels.get(alert.level, '')} — {alert.get_type_display()}\n{alert.description}")

    text = f"\U0001F3D7 {project.name}\n\n" + "\n\n".join(lines) if lines else f"По объекту «{project.name}» активных алертов нет."
    await callback.message.answer(text)


# =========================================================================
# СООБЩЕНИЯ ОТ КЛИЕНТОВ (новое) — сразу по всем объектам, с бейджами по
# объекту (тот же паттерн, что и "Активные алерты"). Ответ на конкретное
# сообщение — общий обработчик в common.py (см. reply_msg: там же).
# =========================================================================

@router.message(F.text == "\U0001F4E8 Сообщения от клиентов")
async def list_client_messages_manager(message: types.Message):
    user, error = await _get_manager(message.from_user.id)
    if error:
        await message.answer(error)
        return

    project_counts = {}
    async for m in ClientMessage.objects.filter(target_role="manager").exclude(status="replied").select_related('project'):
        project_counts.setdefault(m.project, 0)
        project_counts[m.project] += 1

    if not project_counts:
        await message.answer("Нет новых сообщений от клиентов.")
        return

    buttons = [
        [InlineKeyboardButton(text=f"{project.name} ({count})", callback_data=f"mgr_msgs_for:{project.id}")]
        for project, count in project_counts.items()
    ]
    await message.answer("Сообщения от клиентов по объектам:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("mgr_msgs_for:"))
async def show_project_messages_manager(callback: types.CallbackQuery):
    project_id = int(callback.data.split(":")[1])
    user, error = await _get_manager(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return

    await callback.answer()

    async for m in ClientMessage.objects.filter(
        project_id=project_id, target_role="manager"
    ).exclude(status="replied").select_related('client').order_by('-created_at'):
        related_label = " (по проблеме)" if m.related_alert_id else ""
        text = f"💬 От {m.client.first_name}{related_label}\n\n{m.text}"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Ответить", callback_data=f"reply_msg:{m.id}")]])
        await callback.message.answer(text, reply_markup=kb)
        if m.status == "unread":
            m.status = "read"
            await m.asave()


# =========================================================================
# ПРОВЕРКА СМЕТЫ — та же логика, что у клиента (сохранение + продолжение
# диалога), но менеджер сначала выбирает, к какому объекту относится
# смета — он не привязан к одному объекту жёстко, как клиент.
# =========================================================================

class SmetaCheckMgr(StatesGroup):
    waiting_for_file = State()
    chatting = State()


def _smeta_cancel_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Отмена")]], resize_keyboard=True)


def _smeta_chat_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="🔙 Назад")]], resize_keyboard=True)


def _split_telegram_message(text: str, max_len: int = 3900) -> list:
    """См. подробный комментарий в client.py — тот же принцип разбиения
    длинных ответов ИИ на части, безопасные для лимита Telegram."""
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


async def _get_manager_user(tg_id: int):
    return await User.objects.filter(telegram_user_id=tg_id, role="manager").afirst()


@router.message(StateFilter(SmetaCheckMgr), F.text == "❌ Отмена")
async def cancel_smeta_check_mgr(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=manager_main_keyboard())


@router.message(F.text == "\U0001F4CB Проверка сметы")
async def start_smeta_check_mgr(message: types.Message, state: FSMContext):
    user = await _get_manager_user(message.from_user.id)
    if not user:
        await message.answer("Доступ ограничен. Функция только для менеджера.")
        return

    projects = [p async for p in Project.objects.all().order_by('name')]
    if not projects:
        await message.answer("В системе пока нет ни одного объекта.")
        return

    buttons = [[InlineKeyboardButton(text=p.name, callback_data=f"mgr_smeta_proj:{p.id}")] for p in projects]
    await message.answer(
        "📋 Проверка сметы — для какого объекта?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@router.callback_query(F.data.startswith("mgr_smeta_proj:"))
async def choose_smeta_project_mgr(callback: types.CallbackQuery, state: FSMContext):
    project_id = int(callback.data.split(":")[1])
    user = await _get_manager_user(callback.from_user.id)
    if not user:
        await callback.answer("Доступ ограничен", show_alert=True)
        return

    project = await Project.objects.filter(id=project_id).afirst()
    if not project:
        await callback.answer("Объект не найден", show_alert=True)
        return

    await state.update_data(smeta_project_id=project_id)
    await callback.answer()

    # НОВОЕ: если по этому объекту уже есть проанализированная смета от
    # этого менеджера — сразу продолжаем диалог, без повторной загрузки.
    existing = await SmetaUpload.objects.filter(
        project_id=project_id, uploaded_by=user, status="processed"
    ).order_by('-analyzed_at').afirst()

    if existing:
        await state.update_data(smeta_upload_id=existing.id)
        await state.set_state(SmetaCheckMgr.chatting)
        await callback.message.answer(
            f"По объекту «{project.name}» уже есть проанализированная смета "
            f"«{existing.original_name or 'без названия'}» (от {existing.analyzed_at.strftime('%d.%m.%Y')}).\n\n"
            "Можете спросить что угодно по ней — или пришлите новый файл, чтобы заменить её.",
            reply_markup=_smeta_chat_kb()
        )
        return

    await state.set_state(SmetaCheckMgr.waiting_for_file)
    await callback.message.answer(
        f"Объект: {project.name}\n\n"
        "Отправьте смету в любом удобном формате:\n"
        "• фото\n• PDF\n• Excel (.xlsx, .xls)\n• Word (.docx)\n\n"
        "ИИ разберёт смету, сверит с нашими поставщиками и подскажет, где могут "
        "быть переплаты и где можно купить дешевле, не теряя в качестве.",
        reply_markup=_smeta_cancel_kb()
    )


async def _safe_background_task_mgr(coro, message: types.Message):
    """См. подробный комментарий в client.py — та же гарантия: фоновая
    задача никогда не должна падать полностью молча, без единого сообщения
    пользователю."""
    try:
        await coro
    except Exception as e:
        print(f"[Manager] Необработанная ошибка в фоновой задаче: {e}")
        try:
            await message.answer("⚠️ Произошла ошибка при обработке — попробуйте ещё раз.")
        except Exception:
            pass


async def _process_smeta_file_mgr(message: types.Message, state: FSMContext, user, project_id: int):
    from services.file_parser import extract_text_excel, extract_text_docx, extract_text_pdf
    from services.ai_service import analyze_smeta_document
    from django.utils import timezone
    from services.telegram_files import download_telegram_photo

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
            return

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
            await state.clear()
            await message.answer(
                "Похоже, это скан без текстового слоя. Пришлите, пожалуйста, "
                "фото страниц вместо PDF.",
                reply_markup=manager_main_keyboard()
            )
            return
    else:
        raw_text = "[смета прислана фото/сканом — исходный текст недоступен для последующих вопросов]"
        summary = await analyze_smeta_document(file_bytes=file_bytes, mime_type="image/jpeg")

    if summary is None:
        await state.clear()
        await message.answer(
            "⚠️ ИИ временно недоступен, попробуйте прислать смету ещё раз чуть позже.",
            reply_markup=manager_main_keyboard()
        )
        return

    upload = await SmetaUpload.objects.acreate(
        project_id=project_id,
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
        print(f"[Manager] Не удалось скачать файл сметы в постоянное хранилище: {e}")

    await state.update_data(smeta_upload_id=upload.id)
    await state.set_state(SmetaCheckMgr.chatting)

    kb = _smeta_chat_kb()
    full_text = f"📋 РАЗБОР СМЕТЫ\n\n{clean_for_telegram(summary)}"
    chunks = _split_telegram_message(full_text)
    for i, chunk in enumerate(chunks):
        is_last = (i == len(chunks) - 1)
        await message.answer(chunk, reply_markup=kb if is_last else None)

    # НОВОЕ: предложение "составить идеальную смету" теперь вплетено прямо
    # в текст разбора от ИИ — просто запоминаем, что оно было сделано.
    upload.ideal_smeta_offered = True
    await upload.asave()

    await message.answer(
        "Можете задать уточняющий вопрос по этой смете, или ответить на вопрос выше — "
        "или нажмите «🔙 Назад», чтобы выйти.",
        reply_markup=kb
    )


@router.message(SmetaCheckMgr.waiting_for_file, F.photo | F.document)
async def process_smeta_check_file_mgr(message: types.Message, state: FSMContext):
    user = await _get_manager_user(message.from_user.id)
    data = await state.get_data()
    # НОВОЕ: фоновая задача — см. подробный комментарий в client.py, та же
    # причина: долгий реальный поиск цен не должен блокировать "Назад"/
    # "Отмена" от того же человека.
    asyncio.create_task(_safe_background_task_mgr(_process_smeta_file_mgr(message, state, user, data["smeta_project_id"]), message))


@router.message(SmetaCheckMgr.waiting_for_file)
async def process_smeta_check_wrong_type_mgr(message: types.Message, state: FSMContext):
    await message.answer(
        "Пришлите, пожалуйста, файл — фото, PDF, Excel или Word, не текст.",
        reply_markup=_smeta_cancel_kb()
    )


@router.message(SmetaCheckMgr.chatting, F.text == "🔙 Назад")
async def exit_smeta_chat_mgr(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Вышли из проверки сметы.", reply_markup=manager_main_keyboard())


@router.message(SmetaCheckMgr.chatting, F.photo | F.document)
async def process_new_smeta_in_chat_mgr(message: types.Message, state: FSMContext):
    user = await _get_manager_user(message.from_user.id)
    data = await state.get_data()
    # НОВОЕ: фоновая задача — см. подробный комментарий в client.py, та же
    # причина: долгий реальный поиск цен не должен блокировать "Назад"/
    # "Отмена" от того же человека.
    asyncio.create_task(_safe_background_task_mgr(_process_smeta_file_mgr(message, state, user, data["smeta_project_id"]), message))


@router.message(SmetaCheckMgr.chatting)
async def process_smeta_followup_question_mgr(message: types.Message, state: FSMContext):
    from services.ai_service import answer_smeta_followup_question, classify_smeta_intent

    data = await state.get_data()
    upload = await SmetaUpload.objects.filter(id=data.get("smeta_upload_id")).afirst()
    if not upload:
        await state.clear()
        await message.answer("Смета не найдена — начните заново через «📋 Проверка сметы».", reply_markup=manager_main_keyboard())
        return

    if upload.ideal_smeta_offered:
        intent = await classify_smeta_intent(message.text)
        if intent == "accept":
            await message.answer("Хорошо, это может занять около минуты...")
            asyncio.create_task(_safe_background_task_mgr(_generate_and_send_ideal_smeta_mgr(message, upload), message))
            return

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


# =========================================================================
# ЗАГРУЗКА ПРОЕКТА — ИИ предлагает структуру объекта (новый или к
# существующему): этапы, задачи, и, если есть однозначное совпадение,
# исполнителей из реальных верифицированных мастеров. Ничего не создаётся
# в базе, пока менеджер явно не нажмёт "Подтвердить".
# =========================================================================

class ProjectUpload(StatesGroup):
    waiting_for_target = State()
    waiting_for_existing_project = State()
    waiting_for_document = State()
    reviewing_draft = State()
    waiting_for_revision = State()


def _project_review_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить", callback_data="pu_confirm")],
        [InlineKeyboardButton(text="✏️ Изменить", callback_data="pu_revise")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="pu_cancel")],
    ])


@router.message(F.text == "\U0001F4E5 Загрузить проект")
async def start_project_upload(message: types.Message, state: FSMContext):
    user = await _get_manager_user(message.from_user.id)
    if not user:
        await message.answer("Доступ ограничен. Функция только для менеджера/владельца.")
        return

    await state.set_state(ProjectUpload.waiting_for_target)
    await message.answer(
        "📥 Загрузка проекта\n\nЭто новый объект, или добавляем структуру к уже существующему?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🆕 Новый объект", callback_data="pu_target:new")],
            [InlineKeyboardButton(text="📂 Существующий объект", callback_data="pu_target:existing")],
        ])
    )


@router.callback_query(ProjectUpload.waiting_for_target, F.data == "pu_target:new")
async def project_upload_new(callback: types.CallbackQuery, state: FSMContext):
    await state.update_data(target_project_id=None)
    await state.set_state(ProjectUpload.waiting_for_document)
    await callback.answer()
    await callback.message.edit_text(
        "Пришлите документ или просто текстом опишите объект — что строим, какие есть детали. "
        "ИИ предложит разбивку на этапы и задачи."
    )
    await callback.message.answer("👇", reply_markup=_smeta_cancel_kb())


@router.callback_query(ProjectUpload.waiting_for_target, F.data == "pu_target:existing")
async def project_upload_existing_list(callback: types.CallbackQuery, state: FSMContext):
    projects = [p async for p in Project.objects.all().order_by('name')]
    if not projects:
        await callback.answer("В системе пока нет ни одного объекта", show_alert=True)
        return

    await state.set_state(ProjectUpload.waiting_for_existing_project)
    buttons = [[InlineKeyboardButton(text=p.name, callback_data=f"pu_proj:{p.id}")] for p in projects]
    await callback.answer()
    await callback.message.edit_text("К какому объекту добавляем структуру?", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(ProjectUpload.waiting_for_existing_project, F.data.startswith("pu_proj:"))
async def project_upload_existing_chosen(callback: types.CallbackQuery, state: FSMContext):
    project_id = int(callback.data.split(":")[1])
    await state.update_data(target_project_id=project_id)
    await state.set_state(ProjectUpload.waiting_for_document)
    await callback.answer()
    await callback.message.edit_text(
        "Пришлите документ или просто текстом опишите, что нужно добавить/спланировать по этому объекту."
    )
    await callback.message.answer("👇", reply_markup=_smeta_cancel_kb())


@router.message(StateFilter(ProjectUpload.waiting_for_target, ProjectUpload.waiting_for_existing_project, ProjectUpload.waiting_for_document, ProjectUpload.reviewing_draft, ProjectUpload.waiting_for_revision), F.text == "❌ Отмена")
async def cancel_project_upload(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=manager_main_keyboard())


async def _send_long_text(message: types.Message, text: str, reply_markup=None):
    limit = 3800
    if len(text) <= limit:
        await message.answer(text, reply_markup=reply_markup)
        return

    parts = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n\n", 0, limit)
        if split_at == -1:
            split_at = remaining.rfind("\n", 0, limit)
        if split_at == -1:
            split_at = limit
        parts.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    parts.append(remaining)

    for i, part in enumerate(parts):
        is_last = i == len(parts) - 1
        await message.answer(part, reply_markup=reply_markup if is_last else None)


async def _get_project_draft_from_input(message: types.Message):
    """Достаёт текст/фото из входящего сообщения и вызывает анализ ИИ."""
    from services.file_parser import extract_text_excel, extract_text_docx
    from services.ai_service import analyze_project_upload

    if message.photo:
        file_id = message.photo[-1].file_id
        tg_file = await message.bot.get_file(file_id)
        file_bytes_io = await message.bot.download_file(tg_file.file_path)
        return await analyze_project_upload(file_bytes=file_bytes_io.read(), mime_type="image/jpeg")

    if message.document:
        doc = message.document
        filename = (doc.file_name or "").lower()
        tg_file = await message.bot.get_file(doc.file_id)
        file_bytes_io = await message.bot.download_file(tg_file.file_path)
        file_bytes = file_bytes_io.read()

        if filename.endswith((".xlsx", ".xls")):
            return await analyze_project_upload(raw_text=extract_text_excel(file_bytes))
        elif filename.endswith(".docx"):
            return await analyze_project_upload(raw_text=extract_text_docx(file_bytes))
        elif filename.endswith(".pdf"):
            return await analyze_project_upload(pdf_bytes=file_bytes, pdf_filename=doc.file_name or "project.pdf")
        elif filename.endswith((".jpg", ".jpeg", ".png")):
            return await analyze_project_upload(file_bytes=file_bytes, mime_type="image/jpeg")
        else:
            return {"status": "failed", "draft": None, "wrong_format": True}

    # Просто текст
    return await analyze_project_upload(raw_text=message.text)


@router.message(ProjectUpload.waiting_for_document)
async def process_project_document(message: types.Message, state: FSMContext):
    from services.ai_service import render_project_draft_text

    await message.answer("⏳ ИИ анализирует и строит черновик структуры объекта...")
    result = await _get_project_draft_from_input(message)

    if result.get("wrong_format"):
        await message.answer("Такой формат не подходит. Пришлите фото, PDF, Excel, Word, или просто текстом.")
        return

    if result["status"] != "ok" or not result["draft"]:
        await state.clear()
        await message.answer("⚠️ Не удалось построить черновик — попробуйте описать подробнее.", reply_markup=manager_main_keyboard())
        return

    await state.update_data(draft=result["draft"])
    await state.set_state(ProjectUpload.reviewing_draft)

    text = render_project_draft_text(result["draft"])
    await _send_long_text(message, text, reply_markup=_project_review_kb())


@router.callback_query(ProjectUpload.reviewing_draft, F.data == "pu_cancel")
async def project_upload_cancel_review(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("Отменено, ничего не создано.", reply_markup=manager_main_keyboard())


@router.callback_query(ProjectUpload.reviewing_draft, F.data == "pu_revise")
async def project_upload_start_revise(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(ProjectUpload.waiting_for_revision)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        "Напишите, что конкретно изменить, добавить или поправить (в каком разделе и на что):",
        reply_markup=_smeta_cancel_kb()
    )


@router.message(ProjectUpload.waiting_for_revision)
async def process_project_revision(message: types.Message, state: FSMContext):
    from services.ai_service import revise_project_draft, render_project_draft_text

    data = await state.get_data()
    await message.answer("⏳ Вношу правки...")
    result = await revise_project_draft(data["draft"], message.text)

    if result["status"] != "ok" or not result["draft"]:
        await message.answer("⚠️ Не удалось внести правки, попробуйте сформулировать иначе.", reply_markup=_smeta_cancel_kb())
        return

    await state.update_data(draft=result["draft"])
    await state.set_state(ProjectUpload.reviewing_draft)

    text = render_project_draft_text(result["draft"])
    await _send_long_text(message, text, reply_markup=_project_review_kb())


@router.callback_query(ProjectUpload.reviewing_draft, F.data == "pu_confirm")
async def project_upload_confirm(callback: types.CallbackQuery, state: FSMContext):
    """
    Реальное создание записей в базе. Сопоставление предложенного ИИ имени
    исполнителя с реальным пользователем — ТОЛЬКО при однозначном
    совпадении (ровно один такой верифицированный мастер/бригадир).
    Если совпадений несколько или нет вовсе — задача остаётся без
    исполнителя, явно перечисляется в итоговом отчёте.
    """
    data = await state.get_data()
    draft = data["draft"]
    target_project_id = data.get("target_project_id")

    user = await _get_manager_user(callback.from_user.id)
    if not user:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)

    if target_project_id:
        project = await Project.objects.filter(id=target_project_id).afirst()
        if not project:
            await state.clear()
            await callback.message.answer("Объект не найден.", reply_markup=manager_main_keyboard())
            return
    else:
        project_name = draft.get("project_name") or "Новый объект (без названия)"
        project = await Project.objects.acreate(name=project_name, status="active")

    unassigned_tasks = []
    created_phases = 0
    created_tasks = 0

    for i, phase_data in enumerate(draft.get("phases", [])):
        phase = await Phase.objects.acreate(project=project, name=phase_data.get("name", f"Этап {i+1}"), sequence=i + 1)
        created_phases += 1

        for task_data in phase_data.get("tasks", []):
            task = await Task.objects.acreate(
                project=project,
                phase=phase,
                title=task_data.get("title", "Без названия"),
                description=task_data.get("description", ""),
                status="pending",
            )
            created_tasks += 1

            suggested_name = task_data.get("suggested_assignee")
            if suggested_name:
                # Однозначное совпадение — только если ровно ОДИН такой
                # верифицированный мастер/бригадир существует в системе.
                matches = [
                    u async for u in User.objects.filter(
                        role__in=["worker", "foreman"], verification__full_name__iexact=suggested_name.strip(),
                        verification__status="approved"
                    )
                ]
                if len(matches) == 1:
                    await task.assignees.aadd(matches[0])
                    # Заодно привязываем к объекту, если ещё не привязан
                    await ProjectMember.objects.aget_or_create(user=matches[0], project=project)
                else:
                    unassigned_tasks.append(task.title)
            else:
                unassigned_tasks.append(task.title)

    await state.clear()

    summary = (
        f"✅ Готово!\n\n"
        f"Объект: {project.name}\n"
        f"Создано этапов: {created_phases}\n"
        f"Создано задач: {created_tasks}\n"
    )
    if unassigned_tasks:
        summary += (
            f"\n⚠️ Без исполнителя ({len(unassigned_tasks)}) — назначьте вручную через «Назначить задачу»:\n"
            + "\n".join(f"• {t}" for t in unassigned_tasks[:15])
        )

    await callback.message.answer(summary, reply_markup=manager_main_keyboard())


async def _generate_and_send_ideal_smeta_mgr(message: types.Message, upload):
    """См. подробный комментарий в client.py — та же логика для менеджера.
    ИЗМЕНЕНО: используем встроенный веб-поиск модели вместо своего тяжёлого
    конвейера — не нагружает наш сервер."""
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
