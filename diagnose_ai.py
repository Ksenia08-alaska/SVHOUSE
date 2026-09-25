import asyncio
from services.ai_client import client, TEXT_MODEL, VISION_MODEL
import config

async def main():
    print("=" * 60)
    print("OPENROUTER_API_KEY_MAIN установлен:", bool(config.OPENROUTER_API_KEY_MAIN))
    if config.OPENROUTER_API_KEY_MAIN:
        key = config.OPENROUTER_API_KEY_MAIN
        print("Ключ (частично):", key[:8] + "..." + key[-4:] if len(key) > 12 else "СЛИШКОМ КОРОТКИЙ")
    print("TEXT_MODEL:", TEXT_MODEL)
    print("VISION_MODEL:", VISION_MODEL)
    print("=" * 60)

    print("\n>>> Пробуем текстовый запрос...")
    try:
        response = await client.chat.completions.create(
            model=TEXT_MODEL,
            messages=[{"role": "user", "content": "Скажи 'привет' одним словом."}],
            max_tokens=20,
        )
        print("УСПЕХ:", response.choices[0].message.content)
    except Exception as e:
        print("ОШИБКА (текстовая модель):", repr(e))

asyncio.run(main())
