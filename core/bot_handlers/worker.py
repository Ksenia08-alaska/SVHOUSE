import asyncio
from aiogram import Router, F, types
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, 
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from django.utils import timezone

from core.models import User, Task, Phase, WorkReport, MediaAsset, ProjectMember, MaterialConsumption
from core.bot_keyboards import worker_main_keyboard, projects_selection_keyboard
from core.task_service import TaskService, TaskPermissionError

# НОВОЕ: блокировка на пользователя — защита от гонки состояний, когда
# Telegram присылает альбом (несколько фото) почти одновременно, и два
# обработчика читают/пишут список фото параллельно, теряя часть из них
# (обычно выживают первое и последнее — остальные "перетираются").
_photo_locks_per_user = {}

# ИИ: единый модуль по ролям (не путать с фильтром цен — тот отдельно)
from services.ai_service import check_report_text, analyze_worker_photo_report

router = Router()


class ReportWizard(StatesGroup):
    waiting_for_work_start = State()  # НОВОЕ: когда реально начал работу
    waiting_for_work_end = State()    # НОВОЕ: когда реально закончил работу
    waiting_for_text = State()
    waiting_for_hours = State()
    waiting_for_blocker = State()
    waiting_for_blocker_text = State()
    waiting_for_blocker_resolution = State()       # НОВОЕ: решена ли проблема
    waiting_for_blocker_resolution_text = State()  # НОВОЕ: как именно решена
    waiting_for_materials = State()
    waiting_for_photo = State()       # последний шаг — до 10 фото


class MaintenanceReportWizard(StatesGroup):
    waiting_for_photo = State()
    waiting_for_comment = State()


# ── Клавиатуры ──

