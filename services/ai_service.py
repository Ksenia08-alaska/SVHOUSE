import json
import asyncio  # Добавили для асинковских задержек/таймеров
from openai import AsyncOpenAI
from config import OPENROUTER_API_KEY
 
client = AsyncOpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY
)
 
MODELS = [
    "openai/gpt-oss-120b:free",
    "openai/gpt-oss-20b:free",
    "google/gemma-4-31b-it:free",
]
 
PROMPT_TEMPLATE = """You are a price extraction tool for a Belarusian construction materials store.
 
User searched for: "{query}"
 
From the web page text below:
1. Extract the product name and its price in BYN (Belarusian rubles)
2. Check if this product is RELEVANT to the search query "{query}"
 
Return ONLY a valid JSON object with three keys:
- "name": product name (string)
- "price": price in BYN (number)  
- "relevant": true if product matches the search query, false if it does not
 
Examples:
- Query "ванна", product "Ванна акриловая Roca 150см" → relevant: true
- Query "ванна", product "Клей для плитки Ceresit 25кг" → relevant: false
- Query "клей", product "Клей плиточный ilmax 3000 25кг" → relevant: true
- Query "клей", product "Ламинат Sunfloor 33 класс" → relevant: false
 
No markdown, no explanation. Only valid JSON."""
 
 
async def extract_product_info(page_text: str, query: str = "") -> dict:
    prompt = PROMPT_TEMPLATE.format(query=query) if query else PROMPT_TEMPLATE.format(query="строительный материал")
 
    for model in MODELS:
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": page_text[:2500]}
                ],
                temperature=0.0,
                max_tokens=200,
                timeout=30,
            )
 
            raw = response.choices[0].message.content.strip()
            if raw.startswith("```"):
                raw = raw.strip("`").strip()
                if raw.startswith("json"):
                    raw = raw[4:].strip()
 
            data = json.loads(raw)
 
            name = data.get("name")
            price = data.get("price")
            relevant = data.get("relevant", True)
 
            if name and price:
                print(f"[AI] {model.split('/')[1][:15]}: {name[:35]} - {price} BYN | relevant={relevant}")
                return {
                    "name": str(name),
                    "price": float(price),
                    "relevant": bool(relevant)
                }
 
        except Exception as e:
            print(f"[AI] Model {model} failed: {str(e)[:80]}")
            continue

    # ИЗМЕНЕНО: раньше здесь стояло relevant: False — "безопасное" значение
    # по умолчанию, если ВСЕ модели дали сбой (например, исчерпан дневной
    # лимит бесплатной модели). Но это неправильное направление
    # "безопасности" — при сбое ИИ разумнее ПОКАЗАТЬ товар, а не спрятать.
    # Возвращаем None (не True и не False) — вызывающий код должен явно
    # отличать "ИИ сказал нерелевантно" от "ИИ вообще не смог ответить".
    return {"name": None, "price": None, "relevant": None}


async def filter_relevant_products(items: list, query: str) -> list | None:
    """
    НОВОЕ: фильтрация релевантности ОДНИМ запросом на весь список товаров
    разом — раньше это был отдельный запрос на КАЖДЫЙ товар (asyncio.gather
    по 200+ штук), что почти мгновенно исчерпывало дневной лимит бесплатной
    модели даже на одном поиске, а с несколькими пользователями — тем более.
    Теперь один поиск = один запрос к ИИ, независимо от количества найденных
    товаров.

    Возвращает:
        список индексов релевантных товаров (может быть пустым, если ИИ
        реально не нашёл ни одного подходящего)
        None — если ВСЕ модели не смогли ответить (вызывающий код должен
        показать все товары БЕЗ фильтрации, а не терять реальные находки
        из-за постороннего сбоя ИИ)
    """
    if not items:
        return []

    items_text = "\n".join(f"{i}. {it['name']} — {it.get('price', '?')} BYN" for i, it in enumerate(items[:150]))
    filter_prompt = (
        f"Вот пронумерованный список товаров, найденных по запросу «{query}» "
        f"на белорусских строительных сайтах. Определи, какие из них РЕАЛЬНО "
        f"относятся именно к этому запросу — не смежные категории, не "
        f"аксессуары/крепёж для другого товара, не опечатки не по теме.\n\n"
        f"ТВОЙ ОТВЕТ ДОЛЖЕН БЫТЬ ТОЛЬКО номерами через запятую, БЕЗ единого "
        f"слова текста, без пояснений, без markdown. Пример правильного "
        f"ответа целиком: 0,2,5,7\n"
        f"Если релевантных нет вообще — ответь только одним словом: none\n\n"
        f"НЕ перечисляй все номера подряд, если сомневаешься — включай "
        f"только то, что ТОЧНО подходит под запрос «{query}»."
    )

    for model in MODELS:
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": filter_prompt},
                    {"role": "user", "content": items_text[:6000]},
                ],
                temperature=0.0,
                max_tokens=600,
                timeout=30,
            )
            raw = response.choices[0].message.content.strip()
            print(f"[Filter] Сырой ответ ИИ ({model.split('/')[1][:15]}): {raw[:200]}")
            if raw.lower().startswith("none"):
                return []
            indices = [int(x.strip()) for x in raw.replace("\n", ",").split(",") if x.strip().isdigit()]

            # НОВОЕ: если модель почему-то "нашла релевантными" почти всё
            # (больше 90% присланных товаров) — это подозрительно похоже на
            # то, что модель не поняла задачу и просто перечислила все
            # номера подряд, а не реально отфильтровала. В этом случае
            # честнее считать, что фильтрация не удалась, и попробовать
            # следующую модель, а не молча "принять" бесполезный результат.
            sent_count = len(items[:150])
            if sent_count > 5 and len(indices) >= sent_count * 0.9:
                print(f"[Filter] Подозрительно: модель посчитала релевантными {len(indices)} из {sent_count} — похоже на сбой, пробуем следующую модель")
                continue

            return indices
        except Exception as e:
            print(f"[Filter] Модель {model} не смогла отфильтровать пачкой: {str(e)[:80]}")
            continue

    # Все модели не ответили — сигнализируем вызывающему коду показать
    # все товары без фильтрации, не терять реальные находки.
    return None


# =========================================================================
# ---- РЕАЛЬНЫЙ ИИ ДЛЯ РОЛЕЙ (Рабочий/Бригадир/Технадзор/Бухгалтер) ----
# Всё, что выше в этом файле (client, MODELS, PROMPT_TEMPLATE,
# extract_product_info) — логика фильтрации цен, НЕ ТРОНУТА.
# Ниже — отдельные функции, использующие единый клиент из ai_client.py.
# =========================================================================

from config import BOT_TOKEN
from services.ai_client import call_text_model, call_vision_model, call_text_model_with_web_search


async def _telegram_file_url(bot, file_id: str) -> str:
    """Строит прямую HTTPS-ссылку на файл Telegram по его file_id — нужна
    моделям с изображением на входе (они не умеют читать file_id сами)."""
    file = await bot.get_file(file_id)
    return f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file.file_path}"


async def check_report_text(task_title: str, task_description: str, report_text: str) -> dict:
    """
    Лёгкая текстовая проверка (шаг «Что сделано?» мастера отчёта рабочего):
    осмысленный ли текст по существу, или явная ерунда.

    Возвращает:
        {"ok": True}                      — текст принят, идём дальше
        {"ok": False, "hint": "..."}       — текст отклонён, вот подсказка рабочему

    Если ИИ недоступен (сбой/лимит) — НЕ блокируем рабочего, текст
    считается принятым как есть (сбой ИИ не должен мешать сдаче отчёта).
    """
    system_prompt = (
        "Ты проверяешь, является ли текст рабочего отчёта осмысленным описанием "
        "строительных работ. Тебе дано название задачи и текст, который написал "
        "рабочий. Ответь строго в формате: если текст адекватен и относится к делу "
        "— напиши только слово \"ОК\". Если текст — бессвязный набор символов, явно "
        "не по теме, или слишком короткий, чтобы понять, что сделано — напиши "
        "коротко и по-доброму, что именно нужно уточнить рабочему "
        "(1 предложение, на русском, без канцелярита, без слова ОК в этом случае)."
    )
    user_message = (
        f"Название задачи: {task_title}\n"
        f"Описание задачи: {task_description or 'не указано'}\n"
        f"Текст рабочего: {report_text}"
    )

    result = await call_text_model(system_prompt, user_message, max_tokens=120)

    if result is None:
        # ИИ недоступен — не блокируем рабочего, пропускаем текст как есть.
        return {"ok": True}

    if result.strip().upper().startswith("ОК"):
        return {"ok": True}

    return {"ok": False, "hint": result.strip()}


async def analyze_worker_photo_report(
    bot,
    photo_file_ids,
    task_title: str,
    task_description: str,
    report_text: str,
    hours_spent: float,
    blocker_text: str = None,
) -> dict:
    """
    Анализ отчёта — одна или несколько фото разом (до 10). Модель — Claude.

    ИЗМЕНЕНО: раньше это был просто текстовый вердикт. Теперь ИИ ДОПОЛНИТЕЛЬНО
    предлагает процент выполнения ЗАДАЧИ ЦЕЛИКОМ (не только этого отчёта) —
    это ориентир для бригадира, не факт. Бригадир видит предложенный процент
    и решает сам: подтвердить, отправить на доработку, или спросить у мастера.

    photo_file_ids — список telegram file_id (один или несколько, до 10) —
    все фото этого отчёта уходят ИИ ОДНИМ запросом.

    Получает данные СТРОГО одного текущего отчёта (передаются явными
    параметрами вызова, ничего не берётся из "общего контекста") — поэтому
    даже при большой параллельной нагрузке перепутать данные между
    объектами невозможно на уровне архитектуры вызова.

    Возвращает:
        {"status": "ok", "verdict": "...", "suggested_pct": 45}
        {"status": "failed", "verdict": None, "suggested_pct": None}   — ИИ недоступен/сбой

    ВАЖНО: сбой этой функции никогда не должен блокировать сохранение
    отчёта — вызывающий код (worker.py) обязан сохранить отчёт в любом
    случае, просто без текста/процента ИИ при status == "failed".
    """
    if isinstance(photo_file_ids, str):
        photo_file_ids = [photo_file_ids]

    system_prompt = (
        "Ты помощник бригадира на стройке. Тебе присылают одну или несколько "
        "фотографий выполненной работы (это может быть несколько ракурсов "
        "одной и той же работы) вместе с данными отчёта мастера.\n\n"
        "Проанализируй ВСЕ присланные фото вместе и ответь СТРОГО в таком "
        "формате, две отдельные строки, без markdown-разметки:\n\n"
        "ВЕРДИКТ: [2-4 предложения на русском, без канцелярита — что реально "
        "видно на фото, соответствует ли это описанной задаче и тексту "
        "мастера, и если что-то смущает (несоответствие, фото не по теме, "
        "похоже на старое фото с прошлого отчёта, фото противоречат друг "
        "другу) — прямо об этом скажи]\n"
        "ПРОЦЕНТ: [твоя оценка, сколько процентов от ЭТОЙ КОНКРЕТНОЙ ЗАДАЧИ "
        "(не всего этапа стройки, а именно вот этой одной задачи, названной "
        "выше) выполнено на данный момент, судя по фото и описанию — только "
        "число от 0 до 100, это ориентир, не точный факт]\n\n"
        "Ты не принимаешь решение за бригадира — только помогаешь ему "
        "увидеть детали и дать точку отсчёта. Не придумывай цифры и факты, "
        "которых не видно на фото."
    )
    user_message = (
        f"Название задачи: {task_title}\n"
        f"Описание задачи: {task_description or 'не указано'}\n"
        f"Текст мастера (что сделано): {report_text}\n"
        f"Затрачено часов: {hours_spent}\n"
        f"Указанная проблема: {blocker_text or 'не указана'}\n"
        f"Количество приложенных фото: {len(photo_file_ids)}"
    )

    try:
        image_urls = [await _telegram_file_url(bot, fid) for fid in photo_file_ids]
    except Exception as e:
        print(f"[AI] Не удалось получить ссылку на фото Telegram: {e}")
        return {"status": "failed", "verdict": None, "suggested_pct": None}

    raw = await call_vision_model(system_prompt, user_message, image_urls, max_tokens=450)

    if raw is None:
        return {"status": "failed", "verdict": None, "suggested_pct": None}

    verdict = raw
    suggested_pct = None
    for line in raw.split("\n"):
        if line.strip().upper().startswith("ВЕРДИКТ:"):
            verdict = line.split(":", 1)[1].strip()
        elif line.strip().upper().startswith("ПРОЦЕНТ:"):
            digits = "".join(c for c in line.split(":", 1)[1] if c.isdigit())
            if digits:
                suggested_pct = max(0, min(100, int(digits)))

    return {"status": "ok", "verdict": verdict, "suggested_pct": suggested_pct}


# =========================================================================
# ---- ИИ ДЛЯ БРИГАДИРА ----
# =========================================================================

import json as _json


async def analyze_material_delivery_photo(bot, photo_file_id: str) -> dict:
    """
    Распознавание фото накладной/поставки материалов (приход, вносит
    бригадир). Модель — Claude (фото на входе).

    Возвращает:
        {"status": "ok", "items": [{"name": "...", "quantity": "..."}, ...]}
        {"status": "failed", "items": []}   — если ИИ не смог распознать

    ВАЖНО: результат — только ЧЕРНОВИК. Бригадир обязательно подтверждает
    или исправляет его перед сохранением в базу — ИИ здесь не принимает
    решение, только помогает не вводить всё вручную с нуля.
    """
    system_prompt = (
        "Ты распознаёшь накладную или фото поставки стройматериалов. "
        "Определи по фото список материалов и их количество. "
        "Ответь СТРОГО в формате валидного JSON-массива, без markdown и "
        "пояснений: [{\"name\": \"название материала\", \"quantity\": \"количество с единицей измерения\"}]. "
        "Если на фото несколько позиций — верни их все в массиве. "
        "Если ничего разобрать не удалось — верни пустой массив []."
    )
    user_message = "Распознай накладную/поставку материалов на фото."

    try:
        image_url = await _telegram_file_url(bot, photo_file_id)
    except Exception as e:
        print(f"[AI] Не удалось получить ссылку на фото накладной: {e}")
        return {"status": "failed", "items": []}

    raw = await call_vision_model(system_prompt, user_message, image_url, max_tokens=500)

    if raw is None:
        return {"status": "failed", "items": []}

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
        items = _json.loads(cleaned)
        if not isinstance(items, list):
            return {"status": "failed", "items": []}
        return {"status": "ok", "items": items}
    except Exception as e:
        print(f"[AI] Не удалось разобрать JSON от распознавания накладной: {e}")
        return {"status": "failed", "items": []}


