import os
import time
import asyncio
import json
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import Optional

# Импортируем асинковую версию Redis
import redis.asyncio as aioredis

# Импорт парсеров
from services.parsers.oma import search_oma_products
from services.parsers.postroyka import search_postroyka_products
from services.parsers.mamont import search_mamont_products
from services.parsers.fishkaremonta import search_fishkaremonta_products
from services.parsers.sdelaysam import search_sdelaysam_products
from services.parsers.ekt import search_ekt_products
from services.parsers.mile import search_mile_products
from services.parsers.stroy7745 import search_7745_products
from services.parsers.skladna import search_skladna_products
from services.parsers.baumarket import search_baumarket_products
from services.parsers.vek21 import search_21vek_products

from services.ai_service import filter_relevant_products

# =========================================================================
# НОВОЕ: общий "потолок" на одновременные браузерные поиски (mile, oma,
# 7745, 21vek — все через Playwright/Chrome). Раньше КАЖДЫЙ поиск запускал
# все 4 браузера сразу, и если несколько человек искали одновременно (или
# даже один и тот же человек делал несколько запросов подряд без паузы) —
# число процессов Chrome быстро уходило за десятки (у Chrome многопроцессная
# архитектура — один "браузер" это реально 5-8 системных процессов), и
# сервер (всего 1.8 ГБ памяти) буквально захлёбывался, переставая отвечать
# вообще ни на что. Теперь не больше BROWSER_SEARCH_LIMIT браузерных
# парсеров работает одновременно на весь сервис — остальные просто ждут
# своей очереди несколько секунд, вместо того чтобы запускаться все разом.
BROWSER_SEARCH_LIMIT = 2
_browser_search_semaphore = asyncio.Semaphore(BROWSER_SEARCH_LIMIT)


async def _limited_browser_search(coro_func, query: str):
    """Оборачивает один браузерный парсер общим семафором — не более
    BROWSER_SEARCH_LIMIT таких вызовов выполняется одновременно на весь
    сервис, независимо от того, сколько людей ищут прямо сейчас."""
    async with _browser_search_semaphore:
        return await coro_func(query)


app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Подключение к Redis.
# По умолчанию локальный Redis работает на адресе localhost (127.0.0.1) и порту 6379
REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
redis_client = aioredis.from_url(REDIS_URL, decode_responses=True, protocol=2)

# Время жизни кэша (12 часов)
CACHE_TTL_SECONDS = 12 * 3600


@app.get("/")
async def serve_index():
    path = os.path.join(os.getcwd(), "frontend", "index.html")
    if os.path.exists(path):
        return FileResponse(path)
    return {"error": "index.html not found"}


# ИЗМЕНЕНО: убрали /user/save и /user/{tg_id} — это была старая функция
# записи клиентов в Google Таблицу, ещё до того, как появилась полноценная
# система пользователей в Django. Больше не нужна, Google Drive квота
# постоянно переполнялась и засоряла лог ошибками на каждый запрос.


@app.get("/search")
async def search(q: str = Query(..., min_length=1)):
    query_key = f"search_cache:{q.strip().lower()}"
    now = time.time()

    # 1. Попытка получить данные из кэша Redis
    try:
        cached_data = await redis_client.get(query_key)
        if cached_data:
            print(f"[Redis Cache] Отдаём данные из кэша для запроса: '{query_key}'")
            return json.loads(cached_data)
    except Exception as e:
        # Если Redis недоступен, пишем ошибку в лог, но не ломаем поиск для пользователя
        print(f"[Redis Cache Error] Не удалось прочитать кэш: {e}")

    print(f"[API] Запуск параллельного поиска на сайтах для: '{q}'")

    # Параллельный запуск всех парсеров — четыре браузерных (oma, mile,
    # 7745, 21vek) идут через общий семафор-ограничитель, остальные —
    # обычные лёгкие HTTP-запросы, им ограничение не нужно.
    raw = await asyncio.gather(
        _limited_browser_search(search_oma_products, q.strip()),
        search_postroyka_products(q.strip()),
        search_mamont_products(q.strip()),
        search_fishkaremonta_products(q.strip()),
        search_sdelaysam_products(q.strip()),
        _limited_browser_search(search_mile_products, q.strip()),
        search_ekt_products(q.strip()),
        _limited_browser_search(search_7745_products, q.strip()),
        search_skladna_products(q.strip()),
        search_baumarket_products(q.strip()),
        _limited_browser_search(search_21vek_products, q.strip()),
        return_exceptions=True,
    )

    sources = [
        "ОМА",
        "Постройка",
        "Мамонт",
        "Фишка Ремонта",
        "Сделай Сам",
        "Mile",
        "ЕКТ",
        "7745.by",
        "Склад на",
        "Баумаркет",
        "21 век"
    ]

    combined: list[dict] = []
    for items, source in zip(raw, sources):
        if isinstance(items, list):
            for item in items:
                combined.append({
                    "name": item.get("name", ""),
                    "price": item.get("price"),
                    "source": item.get("source") or source,
                    "url": item.get("url", ""),
                })
        else:
            print(f"[API] Парсер {source} вернул ошибку: {items}")

    print(f"[API] Всего найдено до фильтрации: {len(combined)} позиций")

    if not combined:
        return []

    # ИЗМЕНЕНО: фильтрация теперь ОДНИМ запросом к ИИ на весь список сразу
    # (было — отдельный запрос на каждый товар, 200+ штук исчерпывали
    # дневной лимит бесплатной модели почти мгновенно). Если ИИ всё равно
    # недоступен (все модели не ответили) — показываем всё найденное без
    # фильтрации, честно, вместо того чтобы терять реальные результаты.
    relevant_indices = await filter_relevant_products(combined, q.strip().lower())

    if relevant_indices is None:
        print(f"[API] ИИ-фильтр недоступен — показываем все {len(combined)} без фильтрации")
        filtered = combined
    else:
        filtered = [combined[i] for i in relevant_indices if 0 <= i < len(combined)]
        print(f"[API] После фильтрации ИИ: {len(filtered)} (отсеяно: {len(combined) - len(filtered)})")

    # Сортировка по возрастанию цены
    filtered.sort(key=lambda x: x.get("price") or 9_999_999)

    # 2. Попытка сохранить результаты поиска в Redis
    if filtered:
        try:
            await redis_client.setex(
                query_key,
                CACHE_TTL_SECONDS,
                json.dumps(filtered, ensure_ascii=False)
            )
            print(f"[Redis Cache] Успешно записали результаты в кэш для: '{query_key}'")
        except Exception as e:
            print(f"[Redis Cache Error] Не удалось записать кэш в Redis: {e}")

    return filtered
