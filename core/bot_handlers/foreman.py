from aiogram import Router, F, types
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from django.utils import timezone
from django.db.models import Q

from core.models import (
    User, Project, Task, Phase, WorkReport, ProjectMember, MaterialConsumption,
    Supplier, ForemanNote, TaskComment, ClientMessage
)
from core.bot_keyboards import foreman_main_keyboard, worker_main_keyboard
from core.task_service import TaskService, TaskPermissionError
from services.ai_service import (
    analyze_material_delivery_photo,
    generate_project_summary,
    generate_morning_digest,
    clean_for_telegram,
)

router = Router()


# =========================================================================
# СОСТОЯНИЯ FSM
# =========================================================================

class TaskCreation(StatesGroup):
    waiting_for_project = State()     # явный выбор объекта, если их несколько
    waiting_for_title = State()
    waiting_for_phase = State()
    waiting_for_start = State()       # НОВОЕ: плановое начало работы
    waiting_for_deadline = State()    # дедлайн (окончание)
    waiting_for_assignees = State()   # множественный выбор
    waiting_for_comment = State()     # необязательный комментарий к задаче


class MaterialDelivery(StatesGroup):
    choosing_method = State()
    waiting_for_photo = State()
    waiting_for_draft_confirm = State()
    waiting_for_manual_name = State()
    waiting_for_manual_quantity = State()
    waiting_for_manual_supplier = State()


class ForemanNoteWizard(StatesGroup):
    waiting_for_note_text = State()
    waiting_for_reject_comment = State()  # НОВОЕ: обязательный комментарий при отклонении с нерешённой проблемой


class PercentInput(StatesGroup):
    waiting_for_pct = State()


# =========================================================================
# ОБЩАЯ ОТМЕНА — работает на любом шаге любого мастера в этом файле
# =========================================================================

@router.message(StateFilter(TaskCreation, MaterialDelivery, ForemanNoteWizard, PercentInput), F.text == "❌ Отмена")
async def cancel_any_wizard_text(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=foreman_main_keyboard())