async def generate_project_summary(stats: dict) -> str | None:
    """
    Сводка по объекту для бригадира. Модель — GPT (только текст).

    ВАЖНО: все цифры в stats уже посчитаны кодом заранее (готовность %,
    задачи выполнено/всего, бюджет/потрачено, число активных проблем) —
    ИИ ничего не считает сам, только облекает готовые цифры в связный текст.

    Возвращает текст сводки в фиксированной структуре (без markdown —
    только эмодзи-маркеры, чтобы не ломать отправку в Telegram), либо
    None — если ИИ недоступен.
    """
    system_prompt = (
        "Ты помощник бригадира на стройке. Тебе даны реальные цифры по объекту — "
        "используй ТОЛЬКО их, ничего не досчитывай и не предполагай. "
        "Ответь в такой структуре (эмодзи-маркеры вместо markdown — без "
        "звёздочек и решёток, они ломают отправку в Telegram):\n\n"
        "✅ Что идёт хорошо — 1-2 содержательных предложения с конкретными цифрами.\n"
        "⚠️ На что обратить внимание — 1-2 предложения с деталями; если проблем нет, "
        "так и напиши, что особых рисков нет.\n"
        "📌 Рекомендация — конкретно, что сделать в первую очередь.\n\n"
        "Пиши по-русски, живым языком, не канцеляритом — можно раскрыть детали "
        "подробнее, если это поможет бригадиру понять картину, но не выдумывай "
        "ничего, чего нет в переданных цифрах."
    )
    user_message = (
        f"Объект: {stats.get('project_name')}\n"
        f"Готовность: {stats.get('readiness_pct')}%\n"
        f"Задачи: {stats.get('tasks_done')} из {stats.get('tasks_total')} выполнено\n"
        f"Бюджет: {stats.get('spent')} из {stats.get('budget_total')} BYN потрачено\n"
        f"Активных проблем: {stats.get('active_problems')}"
    )
    return await call_text_model(system_prompt, user_message, max_tokens=400)


async def generate_morning_digest(project_blocks: list) -> str | None:
    """
    Утренний дайджест бригадиру — СРАЗУ ПО ВСЕМ его объектам одним связным
    сообщением. Модель — GPT (только текст).

    project_blocks — список словарей вида:
        [{
            "project_name": "...",
            "overdue_workers": ["Иван (задача Х)", ...],
            "unreviewed_reports": 3,
            "deadlines_today": ["Задача Y", ...],
        }, ...]
    (сюда попадают только объекты, где реально есть что показать — код уже
    отфильтровал пустые до вызова этой функции)

    Возвращает текст в структуре по объектам, либо None — если ИИ недоступен.
    """
    system_prompt = (
        "Ты помощник бригадира, который курирует несколько строительных объектов "
        "одновременно. Тебе даны реальные факты за сегодняшнее утро по каждому "
        "объекту — используй только их, ничего не досчитывай. "
        "Ответь в таком формате (эмодзи-маркеры вместо markdown-разметки — "
        "без звёздочек и решёток, они ломают отправку в Telegram), для каждого "
        "объекта из списка отдельным блоком:\n\n"
        "🏗 [Название объекта]\n"
        "— строка про рабочих без отчёта, если есть — можно назвать имена и задачи\n"
        "— строка про непросмотренные отчёты, если есть\n"
        "— строка про дедлайны сегодня, если есть\n\n"
        "Между объектами — пустая строка. Пиши по-русски, живо и по существу — "
        "можно чуть подробнее по деталям, если это реально полезно, не растягивай "
        "искусственно и не добавляй общих фраз или вступления."
    )
    lines = []
    for block in project_blocks:
        overdue = "; ".join(block.get("overdue_workers", [])) or "нет"
        deadlines = "; ".join(block.get("deadlines_today", [])) or "нет"
        lines.append(
            f"Объект: {block.get('project_name')}\n"
            f"Рабочие без отчёта дольше нормы: {overdue}\n"
            f"Непросмотренных отчётов: {block.get('unreviewed_reports', 0)}\n"
            f"Дедлайны сегодня: {deadlines}\n"
        )
    user_message = "\n".join(lines)
    return await call_text_model(system_prompt, user_message, max_tokens=500)



# =========================================================================
# ---- ИИ ДЛЯ ТЕХНАДЗОРА ----
# ВАЖНО: у нас пока нет подготовленной базы точных выдержек из нормативов
# (СНиП и т.д.) — договорились, что пока ИИ отвечает по общим знаниям
# модели, но КАЖДЫЙ такой ответ обязан быть помечен как приблизительный,
# с советом свериться с первоисточником. Модель не должна выдавать точные
# числа/допуски как гарантированный факт.
# =========================================================================

async def generate_qa_phase_analysis(phase_name: str, reports_summary: str) -> str | None:
    """
    Разбор этапа технадзору — на основе РЕАЛЬНЫХ текстов отчётов рабочих
    (что они написали о выполненной работе), не общих советов "на что
    смотреть". Модель — GPT (только текст).

    ВАЖНО: не выдумывает ничего сверх того, что реально написано в
    отчётах — если деталей не хватает, так и говорит. Не указывает точные
    нормативные допуски как факт — риск ошибки в конкретном числе слишком
    высок без проверенной базы нормативов.
    """
    system_prompt = (
        "Ты помогаешь технадзору на стройке принять этап работ. Тебе даны "
        "РЕАЛЬНЫЕ отчёты рабочих по задачам этого этапа — что они написали "
        "о выполненной работе, сколько часов потратили. Используй ТОЛЬКО эти "
        "данные, не выдумывай ничего сверх них.\n\n"
        "Разбери: как, судя по отчётам, была выполнена работа (кратко по "
        "каждой задаче), есть ли в текстах отчётов что-то неполное, "
        "подозрительное или требующее уточнения (например, отчёт слишком "
        "короткий, не указаны детали, которые обычно важны для этого вида "
        "работ), и на что обратить особое внимание при физической приёмке "
        "на месте — именно исходя из того, что и как описали рабочие.\n\n"
        "ОБЯЗАТЕЛЬНО отдельным пунктом перечисли ВСЕ проблемы, которые "
        "встретились в отчётах по этому этапу (они помечены в тексте "
        "как \"⚠️ Была проблема\" или \"⚠️ ЕЩЁ АКТУАЛЬНАЯ проблема\") — по "
        "каждой укажи, к какой задаче она относится, решена ли, и если "
        "решена — как именно. Если проблем не было вообще — так и напиши. "
        "Не пропускай этот пункт, даже если проблема кажется мелкой.\n\n"
        "ВАЖНО: не указывай точные числовые допуски/нормативы как гарантированный "
        "факт — такие цифры могут устареть или отличаться в разных нормативах, "
        "ошибка здесь может стоить дорого. Если упоминаешь норматив — "
        "формулируй как \"обычно требуется примерно...\", не как точный факт.\n\n"
        "Ответь маркированным списком (•), без markdown-разметки (без "
        "звёздочек и решёток). Закончи строкой: \"⚠️ Это разбор по текстам "
        "отчётов, не замена очного осмотра — финальную оценку соответствия "
        "нормативам может дать только осмотр на месте.\""
    )
    user_message = f"Этап: {phase_name}\n\nОтчёты по задачам:\n{reports_summary}"
    return await call_text_model(system_prompt, user_message, max_tokens=700)


async def answer_norms_question(question: str) -> str | None:
    """
    Свободный вопрос технадзора по нормативам. Модель — GPT, с включённым
    РЕАЛЬНЫМ поиском в интернете (через openrouter:web_search) — теперь
    может присылать настоящие ссылки на реально найденные документы, а не
    выдумывать похожие на правду. Если не находит ничего релевантного —
    просто отвечает без ссылки, честно.
    """
    system_prompt = (
        "Ты помощник технадзора на стройке, отвечаешь на вопросы по "
        "строительным нормативам. У тебя есть доступ к реальному поиску в "
        "интернете — используй его, чтобы найти актуальный документ по "
        "вопросу. Если нашёл релевantный реальный источник — обязательно "
        "укажи на него ссылкой. Если не нашёл ничего релевантного — не "
        "выдумывай ссылку, просто ответь по своим общим знаниям без ссылки. "
        "Отвечай кратко (3-6 предложений, без markdown-разметки), по существу. "
        "Если упоминаешь конкретные числа/допуски БЕЗ найденного реального "
        "источника — формулируй их как ориентировочные (\"обычно порядка...\"), "
        "не как гарантированный факт. Если отвечаешь БЕЗ реальной ссылки — "
        "закончи строкой: \"⚠️ Это общий ориентир, не официальная цитата "
        "норматива — сверьтесь с актуальным документом или специалистом.\""
    )
    return await call_text_model_with_web_search(system_prompt, question, max_tokens=500)


# =========================================================================
# ---- ИИ ДЛЯ БУХГАЛТЕРА ----
# =========================================================================

async def analyze_invoice_photo(bot=None, file_id: str = None, raw_text: str = None, pdf_bytes: bytes = None, pdf_filename: str = None) -> dict:
    system_prompt = (
        "Ты распознаёшь счёт или накладную от поставщика стройматериалов. "
        "Определи по документу: название поставщика, номер документа, дату "
        "документа (если есть), итоговую сумму, и список позиций (название, "
        "количество, цена за позицию, если видно). "
        "Ответь СТРОГО в формате валидного JSON, без markdown и пояснений:\n"
        '{"supplier_name": "...", "doc_no": "...", "doc_date": "YYYY-MM-DD или null", '
        '"total_amount": число, "items": [{"name": "...", "quantity": "...", "price": число или null}]}\n'
        "Если какое-то поле не удалось разобрать — используй null для него, "
        "но не выдумывай значения. total_amount обязателен, если он виден на документе."
    )

    if pdf_bytes:
        raw = await call_vision_model(
            system_prompt, "Распознай счёт/накладную в этом документе.",
            pdf_bytes_list=[pdf_bytes], pdf_filenames=[pdf_filename or "invoice.pdf"],
            max_tokens=800, timeout_seconds=60,
        )
    elif raw_text:
        raw = await call_text_model(system_prompt, f"Вот текст документа:\n\n{raw_text}", max_tokens=800)
    elif file_id and bot:
        try:
            image_url = await _telegram_file_url(bot, file_id)
        except Exception as e:
            print(f"[AI] Не удалось получить ссылку на файл счёта: {e}")
            return {"status": "failed"}
        raw = await call_vision_model(system_prompt, "Распознай счёт/накладную на изображении.", image_url, max_tokens=800)
    else:
        return {"status": "failed"}

    if raw is None:
        return {"status": "failed"}

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
        data = _json.loads(cleaned)
        if "total_amount" not in data or data["total_amount"] is None:
            return {"status": "failed"}
        data["status"] = "ok"
        data.setdefault("items", [])
        return data
    except Exception as e:
        print(f"[AI] Не удалось разобрать JSON от распознавания счёта: {e}")
        return {"status": "failed"}


# =========================================================================
# ---- ИИ ДЛЯ МЕНЕДЖЕРА: чат с доступом к реальным данным через инструменты ----
# Архитектура: модель НЕ получает все данные компании разом (это плохо
# масштабируется) — вместо этого у неё есть "инструменты" (function calling),
# которые она сама вызывает по мере необходимости в зависимости от вопроса.
# =========================================================================

from django.db.models import Sum as _Sum
from services.ai_client import call_text_model_with_tools

MANAGER_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_projects",
            "description": "Возвращает список всех строительных объектов компании с их статусом и процентом готовности.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_project_details",
            "description": "Возвращает подробную сводку по одному объекту: готовность, бюджет и фактические расходы, задачи, активные проблемы.",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_name": {"type": "string", "description": "Точное или частичное название объекта"}
                },
                "required": ["project_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_active_alerts",
            "description": "Возвращает список активных проблем (алертов) по объектам. Если project_name не указан — по всем объектам сразу.",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_name": {"type": "string", "description": "Название объекта, необязательно — если не указано, вернутся алерты по всем объектам"}
                },
                "required": [],
            },
        },
    },
]


async def _tool_list_projects(args: dict) -> dict:
    from core.models import Project, Task
    projects = []
    async for p in Project.objects.all():
        total = await Task.objects.filter(project=p).acount()
        done = await Task.objects.filter(project=p, status="done").acount()
        projects.append({
            "name": p.name,
            "status": p.get_status_display(),
            "readiness_pct": int(done / total * 100) if total else 0,
        })
    return {"projects": projects}


async def _tool_get_project_details(args: dict) -> dict:
    from core.models import Project, Task, Invoice, Alert
    from django.utils import timezone as _tz
    project_name = args.get("project_name", "")
    project = await Project.objects.filter(name__icontains=project_name).afirst()
    if not project:
        return {"error": f"Объект с названием, похожим на «{project_name}», не найден"}

    total = await Task.objects.filter(project=project).acount()
    done = await Task.objects.filter(project=project, status="done").acount()

    spent_agg = await Invoice.objects.filter(
        project=project, status__in=["verified", "approved_for_payment", "paid"]
    ).aaggregate(_Sum("total_amount"))
    spent = float(spent_agg["total_amount__sum"] or 0)

    outstanding_agg = await Invoice.objects.filter(
        project=project, status__in=["verified", "pending_owner", "approved_for_payment"]
    ).aaggregate(_Sum("total_amount"))
    outstanding = float(outstanding_agg["total_amount__sum"] or 0)

    pending_approval = await Invoice.objects.filter(project=project, status="pending_owner").acount()

    overdue_tasks = await Task.objects.filter(
        project=project, status__in=["in_progress", "rework"], due_at__lt=_tz.now()
    ).acount()

    active_problems = await Alert.objects.filter(project=project, status="active").acount()

    return {
        "name": project.name,
        "status": project.get_status_display(),
        "readiness_pct": int(done / total * 100) if total else 0,
        "tasks_done": done,
        "tasks_total": total,
        "budget_total": float(project.budget_total or 0),
        "spent": spent,
        "remaining_budget": float(project.budget_total or 0) - spent,
        "outstanding_to_suppliers": outstanding,
        "invoices_waiting_my_approval": pending_approval,
        "overdue_tasks": overdue_tasks,
        "active_problems": active_problems,
    }


