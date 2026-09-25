"""
Единый клиент вызова моделей через OpenRouter — для ИИ-функций по ролям
(Рабочий, Бригадир, Технадзор, Бухгалтер).

ВАЖНО: это НЕ трогает и не заменяет логику фильтрации цен в
services/ai_service.py (client/MODELS/PROMPT_TEMPLATE/extract_product_info
наверху того файла) — там своя, отдельная, уже рабочая система с перебором
бесплатных моделей и собственной обработкой лимитов. Этот модуль — для
всего остального: анализа фото, проверки текста, распознавания документов
и т.д.

Принцип выбора модели: не по роли, а по типу входных данных.
Есть фото/документ на входе → call_vision_model (Claude).
Только текст → call_text_model (GPT).
"""
import json
import asyncio
from openai import AsyncOpenAI
from config import OPENROUTER_API_KEY_MAIN

# ВАЖНО: используем ОТДЕЛЬНЫЙ ключ/аккаунт OpenRouter — OPENROUTER_API_KEY_MAIN,
# а не OPENROUTER_API_KEY (тот остаётся только для фильтра цен наверху
# ai_service.py). Это два разных клиента, разведённые сознательно.
client = AsyncOpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY_MAIN
)

# ИЗМЕНЕНО: раньше здесь стояла "openai/gpt-4o-mini" — OpenAI напрямую
# отказывал в обслуживании запросов с нашего сервера ("unsupported_country
# _region_territory" — блокировка по региону на стороне OpenAI, не наша
# ошибка в коде). Из-за этого "падал" клиентский чат ("Спросить", разбор
# "Объекта") и всё, что использует call_text_model_with_tools. Временно
# ставили Claude Haiku 4.5 (работал, но заметно дороже — $1/$5 за млн
# токенов против $0.15/$0.60 у gpt-4o-mini). Google Gemini 2.5 Flash —
# компромисс: заметно дешевле Claude ($0.30/$2.50), поддерживает вызов
# инструментов, и это ДРУГОЙ поставщик (Google, не OpenAI) — по идее не
# должен зависеть от той же блокировки, но это ещё нужно проверить вживую
# на реальном сервере, гарантии на 100% дать нельзя без теста.
TEXT_MODEL = "google/gemini-2.5-flash"
# Модель для анализа фото — Haiku 4.5: по актуальному каталогу OpenRouter
# (проверьте точный слаг модели там же перед первым запуском — он может
# отличаться от указанного здесь, если каталог обновился) это быстрая и
# дешёвая модель ($1/$5 за млн токенов), при этом заявлена как
# "near-frontier intelligence" — то, что нужно для частого, повторяющегося
# анализа фотоотчётов, где не требуется самый мощный (и самый дорогой)
# уровень Opus.
VISION_MODEL = "anthropic/claude-haiku-4.5"

# НОВОЕ: явный тайм-аут на КАЖДЫЙ запрос к OpenRouter — раньше его не было
# нигде в этом файле вообще. Библиотека openai по умолчанию может ждать
# ответа МИНУТАМИ (иногда до 10 минут), и если сеть/модель на стороне
# OpenRouter "подвисла" — запрос висел без всякого предела, и пользователь
# в боте не получал НИКАКОГО ответа (ни успеха, ни ошибки) неопределённо
# долго. Теперь при таймауте вызывающий код получит None быстро и сможет
# честно сообщить о сбое, а не заставлять человека ждать неизвестно сколько.
REQUEST_TIMEOUT_SECONDS = 45


