from aiogram import Router, F, types
from aiogram.filters import Command, StateFilter
from aiogram.types import ReplyKeyboardRemove, ReplyKeyboardMarkup, KeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from django.utils import timezone
from django.db.models import Q

from core.models import User, Project, ProjectMember, ClientMessage
from core.bot_keyboards import (
    phone_request_keyboard, 
    worker_main_keyboard, 
    foreman_main_keyboard,
    qa_main_keyboard,
    accountant_main_keyboard,
    client_main_keyboard,
    manager_main_keyboard,
    projects_selection_keyboard,
    language_choice_keyboard
)

router = Router()

async def greet_user(message: types.Message, user: User, state: FSMContext):
    if not user.is_active:
        await message.answer("Доступ к системе заблокирован администратором.")
        return

    # НОВОЕ: для ролей, требующих верификации (мастер/бригадир/технадзор/
    # бухгалтер/менеджер) — доступ к обычному меню закрыт, пока анкету не
    # одобрит менеджер. client/owner не затрагиваются.
    from core.bot_handlers.verification import needs_verification, start_verification_flow
    from core.models import UserVerification

    if await needs_verification(user):
        pending = await UserVerification.objects.filter(user=user, status="pending").aexists()
        rejected = await UserVerification.objects.filter(user=user, status="rejected").afirst()

        if pending:
            await message.answer(
                "Ваша анкета уже отправлена и ожидает проверки менеджером. "
                "Как только её одобрят, вам придёт уведомление."
            )
            return

        if rejected:
            await message.answer(
                f"Ваша предыдущая анкета была отклонена.\n\nПричина: {rejected.rejection_reason}\n\n"
                "Заполните анкету заново:"
            )

        await start_verification_flow(message, state, user)
        return

    memberships = []
    async for member in ProjectMember.objects.filter(user=user).select_related('project'):
        memberships.append(member)

    # ИЗМЕНЕНО: добавлен "manager" в исключение — менеджер видит ВСЕ объекты
    # сразу (через свой Mini App / /manager), ему не нужна персональная
    # привязка ProjectMember к конкретному объекту, как клиенту/рабочему.
    if user.role not in ["accountant", "manager"] and len(memberships) == 0:
        await message.answer(
            "Вы успешно авторизованы, но вас еще не прикрепили ни к одному строительному объекту. Обратитесь к менеджеру.",
            reply_markup=ReplyKeyboardRemove()
        )
        return

    # Если объектов несколько — просим выбрать активный в данный момент
    if len(memberships) > 1 and not user.active_project:
        await message.answer(
            f"Приветствуем, {user.first_name or user.username}!\n\n"
            "Пожалуйста, выберите объект, с которым вы хотите работать сейчас:", 
            reply_markup=projects_selection_keyboard(memberships)
        )
        return

    # Автовыбор единственного объекта по умолчанию
    if len(memberships) == 1 and not user.active_project:
        user.active_project = memberships[0].project
        await user.asave()

    # ВЫДАЧА ИНТЕРФЕЙСА НА ОСНОВЕ ВЕРИФИЦИРОВАННОЙ РОЛИ
    keyboards_map = {
        'worker': worker_main_keyboard,
        'foreman': foreman_main_keyboard,
        'qa': qa_main_keyboard,
        'accountant': accountant_main_keyboard,
        'client': client_main_keyboard,
        'manager': manager_main_keyboard,
            }
    
    get_keyboard = keyboards_map.get(user.role, client_main_keyboard)

    # НОВОЕ: клиенту показываем кнопку "Проверка сметы" только если у него
    # реально включена эта услуга хотя бы на одном объекте (галочка в
    # админке на ProjectMember), а не всегда.
    if user.role == "client":
        has_smeta = await ProjectMember.objects.filter(user=user, smeta_enabled=True).aexists()
        reply_markup = client_main_keyboard(show_smeta_check=has_smeta)
    else:
        unread = await get_unread_messages_count(user)
        reply_markup = get_keyboard(unread)

    welcome_text = (
        f"Рады видеть вас снова, {user.first_name or user.username}!\n\n"
        f"Текущий объект: {user.active_project.name if user.active_project else 'Все объекты'}.\n"
        f"Ваша роль: {user.get_role_display()}.\n\n"
        "Используйте меню внизу экрана для работы:"
    )
    await message.answer(welcome_text, reply_markup=reply_markup, parse_mode="Markdown")


