from aiogram import Router, F, types
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from core.models import User, Task, Phase, WorkReport, MediaAsset, ProjectMember
from core.bot_keyboards import worker_main_keyboard, qa_main_keyboard
from services.ai_service import generate_qa_phase_analysis, answer_norms_question, clean_for_telegram

router = Router()


# =========================================================================
# СОСТОЯНИЯ FSM
# =========================================================================

class DefectCreation(StatesGroup):
    waiting_for_title = State()
    waiting_for_photo = State()

class PhaseRejection(StatesGroup):
    waiting_for_comment = State()

class NormsQuestion(StatesGroup):
    waiting_for_question = State()


def cancel_reply_keyboard():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Отмена")]], resize_keyboard=True)


async def _get_qa(tg_id: int):
    """Общая проверка: пользователь существует, это технадзор, и у него
    выбран активный объект. Возвращает (user, error_message)."""
    user = await User.objects.filter(telegram_user_id=tg_id).select_related('active_project').afirst()
    if not user or user.role != "qa":
        return None, "Доступ ограничен. Функция только для технадзора."
    if not user.active_project:
        return None, "У вас не выбран активный объект."
    return user, None


# ── Отмена — работает на любом шаге ──
@router.message(StateFilter(DefectCreation, PhaseRejection, NormsQuestion), F.text == "❌ Отмена")
async def cancel_any_wizard(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=qa_main_keyboard())


# =========================================================================
# ПРИЁМКА ЭТАПОВ — реактивно, по сигналу от рабочего ("Сдать этап")
# =========================================================================

@router.message(F.text == "\U0001F3D7 Приёмка этапов")
async def list_phases_for_review(message: types.Message):
    user, error = await _get_qa(message.from_user.id)
    if error:
        await message.answer(error)
        return

    phases = []
    async for phase in Phase.objects.filter(project=user.active_project, status="ready_for_review"):
        phases.append(phase)

    if not phases:
        await message.answer("Нет этапов, ожидающих приёмки. Всё разобрано!")
        return

    buttons = [[InlineKeyboardButton(text=phase.name, callback_data=f"review_phase:{phase.id}")] for phase in phases]
    await message.answer(
        f"Этапы, ожидающие приёмки на объекте «{user.active_project.name}»:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@router.callback_query(F.data.startswith("review_phase:"))
async def open_phase_review(callback: types.CallbackQuery):
    phase_id = int(callback.data.split(":")[1])
    user, error = await _get_qa(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return

    phase = await Phase.objects.filter(id=phase_id).select_related('project').afirst()
    if not phase or phase.project_id != user.active_project_id:
        await callback.answer("Этот этап относится к другому объекту", show_alert=True)
        return

    await callback.answer()

    # Собираем РЕАЛЬНЫЕ тексты отчётов рабочих по задачам этапа (не просто
    # статус) + все фото — чтобы технадзор видел, что реально сделано,
    # а не общие советы "на что смотреть".
    tasks_lines = []
    photo_file_ids = []
    async for task in Task.objects.filter(phase=phase):
        report_lines = []
        async for report in WorkReport.objects.filter(task=task).select_related('user').order_by('submitted_at'):
            line = f"  {report.user.first_name}: {report.text} (часов: {report.hours_spent})"
            # НОВОЕ: раньше проблема, указанная мастером, вообще не попадала
            # в текст для ИИ — анализ строился только по тексту "что
            # сделано", ИИ физически не мог знать о проблемах.
            if report.blocker_flag:
                if report.blocker_resolved:
                    line += f"\n    ⚠️ Была проблема (решена мастером самостоятельно): {report.blocker_text} — решение: {report.blocker_resolution_text}"
                else:
                    line += f"\n    ⚠️ ЕЩЁ АКТУАЛЬНАЯ проблема: {report.blocker_text}"
            report_lines.append(line)
            async for asset in MediaAsset.objects.filter(report=report):
                photo_file_ids.append(asset.telegram_file_id)

        task_block = f"{task.title} ({task.get_status_display()}):\n" + (
            "\n".join(report_lines) if report_lines else "  (отчётов нет)"
        )
        tasks_lines.append(task_block)

    reports_summary = "\n\n".join(tasks_lines) if tasks_lines else "задач нет"
    has_any_photo = bool(photo_file_ids)

    await callback.message.answer("⏳ Анализирую отчёты по этапу...")
    checklist_text = clean_for_telegram(await generate_qa_phase_analysis(phase.name, reports_summary))
    if checklist_text is None:
        checklist_text = "⚠️ Анализ ИИ временно недоступен — проверяйте по своему опыту и актуальным нормативам."

    photo_note = (
        "\n\n📸 Фотоотчёт по задачам этого этапа можно посмотреть в разделе «Фотоотчёты»."
        if has_any_photo else ""
    )

    photo_warning = ""
    can_approve = True
    if phase.requires_photo_proof and not has_any_photo:
        can_approve = False
        photo_warning = (
            "\n\n🚫 Этот этап помечен как «требует фотофиксации» (скрытые работы), "
            "но ни в одном отчёте по его задачам нет фото. Утвердить нельзя, пока "
            "не появится хотя бы одно фото."
        )

    task_titles = "; ".join(t.title for t in [task async for task in Task.objects.filter(phase=phase)])

    text = (
        f"\U0001F3D7 Этап «{phase.name}» — {phase.project.name}\n\n"
        f"Задачи: {task_titles}\n\n"
        f"{checklist_text}"
        f"{photo_note}"
        f"{photo_warning}"
    )

    buttons = []
    if can_approve:
        buttons.append(InlineKeyboardButton(text="✅ Утвердить", callback_data=f"approve_phase:{phase.id}"))
    buttons.append(InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject_phase:{phase.id}"))

    await callback.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]))