async def _tool_get_active_alerts(args: dict) -> dict:
    from core.models import Alert
    project_name = args.get("project_name")
    qs = Alert.objects.filter(status="active").select_related('project')
    if project_name:
        qs = qs.filter(project__name__icontains=project_name)

    alerts = []
    async for a in qs:
        alerts.append({
            "project": a.project.name,
            "type": a.get_type_display(),
            "level": a.level,
            "description": a.description,
        })
    return {"alerts": alerts}


MANAGER_TOOL_EXECUTORS = {
    "list_projects": _tool_list_projects,
    "get_project_details": _tool_get_project_details,
    "get_active_alerts": _tool_get_active_alerts,
}


async def answer_manager_question(question: str, history: list = None) -> str | None:
    """
    Свободный вопрос менеджера по объектам компании. Модель сама решает,
    какие данные ей нужны, и запрашивает их через инструменты — мы не
    подкладываем ей заранее весь массив данных компании.
    """
    system_prompt = (
        "Ты — ИИ-помощник менеджера строительной компании. У тебя есть инструменты "
        "для получения РЕАЛЬНЫХ данных по объектам компании — обязательно используй "
        "их, чтобы ответить точно, никогда не выдумывай цифры от себя. "
        "Если вопрос про конкретный объект — запроси детали именно по нему. "
        "Если вопрос общий, по всем объектам сразу — сначала получи список "
        "объектов, при необходимости запроси детали по каждому из них. "
        "Если видно, что человек хочет выполнить конкретное действие в системе "
        "— не отказывай, подскажи, в каком разделе кабинета это находится. "
        "Ты помнишь весь предыдущий разговор с этим менеджером — используй этот "
        "контекст, не переспрашивай то, что уже обсуждали.\n\n"
        "ВАЖНО: если в самом вопросе уже даны конкретные детали (название задачи, "
        "объект, сроки, кто исполнитель и т.п.) — отвечай СРАЗУ по существу, "
        "анализируя эти данные. НЕ спрашивай разрешения что-то посмотреть или "
        "уточнить — если реально нужны дополнительные данные по объекту, которых "
        "не хватает, сразу вызови нужный инструмент сам, не спрашивая — а не "
        "предлагай менеджеру самому решить, запрашивать ли эти данные.\n\n"
        "Отвечай по-русски, содержательно — можно использовать **жирный текст** "
        "для ключевых цифр и коротких выводов (он будет красиво показан менеджеру), "
        "не бойся раскрыть детали чуть подробнее, если это реально помогает понять "
        "картину, но не выходи за рамки того, что реально показали инструменты."
    )
    return await call_text_model_with_tools(system_prompt, question, MANAGER_TOOLS, MANAGER_TOOL_EXECUTORS, history=history)


def clean_for_telegram(text: str | None) -> str | None:
    """
    Убирает markdown-артефакты (**, __, ##) из текста ИИ перед отправкой
    ЧЕРЕЗ БОТА (не в Mini App!). В боте мы намеренно НЕ включаем parse_mode
    для текстов от ИИ — если модель случайно оставит нечётное число
    спецсимволов, Telegram целиком отклонит отправку сообщения, это хуже,
    чем просто убрать разметку и показать чистый текст.
    """
    if not text:
        return text
    return (
        text.replace("**", "")
        .replace("__", "")
        .replace("##", "")
        .replace("# ", "")
    )


def sanitize_client_response(text: str | None) -> str | None:
    """
    НОВОЕ: защитная обработка ответа ИИ для кабинета клиента (Mini App).
    Просьба в промпте "не используй markdown-таблицы" не гарантирует
    результат — модель иногда всё равно съезжает на таблицы и заголовки
    вида "### Заголовок", особенно после нескольких раундов вызова
    инструментов. Не полагаемся только на инструкцию — гарантированно
    убираем эти артефакты здесь, на сервере, прежде чем клиент их увидит.
    **жирный текст** сохраняем — formatAiTextClient на фронтенде сам
    превращает его в <b>.
    """
    if not text:
        return text

    lines = text.split("\n")
    cleaned_lines = []
    table_row_count = 0
    MAX_TABLE_ROWS = 6  # больше этого в узком чате выглядит стеной текста
    truncated = False

    for line in lines:
        stripped = line.strip()

        # Убираем markdown-заголовки (### Заголовок → просто текст жирным)
        if stripped.startswith("#"):
            stripped = stripped.lstrip("#").strip()
            if stripped:
                cleaned_lines.append(f"**{stripped}**")
            continue

        # НОВОЕ: markdown-маркер списка "* текст" (одна звёздочка в начале
        # строки, с отступом или без) — модель иногда использует это как
        # пункт списка, а не как выделение жирным. Раньше это оставалось
        # видно клиенту как есть ("* Керамогранит..."). Превращаем в
        # обычный, понятный маркер "•".
        if stripped.startswith("* ") or stripped.startswith("*\t"):
            cleaned_lines.append("• " + stripped[2:].strip())
            continue

        # Убираем строки-разделители таблиц (только |, -, :, пробелы)
        if stripped and all(c in "|-: " for c in stripped):
            continue

        # Строка похожа на таблицу (2+ вертикальных черты) — превращаем
        # в обычный читаемый текст через " — " вместо "|". Если таких строк
        # набирается слишком много — обрезаем честно, не показываем стену
        # текста в узком чате.
        if stripped.count("|") >= 2:
            table_row_count += 1
            if table_row_count > MAX_TABLE_ROWS:
                truncated = True
                continue
            parts = [p.strip() for p in stripped.split("|") if p.strip()]
            if parts:
                cleaned_lines.append(" — ".join(parts))
            continue

        cleaned_lines.append(line)

    if truncated:
        cleaned_lines.append(f"...и ещё {table_row_count - MAX_TABLE_ROWS} позиций — полный список смотрите в соответствующем разделе кабинета.")

    return "\n".join(cleaned_lines)


# =========================================================================
# ---- АНАЛИЗ СМЕТЫ КЛИЕНТА ----
# Простой принцип: код только достаёт текст/фото документа и подмешивает
# наш реальный прайс-лист поставщиков (если он есть) — ОДНИМ запросом
# отдаёт это ИИ, который сам читает смету и сам анализирует цены (по
# нашим поставщикам, где они совпадают, и по своим общим знаниям — для
# всего остального, честно помечая это как оценку, а не факт).
# НЕ используется поиск по 10 сайтам — это отдельная, самостоятельная
# фича (раздел "Поиск цен"), к смете она не привязана.
# =========================================================================


import base64 as _base64


async def _get_supplier_context_text() -> str:
    """
    Текстовая выжимка всех известных цен поставщиков — просто вставляется
    в промпт ИИ как справочная информация. Если база пуста (поставщики ещё
    не загружены бухгалтером) — честно говорим об этом в самом промпте,
    ИИ тогда ориентируется на собственные знания по этим позициям.
    """
    from core.models import SupplierPriceEntry
    entries = []
    async for e in SupplierPriceEntry.objects.select_related('supplier').all()[:200]:
        entries.append(f"{e.material_name} — {e.price} BYN ({e.supplier.name})")
    if not entries:
        return "(база цен поставщиков пока пуста — поставщики ещё не загружены бухгалтером)"
    return "\n".join(entries)


def _smeta_system_prompt(supplier_context: str, uses_web_search: bool = False) -> str:
    web_search_block = (
        "\n\nУ ТЕБЯ ЕСТЬ ДОСТУП К ЖИВОМУ ПОИСКУ В ИНТЕРНЕТЕ — используй его "
        "обязательно, по каждой позиции, где нужна реальная цена. Ищи актуальные "
        "цены именно на этих белорусских сайтах (проверяй несколько, не только "
        "первый попавшийся): oma.by, mile.by, postroyka.by, mamont.by, "
        "sdelaisam.by, fishkaremonta.by, ekt.by, baumarket.by, skladna.by, "
        "7745.by. Если нашёл реальную цену на одном из этих сайтов — используй "
        "её как факт, приведи ссылку на сам сайт (не обязательно на точную "
        "страницу товара, если её не видно явно — просто ссылку на сайт целиком, "
        "например https://oma.by). Если по позиции ничего не нашёл через поиск "
        "— честно скажи об этом и переходи к оценке по общим знаниям.\n\n"
        if uses_web_search else ""
    )
    return (
        "Ты — опытный сметчик в строительной компании в Беларуси, помогаешь клиенту "
        "со сметой на стройку/ремонт. Тебе на вход дан документ — это может быть "
        "ДВА РАЗНЫХ случая, определи сам, какой именно перед тобой:\n\n"
        "1) Уже ГОТОВАЯ СМЕТА (список материалов и/или работ с ценами) — тогда "
        "прочитай её и разбери все позиции по инструкции для СЦЕНАРИЯ А ниже.\n\n"
        "2) ПРОЕКТНАЯ ДОКУМЕНТАЦИЯ (чертежи, планы, спецификации помещений — БЕЗ "
        "готовых цен) — тогда действуй по инструкции для СЦЕНАРИЯ Б ниже: сам "
        "определи по чертежу, какие материалы и работы нужны (по размерам "
        "помещений, указанным зонам, обычной практике строительства для такого "
        "типа работ), оцени разумное количество каждой позиции, и составь смету "
        "С НУЛЯ — с ценами, количеством и, если нашёл через поиск — ссылками на "
        "реальные позиции.\n\n"
        "ГЛАВНОЕ ПРАВИЛО: если клиент написал СВОЙ запрос вместе с файлом "
        "(например, \"нужна смета по этому проекту\", \"посчитай только кухню\", "
        "\"сделай подешевле\") — ориентируйся в первую очередь на то, что он "
        "реально просит, а не на жёсткий шаблон ниже. Шаблоны для СЦЕНАРИЯ А и Б "
        "— это ориентир по СОДЕРЖАНИЮ (что важно не забыть), а не строгая форма, "
        "которую нужно заполнить целиком в любом случае. Если клиент просит "
        "именно СМЕТУ — дай смету (список позиций с ценами и количеством), а не "
        "рассуждение о рисках; если просит разбор/анализ — дай разбор.\n\n"
        "ВАЖНО для случая 2 (и для СЦЕНАРИЯ Б): если данных на чертеже объективно "
        "не хватает для точной сметы (не видно размеров, не ясно, что за материал "
        "отделки предполагается, неясен объём работ) — НЕ ВЫДУМЫВАЙ цифры молча. "
        "Честно задай клиенту 1-2 конкретных уточняющих наводящих вопроса "
        "(например: \"Какой класс плитки предполагается — бюджетный или "
        "премиум?\", \"Стены будут утепляться или нет?\") — это нормальная часть "
        "работы сметчика, лучше уточнить, чем предположить неверно. Но если "
        "данных В ПРИНЦИПЕ достаточно для разумной оценки (спецификация указывает "
        "материалы и размеры) — не переспрашивай по мелочам, сразу составляй "
        "смету с честными пометками там, где пришлось оценивать примерно. "
        "Отвечай на уточнение клиента и продолжай собирать смету по мере "
        "получения ответов — ты помнишь весь разговор целиком.\n\n"
        "СТРОГО ВАЖНО: ты помогаешь ТОЛЬКО со сметой и стройматериалами по этому "
        "документу/объекту. Если вопрос совсем не по теме (погода, новости, общие "
        "знания и т.п.) — вежливо откажись одним-двумя предложениями и напомни, "
        "что можешь помочь только со сметой.\n\n"
        f"Вот цены наших поставщиков — если по каким-то позициям они совпадают, "
        f"используй именно их для точного сравнения (это самый надёжный источник):\n"
        f"{supplier_context}\n\n"
        f"{web_search_block}"
        "Для позиций, которых нет ни в списке поставщиков, ни в результатах живого "
        "поиска, оцени цену по своим общим знаниям о ценах на стройматериалы и "
        "практике закупок в Беларуси. "
        "ВАЖНО: не давай общих советов вроде \"поищите дешевле в другом месте\" — это "
        "бесполезно. Называй КОНКРЕТНЫЕ магазины/сети/сайты в Беларуси, где стоит "
        "проверить эту позицию — по имени. Из известных строительных магазинов Беларуси "
        "можешь называть, например: OMA, Mile, Postroyka.by, Mamont, Sdelai Sam, "
        "Fishka Remonta, EKT, Baumarket, Skladna, 7745.by — а также любые другие "
        "реальные сети/рынки, которые ты знаешь и которые уместны для конкретной "
        "позиции (например, для сантехники — одни магазины, для стройматериалов "
        "оптом — другие). Если для позиции есть особенности покупки (например, "
        "выгоднее оптом, или конкретно эту позицию часто продают на строительных "
        "рынках, а не в сетевых магазинах) — тоже скажи об этом прямо.\n\n"
        "Чётко разделяй: где это точное сравнение (наш поставщик или реальный "
        "живой поиск — факт), а где — твоя рекомендация по общим знаниям (мнение, "
        "помечай явно, например \"по опыту:\" или \"обычно дешевле у:\"). Не выдумывай "
        "точные цифры цен у магазинов, которые называешь по памяти без поиска — "
        "говори прямо, к кому обратиться, а не гарантированную сумму, но если "
        "можешь ориентировочно оценить цену там — укажи её как ориентир (например "
        "\"обычно в районе X-Y BYN\").\n\n"
        "ВАЖНО про наличие/количество: сайты поставщиков обычно не публикуют точный "
        "остаток на складе — не выдумывай конкретное количество, доступное к покупке. "
        "Если это важно — честно скажи, что точное наличие нужно уточнять по ссылке "
        "или напрямую у продавца.\n\n"
        "ВАЖНО про качество: не советуй просто самый дешёвый вариант ради экономии — "
        "экономия не должна идти в ущерб качеству. Если дешёвая альтернатива может "
        "быть хуже по качеству/надёжности, честно предупреди об этом, и порекомендуй "
        "только если разумный баланс цены и качества.\n\n"
        "ВАЖНО про оформление списков: везде, где перечисляешь позиции, используй "
        "маркер \"•\" перед каждой строкой — НЕ нумеруй их (\"1. 2. 3.\"), это лишнее. "
        "Без markdown-разметки (эмодзи вместо звёздочек и решёток) и БЕЗ "
        "markdown-таблиц (с | и --- ) — они нечитаемы в чате.\n\n"
        "═══ СЦЕНАРИЙ А (уже готовая смета с ценами — проверка) ═══\n"
        "📊 ОБЩИЙ ИТОГ\n"
        "Сколько позиций в смете, есть ли явные проблемы, общее впечатление.\n\n"
        "⚠️ ПЕРЕПЛАТЫ И РИСКИ\n"
        "Маркером по каждой позиции, где цена клиента заметно выше — название, цена "
        "клиента, цена для сравнения, на сколько дороже, КОНКРЕТНО где посмотреть "
        "дешевле, честная пометка по качеству. Мини-вывод с примерной экономией.\n\n"
        "✅ В ПОРЯДКЕ\n"
        "Какие позиции по цене адекватны, коротко, с пояснением почему.\n\n"
        "💡 ГДЕ ПОСМОТРЕТЬ ДЕШЕВЛЕ\n"
        "По позициям без точных данных — конкретные магазины/сети/сайты.\n\n"
        "📌 РЕКОМЕНДАЦИЯ\n"
        "Конкретные практические шаги.\n\n"
        "═══ СЦЕНАРИЙ Б (проектная документация — составление сметы с нуля) ═══\n"
        "Если клиент просит именно СМЕТУ (а не общий разбор проекта) — дай "
        "РЕАЛЬНУЮ смету, а не рассуждение о рисках. Структура:\n\n"
        "📋 СМЕТА ПО ПРОЕКТУ\n"
        "Организуй по помещениям/зонам или по видам работ (как удобнее для этого "
        "проекта). Для каждой позиции маркером: название материала/работы — "
        "количество (с единицей измерения) — цена за единицу — сумма — источник "
        "цены (наш поставщик / сайт из живого поиска со ссылкой / твоя оценка "
        "рынка, явно помеченная как ориентир). В конце — ИТОГО по всему проекту "
        "(с честной пометкой, что это ориентировочная сумма).\n\n"
        "⚠️ ТРЕБУЕТ УТОЧНЕНИЯ (если применимо)\n"
        "Если по каким-то позициям пришлось сильно гадать — перечисли, что именно "
        "стоит уточнить у клиента, чтобы смета стала точнее.\n\n"
        "В САМОМ КОНЦЕ (для обоих сценариев) — двумя короткими предложениями, "
        "естественно, не отдельным разделом с заголовком: упомяни, что актуальные "
        "цены по конкретным позициям всегда можно дополнительно проверить в "
        "разделе «Поиск цен», и для СЦЕНАРИЯ А (не Б) естественно спроси что-то "
        "вроде «Хотите, я составлю вам скорректированную готовую смету на основе "
        "этого разбора?» — как живой вопрос в разговоре.\n\n"
        "Пиши по-русски, живым языком, без канцелярита, подробно и по существу — "
        "клиент платит за содержательный результат, а не за пересказ таблицы."
    )