@router.message(Command("start"))
async def send_welcome(message: types.Message, state: FSMContext):
    tg_id = message.from_user.id
    user = await User.objects.filter(telegram_user_id=tg_id).select_related('active_project').afirst()

    if user:
        await greet_user(message, user, state)
    else:
        from core.translations import t
        await message.answer(t("choose_language"), reply_markup=language_choice_keyboard())


@router.callback_query(F.data.startswith("set_lang:"))
async def process_language_choice(callback: types.CallbackQuery, state: FSMContext):
    from core.translations import t
    lang = callback.data.split(":")[1]
    await state.update_data(chosen_language=lang)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)

    welcome_str = t("welcome", lang, name=callback.from_user.first_name or ("друг" if lang == "ru" else "friend"))
    await callback.message.answer(welcome_str, reply_markup=phone_request_keyboard(lang))


@router.message(F.contact)
async def handle_contact(message: types.Message, state: FSMContext):
    contact = message.contact
    tg_id = message.from_user.id
    username = message.from_user.username
    first_name = message.from_user.first_name or "Клиент"

    raw_phone = contact.phone_number
    if not raw_phone.startswith("+"):
        raw_phone = "+" + raw_phone

    fsm_data = await state.get_data()
    chosen_language = fsm_data.get("chosen_language", "ru")

    user = await User.objects.filter(phone=raw_phone).select_related('active_project').afirst()

    if not user:
        user = await User.objects.acreate(
            telegram_user_id=tg_id,
            username=username,
            first_name=first_name,
            phone=raw_phone,
            role="client",
            is_active=True,
            language=chosen_language,
        )
        await greet_user(message, user, state)
    else:
        user.telegram_user_id = tg_id
        user.username = username
        if not user.language:
            user.language = chosen_language
        await user.asave()
        await greet_user(message, user, state)


# =========================================================================
# НОВОЕ: обработчик выбора объекта — раньше кнопки "Сменить объект" и выбор
# при первом входе (если объектов несколько) РИСОВАЛИСЬ, но нажатие на них
# никуда не вело — обработчика не существовало вообще. Один общий хендлер
# для всех ролей, использующих projects_selection_keyboard().
# =========================================================================
@router.callback_query(F.data.startswith("select_project:"))
async def process_select_project(callback: types.CallbackQuery):
    project_id = int(callback.data.split(":")[1])
    tg_id = callback.from_user.id

    user = await User.objects.filter(telegram_user_id=tg_id).afirst()
    if not user:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    # Проверка прав: пользователь должен реально быть привязан к этому объекту
    is_member = await ProjectMember.objects.filter(user=user, project_id=project_id).aexists()
    if not is_member:
        await callback.answer("Этот объект вам не принадлежит", show_alert=True)
        return

    project = await Project.objects.filter(id=project_id).afirst()
    if not project:
        await callback.answer("Объект не найден", show_alert=True)
        return

    user.active_project = project
    await user.asave()

    await callback.answer(f"Активный объект: {project.name}", show_alert=True)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer(f"✅ Теперь вы работаете с объектом «{project.name}».")


# =========================================================================
# НОВОЕ: ОТВЕТ НА СООБЩЕНИЕ КЛИЕНТА — ОБЩИЙ для бригадира и менеджера.
# Один обработчик, а не два разных (по одному в foreman.py/manager.py) —
# иначе оба зарегистрировали бы одинаковый callback_data "reply_msg:...",
# и сработал бы только первый по порядку роутер, второй — никогда.
# =========================================================================

class MessageReply(StatesGroup):
    waiting_for_reply = State()


def _cancel_reply_keyboard():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Отмена")]], resize_keyboard=True)


