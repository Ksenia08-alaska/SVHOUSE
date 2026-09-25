"""
Верификация сотрудников — мастер, бригадир, технадзор, бухгалтер, менеджер
должны заполнить анкету и получить одобрение менеджера, прежде чем получат
доступ к функциям своей роли. Не касается client/owner.

Класс мастерства (A/B/C) считается кодом по годам опыта — только для ролей,
где это имеет смысл (мастер/бригадир/технадзор). У бухгалтера/менеджера
класс не выставляется вообще.
"""
from aiogram import Router, F, types
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton

from core.models import User, UserVerification, VerificationWorkPhoto

router = Router()

# Роли, которым вообще нужна верификация. client/owner — исключены.
VERIFICATION_REQUIRED_ROLES = {"worker", "foreman", "qa", "accountant", "manager"}

# Роли, которым считаем класс мастерства A/B/C. У остальных (accountant,
# manager) класс не имеет смысла — не выставляется.
SKILL_CLASS_ROLES = {"worker", "foreman", "qa"}


async def needs_verification(user: User) -> bool:
    """
    ИЗМЕНЕНО: раньше проверяли только кэшированный флаг user.is_verified —
    он выставлялся один раз при одобрении и никак не откатывался, если
    саму анкету потом удалили или отклонили заново. Теперь проверяем
    напрямую по базе — есть ли СЕЙЧАС хоть одна одобренная анкета. Если
    анкету удалить в админке — доступ пропадёт сам собой, без лишней
    синхронизации где-либо ещё.
    """
    if user.role not in VERIFICATION_REQUIRED_ROLES:
        return False
    has_approved = await UserVerification.objects.filter(user=user, status="approved").aexists()
    return not has_approved


def compute_skill_class(experience_years: int) -> str:
    """Чистая арифметика, не ИИ — <2 года = A, 2-5 = B, >5 = C."""
    if experience_years < 2:
        return "A"
    elif experience_years <= 5:
        return "B"
    return "C"


class Verification(StatesGroup):
    waiting_for_full_name = State()
    waiting_for_photo = State()
    waiting_for_address = State()
    waiting_for_tax_number = State()
    waiting_for_education = State()
    waiting_for_experience = State()
    waiting_for_work_photos = State()
    waiting_for_passport_photo = State()
    waiting_for_consent = State()


def _skip_keyboard():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Пропустить")]], resize_keyboard=True)


def _cancel_only_keyboard():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Отмена")]], resize_keyboard=True)


def _done_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="✅ Готово")], [KeyboardButton(text="Пропустить")]],
        resize_keyboard=True
    )


@router.message(StateFilter(Verification), F.text == "❌ Отмена")
async def cancel_verification(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Заполнение анкеты прервано. Чтобы начать заново, напишите /start.",
        reply_markup=types.ReplyKeyboardRemove()
    )


async def start_verification_flow(message: types.Message, state: FSMContext, user: User):
    """Вызывается из common.py, когда пользователю нужна верификация."""
    await state.update_data(role=user.role)
    await state.set_state(Verification.waiting_for_full_name)
    await message.answer(
        "📋 Для доступа к системе нужно заполнить короткую анкету — её проверит "
        "менеджер, и после одобрения вам откроется доступ.\n\n"
        "Как ваше полное ФИО?",
        reply_markup=_cancel_only_keyboard()
    )


@router.message(Verification.waiting_for_full_name)
async def process_full_name(message: types.Message, state: FSMContext):
    await state.update_data(full_name=message.text.strip())
    await state.set_state(Verification.waiting_for_photo)
    await message.answer(
        "Пришлите своё фото для карточки (по желанию — можно пропустить):",
        reply_markup=_skip_keyboard()
    )


@router.message(Verification.waiting_for_photo, F.photo)
async def process_verification_photo(message: types.Message, state: FSMContext):
    await state.update_data(photo_file_id=message.photo[-1].file_id)
    await _ask_address(message, state)


@router.message(Verification.waiting_for_photo, F.text == "Пропустить")
async def skip_verification_photo(message: types.Message, state: FSMContext):
    await state.update_data(photo_file_id="")
    await _ask_address(message, state)


async def _ask_address(message: types.Message, state: FSMContext):
    await state.set_state(Verification.waiting_for_address)
    await message.answer("Адрес по прописке (город, улица, дом):", reply_markup=_cancel_only_keyboard())