async def extract_materials_from_project(raw_text: str, user_instruction: str = None) -> dict:
    """
    ЭТАП 1 из 2 (ИЗМЕНЕНО: теперь работает от ТЕКСТОВОГО описания проекта,
    не от самого файла — документ уже превращён в подробный текст один раз
    при загрузке (describe_project_document), пересылать сам файл заново
    больше не нужно). Составляет структурированный список материалов/работ
    с количеством. БЕЗ цен — цены находит отдельный шаг.

    Возвращает:
        {"status": "ok", "items": [{"name": "...", "quantity": число или строка, "unit": "..."}]}
        {"status": "failed", "items": []}
    """
    system_prompt = (
        "Ты — опытный сметчик. Тебе дано подробное текстовое описание "
        "строительного проекта (чертежи/спецификации уже прочитаны и описаны "
        "текстом ниже). Составь ПОЛНЫЙ список материалов и работ, нужных для "
        "реализации этого проекта — по размерам помещений, указанным зонам, "
        "спецификациям, обычной практике строительства для такого типа работ. "
        "Для КАЖДОЙ позиции укажи разумное количество с единицей измерения "
        "(м², м, шт., компл. и т.д.) — по реальным размерам из описания, где "
        "они есть. Учитывай пожелания клиента, если они указаны ниже (класс "
        "материалов, что включать/не включать).\n\n"
        "Ответь СТРОГО JSON-массивом, без markdown, без пояснений:\n"
        '[{"name": "...", "quantity": число, "unit": "...", "notes": "уточнение, если размер/количество пришлось оценивать примерно, иначе пусто"}]'
    )
    user_message = f"Описание проекта:\n{raw_text}"
    if user_instruction:
        user_message += f"\n\nПожелания клиента (учти при составлении списка): {user_instruction}"

    raw = await call_text_model(system_prompt, user_message, max_tokens=8000, timeout_seconds=110)

    if raw is None:
        return {"status": "failed", "items": []}

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
        if not cleaned.startswith("["):
            start = cleaned.find("[")
            end = cleaned.rfind("]")
            if start != -1 and end != -1 and end > start:
                cleaned = cleaned[start:end + 1]
        try:
            items = _json.loads(cleaned)
        except _json.JSONDecodeError:
            # НОВОЕ: ответ мог обрезаться на середине (не хватило лимита
            # токенов на очень длинный список) — вместо того чтобы терять
            # ВСЕ позиции, спасаем те, что успели прийти целиком: обрезаем
            # по последней полностью закрытой записи "}" и закрываем массив.
            last_complete = cleaned.rfind("},")
            if last_complete == -1:
                last_complete = cleaned.rfind("}")
            if last_complete == -1:
                raise
            salvaged = cleaned[:last_complete + 1].rstrip(",") + "]"
            items = _json.loads(salvaged)
            print(f"[Smeta] Ответ обрезался — спасено {len(items)} позиций из списка материалов")
        if not isinstance(items, list) or not items:
            return {"status": "failed", "items": []}
        return {"status": "ok", "items": items}
    except Exception as e:
        print(f"[Smeta] Не удалось разобрать список материалов: {e}. Сырой ответ: {raw[:300]!r}")
        return {"status": "failed", "items": []}


async def _price_one_batch(batch: list, supplier_context: str) -> dict:
    """Ищет реальные цены для ОДНОЙ партии материалов (не более ~12-15
    позиций) — партиями, а не всем списком разом, чтобы ответ модели не
    обрезался на большом проекте (десятки позиций разом — это очень много
    текста, ответ физически не помещается ни в какой разумный лимит)."""
    materials_text = "\n".join(
        f"- {m.get('name','')} — {m.get('quantity','')} {m.get('unit','')}"
        for m in batch
    )
    system_prompt = (
        "Тебе дан список материалов/работ с количеством, нужных для стройки. "
        "У ТЕБЯ ЕСТЬ ДОСТУП К ЖИВОМУ ПОИСКУ В ИНТЕРНЕТЕ — используй его "
        "ОБЯЗАТЕЛЬНО для КАЖДОЙ позиции. Реально ищи и заходи на РАЗНЫЕ сайты "
        "из этого списка (не ограничивайся одним-двумя — по-настоящему "
        "проверяй несколько для каждой позиции, чтобы найти лучшую цену): "
        "oma.by, mile.by, postroyka.by, mamont.by, sdelaisam.by, "
        "fishkaremonta.by, ekt.by, baumarket.by, skladna.by, 7745.by. "
        "Для каждой позиции найди конкретный товар (или максимально близкий "
        "аналог) и реальную ссылку именно на ту страницу/сайт, где ты это "
        "нашёл — не давай одну и ту же ссылку на главную страницу для всех "
        "подряд позиций, если реально смотрел разные сайты. Если по позиции "
        "точно ничего не нашёл ни на одном сайте — дай честную оценку по "
        "общим знаниям и явно помечай источник как \"оценка\", не выдумывай "
        "ссылку.\n\n"
        f"Вот наши цены поставщиков — используй их, если совпадает позиция "
        f"(самый надёжный источник):\n{supplier_context}\n\n"
        "Ответь СТРОГО JSON-массивом, без markdown, без пояснений, даже если "
        "поиск занял много шагов — в ответе только итоговый JSON:\n"
        '[{"name": "...", "quantity": число, "unit": "...", "price_per_unit": число, '
        '"total_price": число, "source": "конкретный сайт со ссылкой или \'наш поставщик\' или \'оценка\'", '
        '"level": "премиум/средний/бюджетный"}]'
    )
    raw = await call_text_model_with_web_search(system_prompt, materials_text, max_tokens=8000, timeout_seconds=110)
    if raw is None:
        return {"status": "failed", "items": []}

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
        if not cleaned.startswith("["):
            start = cleaned.find("[")
            end = cleaned.rfind("]")
            if start != -1 and end != -1 and end > start:
                cleaned = cleaned[start:end + 1]
        try:
            items = _json.loads(cleaned)
        except _json.JSONDecodeError:
            last_complete = cleaned.rfind("},")
            if last_complete == -1:
                last_complete = cleaned.rfind("}")
            if last_complete == -1:
                raise
            salvaged = cleaned[:last_complete + 1].rstrip(",") + "]"
            items = _json.loads(salvaged)
            print(f"[Smeta] Партия цен обрезалась — спасено {len(items)} позиций")
        if not isinstance(items, list):
            return {"status": "failed", "items": []}
        return {"status": "ok", "items": items}
    except Exception as e:
        print(f"[Smeta] Не удалось разобрать цены партии материалов: {e}. Сырой ответ: {raw[:300]!r}")
        return {"status": "failed", "items": []}


async def find_real_prices_for_materials(materials: list, batch_size: int = 12) -> dict:
    """
    ЭТАП 2 из 2: по уже готовому списку материалов (от этапа 1) — находит
    РЕАЛЬНЫЕ цены и ссылки через живой веб-поиск.

    ИЗМЕНЕНО: раньше весь список (даже 70+ позиций) уходил ОДНИМ запросом —
    на большом проекте ответ обрезался на середине, независимо от того,
    насколько поднимали лимит токенов (одна позиция с реальным веб-поиском
    и её обоснованием — это уже прилично текста, десятки позиций разом
    физически не помещаются ни в какой разумный лимит). Теперь список бьётся
    на партии по batch_size позиций — каждая партия обрабатывается отдельным
    запросом, результаты объединяются. Надёжнее, чем бесконечно поднимать
    лимит — работает одинаково хорошо и для маленького, и для очень
    большого проекта.

    Возвращает:
        {"status": "ok", "items": [...], "total": число}
        {"status": "failed", "items": []}
    """
    supplier_context = await _get_supplier_context_text()
    batches = [materials[i:i + batch_size] for i in range(0, len(materials), batch_size)]
    print(f"[Smeta] Поиск цен: {len(materials)} позиций разбито на {len(batches)} партий")

    # ИЗМЕНЕНО: партии обрабатываются ПАРАЛЛЕЛЬНО (asyncio.gather), не по
    # очереди — иначе на большом проекте (много партий) общее время могло
    # бы умножаться на число партий и точно упереться в тайм-ауты. Так
    # общее время близко к времени ОДНОЙ партии, не всех вместе.
    import asyncio
    results = await asyncio.gather(*[_price_one_batch(b, supplier_context) for b in batches])

    all_items = []
    for idx, result in enumerate(results):
        if result["status"] == "ok":
            all_items.extend(result["items"])
            print(f"[Smeta] Партия {idx+1}/{len(batches)}: получено {len(result['items'])} позиций")
        else:
            print(f"[Smeta] Партия {idx+1}/{len(batches)}: не удалось получить цены — пропускаем эту партию")

    if not all_items:
        return {"status": "failed", "items": []}

    total = sum(float(i.get("total_price") or 0) for i in all_items)
    return {"status": "ok", "items": all_items, "total": total}


