import time
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton, 
    InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
)
from config import WEB_APP_URL

# Запрос контакта
def phone_request_keyboard(lang: str = "ru"):
    btn_text = "📱 Поделиться контактом" if lang == "ru" else "📱 Share contact"
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=btn_text, request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True
    )

# Меню Рабочего (Строителя)
# ИЗМЕНЕНО: добавлена кнопка "Сдать этап" — отдельно от конкретной задачи,
# т.к. относится ко всему этапу целиком (см. worker.py).
def worker_main_keyboard(unread_count: int = 0, maintenance_count: int = 0):
    msg_label = f"\u2709 Сообщения ({unread_count})" if unread_count > 0 else "\u2709 Сообщения"
    maint_label = f"\U0001F527 Обслуживание ({maintenance_count})"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="\U0001F4CB Мои задачи"), KeyboardButton(text="\U0001F3D7 Сдать этап")],
            [KeyboardButton(text=msg_label), KeyboardButton(text="\U0001F504 Сменить объект")],
            [KeyboardButton(text=maint_label)]
        ],
        resize_keyboard=True
    )

# Меню Бригадира (Прораба)
# ИЗМЕНЕНО: добавлены новые кнопки — Приход материалов, Утренний дайджест.
# "Комментарий к задаче" убран как отдельная кнопка — теперь это необязательный
# шаг прямо внутри мастера "Назначить задачу" (см. foreman.py).
def foreman_main_keyboard(unread_count: int = 0):
    msg_label = f"\u2709 Сообщения ({unread_count})" if unread_count > 0 else "\u2709 Сообщения"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="\U0001F4CA Сводка по объекту"), KeyboardButton(text="\u2795 Назначить задачу")],
            [KeyboardButton(text="\U0001F440 Проверить отчеты"), KeyboardButton(text="\U0001F4E6 Приход материалов/чека")],
            [KeyboardButton(text=msg_label), KeyboardButton(text="\u2600 Утренний дайджест")],
            [KeyboardButton(text="\U0001F504 Сменить объект")]
        ],
        resize_keyboard=True
    )

# Меню Технадзора (QA)
# ИЗМЕНЕНО: "Чек-лист качества" заменён на реактивную "Приёмку этапов"
# (технадзор реагирует на "Сдать этап" от рабочего, а не сам гадает, когда
# идти проверять). Добавлен "Вопрос по нормативам".
def qa_main_keyboard(unread_count: int = 0):
    msg_label = f"\u2709 Сообщения ({unread_count})" if unread_count > 0 else "\u2709 Сообщения"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="\U0001F3D7 Приёмка этапов"), KeyboardButton(text="\U0001F4F8 Фотоотчёты")],
            [KeyboardButton(text="\U0001F6A8 Открыть замечание"), KeyboardButton(text="\U0001F4D8 Вопрос по нормативам")],
            [KeyboardButton(text=msg_label), KeyboardButton(text="\U0001F504 Сменить объект")]
        ],
        resize_keyboard=True
    )

# Меню Бухгалтера
def accountant_main_keyboard(unread_count: int = 0):
    msg_label = f"\u2709 Сообщения ({unread_count})" if unread_count > 0 else "\u2709 Сообщения"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="\U0001F9FE Загрузить счет"), KeyboardButton(text="\U0001F4B3 Счета к оплате")],
            [KeyboardButton(text="\U0001F4C2 История счетов"), KeyboardButton(text="\U0001F4CB Прайс-лист поставщика")],
            [KeyboardButton(text="\U0001F4B8 Внести расход"), KeyboardButton(text=msg_label)],
            [KeyboardButton(text="\U0001F504 Сменить объект")]
        ],
        resize_keyboard=True
    )

# Меню обычного B2C Клиента
def client_main_keyboard(show_smeta_check: bool = False):
    # ИЗМЕНЕНО: кнопка "Проверка сметы" здесь больше не нужна — функция
    # полностью перенесена в Mini App (вкладка "Смета" в кабинете клиента,
    # показывается там же по той же самой галочке smeta_enabled).
    # Параметр show_smeta_check оставлен для обратной совместимости с
    # вызывающим кодом (common.py), но больше не влияет на клавиатуру.
    rows = [[KeyboardButton(text="\U0001F3E0 Личный кабинет")]]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

# Меню Менеджера проекта
def manager_main_keyboard(unread_count: int = 0):
    msg_label = f"\U0001F4E8 Сообщения от клиентов ({unread_count})" if unread_count > 0 else "\U0001F4E8 Сообщения от клиентов"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="\U0001F4C8 Сводка по всем объектам"), KeyboardButton(text="\U0001F514 Активные алерты")],
            [KeyboardButton(text="\U0001F4B0 Финансы"), KeyboardButton(text=msg_label)],
            [KeyboardButton(text="\U0001F4CB Проверка сметы"), KeyboardButton(text="\U0001F4E5 Загрузить проект")],
            [KeyboardButton(text="\U0001F5A5 Кабинет менеджера")]
        ],
        resize_keyboard=True
    )

# НОВОЕ: инлайн-кнопка запуска Mini App менеджера — отдельная от клиентской
# webapp_menu_keyboard(), т.к. ведёт на другой файл (manager.html, а не
# index.html) через отдельный маршрут /manager/.
def manager_webapp_keyboard():
    # ИЗМЕНЕНО: добавлен &v=<время> — заставляет Telegram каждый раз грузить
    # страницу заново, а не показывать старую закэшированную копию.
    url = f"{WEB_APP_URL.rstrip('/')}/manager/?v={int(time.time())}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Открыть кабинет менеджера", web_app=WebAppInfo(url=url))]
    ])

# Выбор объектов
def projects_selection_keyboard(memberships):
    buttons = []
    for member in memberships:
        project = member.project
        buttons.append([InlineKeyboardButton(text=project.name, callback_data=f"select_project:{project.id}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def webapp_menu_keyboard(screen: str = "cabinet"):
    """
    screen: 'cabinet'  -> сразу открыть кабинет объекта
            'analyzer' -> сразу открыть поиск цен
            'smeta'    -> сразу открыть смету
    Значение подхватывается в index.html через ?screen=... (см. правку фронтенда ниже).

    ИЗМЕНЕНО: добавлен &v=<время> — заставляет Telegram каждый раз грузить
    страницу заново, а не показывать старую закэшированную копию (иначе
    после наших обновлений клиент мог видеть старую версию сколько угодно
    долго, не понимая, почему изменения "не применяются").
    """
    url = f"{WEB_APP_URL}?screen={screen}&v={int(time.time())}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Открыть SV House", web_app=WebAppInfo(url=url))]
    ])


def open_staff_chat_keyboard(staff_user_id: int, recipient_is_manager: bool = False):
    if recipient_is_manager:
        url = f"{WEB_APP_URL.rstrip('/')}/manager/?openChat={staff_user_id}&v={int(time.time())}"
    else:
        url = f"{WEB_APP_URL}?screen=cabinet&openChat={staff_user_id}&v={int(time.time())}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Открыть переписку", web_app=WebAppInfo(url=url))]
    ])


def language_choice_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🇷🇺 Русский", callback_data="set_lang:ru"),
        InlineKeyboardButton(text="🇬🇧 English", callback_data="set_lang:en"),
    ]])