async def call_text_model(system_prompt: str, user_message: str, max_tokens: int = 300, timeout_seconds: int = None, history: list = None) -> str | None:
    """
    Обращение к текстовой модели (без фото на входе).
    timeout_seconds — позволяет дать больше времени для заведомо длинных
    ответов (например, список материалов по большому проекту с десятками
    позиций — генерация такого объёма занимает больше времени).
    history — НОВОЕ: реальная память предыдущих сообщений (та же логика,
    что и в остальных функциях этого файла).
    Возвращает текст ответа, либо None — если модель недоступна/упала/не
    ответила за отведённое время.
    Вызывающий код ОБЯЗАН сам решить, что делать при None (как правило —
    не блокировать основное действие пользователя).
    """
    effective_timeout = timeout_seconds or REQUEST_TIMEOUT_SECONDS
    messages = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user_message})
    try:
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=TEXT_MODEL,
                messages=messages,
                temperature=0.2,
                max_tokens=max_tokens,
                timeout=effective_timeout,
            ),
            timeout=effective_timeout + 10,
        )
        return response.choices[0].message.content.strip()
    except Exception as e:
        print(f"[AI-Client] Текстовая модель не ответила: {e}")
        return None


async def call_text_model_with_web_search(system_prompt: str, user_message: str, max_tokens: int = 500, timeout_seconds: int = None, history: list = None) -> str | None:
    """
    То же самое, но с включённым РЕАЛЬНЫМ поиском в интернете — через
    встроенный инструмент OpenRouter (openrouter:web_search). Модель сама
    решает, нужно ли ей искать что-то в сети, чтобы ответить точно; если
    находит реальную страницу — может процитировать её с настоящей ссылкой,
    а не выдумать похожую на правду.

    history — НОВОЕ: реальная память предыдущих сообщений разговора (та же
    логика, что и в call_text_model_with_tools) — позволяет вести
    полноценный диалог с живым поиском, не только разовые вопросы.

    timeout_seconds — НОВОЕ: даёт переопределить стандартный тайм-аут для
    заведомо тяжёлых задач (составление сметы с реальным поиском по многим
    позициям — это дольше, чем короткий вопрос по нормативам).

    Тайм-аут здесь чуть больше обычного — реальный поиск в интернете
    закономерно может занимать дольше простого текстового ответа.
    """
    effective_timeout = timeout_seconds or (REQUEST_TIMEOUT_SECONDS + 15)
    messages = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user_message})
    # НОВОЕ: та же защита, что уже добавлена в call_vision_model —
    # гарантированный обрыв через asyncio.wait_for, не полагаясь только на
    # timeout= самого клиента. Именно ЭТА функция (не vision) обрабатывает
    # PDF/Excel/Word — здесь и было реальное зависание, раз защита раньше
    # стояла только у фото-варианта.
    try:
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=TEXT_MODEL,
                messages=messages,
                tools=[{"type": "openrouter:web_search"}],
                temperature=0.2,
                max_tokens=max_tokens,
                timeout=effective_timeout,
            ),
            timeout=effective_timeout + 25,
        )
        return response.choices[0].message.content.strip()
    except Exception as e:
        print(f"[AI-Client] Текстовая модель с поиском не ответила: {e}")
        return None