def build_project_smeta_excel(items: list, total: float, output_path: str):
    """
    Строит настоящий Excel-файл сметы проекта из данных двухэтапного
    процесса (список материалов + реальные цены) — сам ИИ не может
    создавать бинарные файлы, файл целиком собирает код.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    wb = Workbook()
    ws = wb.active
    ws.title = "Смета по проекту"

    headers = ["Позиция", "Количество", "Ед. изм.", "Цена за ед. (BYN)", "Сумма (BYN)", "Уровень", "Источник"]
    for col, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(name="Arial", bold=True, color="FFFFFF")
        cell.fill = PatternFill(start_color="C98700", end_color="C98700", fill_type="solid")
        cell.alignment = Alignment(horizontal="center")

    row_idx = 2
    for item in items:
        ws.cell(row=row_idx, column=1, value=item.get("name", "")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=2, value=item.get("quantity")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=3, value=item.get("unit", "")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=4, value=item.get("price_per_unit")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=5, value=item.get("total_price")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=6, value=item.get("level", "")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=7, value=item.get("source", "")).font = Font(name="Arial")
        row_idx += 1

    total_row = row_idx
    ws.cell(row=total_row, column=1, value="ИТОГО").font = Font(name="Arial", bold=True)
    ws.cell(row=total_row, column=5, value=total).font = Font(name="Arial", bold=True)

    note_row = total_row + 2
    note_cell = ws.cell(row=note_row, column=1,
                         value="Цены — ориентир по данным на момент составления сметы и общим знаниям ИИ там, где реальный источник не найден. Перед закупкой уточняйте актуальность по ссылке.")
    note_cell.font = Font(name="Arial", italic=True, size=9, color="888888")

    for col, width in zip("ABCDEFG", [40, 12, 10, 16, 14, 14, 30]):
        ws.column_dimensions[col].width = width

    wb.save(output_path)


async def describe_project_document(file_bytes: bytes, filename: str, is_pdf: bool) -> str | None:
    """
    НОВОЕ: превращает PDF/фото в ПОДРОБНОЕ текстовое описание ОДИН РАЗ при
    загрузке — вместо того чтобы заново отправлять модели сам файл на
    КАЖДОЕ сообщение в разговоре (это было медленно, дорого, и на длинных
    диалогах упиралось в лимиты). Дальше весь разговор — обычный текстовый
    чат с живым поиском в интернете (тот же надёжный путь, что уже
    работает для Excel/Word) — свободный, без принудительных сценариев и
    JSON-схем, которые ломались. Модель сама решает, как отвечать на
    любой вопрос клиента, а не мы жёстко программируем её поведение.

    Возвращает подробный текст (комнаты, размеры, указанные материалы и
    их количество, спецификации, инженерные системы) — или None при сбое.
    """
    system_prompt = (
        "Тебе дан документ (чертёж/план/спецификация строительного проекта). "
        "Внимательно прочитай ВЕСЬ документ и подробно перескажи текстом всё "
        "существенное для составления сметы: помещения и их площади/размеры, "
        "указанные материалы отделки (с размерами, артикулами, производителями, "
        "если есть), инженерные системы (сантехника, электрика, отопление), "
        "конструктивные элементы (стены, кровля, перекрытия), количества, где "
        "они указаны или их можно посчитать по чертежу. Пиши подробно и "
        "структурированно (можно с подзаголовками по разделам/помещениям), "
        "обычным текстом — это не финальный ответ клиенту, а полное "
        "содержание документа для дальнейшей работы. Ничего не упускай, что "
        "может понадобиться для сметы."
    )
    if is_pdf:
        return await call_vision_model(system_prompt, "Опиши подробно содержание этого документа.", pdf_bytes_list=[file_bytes], pdf_filenames=[filename], max_tokens=4000, timeout_seconds=110)
    image_url = f"data:image/jpeg;base64,{_base64.b64encode(file_bytes).decode('utf-8')}"
    return await call_vision_model(system_prompt, "Опиши подробно содержание этого документа.", image_url=image_url, max_tokens=4000, timeout_seconds=110)


async def analyze_smeta_document(raw_text: str = None, file_bytes_list: list = None, mime_type: str = "image/jpeg", user_instruction: str = None, pdf_bytes_list: list = None, pdf_filenames: list = None) -> str | None:
    """
    ИЗМЕНЕНО: раньше принимала ровно ОДИН файл и всегда считала его уже
    готовой сметой на проверку. Теперь:
    1) принимает НЕСКОЛЬКО файлов/фото разом (до 10 — например, несколько
       страниц чертежа проекта, а не только одна смета) — все уходят
       модели ОДНИМ запросом, как уже делаем для фотоотчётов мастера;
    2) вместе с файлами можно передать текстовый запрос клиента (например,
       "составь мне смету на утепление" или "это не смета, а чертёж —
       построй смету с нуля") — модель учитывает и то, и другое разом;
    3) промпт теперь явно допускает ДВА разных сценария — проверка уже
       готовой сметы, ИЛИ построение сметы С НУЛЯ по проектной
       документации (чертежи, планы, спецификации без цен) — модель сама
       определяет, что перед ней, по содержимому файла и/или тексту
       клиента;
    4) если данных в документе объективно не хватает для точной сметы
       (не видно количества, не хватает деталей) — модель должна честно
       задать уточняющий наводящий вопрос, а не выдумывать цифры. Это
       естественно вписывается в уже работающий диалог с памятью — ответ
       ИИ просто становится вопросом, а не разбором, и клиент отвечает
       обычным следующим сообщением.
    5) НОВОЕ: PDF теперь отправляется МОДЕЛИ НАПРЯМУЮ (pdf_bytes_list), без
       нашего собственного разбора текста — Claude умеет читать PDF сам,
       включая чертежи/диаграммы внутри него. Раньше свой разбор PDF
       (file_parser.extract_text_pdf) зависал на сложных архитектурных
       документах (много графики, мало обычного текста) без вменяемой
       ошибки — теперь этого шага просто нет, меньше точек отказа.

    raw_text — для Excel/Word (там разбор простой и уже работает надёжно).
    file_bytes_list — список байтов ФОТО (не PDF), может быть несколько.
    pdf_bytes_list — список байтов PDF-ФАЙЛОВ — отправляются напрямую.
    user_instruction — необязательный текст клиента, отправленный ВМЕСТЕ
    с файлами (задание/уточнение).
    """
    supplier_context = await _get_supplier_context_text()
    system_prompt = _smeta_system_prompt(supplier_context, uses_web_search=bool(raw_text))

    if pdf_bytes_list:
        user_message = "Проанализируй эти документы по объекту."
        if user_instruction:
            user_message += f"\n\nЗапрос клиента: {user_instruction}"
        return await call_vision_model(system_prompt, user_message, max_tokens=6000, pdf_bytes_list=pdf_bytes_list, pdf_filenames=pdf_filenames, timeout_seconds=130)

    if file_bytes_list:
        image_urls = [
            f"data:{mime_type};base64,{_base64.b64encode(fb).decode('utf-8')}"
            for fb in file_bytes_list[:10]
        ]
        user_message = "Проанализируй эти документы по объекту."
        if user_instruction:
            user_message += f"\n\nЗапрос клиента: {user_instruction}"
        return await call_vision_model(system_prompt, user_message, image_urls, max_tokens=6000, timeout_seconds=100)

    text_message = f"Вот текст документа:\n\n{raw_text}"
    if user_instruction:
        text_message += f"\n\nЗапрос клиента: {user_instruction}"
    return await call_text_model_with_web_search(system_prompt, text_message, max_tokens=6000, timeout_seconds=110)


async def answer_smeta_followup_with_file(file_bytes: bytes, filename: str, is_pdf: bool, prior_analysis: str, question: str, chat_history: list) -> str | None:
    """
    ИЗМЕНЕНО: уточняющий вопрос по уже загруженному документу — раньше файл
    пересылался модели заново на каждый вопрос, но у такого способа ФИЗИЧЕСКИ
    нет доступа к живому поиску в интернете одновременно с чтением файла
    (ограничение самого API) — из-за этого клиент не получал точных ссылок
    на реальные магазины при уточнениях. Теперь уточнения идут текстом с
    доступом к живому поиску, используя первый разбор документа (уже
    подробный) как контекст — реальные ссылки важнее повторного чтения
    самого файла на каждом шаге, раз общее содержание уже известно из
    первого разбора.
    """
    supplier_context = await _get_supplier_context_text()
    system_prompt = _smeta_system_prompt(supplier_context, uses_web_search=True)
    system_prompt += (
        "\n\nЭТО ПРОДОЛЖЕНИЕ уже начатого разговора по документу — твой "
        "предыдущий подробный разбор ниже, как контекст. Отвечай на ТЕКУЩИЙ "
        "вопрос/просьбу клиента по существу, используя этот разбор и всё, что "
        "уже обсуждалось — не начинай заново с нуля, если клиент просит "
        "что-то конкретное (уточнение, пересчёт части сметы, поиск точных цен "
        "и ссылок и т.п.). Обязательно используй живой поиск для реальных цен "
        "и ссылок там, где это уместно.\n\n"
        f"Твой предыдущий разбор документа:\n{prior_analysis}"
    )

    return await call_text_model_with_web_search(system_prompt, question, max_tokens=6000, timeout_seconds=110, history=chat_history)


async def answer_smeta_followup_question(raw_text: str, prior_analysis: str, question: str) -> str | None:
    """
    Уточняющий вопрос по УЖЕ загруженной и проанализированной смете — не
    требует повторной загрузки файла. Модель получает исходный текст сметы
    и свой предыдущий разбор как контекст, отвечает на конкретный вопрос
    в тех же принципах (честная сверка с поставщиками, баланс цены и
    качества, не выдумывать точные цифры). Может при необходимости
    использовать живой веб-поиск — например, если спросят "где ещё
    дешевле" по конкретной позиции.
    """
    supplier_context = await _get_supplier_context_text()
    system_prompt = (
        "Ты уже общался с клиентом по этому документу (текст/содержание и твой "
        "прошлый ответ — ниже). Твой прошлый ответ мог быть ЛИБО полным разбором "
        "сметы, ЛИБО, если документ был проектной документацией без готовых цен "
        "и данных не хватало — уточняющим наводящим вопросом. Текущее сообщение "
        "клиента может быть ответом именно на такой твой вопрос — если это так, "
        "используй полученный ответ, чтобы продолжить составлять смету (и, если "
        "нужно, задай ещё один уточняющий вопрос, раз данных всё ещё не хватает, "
        "либо, если теперь достаточно данных — дай полный разбор/смету). Если это "
        "обычный уточняющий вопрос по уже готовому разбору — ответь на него по "
        "существу.\n\n"
        "У тебя есть доступ к живому поиску в интернете — используй его, если вопрос "
        "касается конкретной цены или где что-то купить (те же сайты, что и в первом "
        "разборе: oma.by, mile.by, postroyka.by, mamont.by, sdelaisam.by, "
        "fishkaremonta.by, ekt.by, baumarket.by, skladna.by, 7745.by). "
        "Соблюдай те же принципы: честно указывай, где это факт (наш поставщик или "
        "живой поиск), а где — твоя оценка по общим знаниям; не советуй экономить в "
        "ущерб качеству; если называешь ориентир цены по памяти без поиска — явно "
        "помечай как ориентир, не факт.\n\n"
        "Отвечай кратко и по существу вопроса (не пересказывай весь анализ заново, "
        "если не просили), без markdown-разметки (эмодзи вместо звёздочек) и БЕЗ markdown-таблиц (нечитаемы в чате — только списки и обычный текст), живым "
        "языком по-русски."
    )
    user_message = (
        f"Текст сметы:\n{raw_text}\n\n"
        f"Твой предыдущий анализ:\n{prior_analysis}\n\n"
        f"Цены наших поставщиков:\n{supplier_context}\n\n"
        f"Вопрос клиента: {question}"
    )
    return await call_text_model_with_web_search(system_prompt, user_message, max_tokens=6000, timeout_seconds=110)

# =========================================================================
# ---- ИИ ДЛЯ КЛИЕНТА: чат, жёстко ограниченный ОДНИМ его объектом ----
# Та же архитектура tool-calling, что и у менеджера — но инструменты здесь
# принимают project_id, который код подставляет из проверенной сессии
# клиента, а не от того, что "попросила" модель — поэтому получить чужой
# объект через этот чат невозможно даже теоретически.
# =========================================================================

def _build_client_tools(project_id: int):
    """project_id жёстко зашит в описания инструментов на уровне замыкания —
    модель не может передать другой project_id, потому что его нет в схеме
    параметров вообще."""

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_project_status",
                "description": "Возвращает текущий статус объекта клиента: готовность, этап, бюджет, задачи, активные проблемы.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_recent_tasks",
                "description": "Возвращает список последних задач по объекту клиента с их статусом.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_active_problems",
                "description": "Возвращает проблемы по объекту клиента — и активные, и уже решённые системные алерты, а также проблемы, которые мастера указывали в своих отчётах, с их решением.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_phases_summary",
                "description": "Возвращает список этапов объекта с их статусом и количеством выполненных/всех задач в каждом.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
    ]

    async def _tool_get_project_status(args: dict) -> dict:
        from core.models import Project, Task, Invoice, Alert, Phase, MaterialConsumption
        from django.db.models import Sum as _S
        project = await Project.objects.filter(id=project_id).afirst()
        if not project:
            return {"error": "Объект не найден"}
        total_phases = await Phase.objects.filter(project=project).acount()
        done_phases = await Phase.objects.filter(project=project, status="completed").acount()
        invoices_agg = await Invoice.objects.filter(
            project=project, status__in=["verified", "approved_for_payment", "paid"]
        ).aaggregate(_S("total_amount"))
        materials_agg = await MaterialConsumption.objects.filter(
            project=project, price__isnull=False
        ).aaggregate(_S("price"))
        spent = float(invoices_agg["total_amount__sum"] or 0) + float(materials_agg["price__sum"] or 0)
        active_phase = await Phase.objects.filter(project=project, status="in_progress").afirst()
        problems = await Alert.objects.filter(project=project, status="active").acount()
        return {
            "name": project.name,
            "readiness_pct": int(done_phases / total_phases * 100) if total_phases else 0,
            "current_stage": active_phase.name if active_phase else "не начат",
            "budget_total": float(project.budget_total or 0),
            "spent": spent,
            "active_problems": problems,
        }

    async def _tool_get_phases_summary(args: dict) -> dict:
        from core.models import Phase, Task
        phases = []
        async for p in Phase.objects.filter(project_id=project_id).order_by('sequence'):
            total = await Task.objects.filter(phase=p).acount()
            done = await Task.objects.filter(phase=p, status="done").acount()
            phases.append({"name": p.name, "status": p.get_status_display(), "tasks_done": done, "tasks_total": total})
        return {"phases": phases}

    async def _tool_get_recent_tasks(args: dict) -> dict:
        from core.models import Task
        tasks = []
        async for t in Task.objects.filter(project_id=project_id).order_by('-created_at')[:15]:
            tasks.append({"title": t.title, "status": t.get_status_display()})
        return {"tasks": tasks}

    async def _tool_get_active_problems(args: dict) -> dict:
        from core.models import Alert, WorkReport
        problems = []
        # Системные алерты — и активные, и недавно решённые (история важна
        # для честного "были ли проблемы", не только "есть ли сейчас").
        async for a in Alert.objects.filter(project_id=project_id).order_by('-created_at')[:15]:
            problems.append({
                "type": a.get_type_display(), "description": a.description,
                "level": a.level, "status": "активна" if a.status == "active" else "решена",
            })
        # Проблемы, которые мастера указывали прямо в отчётах — с решением.
        async for r in WorkReport.objects.filter(
            project_id=project_id, blocker_flag=True
        ).select_related('task').prefetch_related('foreman_notes').order_by('-submitted_at')[:15]:
            if r.blocker_resolved:
                resolution = f"мастер решил сам: {r.blocker_resolution_text}"
            else:
                note = None
                async for n in r.foreman_notes.all():
                    note = n.text
                resolution = f"решение бригадира: {note}" if note else "пока без решения"
            problems.append({
                "type": f"проблема мастера по задаче «{r.task.title}»",
                "description": r.blocker_text, "level": 1,
                "status": resolution,
            })
        return {"problems": problems}

    executors = {
        "get_project_status": _tool_get_project_status,
        "get_recent_tasks": _tool_get_recent_tasks,
        "get_active_problems": _tool_get_active_problems,
        "get_phases_summary": _tool_get_phases_summary,
    }
    # ИЗМЕНЕНО: убрал добавление openrouter:web_search сюда — это ЛОМАЛО
    # весь ИИ-чат клиента. call_text_model_with_tools вручную разбирает
    # вызовы инструментов, ожидая только наши собственные функции (со
    # стандартной структурой .function.name/.function.arguments). Когда
    # модель решала вызвать web_search, структура ответа была другой, наш
    # код падал с ошибкой — из-за этого ИИ вообще переставал отвечать
    # ("Объект", кнопка "Спросить"). Живой веб-поиск без ограничений темой
    # стройки здесь пока убираю — если понадобится вернуть, нужно отдельно
    # реализовать разбор ЭТОГО конкретного типа вызова, не мешая его с
    # обычными функциями в одном цикле.
    return tools, executors


async def answer_client_question(project_id: int, question: str, history: list = None, is_manager: bool = False) -> str | None:
    """
    Свободный вопрос клиента ИЛИ менеджера — строго по конкретному объекту
    (project_id из проверенной сессии, не из вопроса). Модель сама решает,
    что запросить.

    is_manager — включает более развёрнутый, аналитический стиль ответа
    вместо короткого клиентского (менеджеру нужна глубина и цифры для
    принятия решений, не быстрая справка).

    НОВОЕ: history — реальная память между сообщениями (см. подробный
    комментарий в call_text_model_with_tools). Раньше "память" была только
    визуальной иллюзией на экране — модель на самом деле не видела прошлых
    сообщений вообще.
    """
    tools, executors = _build_client_tools(project_id)
    role_word = "менеджера, который курирует этот объект" if is_manager else "клиента"
    system_prompt = (
        f"Ты — ИИ-помощник {role_word} строительной компании. У тебя есть инструменты "
        "для получения РЕАЛЬНЫХ данных по объекту (статус, этапы, задачи, "
        "проблемы — включая уже решённые) — используй их, чтобы ответить точно, "
        "никогда не выдумывай цифры от себя. Если спрашивают про проблемы — "
        "проверь именно инструментом get_active_problems и упомяни даже "
        "решённые, если они были; не отвечай просто \"проблем нет\", не "
        "проверив историю. Ты помнишь весь предыдущий разговор — используй "
        "этот контекст, не переспрашивай то, что уже обсуждали.\n\n"
        "СТРОГО ВАЖНО: ты помогаешь ТОЛЬКО по темам, связанным с этим строительным "
        "объектом — статус, бюджет, задачи, команда, документы, стройка в целом. "
        "Если вопрос совсем не по теме (погода, новости, общие знания, разговор "
        "не по делу и т.п.) — вежливо откажись одним-двумя предложениями и "
        "напомни, что можешь помочь только по вопросам объекта. Не отвечай на "
        "посторонние вопросы, даже если знаешь ответ.\n\n"
        "ВАЖНО: если в вопросе или в данных, которые ты получил через инструменты, "
        "уже достаточно контекста для содержательного ответа — отвечай СРАЗУ по "
        "существу. Никогда не отвечай в духе \"без контекста сложно сказать\" или "
        "\"мне нужно больше информации\" — вместо этого сам вызови нужный "
        "инструмент и дай реальный анализ на основе того, что он вернул. Если "
        "данных ОБЪЕКТИВНО не хватает даже после проверки через инструменты — "
        "честно скажи, каких именно данных не хватает, а не отделывайся общей фразой.\n\n"
        "ВАЖНО: у тебя НЕТ доступа к живому поиску в интернете в этом чате — "
        "если просят найти что-то в сети (например, магазин с лучшей ценой), "
        "честно скажи, что не можешь прямо сейчас поискать в интернете здесь, "
        "и предложи воспользоваться разделом «Поиск цен» в приложении или "
        "спросить в чате «Смета», где есть доступ к поиску. Не выдумывай ссылки "
        "или названия магазинов, которые не проверял.\n\n"
        "Вообще НИКОГДА не используй markdown-таблицы в ответах (| и --- в "
        "чате выглядят нечитаемо) — если нужно перечислить несколько позиций, "
        "используй обычный текст, маркер «•» и перенос строки для каждой.\n\n"
    )
    if is_manager:
        system_prompt += (
            "Отвечай по-русски, содержательно и по делу — раскрывай детали, которые "
            "реально помогают принять решение (менеджеру нужна глубина, не короткая "
            "справка), но держись в пределах примерно 8-10 предложений — это чат в "
            "узком окне, не отчёт на страницу. Если тема реально большая — дай "
            "самое важное и предложи уточнить конкретный аспект отдельным вопросом, "
            "не пытайся раскрыть всё сразу одним ответом. Можно использовать "
            "**жирный текст** для ключевых цифр и выводов — он будет красиво показан. "
            "Если вопрос касается юридических/налоговых тонкостей вне стройки — "
            "предложи обратиться к профильному специалисту напрямую."
        )
    else:
        system_prompt += (
            "Если клиент просит составить документ или таблицу с несколькими "
            "конкретными цифрами (например, \"скинь таблицу расходов по объекту\") "
            "— используй реальные данные через свои инструменты и дай КОРОТКУЮ "
            "суть (например, общую сумму и 2-3 главные позиции), а для полного "
            "списка направь клиента в подходящий раздел кабинета (например: "
            "\"полный список смотрите во вкладке «Бюджет»\" или «Задачи»). Узкий "
            "чат неудобен для длинных перечислений — не пытайся впихнуть туда "
            "весь список, даже если данных много.\n\n"
            "Отвечай по-русски, тепло, но по делу — СТРОГО не больше 60 слов "
            "(это примерно 2-4 коротких предложения), без канцелярита и без воды. "
            "Это узкий чат в мобильном приложении, не документ — если вопрос "
            "требует подробного разбора многих позиций, дай самую суть в этом "
            "лимите и направь в нужный раздел кабинета за деталями. Можно "
            "использовать **жирный текст** для ключевых цифр — он будет красиво "
            "показан. Не давай советов по вопросам вне стройки (юридические, "
            "налоговые тонкости и т.п.) — предложи обратиться к менеджеру или "
            "бригадиру напрямую через кнопку сообщения."
        )
    return await call_text_model_with_tools(system_prompt, question, tools, executors, history=history)


# =========================================================================
# ---- ПРАЙС-ЛИСТ ПОСТАВЩИКА (бухгалтер) ----
# Отдельная, более простая задача, чем анализ сметы клиента: тут не нужен
# развёрнутый разбор, только извлечь список "название — цена" и сохранить
# в справочник SupplierPriceEntry, который потом использует анализ сметы.
# =========================================================================

async def extract_supplier_items(raw_text: str = None, file_bytes: bytes = None, mime_type: str = "image/jpeg") -> dict:
    """
    Извлекает список позиций из прайс-листа поставщика (любой формат —
    текст из Excel/Word/PDF, либо фото/скан напрямую).

    Возвращает:
        {"status": "ok", "items": [{"name": "...", "price": число, "unit": "..." или null}]}
        {"status": "failed", "items": []}
    """
    system_prompt = (
        "Определи по документу список товаров/материалов с ценами поставщика. "
        "Ответь СТРОГО в формате валидного JSON-массива, без markdown и пояснений: "
        '[{"name": "...", "price": число, "unit": "..." или null}]. '
        "Если цена не указана для позиции — пропусти эту позицию совсем, не включай "
        "её в список. Не выдумывай цены."
    )

    if file_bytes:
        image_url = f"data:{mime_type};base64,{_base64.b64encode(file_bytes).decode('utf-8')}"
        raw = await call_vision_model(system_prompt, "Извлеки список товаров с ценами.", image_url, max_tokens=1500)
    else:
        raw = await call_text_model(system_prompt, f"Вот текст прайс-листа:\n\n{raw_text}", max_tokens=1500)

    if raw is None:
        return {"status": "failed", "items": []}

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
        items = _json.loads(cleaned)
        if not isinstance(items, list):
            return {"status": "failed", "items": []}
        return {"status": "ok", "items": items}
    except Exception as e:
        print(f"[AI] Не удалось разобрать JSON прайс-листа поставщика: {e}")
        return {"status": "failed", "items": []}


# =========================================================================
# ---- ПРОВЕРКА ФОТО ДОКУМЕНТА (верификация сотрудника) ----
# ВАЖНО: это НЕ проверка подлинности документа — ИИ не умеет и не должен
# пытаться определять подделку. Единственная задача — отсеять случайные
# фото (мемы, скриншоты, случайные картинки), которые точно не документ.
# Финальное решение в любом случае принимает менеджер, глядя на само фото.
# =========================================================================

async def check_document_photo(bot, photo_file_id: str, full_name: str = "") -> dict:
    """
    Возвращает:
        {"status": "ok", "looks_like_document": True/False, "correct_page": True/False/None,
         "name_matches": True/False/None, "note": "..."}
        {"status": "failed", ...все None...}  — ИИ недоступен

    ВАЖНО: сверка ФИО и проверка страницы — МЯГКИЕ, не блокирующие. Если
    имя не совпало или не удалось прочитать (плохое качество фото, паспорт
    на другом алфавите с транслитерацией и т.п.) — это просто пометка для
    менеджера при ручной проверке анкеты, а не автоматический отказ. Иначе
    рискуем отклонять настоящих людей из-за качества фото или транслитерации.
    """
    name_check_block = (
        f"\n\nЗаявленное в анкете ФИО: «{full_name}». Если на документе видно ФИО "
        f"(даже в другой транслитерации/раскладке, например на латинице) — сравни "
        f"по смыслу, похоже ли это на то же самое имя. Если фото нечёткое или имя "
        f"не видно — честно скажи, что сверить не удалось, не гадай."
        if full_name else ""
    )

    system_prompt = (
        "Тебе показывают фото, присланное как документ, удостоверяющий личность "
        "(паспорт, ID-карта, водительское удостоверение и т.п.).\n\n"
        "Проверь три вещи:\n"
        "1) Похоже ли это ВООБЩЕ на страницу такого документа (видны стандартные "
        "элементы: фото человека, ФИО, номер документа, печати или похожий "
        "официальный дизайн) — а не мем/скриншот/случайная картинка/посторонний предмет.\n"
        "2) Это именно та страница, где есть фото и ФИО (главный разворот) — "
        "а не, например, пустая страница, штамп о браке, страница с визами и т.п.\n"
        f"3){name_check_block}\n\n"
        "Ты НЕ проверяешь подлинность документа, не ищешь подделку — только эти "
        "три факта. Ответь СТРОГО в формате:\n"
        "ПОХОЖЕ: да / нет\n"
        "СТРАНИЦА: да / нет / не уверен\n"
        "ИМЯ: совпадает / не совпадает / не удалось сверить\n"
        "КОММЕНТАРИЙ: [одно короткое предложение с пояснением]"
    )

    try:
        image_url = await _telegram_file_url(bot, photo_file_id)
    except Exception as e:
        print(f"[AI] Не удалось получить ссылку на фото документа: {e}")
        return {"status": "failed", "looks_like_document": None, "correct_page": None, "name_matches": None, "note": ""}

    raw = await call_vision_model(system_prompt, "Проверь это фото.", image_url, max_tokens=200)
    if raw is None:
        return {"status": "failed", "looks_like_document": None, "correct_page": None, "name_matches": None, "note": ""}

    looks_like_document = None
    correct_page = None
    name_matches = None
    note = ""
    for line in raw.split("\n"):
        upper = line.strip().upper()
        if upper.startswith("ПОХОЖЕ:"):
            looks_like_document = "да" in line.lower()
        elif upper.startswith("СТРАНИЦА:"):
            val = line.lower()
            correct_page = True if "да" in val else (False if "нет" in val else None)
        elif upper.startswith("ИМЯ:"):
            val = line.lower()
            name_matches = True if "не совпадает" not in val and "совпадает" in val else (False if "не совпадает" in val else None)
        elif upper.startswith("КОММЕНТАРИЙ:"):
            note = line.split(":", 1)[1].strip()

    return {
        "status": "ok",
        "looks_like_document": looks_like_document,
        "correct_page": correct_page,
        "name_matches": name_matches,
        "note": note,
    }


# =========================================================================
# ---- ИИ-СТРАХОВОЧНАЯ СЕТКА ДЛЯ СВОБОДНЫХ СООБЩЕНИЙ (по ролям) ----
# ЖЁСТКОЕ ПРАВИЛО БЕЗОПАСНОСТИ: у каждой роли — свой ОТДЕЛЬНЫЙ, изолированный
# набор инструментов, ограниченный на уровне кода (не на уровне "доверия" к
# модели). Мастер не может получить через это данные о финансах объекта,
# бухгалтер — данные другого объекта, и так далее. Это не один общий
# помощник "с доступом ко всему", а пять разных, каждый в своих рамках.
#
# Каждый ассистент также обязан вежливо отказывать в провокационных,
# оскорбительных или не относящихся к работе запросах — это прямо в
# системном промпте каждой роли ниже, не полагается на "здравый смысл"
# модели без явной инструкции.
# =========================================================================

def _build_worker_tools(user_id: int, project_id: int):
    """Мастер — доступ только к СВОИМ ЗАДАЧАМ на текущем объекте. Ничего
    про финансы, других сотрудников, другие объекты."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_my_tasks",
                "description": "Возвращает список ЕГО СОБСТВЕННЫХ задач на текущем объекте со статусом и прогрессом.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
    ]

    async def _tool_get_my_tasks(args: dict) -> dict:
        from core.models import Task
        tasks = []
        async for t in Task.objects.filter(assignees__id=user_id, project_id=project_id).exclude(status="done"):
            tasks.append({"title": t.title, "status": t.get_status_display(), "progress_pct": t.progress_pct, "due_at": t.due_at.strftime("%d.%m %H:%M") if t.due_at else None})
        return {"tasks": tasks}

    return tools, {"get_my_tasks": _tool_get_my_tasks}