@router.message(Verification.waiting_for_address)
async def process_address(message: types.Message, state: FSMContext):
    await state.update_data(address=message.text.strip())
    await state.set_state(Verification.waiting_for_tax_number)
    await message.answer(
        "Налоговый номер (УНП/ИНН), если есть — по желанию:",
        reply_markup=_skip_keyboard()
    )


@router.message(Verification.waiting_for_tax_number)
async def process_tax_number(message: types.Message, state: FSMContext):
    tax_number = "" if message.text == "Пропустить" else message.text.strip()
    await state.update_data(tax_number=tax_number)
    await state.set_state(Verification.waiting_for_education)
    await message.answer(
        "Образование:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Среднее", callback_data="edu:Среднее")],
            [InlineKeyboardButton(text="Среднее специальное", callback_data="edu:Среднее специальное")],
            [InlineKeyboardButton(text="Высшее", callback_data="edu:Высшее")],
            [InlineKeyboardButton(text="Незаконченное высшее", callback_data="edu:Незаконченное высшее")],
        ])
    )


@router.callback_query(Verification.waiting_for_education, F.data.startswith("edu:"))
async def process_education(callback: types.CallbackQuery, state: FSMContext):
    education = callback.data.split(":", 1)[1]
    await state.update_data(education=education)
    await state.set_state(Verification.waiting_for_experience)
    await callback.answer()
    await callback.message.edit_text(f"Образование: {education}")
    await callback.message.answer("Сколько лет опыта работы по вашей специальности? Напишите число:", reply_markup=_cancel_only_keyboard())


@router.message(Verification.waiting_for_experience)
async def process_experience(message: types.Message, state: FSMContext):
    text = message.text.strip()
    if not text.isdigit():
        await message.answer("Пожалуйста, напишите число (например: 3).")
        return

    await state.update_data(experience_years=int(text))
    data = await state.get_data()
    role = data.get("role")

    if role in SKILL_CLASS_ROLES:
        await state.update_data(work_photo_ids=[])
        await state.set_state(Verification.waiting_for_work_photos)
        await message.answer(
            "Прикрепите фото прошлых работ (не обязательно, но очень рекомендуется — "
            "до 10 фото). Присылайте по одному, затем нажмите «✅ Готово», или сразу "
            "нажмите «Пропустить»:",
            reply_markup=_done_keyboard()
        )
    else:
        await _ask_passport(message, state)


@router.message(Verification.waiting_for_work_photos, F.photo)
async def process_work_photo(message: types.Message, state: FSMContext):
    data = await state.get_data()
    photo_ids = data.get("work_photo_ids", [])
    if len(photo_ids) >= 10:
        await message.answer("Уже собрано 10 фото — максимум. Нажмите «✅ Готово».")
        return
    photo_ids.append(message.photo[-1].file_id)
    await state.update_data(work_photo_ids=photo_ids)
    await message.answer(f"Фото {len(photo_ids)}/10 принято. Пришлите ещё, или нажмите «✅ Готово».", reply_markup=_done_keyboard())


@router.message(Verification.waiting_for_work_photos, F.text.in_(["✅ Готово", "Пропустить"]))
async def finish_work_photos(message: types.Message, state: FSMContext):
    await _ask_passport(message, state)


async def _ask_passport(message: types.Message, state: FSMContext):
    await state.set_state(Verification.waiting_for_passport_photo)
    await message.answer(
        "Последний шаг — пришлите фото документа, удостоверяющего личность "
        "(паспорт, ID-карта). Это обязательно.",
        reply_markup=_cancel_only_keyboard()
    )


@router.message(Verification.waiting_for_passport_photo, F.photo)
async def process_passport_photo(message: types.Message, state: FSMContext):
    from services.ai_service import check_document_photo

    data = await state.get_data()
    file_id = message.photo[-1].file_id
    await state.update_data(passport_photo_file_id=file_id)
    await message.answer("⏳ Проверяю фото...")

    check = await check_document_photo(message.bot, file_id, full_name=data.get("full_name", ""))
    await state.update_data(
        passport_ai_check_passed=check.get("looks_like_document"),
        passport_ai_check_note=(
            f"{check.get('note', '')} "
            f"[страница: {check.get('correct_page')}, имя: {check.get('name_matches')}]"
        ).strip()
    )

    # ЕДИНСТВЕННАЯ жёсткая проверка — если это явно вообще не документ.
    # Страница и совпадение имени — мягкие, только предупреждаем и
    # оставляем решение человеку, чтобы не отклонять настоящих людей
    # из-за качества фото, транслитерации или паспорта на другом алфавите.
    if check["status"] == "ok" and check["looks_like_document"] is False:
        await message.answer(
            f"⚠️ Это не похоже на документ, удостоверяющий личность "
            f"({check.get('note', '')}). Пришлите, пожалуйста, реальное фото документа:",
            reply_markup=_cancel_only_keyboard()
        )
        return

    soft_warnings = []
    if check.get("status") == "ok":
        if check.get("correct_page") is False:
            soft_warnings.append("похоже, это не главная страница с фото и ФИО")
        if check.get("name_matches") is False:
            soft_warnings.append("не удалось точно сопоставить ФИО на документе с тем, что вы указали")

    if soft_warnings:
        await message.answer(
            "⚠️ Небольшое замечание перед отправкой: " + "; ".join(soft_warnings) + ". "
            "Если всё в порядке — просто продолжайте, менеджер проверит анкету вручную. "
            "Если хотите — можете прислать другое фото."
        )

    await state.set_state(Verification.waiting_for_consent)
    await message.answer(
        "Согласны, что ваши данные из этой анкеты будут храниться в нашей системе "
        "для проверки и работы с вами как с сотрудником?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Согласен(на)", callback_data="verif_consent:yes")]
        ])
    )


