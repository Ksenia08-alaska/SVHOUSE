import asyncio
import httpx
from config import BOT_TOKEN

async def main():
    print("=" * 60)
    print("Токен бота установлен:", bool(BOT_TOKEN))
    print("=" * 60)

    async with httpx.AsyncClient(timeout=10) as client:
        print("\n>>> Проверяем getWebhookInfo (нет ли зависшего webhook)...")
        try:
            resp = await client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getWebhookInfo")
            data = resp.json()
            print("Ответ:", data)
            webhook_url = data.get("result", {}).get("url", "")
            if webhook_url:
                print("\n НАЙДЕН АКТИВНЫЙ WEBHOOK:", webhook_url)
                print("Это блокирует обычный приём сообщений (polling)  вот и причина!")
            else:
                print("\n Webhook не установлен  это не причина проблемы.")
        except Exception as e:
            print("ОШИБКА при проверке webhook:", repr(e))

        print("\n>>> Проверяем getMe (жив ли бот в принципе)...")
        try:
            resp = await client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe")
            print("Ответ:", resp.json())
        except Exception as e:
            print("ОШИБКА при getMe:", repr(e))

asyncio.run(main())