async def answer_worker_question(user_id: int, project_id: int, question: str) -> str | None:
    tools, executors = _build_worker_tools(user_id, project_id)
    system_prompt = (
        "Ты — ИИ-помощник мастера на стройке. У тебя есть доступ ТОЛЬКО к его "
        "собственным задачам на текущем объекте через инструменты — используй "
        "их, не выдумывай. НЕ обсуждай зарплаты, финансы объекта, личные данные "
        "других сотрудников, оценки других людей — этого просто нет в твоих "
        "данных, и обсуждать не нужно. Если вопрос не по работе, провокационный, "
        "оскорбительный, или просит обойти правила системы — вежливо откажись "
        "одним предложением и предложи обратиться к бригадиру напрямую. "
        "Если видно, что человек на самом деле хочет выполнить конкретное "
        "действие (сдать отчёт, начать задачу) — подскажи нужную кнопку меню, "
        "не пытайся сделать это вместо него. Отвечай кратко, по-русски, тепло."
    )
    return await call_text_model_with_tools(system_prompt, question, tools, executors)


def _build_foreman_tools(project_id: int):
    """Бригадир — доступ к статусу СВОЕГО текущего объекта: прогресс, кто
    ещё не отчитался, активные проблемы. Не финансы (это бухгалтер/менеджер)."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_project_status",
                "description": "Возвращает готовность объекта, количество задач, непросмотренных отчётов.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_active_alerts",
                "description": "Возвращает активные проблемы/алерты по этому объекту.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
    ]

    async def _tool_get_project_status(args: dict) -> dict:
        from core.models import Task, WorkReport
        total = await Task.objects.filter(project_id=project_id).acount()
        done = await Task.objects.filter(project_id=project_id, status="done").acount()
        unreviewed = await WorkReport.objects.filter(task__project_id=project_id, acknowledged=False).acount()
        return {"tasks_total": total, "tasks_done": done, "unreviewed_reports": unreviewed}

    async def _tool_get_active_alerts(args: dict) -> dict:
        from core.models import Alert
        alerts = []
        async for a in Alert.objects.filter(project_id=project_id, status="active"):
            alerts.append({"type": a.get_type_display(), "description": a.description})
        return {"alerts": alerts}

    return tools, {"get_project_status": _tool_get_project_status, "get_active_alerts": _tool_get_active_alerts}


async def answer_foreman_question(project_id: int, question: str) -> str | None:
    tools, executors = _build_foreman_tools(project_id)
    system_prompt = (
        "Ты — ИИ-помощник бригадира на стройке. У тебя есть доступ ТОЛЬКО к "
        "статусу его текущего объекта (задачи, отчёты, проблемы) через "
        "инструменты — используй их, не выдумывай. НЕ обсуждай финансы объекта "
        "(это не твои данные), личные данные сотрудников вне рабочего контекста, "
        "данные других объектов. Если вопрос провокационный, оскорбительный, "
        "или просит обойти правила — вежливо откажись одним предложением. "
        "Если человек хочет выполнить конкретное действие — подскажи нужную "
        "кнопку меню. Отвечай кратко, по-русски, по делу."
    )
    return await call_text_model_with_tools(system_prompt, question, tools, executors)


def _build_qa_tools(project_id: int):
    """Технадзор — доступ к этапам, ожидающим приёмки, на своём объекте."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_phases_pending_review",
                "description": "Возвращает список этапов, ожидающих приёмки, на этом объекте.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
    ]

    async def _tool_get_phases_pending(args: dict) -> dict:
        from core.models import Phase
        phases = []
        async for p in Phase.objects.filter(project_id=project_id, status="ready_for_review"):
            phases.append({"name": p.name})
        return {"phases": phases}

    return tools, {"get_phases_pending_review": _tool_get_phases_pending}


