"""
ИИ-СТРАХОВОЧНАЯ СЕТКА — свободные сообщения по ролям.

ВАЖНО ПРО АРХИТЕКТУРУ: этот роутер должен подключаться в __init__.py
ПОСЛЕДНИМ, после всех остальных роутеров ролей. Раньше эти пять
перехватчиков жили каждый в конце своего файла роли — но это оказалось
хрупко: любая НОВАЯ кнопка, добавленная в тот же файл ПОСЛЕ перехватчика,
оказывалась сломана (перехватчик, не требуя точного текста, перехватывал
её раньше, чем более специфичный, но позже объявленный обработчик).

Вынос в отдельный, ГАРАНТИРОВАННО последний файл устраняет весь класс
этой ошибки навсегда — независимо от того, в каком порядке и в какой файл
добавляются новые кнопки в будущем, все они регистрируются раньше этого
роутера и потому всегда проверяются первыми.

Каждый перехватчик — СТРОГО свой набор данных на свою роль (см.
ai_service.py: answer_worker_question/answer_foreman_question/
answer_qa_question/answer_accountant_question/answer_manager_question),
никакого общего "всё умеющего" помощника. Срабатывает только когда
пользователь не в активном сценарии (StateFilter(None)) — иначе рискует
перехватить ввод посреди анкеты/мастера/чата, как уже однажды случилось.
"""
from aiogram import Router, F, types
from aiogram.filters import StateFilter

from core.models import User

router = Router()


# ── Мастер ──
async def _is_worker_role(message: types.Message) -> bool:
    return await User.objects.filter(telegram_user_id=message.from_user.id, role="worker", is_active=True).aexists()


@router.message(StateFilter(None), _is_worker_role, F.text)
async def worker_ai_fallback(message: types.Message):
    from services.ai_service import answer_worker_question, clean_for_telegram

    user = await User.objects.filter(telegram_user_id=message.from_user.id).select_related('active_project').afirst()
    if not user or not user.active_project:
        await message.answer("Сначала выберите объект через «🔄 Сменить объект».")
        return

    answer = await answer_worker_question(user.id, user.active_project.id, message.text)
    if answer is None:
        await message.answer("Не понял вас — воспользуйтесь кнопками меню ниже.")
        return

    await message.answer(clean_for_telegram(answer))


# ── Бригадир ──
async def _is_foreman_role(message: types.Message) -> bool:
    return await User.objects.filter(telegram_user_id=message.from_user.id, role="foreman", is_active=True).aexists()


@router.message(StateFilter(None), _is_foreman_role, F.text)
async def foreman_ai_fallback(message: types.Message):
    from services.ai_service import answer_foreman_question, clean_for_telegram

    user = await User.objects.filter(telegram_user_id=message.from_user.id).select_related('active_project').afirst()
    if not user or not user.active_project:
        await message.answer("Сначала выберите объект через «🔄 Сменить объект».")
        return

    answer = await answer_foreman_question(user.active_project.id, message.text)
    if answer is None:
        await message.answer("Не понял вас — воспользуйтесь кнопками меню ниже.")
        return

    await message.answer(clean_for_telegram(answer))


# ── Технадзор ──
async def _is_qa_role(message: types.Message) -> bool:
    return await User.objects.filter(telegram_user_id=message.from_user.id, role="qa", is_active=True).aexists()


@router.message(StateFilter(None), _is_qa_role, F.text)
async def qa_ai_fallback(message: types.Message):
    from services.ai_service import answer_qa_question, clean_for_telegram

    user = await User.objects.filter(telegram_user_id=message.from_user.id).select_related('active_project').afirst()
    if not user or not user.active_project:
        await message.answer("Сначала выберите объект через «🔄 Сменить объект».")
        return

    answer = await answer_qa_question(user.active_project.id, message.text)
    if answer is None:
        await message.answer("Не понял вас — воспользуйтесь кнопками меню ниже.")
        return

    await message.answer(clean_for_telegram(answer))


# ── Бухгалтер ──
async def _is_accountant_role(message: types.Message) -> bool:
    return await User.objects.filter(telegram_user_id=message.from_user.id, role="accountant", is_active=True).aexists()


@router.message(StateFilter(None), _is_accountant_role, F.text)
async def accountant_ai_fallback(message: types.Message):
    from services.ai_service import answer_accountant_question, clean_for_telegram

    user = await User.objects.filter(telegram_user_id=message.from_user.id).select_related('active_project').afirst()
    if not user or not user.active_project:
        await message.answer("Сначала выберите объект через «🔄 Сменить объект».")
        return

    answer = await answer_accountant_question(user.active_project.id, message.text)
    if answer is None:
        await message.answer("Не понял вас — воспользуйтесь кнопками меню ниже.")
        return

    await message.answer(clean_for_telegram(answer))


# ── Менеджер (роль owner в системе больше не используется отдельно —
# владелец работает под ролью "manager", отдельной проверки не нужно) ──
async def _is_manager_role(message: types.Message) -> bool:
    return await User.objects.filter(telegram_user_id=message.from_user.id, role="manager", is_active=True).aexists()


@router.message(StateFilter(None), _is_manager_role, F.text)
async def manager_ai_fallback(message: types.Message):
    from services.ai_service import answer_manager_question, clean_for_telegram

    answer = await answer_manager_question(message.text)
    if answer is None:
        await message.answer("Не понял вас — воспользуйтесь кнопками меню ниже.")
        return

    await message.answer(clean_for_telegram(answer))