@router.message(Verification.waiting_for_passport_photo)
async def process_passport_wrong_type(message: types.Message, state: FSMContext):
    await message.answer("Пришлите, пожалуйста, именно фото документа.")


@router.callback_query(Verification.waiting_for_consent, F.data == "verif_consent:yes")
async def process_consent(callback: types.CallbackQuery, state: FSMContext):
    from services.telegram_files import download_telegram_photo

    data = await state.get_data()
    user = await User.objects.filter(telegram_user_id=callback.from_user.id).afirst()
    if not user:
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    skill_class = ""
    if user.role in SKILL_CLASS_ROLES:
        skill_class = compute_skill_class(data["experience_years"])

    verification = await UserVerification.objects.acreate(
        user=user,
        full_name=data["full_name"],
        photo_file_id=data.get("photo_file_id", ""),
        address=data["address"],
        tax_number=data.get("tax_number", ""),
        education=data["education"],
        experience_years=data["experience_years"],
        passport_photo_file_id=data["passport_photo_file_id"],
        passport_ai_check_passed=data.get("passport_ai_check_passed"),
        passport_ai_check_note=data.get("passport_ai_check_note", ""),
        skill_class=skill_class,
        consent_given=True,
        status="pending",
    )

    # НОВОЕ: реально скачиваем фото на наш сервер — не полагаемся только на
    # telegram_file_id, особенно важно для фото документа.
    if data.get("photo_file_id"):
        try:
            verification.photo_image = await download_telegram_photo(
                callback.bot, data["photo_file_id"], filename_prefix=f"verif_{verification.id}_profile"
            )
        except Exception as e:
            print(f"[Verification] Не удалось скачать фото для карточки: {e}")

    try:
        verification.passport_image = await download_telegram_photo(
            callback.bot, data["passport_photo_file_id"], filename_prefix=f"verif_{verification.id}_passport"
        )
    except Exception as e:
        print(f"[Verification] Не удалось скачать фото документа: {e}")

    await verification.asave()

    for file_id in data.get("work_photo_ids", []):
        work_photo = await VerificationWorkPhoto.objects.acreate(verification=verification, telegram_file_id=file_id)
        try:
            work_photo.image = await download_telegram_photo(
                callback.bot, file_id, filename_prefix=f"verif_{verification.id}_work_{work_photo.id}"
            )
            await work_photo.asave()
        except Exception as e:
            print(f"[Verification] Не удалось скачать фото работы: {e}")

    await state.clear()
    await callback.answer(
        "Спасибо! Согласие получено, анкета отправлена на проверку.",
        show_alert=True
    )
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        "✅ Анкета отправлена на проверку менеджеру. Как только её одобрят, "
        "вам придёт уведомление, и откроется доступ к системе.",
        reply_markup=types.ReplyKeyboardRemove()
    )

    # Уведомляем всех менеджеров о новой анкете — проверка теперь только
    # через админку, бот только информирует, что есть что проверить.
    async for manager in User.objects.filter(role="manager"):
        if manager.telegram_user_id:
            try:
                await callback.bot.send_message(
                    chat_id=manager.telegram_user_id,
                    text=(
                        f"📋 Новая анкета на проверку: {verification.full_name} "
                        f"({user.get_role_display()}).\nПроверьте её в админ-панели "
                        f"(раздел «Анкеты верификации»)."
                    )
                )
            except Exception as e:
                print(f"[Verification] Не удалось уведомить менеджера {manager.id}: {e}")