def text_step_keyboard():
    """Используется на шагах, где ожидается свободный текст (текст отчёта, часы) —
    даёт возможность отменить мастер в любой момент."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True
    )

def blocker_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Нет, всё отлично"), KeyboardButton(text="Да, есть проблема")],
            [KeyboardButton(text="❌ Отмена")]
        ],
        resize_keyboard=True,
        one_time_keyboard=True
    )

def _photo_done_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="✅ Готово")],
            [KeyboardButton(text="❌ Отмена")]
        ],
        resize_keyboard=True
    )


def skip_materials_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Пропустить списание")],
            [KeyboardButton(text="❌ Отмена")]
        ],
        resize_keyboard=True,
        one_time_keyboard=True
    )


# ── Отмена мастера — работает на ЛЮБОМ шаге (текст или инлайн) ──

@router.message(StateFilter(ReportWizard), F.text == "❌ Отмена")
async def cancel_report_wizard_text(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Сдача отчёта отменена.", reply_markup=worker_main_keyboard())

@router.callback_query(StateFilter(ReportWizard), F.data == "cancel_wizard")
async def cancel_report_wizard_inline(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("Сдача отчёта отменена.", reply_markup=worker_main_keyboard())


# ─── Вывод задач ───
@router.message(F.text == "📋 Мои задачи")
async def show_worker_tasks(message: types.Message):
    tg_id = message.from_user.id
    user = await User.objects.filter(telegram_user_id=tg_id).select_related('active_project').afirst()
    
    if not user or user.role != "worker":
        await message.answer("Доступ ограничен. Эта команда только для строителей.")
        return

    if not user.active_project:
        # НОВОЕ: если объект не выбран, но рабочий привязан к нескольким —
        # сразу показываем кнопки выбора, а не просто просим переключиться.
        memberships = []
        async for member in ProjectMember.objects.filter(user=user).select_related('project'):
            memberships.append(member)

        if not memberships:
            await message.answer("Вы не привязаны ни к одному объекту. Обратитесь к менеджеру.")
            return

        if len(memberships) == 1:
            user.active_project = memberships[0].project
            await user.asave()
        else:
            await message.answer(
                "У вас несколько объектов — выберите, с каким работаем сейчас:",
                reply_markup=projects_selection_keyboard(memberships)
            )
            return

    tasks = []
    async for task in Task.objects.filter(assignees=user, project=user.active_project).exclude(status="done").select_related('project', 'phase'):
        tasks.append(task)
        
    if not tasks:
        await message.answer(f"У вас нет активных задач на объекте {user.active_project.name}!")
        return

    # ИЗМЕНЕНО: важности больше нет (все задачи равнозначны) — сортируем по
    # сроку сдачи, сначала те, что горят раньше всего (без срока — в конце).
    tasks.sort(key=lambda t: t.due_at or timezone.now() + timezone.timedelta(days=3650))

    await message.answer(f"Задачи в работе на объекте *{user.active_project.name}* (сначала горящие сроки):", parse_mode="Markdown")
    
    now = timezone.now()
    
    for task in tasks:
        is_overdue = False
        is_due_soon = False
        deadline_str = "Не задан"
        if task.due_at:
            deadline_str = task.due_at.strftime("%d.%m.%Y %H:%M")
            if task.due_at < now:
                is_overdue = True
            elif (task.due_at - now).total_seconds() <= 24 * 3600:
                is_due_soon = True

        start_str = task.planned_start_at.strftime("%d.%m.%Y %H:%M") if task.planned_start_at else None

        status_translations = {
            "pending": "Ожидает начала",
            "in_progress": "В работе",
            "rework": "На доработке",
            "ready_for_review": "На проверке у прораба"
        }
        task_status_ru = status_translations.get(task.status, task.status)

        if is_overdue:
            warning_label = "🚨 *ПРОСРОЧЕНО!* 🚨\n"
        elif is_due_soon:
            warning_label = "🔥 *Дедлайн скоро!*\n"
        else:
            warning_label = ""

        task_card = (
            f"{warning_label}"
            f"📌 *Задача №{task.id}: {task.title}*\n\n"
            f"🧱 *Этап:* {task.phase.name}\n"
            f"Описание: {task.description or 'Нет описания'}\n"
            + (f"Начало работы: {start_str}\n" if start_str else "")
            + f"Дедлайн: *{deadline_str}*\n"
            f"Прогресс: {task.progress_pct}%\n"
            f"Статус: {task_status_ru}\n"
        )
        
        buttons = []
        if task.status in ["pending", "rework"]:
            buttons.append([InlineKeyboardButton(text="Начать выполнение", callback_data=f"start_task:{task.id}")])
        elif task.status == "in_progress":
            buttons.append([InlineKeyboardButton(text="Сдать отчет", callback_data=f"report_task:{task.id}")])
            
        keyboard = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
        await message.answer(task_card, reply_markup=keyboard, parse_mode="Markdown")


# ─── Взятие задачи в работу ───
@router.callback_query(F.data.startswith("start_task:"))
async def process_start_task(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    tg_id = callback.from_user.id
    
    user = await User.objects.filter(telegram_user_id=tg_id).afirst()
    if not user:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    try:
        task = await TaskService.update_task_status(
            user_id=user.id, task_id=task_id, new_status="in_progress"
        )
    except TaskPermissionError as e:
        await callback.answer(e.message, show_alert=True)
        return

    # НОВОЕ: если у этапа этой задачи статус ещё "Ожидает начала" — переводим
    # в "В работе". Раньше это нигде не происходило автоматически, из-за
    # чего "Сдать этап" у рабочего никогда не находил свой этап, даже если
    # реальная работа по нему уже вовсю шла.
    phase = await Phase.objects.filter(id=task.phase_id).afirst()
    if phase and phase.status == "pending":
        phase.status = "in_progress"
        await phase.asave()

    await callback.answer("Задача взята в работу!", show_alert=True)
    
    updated_card = (
        f"📌 *Задача №{task.id}: {task.title}*\n\n"
        f"Описание: {task.description or 'Нет описания'}\n"
        f"Статус: В работе\n"
    )
    new_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Сдать отчет", callback_data=f"report_task:{task.id}")],
        [InlineKeyboardButton(text="↩️ Отменить (нажал случайно)", callback_data=f"undo_start_task:{task.id}")]
    ])
    await callback.message.edit_text(updated_card, reply_markup=new_keyboard, parse_mode="Markdown")


@router.callback_query(F.data.startswith("undo_start_task:"))
async def process_undo_start_task(callback: types.CallbackQuery):
    """
    НОВОЕ: мастер мог случайно нажать "Начать выполнение" не по той задаче —
    пока отчёт ещё не сдан, можно откатить обратно в "Ожидает начала",
    не дожидаясь, пока это поправит менеджер вручную через админку.
    """
    task_id = int(callback.data.split(":")[1])
    tg_id = callback.from_user.id

    user = await User.objects.filter(telegram_user_id=tg_id).afirst()
    if not user:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    task = await Task.objects.filter(id=task_id).afirst()
    if not task or not await task.assignees.filter(id=user.id).aexists():
        await callback.answer("Эта задача вам не назначена", show_alert=True)
        return

    if task.status != "in_progress":
        await callback.answer("Эту задачу уже нельзя отменить — она не в статусе «В работе»", show_alert=True)
        return

    task.status = "pending"
    await task.asave()

    await callback.answer("Отменено, задача снова «Ожидает начала»", show_alert=True)
    await callback.message.edit_text(
        f"📌 *Задача №{task.id}: {task.title}*\n\n"
        f"Описание: {task.description or 'Нет описания'}\n"
        f"Статус: Ожидает начала\n",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Начать выполнение", callback_data=f"start_task:{task.id}")]
        ]),
        parse_mode="Markdown"
    )


# ─── Смена объекта ───
@router.message(F.text == "🔄 Сменить объект")
async def change_active_project(message: types.Message):
    tg_id = message.from_user.id
    user = await User.objects.filter(telegram_user_id=tg_id).afirst()
    if not user:
        return

    memberships = []
    async for member in ProjectMember.objects.filter(user=user).select_related('project'):
        memberships.append(member)

    if not memberships:
        await message.answer("Вы не привязаны ни к одному объекту.")
        return

    await message.answer(
        "Выберите объект, на который вы хотите переключиться:",
        reply_markup=projects_selection_keyboard(memberships)
    )


# =========================================================================
# МАСТЕР СДАЧИ ОТЧЁТА — порядок:
# 1. когда начал работу → 2. когда закончил → 3. текст → 4. часы →
# 5. проблема → 6. материалы → 7. фото (до 10, последний шаг)
# После отчёта ИИ предлагает % выполнения задачи — бригадир подтверждает.
#
# НОВОЕ: шаги 1-2 — мастер вручную указывает РЕАЛЬНОЕ время работы (мог
# закончить вчера, а отчёт отправить только сегодня) — отдельно от
# submitted_at (момент отправки отчёта, фиксируется автоматически).
# =========================================================================

@router.callback_query(F.data.startswith("report_task:"))
async def start_report_wizard(callback: types.CallbackQuery, state: FSMContext):
    task_id = int(callback.data.split(":")[1])
    task = await Task.objects.filter(id=task_id).afirst()
    if not task:
        await callback.answer("Задача не найдена", show_alert=True)
        return

    await state.update_data(task_id=task_id, text_retry_count=0)
    await callback.answer()

    await state.set_state(ReportWizard.waiting_for_work_start)
    await callback.message.answer(
        "Когда вы реально начали эту работу? Напишите дату и время — "
        "например «сегодня в 9:00», «вчера в 14:30», «12 июля в 10:00»:",
        reply_markup=text_step_keyboard()
    )


@router.message(ReportWizard.waiting_for_work_start)
async def process_work_start(message: types.Message, state: FSMContext):
    import dateparser
    now = timezone.now()
    parsed = dateparser.parse(
        message.text,
        languages=["ru"],
        settings={"PREFER_DATES_FROM": "past", "RELATIVE_BASE": now.replace(tzinfo=None)}
    )
    if parsed is None:
        await message.answer(
            "Не получилось понять дату и время. Попробуйте написать иначе — "
            "например «сегодня в 9:00», «вчера в 14:30», «12 июля в 10:00»:",
            reply_markup=text_step_keyboard()
        )
        return

    work_started_at = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
    await state.update_data(work_started_at=work_started_at.isoformat())
    await state.set_state(ReportWizard.waiting_for_work_end)
    await message.answer(
        "А когда закончили? Напишите дату и время так же, например "
        "«сегодня в 18:00», «вчера в 17:00»:",
        reply_markup=text_step_keyboard()
    )


@router.message(ReportWizard.waiting_for_work_end)
async def process_work_end(message: types.Message, state: FSMContext):
    import dateparser
    now = timezone.now()
    parsed = dateparser.parse(
        message.text,
        languages=["ru"],
        settings={"PREFER_DATES_FROM": "past", "RELATIVE_BASE": now.replace(tzinfo=None)}
    )
    if parsed is None:
        await message.answer(
            "Не получилось понять дату и время. Попробуйте написать иначе — "
            "например «сегодня в 18:00», «вчера в 17:00»:",
            reply_markup=text_step_keyboard()
        )
        return

    work_finished_at = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
    await state.update_data(work_finished_at=work_finished_at.isoformat())

    await state.set_state(ReportWizard.waiting_for_text)
    await message.answer(
        "Что сделано?\n\nНапишите подробно текстом, какую работу вы выполнили:",
        reply_markup=text_step_keyboard()
    )


@router.message(ReportWizard.waiting_for_text)
async def process_text(message: types.Message, state: FSMContext):
    data = await state.get_data()
    task = await Task.objects.filter(id=data["task_id"]).afirst()

    # ИИ-проверка текста на осмысленность (лёгкая, дешёвая модель, только текст)
    check = await check_report_text(
        task_title=task.title,
        task_description=task.description or "",
        report_text=message.text,
    )

    if not check["ok"]:
        retry_count = data.get("text_retry_count", 0)

        if retry_count >= 2:
            # Страховка от ложного срабатывания ИИ: после 2 отклонений подряд
            # пропускаем текст принудительно, помечаем отчёт для бригадира.
            await state.update_data(report_text=message.text, flagged_for_foreman=True)
            await state.set_state(ReportWizard.waiting_for_hours)
            await message.answer(
                "Хорошо, принимаю как есть — бригадир обратит на этот отчёт особое внимание.\n\n"
                "Сколько часов потрачено всего? Если отчёт охватывает несколько дней — укажите общую сумму часов за всё это время. Введите число:",
                reply_markup=text_step_keyboard()
            )
            return

        await state.update_data(text_retry_count=retry_count + 1)
        await message.answer(
            f"{check['hint']}\n\nПопробуйте описать ещё раз:",
            reply_markup=text_step_keyboard()
        )
        return

    await state.update_data(report_text=message.text, flagged_for_foreman=False)
    await state.set_state(ReportWizard.waiting_for_hours)
    await message.answer(
        "Сколько часов потрачено всего? Если отчёт охватывает несколько дней — "
        "укажите общую сумму часов за всё это время.\n\nВведите число:",
        reply_markup=text_step_keyboard()
    )


@router.message(ReportWizard.waiting_for_hours)
async def process_hours(message: types.Message, state: FSMContext):
    raw_hours = message.text.replace(",", ".")
    try:
        hours = float(raw_hours)
        # ИЗМЕНЕНО: убрали жёсткий потолок вообще — проекты могут идти
        # месяцами, отчёт может суммировать любое реальное количество
        # часов. Оставили только защиту от явных опечаток (случайно лишний
        # ноль и т.п.), не настоящее бизнес-ограничение.
        if hours <= 0 or hours > 100000:
            raise ValueError()
    except ValueError:
        await message.answer("Введите число часов (например: 8, 24, 160):", reply_markup=text_step_keyboard())
        return
        
    await state.update_data(hours_spent=hours)
    await state.set_state(ReportWizard.waiting_for_blocker)
    await message.answer("Возникли ли сегодня какие-то проблемы?", reply_markup=blocker_keyboard())


@router.message(ReportWizard.waiting_for_blocker, F.text == "Нет, всё отлично")
async def process_no_blocker(message: types.Message, state: FSMContext):
    await state.update_data(blocker_flag=False, blocker_text="")
    await _go_to_materials_or_photo(message, state)

@router.message(ReportWizard.waiting_for_blocker, F.text == "Да, есть проблема")
async def process_has_blocker(message: types.Message, state: FSMContext):
    await state.set_state(ReportWizard.waiting_for_blocker_text)
    await message.answer(
        "Опишите проблему(ы). Если их несколько — напишите каждую с новой строки:",
        reply_markup=text_step_keyboard()
    )

@router.message(ReportWizard.waiting_for_blocker_text)
async def process_blocker_text(message: types.Message, state: FSMContext):
    # НОВОЕ: можно указать НЕСКОЛЬКО проблем — каждая строка отдельная
    # проблема, а не одна общая простыня текста.
    problems = [line.strip() for line in message.text.split("\n") if line.strip()]
    await state.update_data(blocker_flag=True, blocker_text=problems[0] if problems else message.text, problems_list=problems)

    # НОВОЕ: наводящий вопрос — решена ли проблема уже по ходу работы.
    # Если нет — бригадир при отправке на доработку будет ОБЯЗАН оставить
    # комментарий с решением (см. process_reject_report ниже).
    await state.set_state(ReportWizard.waiting_for_blocker_resolution)
    await message.answer(
        "Эта проблема уже решена (по ходу работы), или ещё актуальна?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Уже решена", callback_data="blocker_res:yes")],
            [InlineKeyboardButton(text="⚠️ Ещё актуальна", callback_data="blocker_res:no")],
        ])
    )


@router.callback_query(ReportWizard.waiting_for_blocker_resolution, F.data == "blocker_res:yes")
async def process_blocker_resolved_yes(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(ReportWizard.waiting_for_blocker_resolution_text)
    await callback.answer()
    await callback.message.edit_text("Отлично! Опишите, как именно вы решили проблему:")


@router.message(ReportWizard.waiting_for_blocker_resolution_text)
async def process_blocker_resolution_text(message: types.Message, state: FSMContext):
    await state.update_data(blocker_resolved=True, blocker_resolution_text=message.text)
    await _go_to_materials_or_photo(message, state)


@router.callback_query(ReportWizard.waiting_for_blocker_resolution, F.data == "blocker_res:no")
async def process_blocker_resolved_no(callback: types.CallbackQuery, state: FSMContext):
    await state.update_data(blocker_resolved=False, blocker_resolution_text="")
    await callback.answer()
    await callback.message.edit_text("Понял, проблема ещё актуальна — обязательно передам бригадиру.")
    await _go_to_materials_or_photo(callback.message, state)


async def _go_to_materials_or_photo(message: types.Message, state: FSMContext):
    """ИЗМЕНЕНО: раньше материалы спрашивали только на финальном отчёте —
    теперь отчёт один универсальный, и материалы могут расходоваться на
    любом этапе работы, поэтому спрашиваем каждый раз.

    ИЗМЕНЕНО ЕЩЁ РАЗ: цену мастер больше не указывает — это теперь вносит
    бухгалтер (чеками/фото/вручную, с ИИ-распознаванием). Мастер просто
    фиксирует, что и сколько использовано, без денег.
    """
    await state.set_state(ReportWizard.waiting_for_materials)
    await message.answer(
        "Укажите израсходованные материалы — по одному на строку, в формате:\n"
        "Название - Количество\n\n"
        "Например:\nЦемент - 10 мешков\nКирпич - 500 шт\n\n"
        "Если материалы не тратились, нажмите кнопку пропуска:",
        reply_markup=skip_materials_keyboard()
    )


def _parse_materials_input(text: str) -> list:
    """
    Разбирает свободный ввод "Название - Количество" построчно. Цену
    мастер не указывает — это вносит бухгалтер отдельно.

    ИЗМЕНЕНО: раньше делили только по переносу строки — если мастер писал
    несколько материалов В ОДНУ строку через точку с запятой (частое
    реальное поведение, особенно с телефона), весь "хвост" после первого
    дефиса целиком попадал в поле количества ПЕРВОГО материала одной
    огромной строкой — остальные материалы терялись как отдельные записи.
    Теперь делим и по переносам строк, и по ";" внутри строки.
    """
    items = []
    raw_lines = []
    for line in text.split("\n"):
        raw_lines.extend(line.split(";"))
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("-")]
        name = parts[0] if parts else line
        quantity = parts[1] if len(parts) > 1 else ""
        items.append({"name": name, "quantity": quantity})
    return items


@router.message(ReportWizard.waiting_for_materials)
async def process_materials(message: types.Message, state: FSMContext):
    if message.text == "Пропустить списание":
        await state.update_data(materials_items=[])
    else:
        items = _parse_materials_input(message.text)
        await state.update_data(materials_items=items)

    await state.update_data(photo_file_ids=[])
    await state.set_state(ReportWizard.waiting_for_photo)
    await message.answer(
        "Последний шаг — фотофиксация работы (обязательно, можно до 10 фото подряд).\n"
        "Присылайте фото по одному, а когда закончите — нажмите «✅ Готово»:",
        reply_markup=_photo_done_keyboard()
    )


@router.message(ReportWizard.waiting_for_photo, F.photo)
async def process_photo(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    lock = _photo_locks_per_user.setdefault(user_id, asyncio.Lock())

    async with lock:
        data = await state.get_data()
        photo_ids = data.get("photo_file_ids", [])

        if len(photo_ids) >= 10:
            await message.answer("Уже собрано 10 фото — это максимум. Нажмите «✅ Готово», чтобы отправить отчёт.")
            return

        photo_ids.append(message.photo[-1].file_id)
        await state.update_data(photo_file_ids=photo_ids)

        # ИЗМЕНЕНО: убрали подтверждение "Фото X/10 принято" на каждое фото —
        # если мастер присылает несколько фото разом (альбомом), это выливалось
        # в частокол одинаковых сообщений подряд. Кнопка "Готово" всегда видна
        # на клавиатуре — этого достаточно, отдельное сообщение не нужно.
        # Предупреждаем только при достижении реального предела (10).
        if len(photo_ids) == 10:
            await message.answer("Достигнут максимум — 10 фото. Нажмите «✅ Готово».", reply_markup=_photo_done_keyboard())


@router.message(ReportWizard.waiting_for_photo, F.text == "✅ Готово")
async def process_photo_done(message: types.Message, state: FSMContext):
    data = await state.get_data()
    photo_ids = data.get("photo_file_ids", [])

    if not photo_ids:
        await message.answer("Нужно прислать хотя бы одно фото, прежде чем нажать «Готово».")
        return

    await finalize_report(message, state)


# ─── Финальное сохранение отчёта + ИИ-анализ + уведомление бригадиру ───
async def finalize_report(message: types.Message, state: FSMContext):
    import traceback
    data = await state.get_data()
    tg_id = message.from_user.id

    user = await User.objects.filter(telegram_user_id=tg_id).afirst()
    task = await Task.objects.filter(id=data["task_id"]).select_related('project').afirst()

    if not task or not user:
        await state.clear()
        await message.answer("⚠️ Не удалось найти задачу — попробуйте начать заново.", reply_markup=worker_main_keyboard())
        return

    # 1. Создаём отчёт в базе — это должно пройти всегда, дальнейшие шаги
    # обёрнуты в защиту, чтобы сбой на любом из них не оставлял бота
    # молчащим (как было раньше — отчёт сохранялся, а бот падал молча).
    from django.utils.dateparse import parse_datetime
    work_started_raw = data.get("work_started_at")
    work_finished_raw = data.get("work_finished_at")

    report = await WorkReport.objects.acreate(
        project=task.project,
        task=task,
        user=user,
        text=data["report_text"],
        hours_spent=data["hours_spent"],
        blocker_flag=data.get("blocker_flag", False),
        blocker_text=data.get("blocker_text", ""),
        blocker_resolved=data.get("blocker_resolved"),
        blocker_resolution_text=data.get("blocker_resolution_text", ""),
        flagged_for_foreman=data.get("flagged_for_foreman", False),
        work_started_at=parse_datetime(work_started_raw) if work_started_raw else None,
        work_finished_at=parse_datetime(work_finished_raw) if work_finished_raw else None,
    )

    # НОВОЕ: сохраняем ВЕСЬ список проблем, если их несколько — не только
    # первую (та по-прежнему дублируется в blocker_text выше, для обратной
    # совместимости с местами кода, которые читают одно поле).
    try:
        from core.models import ReportProblem
        for problem_text in data.get("problems_list", []):
            await ReportProblem.objects.acreate(report=report, text=problem_text)
    except Exception as e:
        print(f"[Worker] Не удалось сохранить список проблем отчёта #{report.id}: {e}")

    # НОВОЕ: подтверждение мастеру теперь уходит СРАЗУ после создания
    # отчёта — до скачивания фото. Раньше оно стояло в конце, и мастер
    # ждал, пока все фото (до 10 штук) по одному скачаются с серверов
    # Telegram, прежде чем видел хоть какой-то ответ — заметная задержка.
    # Скачивание фото и остальная обработка идут уже после, не блокируя
    # то, что мастер видит на экране.
    await state.clear()
    await message.answer("👍 Отлично, отчёт принят! Отправляю бригадиру на проверку.", reply_markup=worker_main_keyboard())

    # 2. Сохраняем ВСЕ фото (до 10 штук) — реально скачиваем файл, не
    # только telegram_file_id, чтобы не зависеть от Telegram бессрочно.
    # ИЗМЕНЕНО: раньше сбой на ОДНОМ фото в цикле мог уронить всю функцию
    # молча (создание MediaAsset было вне try/except) — теперь каждое фото
    # обрабатывается независимо, сбой на одном не мешает остальным.
    from services.telegram_files import download_telegram_photo
    for file_id in data.get("photo_file_ids", []):
        try:
            asset = await MediaAsset.objects.acreate(report=report, telegram_file_id=file_id)
            try:
                asset.image = await download_telegram_photo(message.bot, file_id, filename_prefix=f"report_{report.id}")
                await asset.asave()
            except Exception as e:
                # Сбой скачивания НЕ должен ломать отчёт — telegram_file_id
                # уже сохранён выше, фото всё ещё доступно (пока жив file_id).
                print(f"[Worker] Не удалось скачать фото отчёта в постоянное хранилище: {e}")
        except Exception as e:
            print(f"[Worker] ОШИБКА при сохранении фото {file_id} отчёта #{report.id}: {e}\n{traceback.format_exc()}")

    # Раз отчёт пришёл — гасим активный алерт "просрочен отчёт" по этой
    # задаче, если он был создан фоновой проверкой эскалации.
    try:
        from core.models import Alert
        await Alert.objects.filter(task=task, type="missed_report", status="active").aupdate(status="resolved")
    except Exception as e:
        print(f"[Worker] Не удалось погасить алерт по задаче #{task.id}: {e}")

    # 3. Материалы — теперь на каждом отчёте, не только на "финальном".
    # Цену мастер не указывает — это отдельно вносит бухгалтер.
    try:
        for item in data.get("materials_items", []):
            await MaterialConsumption.objects.acreate(
                project=task.project,
                task=task,
                phase=task.phase,
                user=user,
                record_type="consumption",
                material_name=item["name"],
                quantity=item.get("quantity", ""),
            )
    except Exception as e:
        print(f"[Worker] Не удалось сохранить материалы по отчёту #{report.id}: {e}")

    # ИЗМЕНЕНО: статус задачи здесь БОЛЬШЕ НЕ МЕНЯЕТСЯ автоматически — раньше
    # финальный отчёт сразу переводил задачу в "Готово к проверке". Теперь
    # единый отчёт всегда просто ложится на рассмотрение бригадиру (виден
    # через бейдж "Проверить отчеты"), а решение — подтвердить процент
    # (вплоть до закрытия задачи при 100%), отправить на доработку, или
    # спросить у мастера — принимает бригадир.

    # 4. ИИ-анализ фото — получает весь пакет данных этого отчёта разом,
    # предлагает вердикт и процент выполнения (ориентир для бригадира).
    # Подтверждение мастеру уже отправлено выше, сразу после сохранения.
    try:
        ai_result = await analyze_worker_photo_report(
            bot=message.bot,
            photo_file_ids=data.get("photo_file_ids", []),
            task_title=task.title,
            task_description=task.description or "",
            report_text=data["report_text"],
            hours_spent=data["hours_spent"],
            blocker_text=data.get("blocker_text") or None,
        )
        report.ai_status = ai_result["status"]
        report.ai_verdict = ai_result["verdict"]
        report.ai_suggested_pct = ai_result.get("suggested_pct")
        await report.asave()
    except Exception as e:
        print(f"[Worker] ОШИБКА при ИИ-анализе отчёта #{report.id}: {e}\n{traceback.format_exc()}")
        report.ai_status = "failed"
        await report.asave()

    # 5. Уведомление бригадиру — лёгкий пинг, без карточки/фото/кнопок.
    # Вся содержательная карточка (фото + вердикт ИИ + предложенный % +
    # три кнопки решения) открывается внутри «Проверить отчеты» у бригадира.
    try:
        async for member in ProjectMember.objects.filter(project=task.project, user__role="foreman").select_related('user'):
            foreman = member.user
            if not foreman.telegram_user_id:
                continue
            try:
                await message.bot.send_message(
                    chat_id=foreman.telegram_user_id,
                    text=(
                        f"📥 Новый отчёт от {user.first_name} — «{task.title}».\n"
                        f"Перейдите в «👀 Проверить отчеты»."
                    )
                )
            except Exception as e:
                print(f"Ошибка отправки уведомления прорабу: {e}")
    except Exception as e:
        print(f"[Worker] ОШИБКА при рассылке уведомлений бригадирам по отчёту #{report.id}: {e}\n{traceback.format_exc()}")


# =========================================================================
# СДАТЬ ЭТАП (новое) — самостоятельное действие рабочего, не привязано к
# одной конкретной задаче. Строго ограничено ТЕКУЩИМ активным объектом
# рабочего, чтобы не перепутать этапы разных объектов между собой.
# =========================================================================

@router.message(F.text == "\U0001F3D7 Сдать этап")
async def start_submit_phase(message: types.Message):
    tg_id = message.from_user.id
    user = await User.objects.filter(telegram_user_id=tg_id).select_related('active_project').afirst()

    if not user or user.role != "worker":
        await message.answer("Доступ ограничен. Функция только для строителей.")
        return

    if not user.active_project:
        await message.answer("У вас не выбран активный объект. Нажмите «🔄 Сменить объект».")
        return

    # Строго только этапы ТЕКУЩЕГО активного объекта — исключает путаницу
    # с этапами других объектов, к которым рабочий тоже может быть привязан.
    # ИЗМЕНЕНО: раньше смотрели строго на status="in_progress" — это было
    # хрупко (если по какой-то причине статус этапа не обновился вовремя,
    # кнопка "залипала" и ничего не находила, хотя реальная работа шла).
    # Теперь берём все этапы, которые ещё не сданы и не завершены —
    # решает всё равно проверка "все ли задачи закрыты" чуть ниже.
    phases = []
    async for phase in Phase.objects.filter(project=user.active_project, status__in=["pending", "in_progress"]):
        if await Task.objects.filter(phase=phase).aexists():
            phases.append(phase)

    if not phases:
        await message.answer(
            f"На объекте «{user.active_project.name}» сейчас нет этапов с задачами, ожидающих сдачи."
        )
        return

    buttons = [[InlineKeyboardButton(text=phase.name, callback_data=f"submit_phase:{phase.id}")] for phase in phases]
    await message.answer(
        f"Какой этап на объекте «{user.active_project.name}» сдаём на приёмку?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@router.callback_query(F.data.startswith("submit_phase:"))
async def confirm_submit_phase(callback: types.CallbackQuery):
    phase_id = int(callback.data.split(":")[1])
    tg_id = callback.from_user.id

    user = await User.objects.filter(telegram_user_id=tg_id).select_related('active_project').afirst()
    if not user or user.role != "worker":
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    phase = await Phase.objects.filter(id=phase_id).select_related('project').afirst()
    if not phase:
        await callback.answer("Этап не найден", show_alert=True)
        return

    # Повторная проверка (не доверяем только тому, что было выбрано раньше):
    # этап должен принадлежать ТЕКУЩЕМУ активному объекту рабочего.
    if not user.active_project or phase.project_id != user.active_project_id:
        await callback.answer("Этот этап относится к другому объекту", show_alert=True)
        return

    total_tasks = await Task.objects.filter(phase=phase).acount()
    done_tasks = await Task.objects.filter(phase=phase, status="done").acount()

    if total_tasks == 0:
        await callback.answer("У этого этапа ещё нет ни одной задачи", show_alert=True)
        return

    if done_tasks < total_tasks:
        await callback.answer(
            f"Не все задачи по этапу ещё закрыты ({done_tasks} из {total_tasks}). "
            f"Сдать этап можно, когда все задачи будут в статусе «Выполнено».",
            show_alert=True
        )
        return

    phase.status = "ready_for_review"
    await phase.asave()

    await callback.answer("Этап отправлен на приёмку технадзору!", show_alert=True)
    await callback.message.edit_text(f"✅ Этап «{phase.name}» отправлен на приёмку.")

    # Лёгкий пинг технадзору — полная информация будет доступна в его
    # разделе «Приёмка этапов», а не сразу в чате.
    async for member in ProjectMember.objects.filter(project=phase.project, user__role="qa").select_related('user'):
        qa_user = member.user
        if qa_user.telegram_user_id:
            try:
                await callback.bot.send_message(
                    chat_id=qa_user.telegram_user_id,
                    text=(
                        f"\U0001F3D7 Этап «{phase.name}» готов к приёмке — {phase.project.name}.\n"
                        f"Перейдите в «Приёмка этапов»."
                    )
                )
            except Exception as e:
                print(f"[Worker] Не удалось уведомить технадзора {qa_user.id}: {e}")


# =========================================================================
# НОВОЕ: "Сообщения" — клиент теперь может написать любому участнику
# команды (не только бригадиру/менеджеру) через вкладку "Команда" в своём
# кабинете. Ответ обрабатывает общий обработчик в common.py (reply_msg:).
# =========================================================================
@router.message(F.text.startswith("\u2709 Сообщения"))
async def list_client_messages_worker(message: types.Message):
    from core.models import ClientMessage

    user = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    if not user:
        return

    messages = [m async for m in ClientMessage.objects.filter(
        target_user=user
    ).exclude(status="replied").select_related('client').order_by('-created_at')]

    if not messages:
        await message.answer("Нет новых сообщений от клиентов.")
        return

    await message.answer(f"Сообщений, ожидающих ответа: {len(messages)}")

    for m in messages:
        text = f"💬 От {m.client.first_name}\n\n{m.text}"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Ответить", callback_data=f"reply_msg:{m.id}")]])
        await message.answer(text, reply_markup=kb)
        if m.status == "unread":
            m.status = "read"
            await m.asave()


# ══════════════ НОВОЕ: ОБСЛУЖИВАНИЕ (отдельный поток задач, не связанный с этапами стройки) ══════════════

from core.models import MaintenanceTask, MaintenanceReport


def maintenance_task_keyboard(task_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📸 Сдать с фото", callback_data=f"maint_submit:{task_id}")]
    ])


@router.message(F.text.startswith("\U0001F527 Обслуживание"))
async def show_maintenance_tasks(message: types.Message):
    user = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    if not user:
        return

    tasks = [t async for t in MaintenanceTask.objects.filter(
        assignees=user, status__in=["pending", "in_progress", "problem"]
    ).select_related('project').order_by('due_at')]

    if not tasks:
        await message.answer("Активных задач по обслуживанию пока нет.")
        return

    for t in tasks:
        status_label = "⚠️ Просрочена" if t.status == "problem" else "Назначена"
        text = (
            f"🔧 {t.title}\n\n"
            f"Объект: {t.project.name}\n"
            f"Вид: {t.get_service_types_display()}\n"
            f"Срок: {t.due_at.strftime('%d.%m.%Y %H:%M')}\n"
            f"Статус: {status_label}\n\n"
            f"{t.description or ''}"
        )
        await message.answer(text, reply_markup=maintenance_task_keyboard(t.id))


@router.callback_query(F.data.startswith("maint_submit:"))
async def start_maintenance_submit(callback: types.CallbackQuery, state: FSMContext):
    task_id = int(callback.data.split(":")[1])
    task = await MaintenanceTask.objects.filter(id=task_id).afirst()
    if not task:
        await callback.answer("Задача не найдена", show_alert=True)
        return

    await state.update_data(maintenance_task_id=task_id)
    await state.set_state(MaintenanceReportWizard.waiting_for_photo)
    await callback.answer()
    await callback.message.answer("Пришлите фото выполненной работы — это обязательно для сдачи задачи.")


@router.message(MaintenanceReportWizard.waiting_for_photo, F.photo)
async def receive_maintenance_photo(message: types.Message, state: FSMContext):
    await state.update_data(maintenance_photo_id=message.photo[-1].file_id)
    await state.set_state(MaintenanceReportWizard.waiting_for_comment)
    await message.answer("Фото принято. Хотите добавить комментарий? Напишите текст, или отправьте «-», чтобы пропустить.")


@router.message(MaintenanceReportWizard.waiting_for_photo)
async def reject_non_photo(message: types.Message):
    await message.answer("Нужно именно фото — без него сдать задачу нельзя. Пришлите, пожалуйста, фотографию.")


@router.message(MaintenanceReportWizard.waiting_for_comment)
async def receive_maintenance_comment(message: types.Message, state: FSMContext):
    data = await state.get_data()
    task_id = data["maintenance_task_id"]
    photo_file_id = data["maintenance_photo_id"]
    comment = "" if message.text.strip() == "-" else message.text.strip()

    user = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    task = await MaintenanceTask.objects.filter(id=task_id).select_related('project').afirst()

    from services.telegram_files import download_telegram_photo
    photo_field = await download_telegram_photo(message.bot, photo_file_id, filename_prefix=f"maintenance_{task_id}")

    await MaintenanceReport.objects.acreate(task=task, worker=user, photo=photo_field, comment=comment)

    task.status = "done"
    await task.asave()

    await state.clear()
    await message.answer("✅ Отчёт принят, задача по обслуживанию закрыта. Спасибо!", reply_markup=worker_main_keyboard())

    try:
        from config import BOT_TOKEN
        from aiogram import Bot
        bot = Bot(token=BOT_TOKEN)
        managers = User.objects.filter(role="manager", is_active=True)
        async for mgr in managers:
            if mgr.telegram_user_id:
                await bot.send_message(
                    chat_id=mgr.telegram_user_id,
                    text=f"✅ Задача по обслуживанию выполнена: «{task.title}» на объекте {task.project.name} — {user.first_name}."
                )
        await bot.session.close()
    except Exception as e:
        print(f"[Maintenance] Не удалось уведомить менеджера о выполнении: {e}")