@router.callback_query(F.data.startswith("approve_phase:"))
async def process_approve_phase(callback: types.CallbackQuery):
    phase_id = int(callback.data.split(":")[1])
    user, error = await _get_qa(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return

    phase = await Phase.objects.filter(id=phase_id).select_related('project').afirst()
    if not phase or phase.project_id != user.active_project_id:
        await callback.answer("Этот этап относится к другому объекту", show_alert=True)
        return

    # Повторная проверка жёсткого правила — на случай, если что-то изменилось
    # между открытием карточки и нажатием кнопки.
    if phase.requires_photo_proof:
        has_photo = False
        async for task in Task.objects.filter(phase=phase):
            async for report in WorkReport.objects.filter(task=task):
                if await MediaAsset.objects.filter(report=report).aexists():
                    has_photo = True
        if not has_photo:
            await callback.answer("Нельзя утвердить без фото скрытых работ", show_alert=True)
            return

    phase.status = "completed"
    phase.approved_by = user
    await phase.asave()

    await callback.answer("Этап утверждён!", show_alert=True)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(f"✅ Этап «{phase.name}» утверждён технадзором.")

    async for task in Task.objects.filter(phase=phase).prefetch_related('assignees'):
        async for worker in task.assignees.all():
            if worker.telegram_user_id:
                try:
                    await callback.bot.send_message(
                        chat_id=worker.telegram_user_id,
                        text=f"✅ Технадзор утвердил этап «{phase.name}» — {phase.project.name}."
                    )
                except Exception:
                    pass


@router.callback_query(F.data.startswith("reject_phase:"))
async def start_reject_phase(callback: types.CallbackQuery, state: FSMContext):
    phase_id = int(callback.data.split(":")[1])
    user, error = await _get_qa(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return

    phase = await Phase.objects.filter(id=phase_id).afirst()
    if not phase or phase.project_id != user.active_project_id:
        await callback.answer("Этот этап относится к другому объекту", show_alert=True)
        return

    await state.update_data(reject_phase_id=phase_id)
    await state.set_state(PhaseRejection.waiting_for_comment)
    await callback.answer()
    await callback.message.answer(
        "Опишите, что нужно исправить (это увидят исполнители этапа):",
        reply_markup=cancel_reply_keyboard()
    )


@router.message(PhaseRejection.waiting_for_comment)
async def process_reject_phase_comment(message: types.Message, state: FSMContext):
    data = await state.get_data()
    phase = await Phase.objects.filter(id=data["reject_phase_id"]).select_related('project').afirst()

    if not phase:
        await state.clear()
        await message.answer("Этап не найден.", reply_markup=qa_main_keyboard())
        return

    phase.status = "in_progress"
    await phase.asave()
    await state.clear()

    await message.answer(f"❌ Этап «{phase.name}» отклонён и возвращён в работу.", reply_markup=qa_main_keyboard())

    async for task in Task.objects.filter(phase=phase).prefetch_related('assignees'):
        async for worker in task.assignees.all():
            if worker.telegram_user_id:
                try:
                    await message.bot.send_message(
                        chat_id=worker.telegram_user_id,
                        text=(
                            f"❌ Технадзор отклонил этап «{phase.name}» — {phase.project.name}.\n\n"
                            f"Замечание: {message.text}"
                        ),
                        reply_markup=worker_main_keyboard()
                    )
                except Exception:
                    pass


# =========================================================================
# ОТКРЫТЬ ЗАМЕЧАНИЕ (как было — фиксация брака с обязательным фото)
# =========================================================================

@router.message(F.text == "\U0001F6A8 Открыть замечание")
async def start_defect_creation(message: types.Message, state: FSMContext):
    user, error = await _get_qa(message.from_user.id)
    if error:
        await message.answer(error)
        return

    await state.set_state(DefectCreation.waiting_for_title)
    await message.answer(
        "Фиксация брака / замечания\n\nШаг 1 из 2: Опишите текстом, какой дефект вы обнаружили:",
        reply_markup=cancel_reply_keyboard()
    )

@router.message(DefectCreation.waiting_for_title)
async def process_defect_title(message: types.Message, state: FSMContext):
    await state.update_data(defect_title=message.text)
    await state.set_state(DefectCreation.waiting_for_photo)
    await message.answer("Шаг 2 из 2: Пришлите фотографию дефекта (обязательно):")

@router.message(DefectCreation.waiting_for_photo, F.photo)
async def process_defect_photo(message: types.Message, state: FSMContext):
    file_id = message.photo[-1].file_id
    data = await state.get_data()

    qa, error = await _get_qa(message.from_user.id)
    if error:
        await state.clear()
        await message.answer(error)
        return

    phase = await Phase.objects.filter(project=qa.active_project, status="in_progress").afirst()
    if not phase:
        phase = await Phase.objects.filter(project=qa.active_project).afirst()

    foreman_member = await ProjectMember.objects.filter(project=qa.active_project, user__role="foreman").select_related('user').afirst()

    task = await Task.objects.acreate(
        project=qa.active_project,
        phase=phase,
        title=f"Устранить дефект: {data['defect_title']}",
        status="rework",
    )
    if foreman_member:
        await task.assignees.aadd(foreman_member.user)

    await state.clear()
    await message.answer(
        f"✅ Замечание зафиксировано как задача №{task.id} на доработку!",
        reply_markup=qa_main_keyboard()
    )

    if foreman_member and foreman_member.user.telegram_user_id:
        try:
            await message.bot.send_photo(
                chat_id=foreman_member.user.telegram_user_id,
                photo=file_id,
                caption=(
                    f"🚨 Получено замечание от технадзора!\n\n"
                    f"Объект: {qa.active_project.name}\n"
                    f"Замечание: {data['defect_title']}\n"
                    f"Создана задача №{task.id} на доработку."
                )
            )
        except Exception as e:
            print(f"[QA] Не удалось отправить пуш прорабу: {e}")


# =========================================================================
# ВОПРОС ПО НОРМАТИВАМ (новое) — ИИ отвечает с явной пометкой приблизительности
# =========================================================================

@router.message(F.text == "\U0001F4D8 Вопрос по нормативам")
async def start_norms_question(message: types.Message, state: FSMContext):
    user, error = await _get_qa(message.from_user.id)
    if error:
        await message.answer(error)
        return

    await state.set_state(NormsQuestion.waiting_for_question)
    await message.answer(
        "Задайте вопрос по нормативам (например: «какой допуск отклонения стены по СНиП») — "
        "можно спросить сколько угодно вопросов подряд, пока не нажмёте «Выйти»:",
        reply_markup=_norms_session_keyboard()
    )


def _norms_session_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🚪 Выйти")]],
        resize_keyboard=True
    )


@router.message(NormsQuestion.waiting_for_question, F.text == "🚪 Выйти")
async def exit_norms_question(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Вышли из раздела вопросов по нормативам.", reply_markup=qa_main_keyboard())


@router.message(NormsQuestion.waiting_for_question)
async def process_norms_question(message: types.Message, state: FSMContext):
    # ИЗМЕНЕНО: НЕ выходим из состояния после ответа — можно спрашивать
    # дальше сколько угодно раз подряд, пока явно не нажали "Выйти".
    await message.answer("⏳ Ищу ответ...")

    answer = clean_for_telegram(await answer_norms_question(message.text))
    if answer is None:
        answer = "⚠️ ИИ временно недоступен. Свяжитесь с первоисточником норматива напрямую."

    await message.answer(answer, reply_markup=_norms_session_keyboard())


# =========================================================================
# ФОТООТЧЁТЫ (новое) — отдельный раздел от "Приёмки этапов", не смешивается
# с текстом решения. Смотрит на ТЕ ЖЕ этапы (status='ready_for_review'),
# поэтому как только этап утверждён или отклонён — он автоматически
# перестаёт попадать в этот список: фото никуда не удаляются из базы,
# просто больше не показываются здесь, раз решение уже принято.
# =========================================================================

@router.message(F.text == "\U0001F4F8 Фотоотчёты")
async def list_phases_for_photos(message: types.Message):
    user, error = await _get_qa(message.from_user.id)
    if error:
        await message.answer(error)
        return

    phases = []
    async for phase in Phase.objects.filter(project=user.active_project, status="ready_for_review"):
        phases.append(phase)

    if not phases:
        await message.answer("Нет этапов, ожидающих приёмки — фотоотчётов пока нет.")
        return

    buttons = [[InlineKeyboardButton(text=phase.name, callback_data=f"photo_phase:{phase.id}")] for phase in phases]
    await message.answer(
        f"По какому этапу посмотреть фотоотчёт на объекте «{user.active_project.name}»?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@router.callback_query(F.data.startswith("photo_phase:"))
async def list_tasks_for_photos(callback: types.CallbackQuery):
    phase_id = int(callback.data.split(":")[1])
    user, error = await _get_qa(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return

    phase = await Phase.objects.filter(id=phase_id, status="ready_for_review").afirst()
    if not phase or phase.project_id != user.active_project_id:
        await callback.answer("Этап не найден или уже решён", show_alert=True)
        return

    tasks = []
    async for task in Task.objects.filter(phase=phase):
        has_photo = await MediaAsset.objects.filter(report__task=task).aexists()
        if has_photo:
            tasks.append(task)

    await callback.answer()

    if not tasks:
        await callback.message.edit_text(f"По этапу «{phase.name}» фото пока нет.")
        return

    buttons = [[InlineKeyboardButton(text=t.title, callback_data=f"photo_task:{t.id}")] for t in tasks]
    await callback.message.edit_text(
        f"\U0001F4F8 Этап «{phase.name}» — задачи с фото:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )


@router.callback_query(F.data.startswith("photo_task:"))
async def send_task_photos(callback: types.CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    user, error = await _get_qa(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return

    task = await Task.objects.filter(id=task_id).select_related('project').afirst()
    if not task or task.project_id != user.active_project_id:
        await callback.answer("Задача относится к другому объекту", show_alert=True)
        return

    photo_file_ids = []
    async for report in WorkReport.objects.filter(task=task):
        async for asset in MediaAsset.objects.filter(report=report):
            photo_file_ids.append(asset.telegram_file_id)

    await callback.answer()

    if not photo_file_ids:
        await callback.message.answer(f"По задаче «{task.title}» фото нет.")
        return

    from aiogram.types import InputMediaPhoto
    await callback.message.answer(f"\U0001F4F8 {task.title}")
    for i in range(0, len(photo_file_ids), 10):
        batch = photo_file_ids[i:i + 10]
        try:
            if len(batch) == 1:
                await callback.message.answer_photo(batch[0])
            else:
                await callback.message.answer_media_group([InputMediaPhoto(media=fid) for fid in batch])
        except Exception as e:
            print(f"[QA] Не удалось отправить фото задачи: {e}")


# =========================================================================
# НОВОЕ: "Сообщения" — см. подробный комментарий в worker.py, тот же принцип.
# =========================================================================
@router.message(F.text.startswith("\u2709 Сообщения"))
async def list_client_messages_qa(message: types.Message):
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