@router.callback_query(StateFilter(TaskCreation, MaterialDelivery, ForemanNoteWizard, PercentInput), F.data == "cancel_wizard")
async def cancel_any_wizard_inline(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer("Отменено.", reply_markup=foreman_main_keyboard())


def cancel_reply_keyboard():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Отмена")]], resize_keyboard=True)

def cancel_inline_button():
    return [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_wizard")]


async def _get_foreman(tg_id: int):
    """Общая проверка: пользователь существует, это бригадир (или владелец),
    и у него выбран активный объект. Возвращает (user, error_message)."""
    user = await User.objects.filter(telegram_user_id=tg_id).select_related('active_project').afirst()
    if not user or user.role != "foreman":
        return None, "Доступ ограничен. Функция только для бригадиров."
    if not user.active_project:
        return None, "У вас не выбран активный объект."
    return user, None


# =========================================================================
# СВОДКА ПО ОБЪЕКТУ — реальный ИИ вместо заглушки
# =========================================================================

async def _list_foreman_projects(user):
    """Список объектов, где этот пользователь реально участвует (не только
    его active_project) — нужен и для сводки, и для дайджеста."""
    project_ids = []
    async for member in ProjectMember.objects.filter(user=user).select_related('project'):
        project_ids.append(member.project)
    return project_ids


async def _collect_project_stats(project):
    """Собирает реальные цифры по одному объекту — используется и сводкой,
    и дайджестом. Код считает всё сам, ИИ ничего не досчитывает."""
    from core.models import Invoice, Alert
    from django.db.models import Sum

    total_tasks = await Task.objects.filter(project=project).acount()
    done_tasks = await Task.objects.filter(project=project, status="done").acount()
    readiness_pct = int((done_tasks / total_tasks * 100)) if total_tasks else 0

    spent_agg = await Invoice.objects.filter(
        project=project, status__in=["verified", "approved_for_payment", "paid"]
    ).aaggregate(Sum("total_amount"))
    spent = spent_agg["total_amount__sum"] or 0

    active_problems = await Alert.objects.filter(project=project, status="active").acount()

    return {
        "project_name": project.name,
        "readiness_pct": readiness_pct,
        "tasks_done": done_tasks,
        "tasks_total": total_tasks,
        "budget_total": project.budget_total or 0,
        "spent": float(spent),
        "active_problems": active_problems,
    }


# ── СВОДКА: всегда даём выбрать объект, если их 2+ (даже если один уже
# активен) — бригадир мог захотеть посмотреть именно ДРУГОЙ свой объект. ──
@router.message(F.text == "📊 Сводка по объекту")
async def show_project_summary(message: types.Message):
    user = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    if not user or user.role != "foreman":
        await message.answer("Доступ ограничен. Функция только для бригадиров.")
        return

    projects = await _list_foreman_projects(user)
    if not projects:
        await message.answer("У вас нет привязанных объектов.")
        return

    if len(projects) == 1:
        await _send_project_summary(message, message.bot, projects[0])
        return

    buttons = [[InlineKeyboardButton(text=p.name, callback_data=f"summary_for:{p.id}")] for p in projects]
    await message.answer("По какому объекту сводку показать?", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("summary_for:"))
async def show_project_summary_chosen(callback: types.CallbackQuery):
    project_id = int(callback.data.split(":")[1])
    user = await User.objects.filter(telegram_user_id=callback.from_user.id).afirst()
    is_member = await ProjectMember.objects.filter(user=user, project_id=project_id).aexists()
    if not is_member:
        await callback.answer("Этот объект вам не принадлежит", show_alert=True)
        return

    from core.models import Project
    project = await Project.objects.filter(id=project_id).afirst()
    await callback.answer()
    await _send_project_summary(callback.message, callback.bot, project)


async def _send_project_summary(message: types.Message, bot, project):
    stats = await _collect_project_stats(project)

    await message.answer("⏳ Формирую сводку...")
    summary_text = clean_for_telegram(await generate_project_summary(stats))

    if summary_text is None:
        summary_text = (
            f"• Готовность: {stats['readiness_pct']}%\n"
            f"• Задачи: {stats['tasks_done']} из {stats['tasks_total']}\n"
            f"• Потрачено: {stats['spent']:.0f} из {stats['budget_total']} BYN\n"
            f"• Активных проблем: {stats['active_problems']}\n\n"
            f"⚠️ Текстовый анализ ИИ временно недоступен, показаны сырые цифры."
        )

    await bot.send_message(
        chat_id=message.chat.id,
        text=f"📊 СВОДКА ПО ОБЪЕКТУ «{project.name}»\n\n{summary_text}"
    )


# ── УТРЕННИЙ ДАЙДЖЕСТ: это сводка СРАЗУ ПО ВСЕМ объектам бригадира одним
# сообщением — в этом и смысл "дайджеста" (не открывать каждый объект
# отдельно, а увидеть всю картину с утра разом). Поэтому здесь НЕТ выбора
# объекта — он всегда по всем сразу. ──
@router.message(F.text == "\u2600 Утренний дайджест")
async def show_morning_digest(message: types.Message):
    user = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    if not user or user.role != "foreman":
        await message.answer("Доступ ограничен. Функция только для бригадиров.")
        return

    projects = await _list_foreman_projects(user)
    if not projects:
        await message.answer("У вас нет привязанных объектов.")
        return

    now = timezone.now()
    per_project_blocks = []

    for project in projects:
        overdue_workers = []
        async for task in Task.objects.filter(project=project, status="in_progress").select_related('phase').prefetch_related('assignees'):
            last_report = await WorkReport.objects.filter(task=task).order_by('-submitted_at').afirst()
            if not last_report or (now - last_report.submitted_at).total_seconds() > 24 * 3600:
                async for worker in task.assignees.all():
                    overdue_workers.append(f"{worker.first_name} (задача «{task.title}»)")

        unreviewed_reports = await WorkReport.objects.filter(
            task__project=project, acknowledged=False
        ).acount()

        deadlines_today = []
        async for task in Task.objects.filter(project=project, due_at__date=now.date()).exclude(status="done"):
            deadlines_today.append(task.title)

        # Пропускаем объекты, где вообще нечего показать — не раздуваем дайджест
        if not overdue_workers and not unreviewed_reports and not deadlines_today:
            continue

        per_project_blocks.append({
            "project_name": project.name,
            "overdue_workers": overdue_workers,
            "unreviewed_reports": unreviewed_reports,
            "deadlines_today": deadlines_today,
        })

    if not per_project_blocks:
        await message.answer("\u2600 Утренний дайджест\n\nПо всем вашим объектам сейчас спокойно — ничего срочного нет.")
        return

    await message.answer("⏳ Формирую дайджест...")
    digest_text = clean_for_telegram(await generate_morning_digest(per_project_blocks))

    if digest_text is None:
        lines = []
        for block in per_project_blocks:
            lines.append(f"«{block['project_name']}»:")
            lines.append(f"  • Без отчёта дольше нормы: {len(block['overdue_workers'])}")
            lines.append(f"  • Непросмотренных отчётов: {block['unreviewed_reports']}")
            lines.append(f"  • Дедлайнов сегодня: {len(block['deadlines_today'])}")
        digest_text = "\n".join(lines) + "\n\n⚠️ Текстовый анализ ИИ временно недоступен, показаны сырые цифры."

    await message.answer(f"\u2600 УТРЕННИЙ ДАЙДЖЕСТ\n\n{digest_text}")


# =========================================================================
# МАСТЕР НАЗНАЧЕНИЯ ЗАДАЧИ — 5 шагов + множественный выбор исполнителей
# =========================================================================

@router.message(F.text == "➕ Назначить задачу")
async def start_task_creation(message: types.Message, state: FSMContext):
    user, error = await _get_foreman(message.from_user.id)
    if error:
        await message.answer(error)
        return

    # НОВОЕ: если бригадир привязан к нескольким объектам — явно спрашиваем,
    # для какого именно создаётся задача, а не молча берём "текущий активный".
    memberships = []
    async for member in ProjectMember.objects.filter(user=user).select_related('project'):
        memberships.append(member)

    if len(memberships) > 1:
        buttons = [
            [InlineKeyboardButton(text=m.project.name, callback_data=f"tc_project:{m.project.id}")]
            for m in memberships
        ]
        await state.set_state(TaskCreation.waiting_for_project)
        await message.answer(
            "Для какого объекта создаём задачу?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
        )
        return

    # Единственный объект — используем его напрямую, без лишнего шага
    target_project = memberships[0].project if memberships else user.active_project
    await state.update_data(creating_for_project_id=target_project.id, creating_for_project_name=target_project.name)
    await state.set_state(TaskCreation.waiting_for_title)
    await message.answer(
        f"Назначение задачи на объекте: *{target_project.name}*\n\n"
        "Шаг 1 из 5: Введите название новой задачи:",
        reply_markup=cancel_reply_keyboard(),
        parse_mode="Markdown"
    )


@router.callback_query(TaskCreation.waiting_for_project, F.data.startswith("tc_project:"))
async def process_task_project_choice(callback: types.CallbackQuery, state: FSMContext):
    project_id = int(callback.data.split(":")[1])
    user, error = await _get_foreman(callback.from_user.id)
    if error:
        await state.clear()
        await callback.answer(error, show_alert=True)
        return

    is_member = await ProjectMember.objects.filter(user=user, project_id=project_id).aexists()
    if not is_member:
        await callback.answer("Этот объект вам не принадлежит", show_alert=True)
        return

    project = await Project.objects.filter(id=project_id).afirst()
    await state.update_data(creating_for_project_id=project.id, creating_for_project_name=project.name)
    await state.set_state(TaskCreation.waiting_for_title)
    await callback.answer()
    await callback.message.edit_text(
        f"Назначение задачи на объекте: *{project.name}*\n\n"
        "Шаг 1 из 5: Введите название новой задачи:",
        parse_mode="Markdown"
    )
    await callback.message.answer("👇", reply_markup=cancel_reply_keyboard())


@router.message(TaskCreation.waiting_for_title)
async def process_task_title(message: types.Message, state: FSMContext):
    await state.update_data(task_title=message.text)

    user, error = await _get_foreman(message.from_user.id)
    if error:
        await state.clear()
        await message.answer(error)
        return

    data = await state.get_data()
    phases = []
    async for phase in Phase.objects.filter(project_id=data["creating_for_project_id"]):
        phases.append(phase)

    if not phases:
        await state.clear()
        await message.answer(
            "На этом объекте ещё нет этапов работ. Создайте этапы в админке перед назначением задач.",
            reply_markup=foreman_main_keyboard()
        )
        return

    buttons = [[InlineKeyboardButton(text=phase.name, callback_data=f"tc_phase:{phase.id}")] for phase in phases]
    buttons.append(cancel_inline_button())

    await state.set_state(TaskCreation.waiting_for_phase)
    await message.answer("Шаг 2 из 5: Выберите этап работ:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(TaskCreation.waiting_for_phase, F.data.startswith("tc_phase:"))
async def process_task_phase(callback: types.CallbackQuery, state: FSMContext):
    phase_id = int(callback.data.split(":")[1])
    await state.update_data(phase_id=phase_id)

    await state.set_state(TaskCreation.waiting_for_start)
    await callback.answer()
    await callback.message.edit_text(
        "Шаг 3 из 5: Когда должны начать работу? Напишите как удобно — например: "
        "«сегодня», «завтра в 9:00», «15 июля к 10:00». Или напишите «пропустить»."
    )
    await callback.message.answer("👇", reply_markup=cancel_reply_keyboard())


@router.message(TaskCreation.waiting_for_start)
async def process_task_start(message: types.Message, state: FSMContext):
    import dateparser
    now = timezone.now()
    text = message.text.strip().lower()

    if text in ("пропустить", "нет", "не важно"):
        planned_start_at = None
    else:
        parsed = dateparser.parse(
            message.text,
            languages=["ru"],
            settings={"PREFER_DATES_FROM": "future", "RELATIVE_BASE": now.replace(tzinfo=None)}
        )
        if parsed is None:
            await message.answer(
                "Не получилось понять дату. Попробуйте написать иначе — например: "
                "«сегодня», «завтра в 9:00», «15 июля», или напишите «пропустить»:",
                reply_markup=cancel_reply_keyboard()
            )
            return
        planned_start_at = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed

    await state.update_data(planned_start_at=planned_start_at.isoformat() if planned_start_at else None)
    await state.set_state(TaskCreation.waiting_for_deadline)
    await message.answer(
        "Шаг 4 из 5: Дедлайн — до какого числа и времени сдать? Напишите как удобно, "
        "например: «завтра до 18:00», «через 3 дня», «15 июля к 12:00». "
        "Постарайтесь указать время, а не только дату — так мастер точно поймёт, "
        "когда именно нужно закончить.",
        reply_markup=cancel_reply_keyboard()
    )


@router.message(TaskCreation.waiting_for_deadline)
async def process_task_deadline(message: types.Message, state: FSMContext):
    import dateparser

    now = timezone.now()
    text = message.text.strip().lower()

    if text in ("пропустить", "нет", "без срока", "не важно"):
        due_at = None
    else:
        parsed = dateparser.parse(
            message.text,
            languages=["ru"],
            settings={"PREFER_DATES_FROM": "future", "RELATIVE_BASE": now.replace(tzinfo=None)}
        )
        if parsed is None:
            await message.answer(
                "Не получилось понять дату. Попробуйте написать иначе — например: "
                "«завтра до 18:00», «через 3 дня», «15 июля к 12:00», или напишите «пропустить»:",
                reply_markup=cancel_reply_keyboard()
            )
            return
        due_at = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
        if due_at.hour == 0 and due_at.minute == 0:
            due_at = due_at.replace(hour=18, minute=0)  # если время не указали явно — конец рабочего дня

    await state.update_data(due_at=due_at.isoformat() if due_at else None)
    data = await state.get_data()

    user, error = await _get_foreman(message.from_user.id)
    if error:
        await state.clear()
        await message.answer(error)
        return

    workers = []
    async for member in ProjectMember.objects.filter(project_id=data["creating_for_project_id"], user__role="worker").select_related('user'):
        workers.append(member.user)

    if not workers:
        await state.clear()
        await message.answer(
            "К этому объекту ещё не привязаны мастера. Добавьте их в админке на странице объекта.",
            reply_markup=foreman_main_keyboard()
        )
        return

    await state.update_data(selected_worker_ids=[])
    await state.set_state(TaskCreation.waiting_for_assignees)
    deadline_label = due_at.strftime('%d.%m.%Y %H:%M') if due_at else "без срока"
    await message.answer(
        f"Дедлайн: {deadline_label}\n\n"
        f"Шаг 5 из 5: Выберите исполнителя(ей) — можно несколько, затем нажмите «Готово»:",
        reply_markup=_assignee_selection_keyboard(workers, [])
    )


def _assignee_selection_keyboard(workers, selected_ids):
    buttons = []
    for w in workers:
        mark = "✅ " if w.id in selected_ids else ""
        buttons.append([InlineKeyboardButton(text=f"{mark}{w.first_name}", callback_data=f"tc_toggle_worker:{w.id}")])
    buttons.append([InlineKeyboardButton(text="✔️ Готово", callback_data="tc_assignees_done")])
    buttons.append(cancel_inline_button())
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@router.callback_query(TaskCreation.waiting_for_assignees, F.data.startswith("tc_toggle_worker:"))
async def toggle_assignee(callback: types.CallbackQuery, state: FSMContext):
    worker_id = int(callback.data.split(":")[1])
    data = await state.get_data()
    selected = set(data.get("selected_worker_ids", []))

    if worker_id in selected:
        selected.discard(worker_id)
    else:
        selected.add(worker_id)

    await state.update_data(selected_worker_ids=list(selected))

    user, error = await _get_foreman(callback.from_user.id)
    if error:
        await state.clear()
        await callback.answer()
        return

    workers = []
    async for member in ProjectMember.objects.filter(project_id=data["creating_for_project_id"], user__role="worker").select_related('user'):
        workers.append(member.user)

    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=_assignee_selection_keyboard(workers, list(selected)))


@router.callback_query(TaskCreation.waiting_for_assignees, F.data == "tc_assignees_done")
async def finish_task_creation(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected_ids = data.get("selected_worker_ids", [])

    if not selected_ids:
        await callback.answer("Выберите хотя бы одного исполнителя", show_alert=True)
        return

    # НОВОЕ: перед созданием задачи — необязательный шаг с комментарием
    # (не отдельная кнопка меню, а часть этого же мастера).
    buttons = [[InlineKeyboardButton(text="Пропустить", callback_data="tc_comment_skip")]]
    await state.set_state(TaskCreation.waiting_for_comment)
    await callback.answer()
    await callback.message.edit_text(
        "Хотите оставить комментарий к задаче для исполнителей? Можно пропустить.\n\n"
        "Напишите текст, или нажмите «Пропустить»:",
    )
    await callback.message.answer("👇", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(TaskCreation.waiting_for_comment, F.data == "tc_comment_skip")
async def skip_task_comment(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await _create_task_and_notify(callback.bot, callback.message, callback.from_user.id, state, comment_text=None)


@router.message(TaskCreation.waiting_for_comment)
async def process_task_comment(message: types.Message, state: FSMContext):
    await _create_task_and_notify(message.bot, message, message.from_user.id, state, comment_text=message.text)


async def _create_task_and_notify(bot, message: types.Message, tg_id: int, state: FSMContext, comment_text: str = None):
    data = await state.get_data()
    selected_ids = data.get("selected_worker_ids", [])

    user, error = await _get_foreman(tg_id)
    if error:
        await state.clear()
        await message.answer(error)
        return

    from datetime import datetime
    target_project = await Project.objects.filter(id=data["creating_for_project_id"]).afirst()
    phase = await Phase.objects.filter(id=data["phase_id"]).afirst()

    task = await Task.objects.acreate(
        project=target_project,
        phase=phase,
        title=data["task_title"],
        planned_start_at=datetime.fromisoformat(data["planned_start_at"]) if data.get("planned_start_at") else None,
        due_at=datetime.fromisoformat(data["due_at"]) if data.get("due_at") else None,
        status="pending",
    )

    workers = []
    async for w in User.objects.filter(id__in=selected_ids):
        await task.assignees.aadd(w)
        workers.append(w)

    if comment_text:
        await TaskComment.objects.acreate(task=task, author=user, text=comment_text)

    await state.clear()

    names = ", ".join(w.first_name for w in workers)
    await message.answer(f"✅ Задача «{task.title}» создана и назначена: {names}")
    await message.answer("Меню:", reply_markup=foreman_main_keyboard())

    # Уведомляем каждого назначенного рабочего
    for w in workers:
        if w.telegram_user_id:
            try:
                notification_text = (
                    f"🛠️ *Вам назначена новая задача!*\n\n"
                    f"• Объект: {target_project.name}\n"
                    f"• Этап: {phase.name}\n"
                    f"• Задача: {task.title}\n"
                )
                if comment_text:
                    notification_text += f"\n💬 Комментарий бригадира: {comment_text}\n"
                notification_text += "\nЗайдите в «Мои задачи», чтобы начать выполнение."

                await bot.send_message(
                    chat_id=w.telegram_user_id,
                    text=notification_text,
                    reply_markup=worker_main_keyboard(),
                    parse_mode="Markdown"
                )
            except Exception as e:
                print(f"[Foreman] Не удалось уведомить рабочего {w.id}: {e}")


# =========================================================================
# ПРИЁМ ОТЧЁТОВ
# =========================================================================

@router.message(F.text == "👀 Проверить отчеты")
async def review_worker_reports(message: types.Message):
    user, error = await _get_foreman(message.from_user.id)
    if error:
        await message.answer(error)
        return

    # ИЗМЕНЕНО: раньше считали отдельно "финальный, ждущий решения" и
    # "непросмотренные промежуточные" — теперь единый отчёт, просто считаем
    # непросмотренные (acknowledged=False) по каждой задаче.
    task_counts = []
    async for task in Task.objects.filter(project=user.active_project).exclude(status="done"):
        count = await WorkReport.objects.filter(task=task, acknowledged=False).acount()
        if count > 0:
            task_counts.append((task, count))

    if not task_counts:
        await message.answer("Нет отчётов, ожидающих внимания. Всё разобрано!")
        return

    buttons = [
        [InlineKeyboardButton(text=f"{task.title} ({count})", callback_data=f"review_task:{task.id}")]
        for task, count in task_counts
    ]
    buttons.append([InlineKeyboardButton(text="🔙 Назад", callback_data="review_back_to_menu")])
    await message.answer(
        f"Задачи с непросмотренными отчётами на объекте «{user.active_project.name}»:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@router.callback_query(F.data == "review_back_to_menu")
async def review_back_to_menu(callback: types.CallbackQuery):
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("Возврат в меню.", reply_markup=foreman_main_keyboard())


@router.callback_query(F.data.startswith("review_task:"))
async def review_task_reports(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    user, error = await _get_foreman(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return

    task = await Task.objects.filter(id=task_id).afirst()
    if not task or task.project_id != user.active_project_id:
        await callback.answer("Эта задача относится к другому объекту", show_alert=True)
        return

    reports = []
    async for report in WorkReport.objects.filter(task_id=task_id, acknowledged=False).select_related('task', 'user'):
        reports.append(report)

    await callback.answer()

    if not reports:
        await callback.message.edit_text("По этой задаче уже всё разобрано.")
        return

    await callback.message.edit_text(f"Отчёты по задаче «{task.title}»:")
    for report in reports:
        await _send_report_card(callback.bot, callback.message.chat.id, report)


async def _send_report_card(bot, chat_id: int, report: WorkReport):
    """Единая карточка отчёта (без деления на промежуточный/финальный) —
    с предложенным ИИ процентом выполнения и тремя действиями бригадира."""
    from services.ai_service import clean_for_telegram

    task = report.task
    verdict = clean_for_telegram(report.ai_verdict) if report.ai_verdict else "⚠️ Анализ ИИ недоступен для этого отчёта."
    flagged = "\n⚠️ Текст не прошёл автопроверку ИИ." if report.flagged_for_foreman else ""
    suggested_pct = report.ai_suggested_pct
    pct_line = (
        f"🎯 ИИ предлагает процент выполнения ЭТОЙ ЗАДАЧИ: {suggested_pct}%"
        if suggested_pct is not None else
        "🎯 ИИ не смог предложить процент — потребуется ввести вручную."
    )

    # ИЗМЕНЕНО: убрали parse_mode="Markdown" — текст здесь наполовину
    # свободный (то, что написал мастер, и вердикт ИИ), и один непарный
    # символ (*, _, [ и т.п.) заставлял Telegram ЦЕЛИКОМ отклонять
    # сообщение с ошибкой — бот при этом молчал, будто завис. Обычный
    # текст без разметки не может сломаться на special-символах.
    # НОВОЕ: показываем, решена ли проблема мастером, и если нет —
    # обязательная заметная пометка бригадиру.
    if report.blocker_flag:
        if report.blocker_resolved:
            problem_line = f"Проблема: Да ({report.blocker_text}) — ✅ мастер решил сам: {report.blocker_resolution_text}"
        else:
            problem_line = f"Проблема: Да ({report.blocker_text}) — ⚠️ ЕЩЁ АКТУАЛЬНА"
    else:
        problem_line = "Проблема: Нет"

    mandatory_note = (
        "\n\n🚨 У мастера ЕЩЁ АКТУАЛЬНАЯ проблема — отправьте на доработку и обязательно "
        "оставьте комментарий с решением для мастера."
        if (report.blocker_flag and report.blocker_resolved is False) else ""
    )

    text = (
        f"Задача: {task.title} (сейчас подтверждено: {task.progress_pct}%)\n"
        f"Мастер: {report.user.first_name}\n"
        f"Часы: {report.hours_spent}\n"
        f"Текст: {report.text}\n"
        f"{problem_line}"
        f"{flagged}\n\n"
        f"{verdict}\n\n"
        f"{pct_line}"
        f"{mandatory_note}"
    )

    confirm_label = f"✅ Подтвердить {suggested_pct}%" if suggested_pct is not None else "✅ Указать процент"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=confirm_label, callback_data=f"confirm_pct:{report.id}")],
        [InlineKeyboardButton(text="✏️ Изменить процент", callback_data=f"edit_pct:{report.id}")],
        [InlineKeyboardButton(text="📝 На доработку", callback_data=f"reject_rep:{report.id}")],
        [InlineKeyboardButton(text="❓ Спросить у мастера", callback_data=f"note_report:{report.id}")],
    ])

    photo_ids = [a.telegram_file_id async for a in report.assets.all()]

    async def _send_text_only():
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)

    try:
        if photo_ids:
            # ИЗМЕНЕНО: раньше при РОВНО одном фото текст шёл как подпись
            # (caption) к фото — а у caption отдельный, куда более короткий
            # лимит Telegram (1024 символа против 4096 у обычного
            # сообщения). Стоило вердикту ИИ получиться подлиннее — Telegram
            # отклонял отправку целиком, и запасной вариант молча слал
            # только текст, без фото. Теперь фото ВСЕГДА идут отдельно от
            # текста, без caption — лимит тут вообще не может сработать.
            from aiogram.types import InputMediaPhoto
            for i in range(0, len(photo_ids), 10):
                batch = photo_ids[i:i + 10]
                try:
                    if len(batch) == 1:
                        await bot.send_photo(chat_id=chat_id, photo=batch[0])
                    else:
                        await bot.send_media_group(chat_id=chat_id, media=[InputMediaPhoto(media=fid) for fid in batch])
                except Exception as e:
                    print(f"[Foreman] Не удалось отправить пачку фото отчёта {report.id}: {e}")
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
        else:
            await _send_text_only()
    except Exception as e:
        print(f"[Foreman] Не удалось отправить карточку отчёта {report.id}: {e}")
        # НОВОЕ: раньше на этом сбой карточки замолкал полностью — теперь
        # обязательно пробуем хотя бы текстовый вариант без фото, чтобы
        # бригадир в любом случае увидел карточку и мог принять решение.
        try:
            await _send_text_only()
        except Exception as e2:
            print(f"[Foreman] Не удалось отправить даже текстовый вариант карточки {report.id}: {e2}")


# ── Подтвердить процент выполнения (одним тапом — по числу от ИИ) ──
@router.callback_query(F.data.startswith("confirm_pct:"))
async def process_confirm_pct(callback: types.CallbackQuery, state: FSMContext):
    report_id = int(callback.data.split(":")[1])
    foreman = await User.objects.filter(telegram_user_id=callback.from_user.id).select_related('active_project').afirst()
    if not foreman:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    report = await WorkReport.objects.filter(id=report_id).select_related('task', 'user', 'project').afirst()
    if not report:
        await callback.answer("Отчёт не найден", show_alert=True)
        return
    if not foreman.active_project or report.project_id != foreman.active_project_id:
        await callback.answer("Этот отчёт относится к другому объекту", show_alert=True)
        return

    if report.ai_suggested_pct is None:
        await state.update_data(pct_report_id=report_id)
        await state.set_state(PercentInput.waiting_for_pct)
        await callback.answer()
        await callback.message.answer(
            "ИИ не смог предложить процент. Введите число от 0 до 100:",
            reply_markup=cancel_reply_keyboard()
        )
        return

    await callback.answer("Подтверждено", show_alert=True)
    await callback.message.edit_reply_markup(reply_markup=None)
    await _apply_confirmed_pct(callback.bot, callback.message, foreman, report, report.ai_suggested_pct)


@router.callback_query(F.data.startswith("edit_pct:"))
async def process_edit_pct(callback: types.CallbackQuery, state: FSMContext):
    """НОВОЕ: бригадир может ввести свой процент в любой момент, не только
    когда ИИ не смог предложить число — если он не согласен с оценкой ИИ."""
    report_id = int(callback.data.split(":")[1])
    foreman = await User.objects.filter(telegram_user_id=callback.from_user.id).select_related('active_project').afirst()
    if not foreman:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    report = await WorkReport.objects.filter(id=report_id).select_related('project').afirst()
    if not report:
        await callback.answer("Отчёт не найден", show_alert=True)
        return
    if not foreman.active_project or report.project_id != foreman.active_project_id:
        await callback.answer("Этот отчёт относится к другому объекту", show_alert=True)
        return

    await state.update_data(pct_report_id=report_id)
    await state.set_state(PercentInput.waiting_for_pct)
    await callback.answer()
    await callback.message.answer("Введите свой процент выполнения (0-100):", reply_markup=cancel_reply_keyboard())


@router.message(PercentInput.waiting_for_pct)
async def process_manual_pct(message: types.Message, state: FSMContext):
    raw = message.text.strip().replace("%", "")
    if not raw.isdigit() or not (0 <= int(raw) <= 100):
        await message.answer("Введите число от 0 до 100.")
        return

    # ИЗМЕНЕНО: раньше число сохранялось сразу же, как только его ввели —
    # не давая возможности передумать/поправить опечатку. Теперь это только
    # черновик — реально сохраняется в базу лишь по явному "Подтвердить".
    pct = int(raw)
    await state.update_data(pending_pct=pct)
    await message.answer(
        f"Вы ввели {pct}%. Подтвердить именно эту цифру?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"✅ Подтвердить {pct}%", callback_data="confirm_manual_pct")],
            [InlineKeyboardButton(text="✏️ Ввести другое число", callback_data="retry_manual_pct")],
        ])
    )


@router.callback_query(PercentInput.waiting_for_pct, F.data == "confirm_manual_pct")
async def confirm_manual_pct_final(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    foreman = await User.objects.filter(telegram_user_id=callback.from_user.id).afirst()
    report = await WorkReport.objects.filter(id=data.get("pct_report_id")).select_related('task', 'user').afirst()
    if not report:
        await state.clear()
        await callback.answer()
        await callback.message.answer("Отчёт не найден.", reply_markup=foreman_main_keyboard())
        return

    pct = data.get("pending_pct")
    await state.clear()
    await callback.answer("Сохранено", show_alert=True)
    await callback.message.edit_reply_markup(reply_markup=None)
    await _apply_confirmed_pct(callback.bot, callback.message, foreman, report, pct)


@router.callback_query(PercentInput.waiting_for_pct, F.data == "retry_manual_pct")
async def retry_manual_pct(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text("Хорошо, введите другое число процента (0-100):")


async def _try_shift_phase_tasks(task) -> str:
    """
    НОВОЕ: если задача завершилась позже своего срока (due_at), сдвигает
    оставшиеся незакрытые задачи ТОГО ЖЕ этапа на ту же задержку — но
    только если это укладывается в резерв этапа (phase.due_at +
    phase.reserve_days). Сам срок этапа НИКОГДА не сдвигается автоматически
    — если сдвиг вышел бы за пределы резерва, создаётся алерт для
    менеджера, а решение (юридический вопрос — перезаключать ли договор)
    остаётся за человеком.

    Возвращает короткую строку-примечание для сообщения бригадиру (пусто,
    если сдвига не потребовалось).
    """
    from datetime import timedelta
    from core.models import Alert

    if not task.due_at:
        return ""

    now = timezone.now()
    if now <= task.due_at:
        return ""  # задача не просрочена, сдвигать нечего

    delay = now - task.due_at
    phase = task.phase

    remaining_tasks = [t async for t in Task.objects.filter(phase=phase).exclude(id=task.id).exclude(status="done")]
    if not remaining_tasks:
        return ""

    if phase.due_at:
        phase_limit = phase.due_at + timedelta(days=phase.reserve_days)
        latest_due = max((t.due_at for t in remaining_tasks if t.due_at), default=None)
        if latest_due and (latest_due + delay) > phase_limit:
            # Не укладывается в резерв — НЕ сдвигаем автоматически,
            # сигнализируем менеджеру, что нужно решение человека.
            await Alert.objects.acreate(
                project=task.project, task=task, type="delay_risk", level=2,
                description=(
                    f"Задача «{task.title}» завершена с задержкой {delay.days} дн. — "
                    f"автоматический сдвиг остальных задач этапа «{phase.name}» вышел бы "
                    f"за пределы резерва ({phase.reserve_days} дн.). Требуется решение "
                    f"человека — возможен вопрос перезаключения договора."
                ),
            )
            return " ⚠️ Задержка превышает резерв этапа — уведомление отправлено менеджеру, сроки не сдвинуты автоматически."

    # Укладывается в резерв — сдвигаем остальные задачи этапа
    for t in remaining_tasks:
        if t.due_at:
            t.due_at = t.due_at + delay
        if t.planned_start_at:
            t.planned_start_at = t.planned_start_at + delay
        await t.asave()

    return f" Остальные задачи этапа сдвинуты на {delay.days} дн. (в пределах резерва этапа)."


async def _apply_confirmed_pct(bot, message_obj, foreman, report, pct: int):
    """Общая логика подтверждения процента — используется и при быстром
    подтверждении числа от ИИ, и при ручном вводе."""
    report.confirmed_pct = pct
    report.acknowledged = True
    await report.asave()

    task = report.task
    task.progress_pct = pct
    shift_note = ""
    if pct >= 100:
        task.status = "done"
        task.closed_by = foreman
        await task.asave()
        shift_note = await _try_shift_phase_tasks(task)
    else:
        await task.asave()

    status_note = " Задача закрыта! 🎉" if pct >= 100 else ""
    await message_obj.answer(f"✅ Подтверждено: {pct}% по задаче «{task.title}».{status_note}{shift_note}", reply_markup=foreman_main_keyboard())

    if report.user.telegram_user_id:
        try:
            note_text = f"✅ Бригадир подтвердил прогресс по задаче «{task.title}»: {pct}%."
            if pct >= 100:
                note_text += " Задача закрыта, отличная работа! 🎉"
            await bot.send_message(chat_id=report.user.telegram_user_id, text=note_text)
        except Exception:
            pass


# ── «Спросить у мастера» — короткое сообщение, не меняет процент ──
@router.callback_query(F.data.startswith("note_report:"))
async def process_note_report_start(callback: types.CallbackQuery, state: FSMContext):
    report_id = int(callback.data.split(":")[1])
    foreman = await User.objects.filter(telegram_user_id=callback.from_user.id).select_related('active_project').afirst()
    if not foreman:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    report = await WorkReport.objects.filter(id=report_id).select_related('project').afirst()
    if not report:
        await callback.answer("Отчёт не найден", show_alert=True)
        return
    if not foreman.active_project or report.project_id != foreman.active_project_id:
        await callback.answer("Этот отчёт относится к другому объекту", show_alert=True)
        return

    await state.update_data(note_report_id=report_id)
    await state.set_state(ForemanNoteWizard.waiting_for_note_text)
    await callback.answer()
    await callback.message.answer("Напишите сообщение для мастера:", reply_markup=cancel_reply_keyboard())


@router.message(ForemanNoteWizard.waiting_for_note_text)
async def process_note_report_text(message: types.Message, state: FSMContext):
    data = await state.get_data()
    foreman = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    report = await WorkReport.objects.filter(id=data["note_report_id"]).select_related('user', 'task').afirst()

    if not report:
        await state.clear()
        await message.answer("Отчёт не найден.", reply_markup=foreman_main_keyboard())
        return

    await ForemanNote.objects.acreate(report=report, author=foreman, text=message.text)
    # НЕ помечаем acknowledged=True здесь — вопрос ещё не решён, отчёт
    # по-прежнему должен быть виден в "Проверить отчеты" до того, как
    # придёт ответ и бригадир примет решение (подтвердит процент или
    # отправит на доработку).
    await state.clear()
    await message.answer("Вопрос отправлен мастеру. Отчёт остаётся в очереди до решения.", reply_markup=foreman_main_keyboard())

    if report.user.telegram_user_id:
        try:
            await message.bot.send_message(
                chat_id=report.user.telegram_user_id,
                text=f"💬 Бригадир по задаче «{report.task.title}»:\n\n{message.text}"
            )
        except Exception as e:
            print(f"[Foreman] Не удалось переслать сообщение мастеру: {e}")


# ── На доработку ──
@router.callback_query(F.data.startswith("reject_rep:"))
async def process_reject_report(callback: types.CallbackQuery, state: FSMContext):
    report_id = int(callback.data.split(":")[1])
    foreman = await User.objects.filter(telegram_user_id=callback.from_user.id).afirst()
    if not foreman:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    report = await WorkReport.objects.filter(id=report_id).select_related('task', 'user').afirst()
    if not report:
        await callback.answer("Отчёт не найден", show_alert=True)
        return

    # НОВОЕ: если у мастера ЕЩЁ АКТУАЛЬНАЯ проблема — комментарий с решением
    # ОБЯЗАТЕЛЕН, нельзя просто отправить на доработку без объяснения, что
    # мастеру делать с этой проблемой дальше.
    if report.blocker_flag and report.blocker_resolved is False:
        await state.update_data(reject_report_id=report_id)
        await state.set_state(ForemanNoteWizard.waiting_for_reject_comment)
        await callback.answer()
        await callback.message.answer(
            "У мастера ещё актуальная проблема — обязательно напишите комментарий "
            "с решением, он уйдёт вместе с отправкой на доработку:",
            reply_markup=cancel_reply_keyboard()
        )
        return

    try:
        task = await TaskService.update_task_status(user_id=foreman.id, task_id=report.task_id, new_status="rework")
    except TaskPermissionError as e:
        await callback.answer(e.message, show_alert=True)
        return

    report.acknowledged = True
    await report.asave()

    await callback.answer("Отправлено на доработку", show_alert=True)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(f"❌ Отчёт #{report.id} отклонён. Задача «{task.title}» на доработке.")

    if report.user.telegram_user_id:
        try:
            await callback.bot.send_message(
                chat_id=report.user.telegram_user_id,
                text=f"⚠️ Прораб вернул задачу «{task.title}» на доработку. Исправьте и сдайте отчёт заново.",
            )
        except Exception:
            pass


@router.message(ForemanNoteWizard.waiting_for_reject_comment)
async def process_reject_with_comment(message: types.Message, state: FSMContext):
    data = await state.get_data()
    foreman = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    report = await WorkReport.objects.filter(id=data["reject_report_id"]).select_related('task', 'user').afirst()

    if not report:
        await state.clear()
        await message.answer("Отчёт не найден.", reply_markup=foreman_main_keyboard())
        return

    try:
        task = await TaskService.update_task_status(user_id=foreman.id, task_id=report.task_id, new_status="rework")
    except TaskPermissionError as e:
        await message.answer(e.message)
        return

    report.acknowledged = True
    await report.asave()

    # НОВОЕ: сохраняем сам комментарий — раньше он только отправлялся
    # сообщением мастеру и нигде не оставался, из-за чего клиент не мог
    # увидеть, как бригадир решил проблему.
    await ForemanNote.objects.acreate(report=report, author=foreman, text=message.text)

    await state.clear()

    await message.answer(f"❌ Отчёт #{report.id} отклонён. Задача «{task.title}» на доработке.", reply_markup=foreman_main_keyboard())

    if report.user.telegram_user_id:
        try:
            await message.bot.send_message(
                chat_id=report.user.telegram_user_id,
                text=(
                    f"⚠️ Прораб вернул задачу «{task.title}» на доработку.\n\n"
                    f"Комментарий по вашей проблеме: {message.text}\n\n"
                    "Исправьте и сдайте отчёт заново."
                ),
            )
        except Exception:
            pass


# =========================================================================
# ПРИХОД МАТЕРИАЛОВ — фото (ИИ-черновик) или вручную, поставщик из Supplier
# =========================================================================

@router.message(F.text == "\U0001F4E6 Приход материалов/чека")
async def start_material_delivery(message: types.Message, state: FSMContext):
    user, error = await _get_foreman(message.from_user.id)
    if error:
        await message.answer(error)
        return

    buttons = [
        [InlineKeyboardButton(text="📷 Прислать фото накладной", callback_data="md_method:photo")],
        [InlineKeyboardButton(text="✍️ Ввести вручную", callback_data="md_method:manual")],
        cancel_inline_button(),
    ]
    await state.set_state(MaterialDelivery.choosing_method)
    await message.answer("Как хотите внести приход материалов?", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(MaterialDelivery.choosing_method, F.data == "md_method:photo")
async def md_choose_photo(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(MaterialDelivery.waiting_for_photo)
    await callback.answer()
    await callback.message.edit_text("Пришлите фото накладной или самого товара:")


@router.message(MaterialDelivery.waiting_for_photo, F.photo)
async def md_process_photo(message: types.Message, state: FSMContext):
    file_id = message.photo[-1].file_id
    await state.update_data(photo_file_id=file_id)

    await message.answer("⏳ _Распознаю накладную..._", parse_mode="Markdown")
    result = await analyze_material_delivery_photo(message.bot, file_id)

    if result["status"] != "ok" or not result["items"]:
        await message.answer(
            "Не удалось распознать накладную автоматически. Введите данные вручную.\n\n"
            "Название материала:",
            reply_markup=cancel_reply_keyboard()
        )
        await state.set_state(MaterialDelivery.waiting_for_manual_name)
        return

    await state.update_data(draft_items=result["items"])
    items_text = "\n".join(f"• {i.get('name', '?')} — {i.get('quantity', '?')}" for i in result["items"])

    buttons = [
        [InlineKeyboardButton(text="✅ Подтвердить", callback_data="md_confirm")],
        [InlineKeyboardButton(text="✏️ Исправить вручную", callback_data="md_correct")],
        cancel_inline_button(),
    ]
    await state.set_state(MaterialDelivery.waiting_for_draft_confirm)
    await message.answer(
        f"Похоже, привезли:\n{items_text}\n\nВсё верно?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@router.callback_query(MaterialDelivery.waiting_for_draft_confirm, F.data == "md_correct")
async def md_correct_manually(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(MaterialDelivery.waiting_for_manual_name)
    await callback.answer()
    await callback.message.edit_text("Хорошо, введите вручную.\n\nНазвание материала:")


@router.callback_query(MaterialDelivery.waiting_for_draft_confirm, F.data == "md_confirm")
async def md_confirm_draft(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    user, error = await _get_foreman(callback.from_user.id)
    if error:
        await state.clear()
        await callback.answer()
        await callback.message.answer(error)
        return

    from services.telegram_files import download_telegram_photo
    from django.core.files.base import ContentFile
    photo_bytes = None
    photo_filename = None
    if data.get("photo_file_id"):
        try:
            downloaded = await download_telegram_photo(
                callback.bot, data["photo_file_id"], filename_prefix="material_delivery"
            )
            photo_bytes = downloaded.read()
            photo_filename = downloaded.name
        except Exception as e:
            print(f"[Foreman] Не удалось скачать фото накладной в постоянное хранилище: {e}")

    for item in data.get("draft_items", []):
        # НОВОЕ: свежая копия ContentFile на каждую запись — один и тот же
        # объект файла нельзя сохранить дважды подряд (после первого
        # сохранения его "позиция чтения" уже в конце, вторая запись
        # получила бы пустой файл).
        photo_image = ContentFile(photo_bytes, name=photo_filename) if photo_bytes else None
        await MaterialConsumption.objects.acreate(
            project=user.active_project,
            user=user,
            record_type="delivery",
            material_name=item.get("name", "Не распознано"),
            quantity=item.get("quantity", "не указано"),
            telegram_file_id=data.get("photo_file_id"),
            photo_image=photo_image,
        )

    await state.clear()
    await callback.answer("Сохранено!", show_alert=True)
    await callback.message.edit_text("✅ Приход материалов сохранён.")
    await callback.message.answer("Меню:", reply_markup=foreman_main_keyboard())


@router.callback_query(MaterialDelivery.choosing_method, F.data == "md_method:manual")
async def md_choose_manual(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(MaterialDelivery.waiting_for_manual_name)
    await callback.answer()
    await callback.message.edit_text("Название материала:")


@router.message(MaterialDelivery.waiting_for_manual_name)
async def md_manual_name(message: types.Message, state: FSMContext):
    await state.update_data(manual_name=message.text)
    await state.set_state(MaterialDelivery.waiting_for_manual_quantity)
    await message.answer("Количество:", reply_markup=cancel_reply_keyboard())


@router.message(MaterialDelivery.waiting_for_manual_quantity)
async def md_manual_quantity(message: types.Message, state: FSMContext):
    await state.update_data(manual_quantity=message.text)

    user, error = await _get_foreman(message.from_user.id)
    if error:
        await state.clear()
        await message.answer(error)
        return

    suppliers = []
    async for s in Supplier.objects.all()[:10]:
        suppliers.append(s)

    buttons = [[InlineKeyboardButton(text=s.name, callback_data=f"md_supplier:{s.id}")] for s in suppliers]
    buttons.append([InlineKeyboardButton(text="➕ Новый поставщик", callback_data="md_supplier:new")])
    buttons.append(cancel_inline_button())

    await state.set_state(MaterialDelivery.waiting_for_manual_supplier)
    await message.answer("От какого поставщика?", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(MaterialDelivery.waiting_for_manual_supplier, F.data.startswith("md_supplier:"))
async def md_manual_supplier(callback: types.CallbackQuery, state: FSMContext):
    choice = callback.data.split(":")[1]

    if choice == "new":
        await state.update_data(awaiting_new_supplier=True)
        await callback.answer()
        await callback.message.edit_text("Введите название нового поставщика:")
        return

    data = await state.get_data()
    user, error = await _get_foreman(callback.from_user.id)
    if error:
        await state.clear()
        await callback.answer()
        return

    supplier = await Supplier.objects.filter(id=int(choice)).afirst()
    await MaterialConsumption.objects.acreate(
        project=user.active_project,
        user=user,
        record_type="delivery",
        material_name=data["manual_name"],
        quantity=data["manual_quantity"],
        supplier=supplier,
    )
    await state.clear()
    await callback.answer("Сохранено!", show_alert=True)
    await callback.message.edit_text("✅ Приход материалов сохранён.")
    await callback.message.answer("Меню:", reply_markup=foreman_main_keyboard())


@router.message(MaterialDelivery.waiting_for_manual_supplier)
async def md_new_supplier_name(message: types.Message, state: FSMContext):
    data = await state.get_data()
    if not data.get("awaiting_new_supplier"):
        return

    user, error = await _get_foreman(message.from_user.id)
    if error:
        await state.clear()
        await message.answer(error)
        return

    supplier, _ = await Supplier.objects.aget_or_create(name=message.text)
    await MaterialConsumption.objects.acreate(
        project=user.active_project,
        user=user,
        record_type="delivery",
        material_name=data["manual_name"],
        quantity=data["manual_quantity"],
        supplier=supplier,
    )
    await state.clear()
    await message.answer("✅ Приход материалов сохранён.", reply_markup=foreman_main_keyboard())


# =========================================================================
# СООБЩЕНИЯ ОТ КЛИЕНТОВ (новое) — отдельный раздел, не смешивается с
# "Проверить отчеты"/приходом материалов. Ответ на конкретное сообщение —
# общий обработчик в common.py (см. reply_msg: там же).
# =========================================================================

@router.message(F.text == "\u2709 Сообщения")
async def list_client_messages_foreman(message: types.Message):
    user, error = await _get_foreman(message.from_user.id)
    if error:
        await message.answer(error)
        return

    messages = []
    async for m in ClientMessage.objects.filter(
        project=user.active_project, target_role="foreman"
    ).exclude(status="replied").select_related('client').order_by('-created_at'):
        messages.append(m)

    if not messages:
        await message.answer("Нет новых сообщений от клиентов.")
        return

    await message.answer(f"Сообщений, ожидающих ответа: {len(messages)}")

    for m in messages:
        related_label = " (по проблеме)" if m.related_alert_id else ""
        text = f"💬 От {m.client.first_name}{related_label}\n\n{m.text}"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Ответить", callback_data=f"reply_msg:{m.id}")]])
        await message.answer(text, reply_markup=kb)
        if m.status == "unread":
            m.status = "read"
            await m.asave()