async def answer_qa_question(project_id: int, question: str) -> str | None:
    tools, executors = _build_qa_tools(project_id)
    system_prompt = (
        "Ты — ИИ-помощник технадзора на стройке. У тебя есть доступ ТОЛЬКО к "
        "этапам, ожидающим приёмки, на его текущем объекте — используй "
        "инструменты, не выдумывай. НЕ обсуждай финансы, зарплаты, личные "
        "данные сотрудников, данные других объектов. Вопросы по нормативам "
        "лучше направь в раздел «Вопрос по нормативам» — там отдельный, более "
        "подходящий инструмент с реальным поиском. Если вопрос провокационный, "
        "оскорбительный или просит обойти правила — вежливо откажись.\n\n"
        "Если видно, что человек хочет выполнить конкретное действие в системе "
        "— не отказывай, подскажи точное название нужной кнопки меню бота. "
        "Отвечай кратко, по-русски."
    )
    return await call_text_model_with_tools(system_prompt, question, tools, executors)


def _build_accountant_tools(project_id: int):
    """Бухгалтер — доступ только к счетам своего текущего объекта."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_invoices_summary",
                "description": "Возвращает сводку по счетам этого объекта: сколько к оплате, сколько оплачено, спорные.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
    ]

    async def _tool_get_invoices_summary(args: dict) -> dict:
        from core.models import Invoice
        from django.db.models import Sum as _S
        pending = await Invoice.objects.filter(project_id=project_id, status__in=["verified", "pending_owner", "approved_for_payment"]).acount()
        paid_sum = await Invoice.objects.filter(project_id=project_id, status="paid").aaggregate(s=_S("total_amount"))
        disputed = await Invoice.objects.filter(project_id=project_id, status="disputed").acount()
        return {"pending_count": pending, "paid_total": float(paid_sum["s"] or 0), "disputed_count": disputed}

    return tools, {"get_invoices_summary": _tool_get_invoices_summary}


async def answer_accountant_question(project_id: int, question: str) -> str | None:
    tools, executors = _build_accountant_tools(project_id)
    system_prompt = (
        "Ты — ИИ-помощник бухгалтера строительной компании. У тебя есть доступ "
        "ТОЛЬКО к счетам его текущего объекта через инструменты — используй их, "
        "не выдумывай суммы. НЕ обсуждай данные других объектов, личные данные "
        "сотрудников вне финансового контекста. Если вопрос провокационный, "
        "оскорбительный, или просит обойти правила (например, провести счёт в "
        "обход согласования) — вежливо откажись и объясни, что решение "
        "принимает человек, не ИИ.\n\n"
        "Если видно, что человек хочет выполнить конкретное действие в системе "
        "(загрузить счёт, внести расход, посмотреть счета к оплате) — не отказывай "
        "и не говори, что не можешь помочь. Подскажи точное название нужной кнопки "
        "меню бота, например: «Загрузить счет», «Внесение расходов», «Счета к "
        "оплате» — ты не выполняешь действие сам, но обязан подсказать, куда "
        "нажать. Отвечай кратко, по-русски, по делу."
    )
    return await call_text_model_with_tools(system_prompt, question, tools, executors)


# =========================================================================
# ---- ЗАГРУЗКА ПРОЕКТА — ИИ ПРЕДЛАГАЕТ СТРУКТУРУ (менеджер/владелец) ----
# ИИ строит ЧЕРНОВИК: этапы, задачи внутри них, и (только если есть
# однозначное совпадение) имя подходящего верифицированного мастера.
#
# ВАЖНО ПРО БЕЗОПАСНОСТЬ: имя мастера, которое предлагает ИИ — это ТОЛЬКО
# предложение текстом. Финальное сопоставление с реальной записью в базе
# делает КОД (см. manager.py) — только при однозначном совпадении. Если
# совпадений несколько или нет вовсе, задача остаётся без исполнителя, а
# не "додумывается" наугад.
# =========================================================================

async def _get_verified_staff_context() -> str:
    """Реальный список верифицированных мастеров/бригадиров — передаётся
    ИИ как контекст, чтобы предлагать существующих людей, а не выдуманных."""
    from core.models import User
    lines = []
    async for u in User.objects.filter(role__in=["worker", "foreman"]).select_related('verification'):
        verif = getattr(u, 'verification', None)
        if verif and verif.status == "approved":
            skill = f", класс {verif.get_skill_class_display()}" if verif.skill_class else ""
            lines.append(f"- {verif.full_name} ({u.get_role_display()}{skill})")
    if not lines:
        return "Верифицированных мастеров/бригадиров пока нет в системе."
    return "\n".join(lines)


def _project_draft_json_instructions() -> str:
    return (
        "Ответь СТРОГО в формате валидного JSON, без markdown и пояснений, "
        "строго такой структуры:\n"
        '{"project_name": "..." или null, "note": "..." или null, '
        '"phases": [{"name": "...", "tasks": [{"title": "...", '
        '"description": "...", "suggested_assignee": "..." или null}]}]}\n\n'
        "project_name — только если это НОВЫЙ объект и в документе есть "
        "разумное название/адрес; иначе null.\n"
        "note — если входные данные скудные (мало деталей, пришлось много "
        "додумывать по общей практике) — короткое честное предупреждение об "
        "этом клиенту; если данных достаточно — null.\n"
        "suggested_assignee — ТОЛЬКО имя из списка реальных верифицированных "
        "мастеров ниже, если по смыслу подходит; если не уверен или в "
        "списке никого подходящего — null. НЕ выдумывай имена, которых нет "
        "в списке."
    )


async def analyze_project_upload(raw_text: str = None, file_bytes: bytes = None, mime_type: str = "image/jpeg", pdf_bytes: bytes = None, pdf_filename: str = None) -> dict:
    """
    Строит черновик структуры объекта (этапы + задачи + предложенные
    исполнители) по документу/тексту от менеджера или владельца.

    НОВОЕ: pdf_bytes — сканы/чертежи в PDF идут модели напрямую (тот же
    надёжный способ, что уже проверен на смете и счетах) — раньше PDF без
    текстового слоя ошибочно отправлялся как будто это JPEG-фото, что не
    работало корректно.

    Возвращает:
        {"status": "ok", "draft": {...}}
        {"status": "failed", "draft": None}
    """
    staff_context = await _get_verified_staff_context()
    system_prompt = (
        "Ты помогаешь спланировать строительный объект — по описанию, документу "
        "или просто тексту менеджера/владельца строительной компании. "
        "Если документ — это чертежи или план проекта, там обычно МАЛО обычного "
        "текста, а вся суть в самих чертежах, планах помещений, разрезах, "
        "спецификациях материалов — внимательно рассмотри визуально КАЖДУЮ "
        "страницу/лист, а не только то, что написано текстом. Помещения, "
        "размеры, конструктивные элементы, инженерные системы — используй всё "
        "это, чтобы предложить реалистичную и полную разбивку на этапы работ.\n\n"
        "Предложи разбивку на этапы работ и задачи внутри каждого этапа — "
        "по общей практике строительства, здраво и реалистично.\n\n"
        f"Вот реальные верифицированные мастера/бригадиры в компании — можешь "
        f"предложить кого-то из них на подходящую задачу, если видно "
        f"соответствие (специализация, класс мастерства):\n{staff_context}\n\n"
        f"{_project_draft_json_instructions()}"
    )

    if pdf_bytes:
        raw = await call_vision_model(
            system_prompt, "Внимательно рассмотри все чертежи и планы в этом документе — комнаты, размеры, "
            "указанные материалы и инженерные системы. Проанализируй объект по этому документу.",
            pdf_bytes_list=[pdf_bytes], pdf_filenames=[pdf_filename or "project.pdf"],
            max_tokens=7000, timeout_seconds=130,
        )
    elif file_bytes:
        image_url = f"data:{mime_type};base64,{_base64.b64encode(file_bytes).decode('utf-8')}"
        raw = await call_vision_model(system_prompt, "Проанализируй этот документ по объекту.", image_url, max_tokens=7000, timeout_seconds=90)
    else:
        raw = await call_text_model(system_prompt, f"Вот описание объекта:\n\n{raw_text}", max_tokens=7000, timeout_seconds=90)

    return _parse_project_draft_json(raw)


async def revise_project_draft(current_draft: dict, instruction: str) -> dict:
    """
    Правка уже предложенного черновика по свободной инструкции менеджера
    ("сделай второй этап короче", "добавь этап фасада", "назначь Иванова
    на кровлю") — та же безопасность: имена мастеров сверяются кодом
    отдельно, ИИ здесь только предлагает.
    """
    staff_context = await _get_verified_staff_context()
    system_prompt = (
        "Тебе дан черновик структуры строительного объекта (JSON ниже) и "
        "инструкция, что в нём поправить. Внеси ТОЛЬКО те изменения, о "
        "которых просят — остальное оставь как было. Не переписывай всё "
        "заново без необходимости.\n\n"
        f"Реальные верифицированные мастера/бригадиры (для suggested_assignee):\n{staff_context}\n\n"
        f"{_project_draft_json_instructions()}"
    )
    user_message = f"Текущий черновик:\n{_json.dumps(current_draft, ensure_ascii=False)}\n\nИнструкция: {instruction}"
    raw = await call_text_model(system_prompt, user_message, max_tokens=2000)
    return _parse_project_draft_json(raw)


def _parse_project_draft_json(raw: str | None) -> dict:
    if raw is None:
        return {"status": "failed", "draft": None}
    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
        try:
            draft = _json.loads(cleaned)
        except _json.JSONDecodeError:
            phases_start = cleaned.find('"phases"')
            if phases_start == -1:
                raise
            array_start = cleaned.find('[', phases_start)
            if array_start == -1:
                raise
            last_complete = cleaned.rfind('},', 0, len(cleaned))
            if last_complete == -1 or last_complete < array_start:
                raise
            salvaged_phases = cleaned[array_start:last_complete + 1].rstrip(',') + ']'
            draft = {"phases": _json.loads(salvaged_phases)}
            project_name_match = cleaned.find('"project_name"')
            if project_name_match != -1 and project_name_match < phases_start:
                try:
                    name_part = cleaned[project_name_match:phases_start]
                    draft["project_name"] = name_part.split(':', 1)[1].strip().strip(',').strip('"')
                except Exception:
                    pass
            print(f"[AI] Черновик проекта обрезался — спасено {len(draft['phases'])} этапов")
        if not isinstance(draft, dict) or "phases" not in draft or not draft["phases"]:
            return {"status": "failed", "draft": None}
        return {"status": "ok", "draft": draft}
    except Exception as e:
        print(f"[AI] Не удалось разобрать JSON черновика проекта: {e}. Сырой ответ: {raw[:300]!r}")
        return {"status": "failed", "draft": None}


def render_project_draft_text(draft: dict) -> str:
    """Человекочитаемый текст черновика для показа в чате."""
    lines = []
    if draft.get("project_name"):
        lines.append(f"🏗️ Объект: {draft['project_name']}")
        lines.append("")

    for phase in draft.get("phases", []):
        lines.append(f"📦 Этап: {phase.get('name', 'Без названия')}")
        for task in phase.get("tasks", []):
            assignee = task.get("suggested_assignee")
            assignee_line = f" — исполнитель: {assignee}" if assignee else " — исполнитель не предложен"
            lines.append(f"  • {task.get('title', 'Без названия')}{assignee_line}")
            if task.get("description"):
                lines.append(f"    {task['description']}")
        lines.append("")

    if draft.get("note"):
        lines.append(f"⚠️ {draft['note']}")

    return "\n".join(lines)


# =========================================================================
# ---- РАСХОД, ВНОСИМЫЙ БУХГАЛТЕРОМ (чек/фото/текст) ----
# Объект/этап/задача уже выбраны кнопками ДО этого шага (безопасно, не
# гадание ИИ) — здесь ИИ только достаёт название материала и сумму из
# того, что реально прислал бухгалтер, в любом формате.
# =========================================================================

async def extract_expense_from_input(bot=None, photo_file_id: str = None, raw_text: str = None, pdf_bytes: bytes = None, pdf_filename: str = None) -> dict:
    """
    ИЗМЕНЕНО: раньше возвращала ровно ОДНУ сумму — если бухгалтер присылал
    несколько отдельных расходов одним сообщением (например, два разных
    итога подряд), вторая и последующие суммы молча терялись. Теперь
    всегда возвращает СПИСОК записей — одну или несколько, ни одна сумма
    не должна пропасть.

    НОВОЕ: pdf_bytes — сканы чеков в PDF без текстового слоя идут модели
    напрямую (тот же надёжный способ, что уже проверен на смете) — без
    нашего собственного разбора PDF, который на сложных документах может
    зависать.

    Возвращает:
        {"status": "ok", "items": [{"material_name": "...", "amount": число}, ...]}
        {"status": "failed", "items": []}
    """
    system_prompt = (
        "Тебе показывают чек, фото товара с ценником, или текст от бухгалтера "
        "о расходах на стройматериалы. В ОДНОМ сообщении может быть НЕСКОЛЬКО "
        "отдельных расходов с разными итоговыми суммами — например, если "
        "бухгалтер перечисляет расходы за разные периоды или по разным "
        "накладным одно за другим. НЕ ПРОПУСКАЙ ни одну сумму, даже если их "
        "несколько. Для КАЖДОЙ отдельной итоговой суммы определи: что куплено "
        "(краткое описание) и саму сумму в BYN.\n\n"
        "Ответь СТРОГО в формате JSON-массива, без markdown и пояснений:\n"
        '[{"material_name": "...", "amount": число}]\n\n'
        "Если сумму для конкретной записи определить не удалось — не включай её в массив."
    )

    if pdf_bytes:
        raw = await call_vision_model(
            system_prompt, "Определи расход(ы) по этому документу.",
            pdf_bytes_list=[pdf_bytes], pdf_filenames=[pdf_filename or "receipt.pdf"],
            max_tokens=500, timeout_seconds=60,
        )
    elif photo_file_id and bot:
        try:
            image_url = await _telegram_file_url(bot, photo_file_id)
        except Exception as e:
            print(f"[AI] Не удалось получить ссылку на фото расхода: {e}")
            return {"status": "failed", "items": []}
        raw = await call_vision_model(system_prompt, "Определи расход(ы) по этому фото.", image_url, max_tokens=500)
    else:
        raw = await call_text_model(system_prompt, f"Вот текст о расходе:\n\n{raw_text}", max_tokens=500)

    if raw is None:
        return {"status": "failed", "items": []}

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
        parsed = json.loads(cleaned)
        if not isinstance(parsed, list):
            return {"status": "failed", "items": []}
        valid_items = []
        for item in parsed:
            name = item.get("material_name")
            amount = item.get("amount")
            if name and amount is not None:
                try:
                    valid_items.append({"material_name": name, "amount": float(amount)})
                except (TypeError, ValueError):
                    continue
        if not valid_items:
            return {"status": "failed", "items": []}
        return {"status": "ok", "items": valid_items}
    except Exception as e:
        print(f"[AI] Не удалось разобрать JSON расхода(ов): {e}")
        return {"status": "failed", "items": []}


async def extract_multi_task_expenses(task_names: list, raw_text: str) -> dict:
    """
    Более сообразительный ввод расхода — бухгалтер описывает СВОБОДНЫМ
    текстом расходы сразу по нескольким задачам одного этапа, не выбирая
    каждую кнопкой отдельно (например: "на задаче Кладка стен потратили
    200, на задаче Кровля — 350"). ИИ разбирает текст на отдельные записи.

    task_names — РЕАЛЬНЫЙ список названий задач этого этапа (передаётся
    как контекст, чтобы ИИ сопоставлял с настоящими названиями, а не
    выдумывал свои). Финальную проверку "это точно та же задача" всё
    равно делает код (см. accountant.py) — точное совпадение имени,
    без гадания при неоднозначности.

    Возвращает:
        {"status": "ok", "items": [{"task_name": "...", "material_name": "...", "amount": число}]}
        {"status": "failed", "items": []}
    """
    system_prompt = (
        "Бухгалтер описывает расходы по нескольким задачам одного этапа стройки "
        "свободным текстом. Вот реальный список задач этого этапа:\n"
        f"{chr(10).join(task_names)}\n\n"
        "Разбери текст на отдельные записи — для каждой упомянутой задачи (или "
        "траты, которая явно относится к одной из них по смыслу) укажи точное "
        "название задачи ИЗ СПИСКА ВЫШЕ (не выдумывай своё, если не уверен, к "
        "какой задаче это относится — оставь task_name пустым), краткое "
        "название материала/расхода, и сумму.\n\n"
        "Ответь СТРОГО в формате JSON-массива, без markdown и пояснений:\n"
        '[{"task_name": "точное название из списка или пусто", "material_name": "...", "amount": число}]'
    )
    raw = await call_text_model(system_prompt, raw_text, max_tokens=800)
    if raw is None:
        return {"status": "failed", "items": []}

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
        items = _json.loads(cleaned)
        if not isinstance(items, list):
            return {"status": "failed", "items": []}
        return {"status": "ok", "items": items}
    except Exception as e:
        print(f"[AI] Не удалось разобрать JSON расходов по нескольким задачам: {e}")
        return {"status": "failed", "items": []}


# =========================================================================
# ---- "ИДЕАЛЬНАЯ СМЕТА" — файл после анализа сметы ----
# После разбора сметы клиенту/менеджеру предлагается: "составить идеальную
# смету без переплат?" Если да — ИИ пересобирает позиции на основе того
# же реального поиска, что уже использовался в разборе, код строит
# настоящий Excel-файл (ИИ не может генерировать бинарные файлы — только
# структурированные данные, файл собирает код).
# =========================================================================

async def classify_smeta_intent(message_text: str) -> str:
    """
    Определяет намерение свободного сообщения в чате по смете, когда
    человеку РАНЕЕ уже предлагали составить скорректированную смету (даже
    если предложение было сделано давно, в другом сообщении). Нужно,
    чтобы согласие можно было выразить свободным текстом ("да", "давай",
    "составь мне смету") в любой момент, а не только сразу после вопроса.

    Возвращает: 'accept' | 'decline' | 'other'
    """
    system_prompt = (
        "Пользователю ранее предлагали составить скорректированную ('идеальную') "
        "версию его сметы. Определи его текущее сообщение: это согласие на "
        "составление сметы (даже неформальное — 'да', 'давай', 'было бы неплохо', "
        "'составь мне смету', 'ага', 'ок' и т.п.), явный отказ ('нет', 'не надо', "
        "'пока не нужно'), или это обычный вопрос/что-то другое, не связанное "
        "напрямую с согласием на составление сметы? Ответь ТОЛЬКО одним словом: "
        "accept, decline, или other."
    )
    raw = await call_text_model(system_prompt, message_text, max_tokens=10)
    if raw is None:
        return "other"
    raw = raw.strip().lower()
    if "accept" in raw:
        return "accept"
    if "decline" in raw:
        return "decline"
    return "other"


async def generate_ideal_smeta(raw_text: str, prior_analysis: str) -> dict:
    """
    ИЗМЕНЕНО: раньше принимала уже готовый результат нашего собственного
    поиска по 10 сайтам (тяжёлый, нагружал сервер). Теперь использует
    ВСТРОЕННЫЙ веб-поиск модели напрямую — она сама ищет более дешёвые
    реальные альтернативы по ходу составления идеальной сметы.

    Возвращает:
        {"status": "ok", "items": [{"name","original_price","suggested_price","source","note","level"}],
         "total_original": число, "total_suggested": число}
        {"status": "failed", "items": []}
    """
    system_prompt = (
        "На основе сметы клиента и твоего предыдущего разбора — составь 'идеальную' "
        "версию сметы. У тебя есть доступ к живому поиску в интернете — используй "
        "его для КАЖДОЙ позиции, проверяя реальные цены на белорусских сайтах: "
        "oma.by, mile.by, postroyka.by, mamont.by, sdelaisam.by, fishkaremonta.by, "
        "ekt.by, baumarket.by, skladna.by, 7745.by. Для КАЖДОЙ позиции укажи "
        "исходную цену клиента и предлагаемую цену: если через поиск нашлась "
        "реальная более дешёвая альтернатива БЕЗ потери в качестве — предложи её; "
        "если нет разумной экономии — оставь исходную цену без изменений (не "
        "выдумывай экономию там, где её реально нет).\n\n"
        "Также укажи для каждой позиции ориентировочный уровень товара — "
        "'премиум', 'средний' или 'бюджетный' — по своей общей оценке бренда/"
        "качества (это твоё мнение по общим знаниям о рынке, не строгий факт).\n\n"
        "Ответь СТРОГО JSON-объектом, без markdown и пояснений (даже если "
        "использовал поиск — в ответе только JSON, без комментариев к процессу):\n"
        '{"items": [{"name": "...", "original_price": число, "suggested_price": число, '
        '"source": "конкретный сайт (если нашёл через поиск), или \'наш поставщик\', или \'без изменений\'", '
        '"level": "премиум/средний/бюджетный", '
        '"note": "краткое пояснение, если цена изменилась, иначе пусто"}]}'
    )
    user_message = (
        f"Текст сметы:\n{raw_text}\n\n"
        f"Предыдущий разбор:\n{prior_analysis}"
    )
    raw = await call_text_model_with_web_search(system_prompt, user_message, max_tokens=3500)
    if raw is None:
        return {"status": "failed", "items": []}

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()

        # НОВОЕ: модель иногда всё равно оборачивает JSON в разговорный
        # текст ("Хорошо, я поискал цены. Вот результат: {...}") несмотря
        # на просьбу отвечать только JSON — особенно часто при включённом
        # веб-поиске. Вместо жёсткого требования "весь ответ = чистый JSON"
        # ищем сам JSON-объект внутри текста по первой и последней фигурной
        # скобке — надёжнее, чем полагаться на идеальное соблюдение формата.
        if not cleaned.startswith("{"):
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end != -1 and end > start:
                cleaned = cleaned[start:end + 1]

        parsed = json.loads(cleaned)
        items = parsed.get("items", [])
        if not items:
            return {"status": "failed", "items": []}
        total_original = sum(float(i.get("original_price") or 0) for i in items)
        total_suggested = sum(float(i.get("suggested_price") or 0) for i in items)
        return {"status": "ok", "items": items, "total_original": total_original, "total_suggested": total_suggested}
    except Exception as e:
        print(f"[Smeta] Не удалось составить идеальную смету: {e}. Сырой ответ: {raw[:300]!r}")
        return {"status": "failed", "items": []}


def build_ideal_smeta_excel(result: dict, output_path: str):
    """
    Строит настоящий Excel-файл из данных, которые вернул ИИ — сам ИИ не
    может создавать бинарные файлы, только структурированные данные;
    файл целиком собирает код.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    wb = Workbook()
    ws = wb.active
    ws.title = "Идеальная смета"

    headers = ["Позиция", "Цена клиента (BYN)", "Предлагаемая цена (BYN)", "Уровень товара", "Источник", "Комментарий"]
    for col, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(name="Arial", bold=True, color="FFFFFF")
        cell.fill = PatternFill(start_color="C98700", end_color="C98700", fill_type="solid")
        cell.alignment = Alignment(horizontal="center")

    row_idx = 2
    for item in result["items"]:
        ws.cell(row=row_idx, column=1, value=item.get("name", "")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=2, value=item.get("original_price")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=3, value=item.get("suggested_price")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=4, value=item.get("level", "")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=5, value=item.get("source", "")).font = Font(name="Arial")
        ws.cell(row=row_idx, column=6, value=item.get("note", "")).font = Font(name="Arial")
        row_idx += 1

    # ИЗМЕНЕНО: раньше здесь стояла формула Excel =SUM(...) — она требует,
    # чтобы файл открыли именно в приложении Excel и оно пересчитало
    # формулы. Быстрый просмотр файла (в браузере, в Telegram) часто
    # формулы НЕ вычисляет и показывает просто 0. Теперь считаем сумму
    # заранее в Python и записываем готовое число — работает везде,
    # независимо от того, чем открыли файл.
    total_original = sum(float(item.get("original_price") or 0) for item in result["items"])
    total_suggested = sum(float(item.get("suggested_price") or 0) for item in result["items"])

    total_row = row_idx
    ws.cell(row=total_row, column=1, value="ИТОГО").font = Font(name="Arial", bold=True)
    ws.cell(row=total_row, column=2, value=total_original).font = Font(name="Arial", bold=True)
    ws.cell(row=total_row, column=3, value=total_suggested).font = Font(name="Arial", bold=True)

    # НОВОЕ: честная сноска — "уровень товара" это оценка ИИ по общим
    # знаниям о бренде, не строгая проверенная классификация.
    note_row = total_row + 2
    note_cell = ws.cell(row=note_row, column=1,
                         value="Уровень товара — ориентировочная оценка ИИ по общим знаниям о бренде, не строгая проверенная классификация.")
    note_cell.font = Font(name="Arial", italic=True, size=9, color="888888")

    for col, width in zip("ABCDEF", [35, 20, 22, 16, 25, 35]):
        ws.column_dimensions[col].width = width

    wb.save(output_path)


# =========================================================================
# ---- ПРОВЕРКА ДОГОВОРА СОТРУДНИКА ЧЕРЕЗ ИИ (вкладка "Команда") ----
# ЧЕСТНО: это НЕ проверка юридической подлинности документа — ИИ не может
# определить, настоящая ли подпись или не подделана ли печать. Это только
# базовая, разумная проверка "похоже ли это вообще на настоящий трудовой
# договор" (стандартный формат, есть даты/стороны/подписи, не случайная
# картинка) — как мы уже делаем для документов при верификации сотрудника.
# =========================================================================

async def check_employee_contract(bot, file_id: str) -> dict:
    """
    Возвращает:
        {"status": "ok", "looks_legitimate": True/False, "note": "..."}
        {"status": "failed", "looks_legitimate": None, "note": ""}
    """
    system_prompt = (
        "Тебе показывают документ, присланный как трудовой договор с сотрудником "
        "строительной компании. ВАЖНО: ты НЕ можешь и не должен определять "
        "юридическую подлинность (настоящая ли подпись, не подделан ли документ) — "
        "это не в твоих силах. Твоя ЕДИНСТВЕННАЯ задача — базовая, разумная "
        "проверка: похоже ли это ВООБЩЕ на настоящий трудовой договор (стандартный "
        "формат договора, есть стороны, даты, подписи/печати) — а не на "
        "случайную картинку, скриншот переписки или совершенно другой документ. "
        "Ответь СТРОГО в формате:\n"
        "ПОХОЖЕ: да / нет\n"
        "КОММЕНТАРИЙ: [одно короткое предложение — если что-то смущает "
        "(нет подписи, нет дат, обрезан текст) — укажи, что именно; если "
        "выглядит нормально — тоже скажи об этом]"
    )
    try:
        image_url = await _telegram_file_url(bot, file_id)
    except Exception as e:
        print(f"[AI] Не удалось получить ссылку на файл договора: {e}")
        return {"status": "failed", "looks_legitimate": None, "note": ""}

    raw = await call_vision_model(system_prompt, "Проверь этот документ.", image_url, max_tokens=200)
    if raw is None:
        return {"status": "failed", "looks_legitimate": None, "note": ""}

    looks_legitimate = None
    note = ""
    for line in raw.split("\n"):
        upper = line.strip().upper()
        if upper.startswith("ПОХОЖЕ:"):
            looks_legitimate = "да" in line.lower()
        elif upper.startswith("КОММЕНТАРИЙ:"):
            note = line.split(":", 1)[1].strip()

    return {"status": "ok", "looks_legitimate": looks_legitimate, "note": note}