@router.message(StateFilter(MessageReply), F.text == "❌ Отмена")
async def cancel_message_reply(message: types.Message, state: FSMContext):
    await state.clear()
    tg_id = message.from_user.id
    user = await User.objects.filter(telegram_user_id=tg_id).afirst()
    keyboards_map = {
        'worker': worker_main_keyboard,
        'foreman': foreman_main_keyboard,
        'qa': qa_main_keyboard,
        'accountant': accountant_main_keyboard,
        'client': client_main_keyboard,
        'manager': manager_main_keyboard,
    }
    if user:
        unread = await get_unread_messages_count(user) if user.role != "client" else 0
        kb = keyboards_map.get(user.role, client_main_keyboard)(unread) if user.role != "client" else client_main_keyboard()
    else:
        kb = ReplyKeyboardRemove()
    await message.answer("Отменено.", reply_markup=kb)


@router.callback_query(F.data.startswith("reply_msg:"))
async def start_reply_to_client(callback: types.CallbackQuery, state: FSMContext):
    msg_id = int(callback.data.split(":")[1])
    tg_id = callback.from_user.id

    user = await User.objects.filter(telegram_user_id=tg_id).select_related('active_project').afirst()
    if not user or user.role == "client":
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    client_msg = await ClientMessage.objects.filter(id=msg_id).select_related('project').afirst()
    if not client_msg:
        await callback.answer("Сообщение не найдено", show_alert=True)
        return

    # НОВОЕ: сообщение может быть адресовано либо роли (target_role — старый
    # способ, только бригадир/менеджер), либо КОНКРЕТНОМУ человеку
    # (target_user — новое, из вкладки "Команда", любая роль).
    is_addressed_to_role = user.role in ("foreman", "manager") and client_msg.target_role == user.role
    is_addressed_to_me = client_msg.target_user_id == user.id
    if not is_addressed_to_role and not is_addressed_to_me:
        await callback.answer("Это сообщение адресовано не вам", show_alert=True)
        return

    # Бригадир может отвечать только на сообщения по своему активному объекту
    if user.role == "foreman" and client_msg.project_id != user.active_project_id:
        await callback.answer("Это сообщение относится к другому объекту", show_alert=True)
        return

    await state.update_data(reply_msg_id=msg_id)
    await state.set_state(MessageReply.waiting_for_reply)
    await callback.answer()
    await callback.message.answer("Напишите ответ клиенту:", reply_markup=_cancel_reply_keyboard())


@router.message(MessageReply.waiting_for_reply)
async def process_reply_to_client(message: types.Message, state: FSMContext):
    data = await state.get_data()
    tg_id = message.from_user.id

    replier = await User.objects.filter(telegram_user_id=tg_id).afirst()
    client_msg = await ClientMessage.objects.filter(id=data["reply_msg_id"]).select_related('client', 'project').afirst()

    if not client_msg:
        await state.clear()
        await message.answer("Сообщение не найдено.")
        return

    client_msg.reply_text = message.text
    client_msg.replied_by = replier
    client_msg.replied_at = timezone.now()
    client_msg.status = "replied"
    await client_msg.asave()
    await state.clear()

    keyboards_map = {
        'worker': worker_main_keyboard,
        'foreman': foreman_main_keyboard,
        'qa': qa_main_keyboard,
        'accountant': accountant_main_keyboard,
        'manager': manager_main_keyboard,
    }
    unread = await get_unread_messages_count(replier)
    kb = keyboards_map.get(replier.role, manager_main_keyboard)(unread)
    await message.answer("Ответ отправлен клиенту.", reply_markup=kb)

    if client_msg.client.telegram_user_id:
        try:
            await message.bot.send_message(
                chat_id=client_msg.client.telegram_user_id,
                text=f"💬 Ответ по объекту «{client_msg.project.name}»:\n\n{message.text}"
            )
        except Exception as e:
            print(f"[Common] Не удалось переслать ответ клиенту: {e}")


# =========================================================================
# НОВОЕ: общий подсчёт непрочитанных сообщений от клиентов — для метки
# "(N)" на кнопке "Сообщения" в меню каждой роли.
# =========================================================================
async def get_unread_messages_count(user) -> int:
    """
    Считает сообщения, ожидающие ответа: адресованные лично этому человеку
    (target_user), плюс — для бригадира/менеджера — ещё и адресованные их
    роли в целом (старый способ, target_role).
    """
    query = Q(target_user=user)
    if user.role == "foreman" and user.active_project_id:
        query |= Q(target_role="foreman", project_id=user.active_project_id)
    elif user.role == "manager":
        query |= Q(target_role="manager")

    return await ClientMessage.objects.filter(query).exclude(status="replied").acount()