async def _call_vision_model_raw_http(system_prompt: str, user_message: str, pdf_bytes_list: list, pdf_filenames: list, max_tokens: int, timeout_seconds: int, history: list = None) -> str | None:
    """
    НОВОЕ: сырой HTTP-запрос к OpenRouter напрямую (через httpx), в обход
    библиотеки openai — она не поддерживает тип содержимого "file" для PDF
    (это расширение самого OpenRouter, которого нет в официальном API
    OpenAI, на который рассчитана типизация этой библиотеки). Сам сервер
    OpenRouter прекрасно принимает такой запрос — дело было именно в
    клиентской библиотеке, не в модели и не в OpenRouter.

    history — НОВОЕ: прошлые сообщения разговора — чтобы уточняющие вопросы
    по УЖЕ загруженному документу шли тем же самым надёжным способом (файл
    отправляется модели заново вместе с историей), а не через отдельную,
    более хрупкую логику.
    """
    import httpx
    import base64 as _b64

    filenames = pdf_filenames or [f"document_{i}.pdf" for i in range(len(pdf_bytes_list))]
    content = [{"type": "text", "text": user_message}]
    for pdf_bytes, fname in zip(pdf_bytes_list, filenames):
        b64_data = _b64.b64encode(pdf_bytes).decode("utf-8")
        content.append({
            "type": "file",
            "file": {
                "filename": fname,
                "file_data": f"data:application/pdf;base64,{b64_data}",
            },
        })

    messages = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": content})

    payload = {
        "model": VISION_MODEL,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": max_tokens,
        "stream": False,
    }

    try:
        async with httpx.AsyncClient(timeout=timeout_seconds + 15) as http_client:
            response = await http_client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENROUTER_API_KEY_MAIN}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if response.status_code != 200:
                print(f"[AI-Client] OpenRouter (PDF, прямой HTTP) вернул ошибку {response.status_code}: {response.text[:300]}")
                return None
            try:
                data = response.json()
            except Exception:
                # НОВОЕ: подстраховка — если ответ всё же пришёл построчно
                # (формат "data: {...}", похожий на потоковый), разбираем
                # вручную и берём последний валидный JSON-объект с текстом.
                print(f"[AI-Client] Ответ не разобрался как обычный JSON, пробуем построчно. Начало ответа: {response.text[:500]!r}")
                last_json = None
                for line in response.text.splitlines():
                    line = line.strip()
                    if line.startswith("data:"):
                        line = line[len("data:"):].strip()
                    if not line or line == "[DONE]":
                        continue
                    try:
                        last_json = json.loads(line)
                    except Exception:
                        continue
                if not last_json:
                    print(f"[AI-Client] Не удалось разобрать ответ даже построчно")
                    return None
                data = last_json
            content = data["choices"][0]["message"]["content"].strip()
            # НОВОЕ: иногда провайдер возвращает "успешный" ответ, где
            # содержимое — просто пустые пробелы/переносы строк, без единого
            # реального символа (похоже на случай, когда генерация для очень
            # большого документа с объёмным запросом не удалась на стороне
            # провайдера, но он всё равно вернул код 200). Явно считаем это
            # сбоем, а не пытаемся работать с пустотой дальше.
            if not content or not content.strip():
                print(f"[AI-Client] Модель вернула пустой ответ (только пробелы) — считаем сбоем. Длина сырого ответа: {len(response.text)}")
                return None
            return content
    except Exception as e:
        print(f"[AI-Client] Прямой HTTP-запрос с PDF не удался: {e}")
        return None


async def call_vision_model(system_prompt: str, user_message: str, image_url=None, max_tokens: int = 400, pdf_bytes_list: list = None, pdf_filenames: list = None, timeout_seconds: int = None, history: list = None) -> str | None:
    """
    Обращение к модели с изображением(-ями) и/или PDF-файлом(-ами) на входе
    (Claude). Claude умеет читать PDF НАПРЯМУЮ (текст И чертежи/картинки
    внутри самого PDF) — не нужно самим извлекать текст на своей стороне.

    ИЗМЕНЕНО: если есть PDF — отправляем запрос НАПРЯМУЮ через httpx (сырой
    HTTP), А НЕ через библиотеку openai. Причина: пакет "openai" (клиент для
    ChatGPT) использует строгую проверку типов (Pydantic) для содержимого
    сообщения — он не знает про тип "file" для PDF, это расширение самого
    OpenRouter, которого нет в официальном API OpenAI. Из-за этого библиотека
    либо отклоняет такой запрос, либо отправляет его неправильно, и мы
    получали загадочную ошибку разбора ответа. Сам сервер OpenRouter это
    прекрасно принимает — просто нужно обращаться к нему напрямую, в обход
    типов этой конкретной библиотеки.

    image_url — одна ссылка (строка) или список ссылок на фото.
    pdf_bytes_list — список байтов PDF-файлов (не ссылки — сами байты,
    отправляются как base64 внутри запроса).
    timeout_seconds — НОВОЕ: даёт переопределить стандартный тайм-аут для
    заведомо тяжёлых задач (например, составление сметы с нуля по целому
    архитектурному альбому — это объективно требует от модели больше
    времени, чем обычная проверка одного фото). Если не указано — берётся
    стандартный REQUEST_TIMEOUT_SECONDS.
    Возвращает текст ответа, либо None — если модель недоступна/упала/не
    ответила за отведённое время.
    """
    effective_timeout = timeout_seconds or REQUEST_TIMEOUT_SECONDS

    if pdf_bytes_list:
        return await _call_vision_model_raw_http(
            system_prompt, user_message, pdf_bytes_list, pdf_filenames, max_tokens, effective_timeout, history=history
        )

    content = [{"type": "text", "text": user_message}]
    if image_url:
        image_urls = [image_url] if isinstance(image_url, str) else list(image_url)
        for url in image_urls:
            content.append({"type": "image_url", "image_url": {"url": url}})

    messages = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": content})

    # НОВОЕ: раньше полагались ТОЛЬКО на параметр timeout= у самого клиента
    # OpenRouter — на практике для тяжёлых запросов (несколько фото + очень
    # сложная задача для модели, например "составь смету с нуля по
    # чертежу") это не сработало как ожидалось, и запрос "завис" вплоть до
    # принудительного убийства процесса gunicorn на 200+ секунде. Теперь
    # ГАРАНТИРОВАННО обрываем сами через asyncio.wait_for — не полагаясь на
    # то, как именно библиотека трактует свой внутренний timeout.
    try:
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=VISION_MODEL,
                messages=messages,
                temperature=0.2,
                max_tokens=max_tokens,
                timeout=effective_timeout,
            ),
            timeout=effective_timeout + 15,
        )
        return response.choices[0].message.content.strip()
    except Exception as e:
        print(f"[AI-Client] Vision-модель не ответила: {e}")
        return None


