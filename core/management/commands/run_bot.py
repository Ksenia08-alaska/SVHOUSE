# venv\Scripts\activate
# python manage.py runserver
# python manage.py run_bot

# python manage.py runserver 8000
# uvicorn api.routes:app --reload --port 8001

import asyncio
from django.core.management.base import BaseCommand
from aiogram import Bot, Dispatcher
from config import BOT_TOKEN

# Подключаем работу с Redis и FSM
from aiogram.fsm.storage.redis import RedisStorage
from redis.asyncio import Redis

# Импортируем наш роутер
from core.bot_handlers import main_router

# Настраиваем асинковское подключение к вашему Redis
redis_fsm_client = Redis(host="127.0.0.1", port=6379, db=1, protocol=2) # db=1 чтобы не пересекаться с кэшем поиска
storage = RedisStorage(redis_fsm_client)

bot = Bot(token=BOT_TOKEN)
# Передаем хранилище Redis в Диспетчер
dp = Dispatcher(storage=storage)

dp.include_router(main_router)


class Command(BaseCommand):
    help = "Запуск асинхронного Телеграм-бота SV House"

    def handle(self, *args, **options):
        self.stdout.write(self.style.SUCCESS(" Запуск Телеграм-бота с FSM в Redis..."))
        try:
            asyncio.run(dp.start_polling(bot))
        except KeyboardInterrupt:
            self.stdout.write(self.style.WARNING(" Бот остановлен."))