# =========================================================================
# НОВОЕ: ответ сотрудника в ПОЛНОЦЕННОМ треде переписки (StaffChatMessage) —
# в отличие от старого reply_msg: (один ответ на одно сообщение старого
# формата), здесь ответ добавляется в общий тред, и клиент получает
# диплинк прямо в это же окно чата в Mini App.
# =========================================================================
class StaffChatReply(StatesGroup):
    waiting_for_reply = State()


@router.callback_query(F.data.startswith("reply_staffchat:"))
async def start_staffchat_reply(callback: types.CallbackQuery, state: FSMContext):
    _, staff_id, client_id, project_id = callback.data.split(":")
    tg_id = callback.from_user.id
    user = await User.objects.filter(telegram_user_id=tg_id).afirst()
    if not user or str(user.id) != staff_id:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    await state.update_data(sc_staff_id=staff_id, sc_client_id=client_id, sc_project_id=project_id)
    await state.set_state(StaffChatReply.waiting_for_reply)
    await callback.answer()
    await callback.message.answer("Напишите ответ клиенту:", reply_markup=_cancel_reply_keyboard())


@router.message(StateFilter(StaffChatReply.waiting_for_reply), F.text == "❌ Отмена")
async def cancel_staffchat_reply(message: types.Message, state: FSMContext):
    await state.clear()
    tg_id = message.from_user.id
    user = await User.objects.filter(telegram_user_id=tg_id).afirst()
    keyboards_map = {
        'worker': worker_main_keyboard,
        'foreman': foreman_main_keyboard,
        'qa': qa_main_keyboard,
        'accountant': accountant_main_keyboard,
        'client': client_main_keyboard,
        'manager': manager_main_keyboard,
    }
    if user:
        unread = await get_unread_messages_count(user) if user.role != "client" else 0
        kb = keyboards_map.get(user.role, client_main_keyboard)(unread) if user.role != "client" else client_main_keyboard()
    else:
        kb = ReplyKeyboardRemove()
    await message.answer("Отменено.", reply_markup=kb)


@router.message(StateFilter(StaffChatReply.waiting_for_reply))
async def process_staffchat_reply(message: types.Message, state: FSMContext):
    from core.models import StaffChatMessage, Project
    from core.bot_keyboards import open_staff_chat_keyboard

    data = await state.get_data()
    staff_id = data.get("sc_staff_id")
    client_id = data.get("sc_client_id")
    project_id = data.get("sc_project_id")
    await state.clear()

    staff_user = await User.objects.filter(id=staff_id).afirst()
    client_user = await User.objects.filter(id=client_id).afirst()
    project = await Project.objects.filter(id=project_id).afirst()
    if not staff_user or not client_user or not project:
        await message.answer("Не удалось отправить ответ — что-то пошло не так.")
        return

    await StaffChatMessage.objects.acreate(
        project=project, client=client_user, staff=staff_user, sender=staff_user, text=message.text,
    )

    keyboards_map = {
        'worker': worker_main_keyboard,
        'foreman': foreman_main_keyboard,
        'qa': qa_main_keyboard,
        'accountant': accountant_main_keyboard,
        'manager': manager_main_keyboard,
    }
    unread = await get_unread_messages_count(staff_user)
    kb = keyboards_map.get(staff_user.role, manager_main_keyboard)(unread)
    await message.answer("Ответ отправлен клиенту.", reply_markup=kb)

    if client_user.telegram_user_id:
        try:
            staff_name = staff_user.first_name or "Сотрудник"
            await message.bot.send_message(
                chat_id=client_user.telegram_user_id,
                text=f"💬 Ответ от {staff_name} по объекту «{project.name}»:\n\n{message.text}",
                reply_markup=open_staff_chat_keyboard(staff_user.id, recipient_is_manager=(client_user.role == "manager")),
            )
        except Exception as e:
            print(f"[Common] Не удалось переслать ответ клиенту (StaffChat): {e}")