async def call_text_model_with_tools(system_prompt: str, user_message: str, tools: list, tool_executors: dict, max_rounds: int = 4, history: list = None) -> str | None:
    """
    Текстовая модель с доступом к "инструментам" (function calling) — модель
    САМА решает, какие реальные данные ей нужны для ответа, и запрашивает
    их через вызов нужной функции, вместо того чтобы мы заранее пихали ей
    в контекст ВСЁ подряд. Это осознанный выбор архитектуры: при росте
    компании (много объектов) стоимость и объём одного запроса не растёт
    линейно от размера всей базы — модель запрашивает только то, что
    реально нужно для конкретного вопроса.

    tools — список описаний функций в формате OpenAI/OpenRouter tool-calling.
    tool_executors — {"имя_функции": async def(args: dict) -> JSON-совместимый результат}

    НОВОЕ: history — список прошлых сообщений разговора
    [{"role": "user"/"assistant", "content": "..."}] — передаётся МЕЖДУ
    системным промптом и текущим вопросом, чтобы модель реально видела
    контекст прошлого разговора, а не отвечала как в первый раз. Раньше
    этого параметра не было вообще — "память" была только визуальной,
    на экране, а не настоящей.

    Возвращает финальный текстовый ответ модели, либо None при сбое.

    ВАЖНО: тайм-аут применяется К КАЖДОМУ раунду отдельно (их может быть
    до max_rounds) — так один "зависший" раунд не растягивается на
    неопределённое время, а быстро проваливается в None.
    """
    messages = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user_message})
    try:
        for _ in range(max_rounds):
            response = await asyncio.wait_for(
                client.chat.completions.create(
                    model=TEXT_MODEL,
                    messages=messages,
                    tools=tools,
                    tool_choice="auto",
                    max_tokens=2500,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                ),
                timeout=REQUEST_TIMEOUT_SECONDS + 10,
            )
            msg = response.choices[0].message

            if not msg.tool_calls:
                return (msg.content or "").strip() or None

            messages.append({
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in msg.tool_calls
                ],
            })

            for tc in msg.tool_calls:
                executor = tool_executors.get(tc.function.name)
                if executor:
                    try:
                        args = json.loads(tc.function.arguments or "{}")
                    except Exception:
                        args = {}
                    try:
                        result = await executor(args)
                    except Exception as e:
                        result = {"error": f"Не удалось выполнить: {e}"}
                else:
                    result = {"error": "Неизвестный инструмент"}

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, ensure_ascii=False, default=str),
                })

        return "Не удалось получить полный ответ за отведённое число шагов — уточните вопрос."
    except Exception as e:
        print(f"[AI-Client] Tool-calling запрос не удался: {e}")
        return None
