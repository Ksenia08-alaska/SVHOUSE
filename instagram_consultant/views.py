import json
import os

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from .models import InstagramLead, InstagramMessage
from .ai_logic import answer_instagram_lead


def _parse_json_body(request) -> dict:
    try:
        return json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return {}


async def _notify_order_bot(username: str, summary: str, lead):
    """
    Уведомление уходит напрямую в Telegram по токену order_bot (тот же
    бот, куда уже приходят заявки с сайта) — через прямой HTTP-запрос к
    Telegram API, ничего общего с ботом SV House не запускаем и не трогаем.
    """
    token = os.getenv("ORDER_BOT_TOKEN")
    chat_ids_raw = os.getenv("ORDER_BOT_CHAT_IDS", "")
    chat_ids = [c.strip() for c in chat_ids_raw.split(",") if c.strip()]

    if not token or not chat_ids:
        print("[InstagramConsultant] ORDER_BOT_TOKEN или ORDER_BOT_CHAT_IDS не заданы — уведомление не отправлено")
        return

    import aiohttp
    profile_link = f"https://instagram.com/{username}" if username else "не удалось определить профиль"

    # Полный текст переписки — не только резюме, но и сама история целиком,
    # чтобы менеджеру не приходилось переспрашивать то, что уже обсуждали.
    conversation_lines = []
    async for m in InstagramMessage.objects.filter(lead=lead).order_by('created_at'):
        speaker = "Клиент" if m.role == "user" else "ИИ"
        conversation_lines.append(f"{speaker}: {m.text}")
    conversation_text = "\n".join(conversation_lines[-20:])  # последние 20 сообщений, чтобы не разрослось

    text = (
        f"📩 Клиент в Instagram Директе ждёт вашего ответа\n\n"
        f"Instagram: @{username or 'без ника'}\n"
        f"Профиль: {profile_link}\n\n"
        f"Резюме: {summary or 'уточните в переписке'}\n\n"
        f"— Полная переписка —\n{conversation_text}\n\n"
        f"Если сейчас не рабочее время — клиенту уже написали, что менеджер ответит в рабочее время."
    )

    # Ссылка ведёт напрямую в Instagram (официальный формат "написать
    # этому человеку"), не в интерфейс SendPulse — надёжнее, не зависит
    # от внутреннего устройства их сайта.
    chat_url = f"https://ig.me/m/{username}" if username else "https://instagram.com"

    reply_markup = {
        "inline_keyboard": [[{"text": "Перейти в чат", "url": chat_url}]]
    }

    async with aiohttp.ClientSession() as session:
        for chat_id in chat_ids:
            try:
                await session.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": text, "reply_markup": reply_markup},
                    timeout=aiohttp.ClientTimeout(total=10),
                )
            except Exception as e:
                print(f"[InstagramConsultant] Не удалось уведомить chat_id={chat_id}: {e}")


@csrf_exempt
async def message_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    contact_id = body.get("contact_id")
    message_text = (body.get("message") or "").strip()
    username = body.get("username") or ""
    name = body.get("name") or ""

    if not contact_id or not message_text:
        return JsonResponse({"status": "error", "message": "Не хватает contact_id или message"}, status=400)

    lead, _ = await InstagramLead.objects.aget_or_create(
        contact_id=contact_id,
        defaults={"username": username, "name": name},
    )
    if username and lead.username != username:
        lead.username = username
        await lead.asave()

    await InstagramMessage.objects.acreate(lead=lead, role="user", text=message_text)

    if lead.handoff_active:
        # Разговор уже передан менеджеру — ИИ молчит, чтобы не мешать.
        return JsonResponse({"status": "ok", "reply": "", "handoff": True})

    history = []
    async for m in InstagramMessage.objects.filter(lead=lead).order_by('created_at'):
        history.append({"role": "user" if m.role == "user" else "assistant", "content": m.text})
    history = history[:-1] if history else []

    result = await answer_instagram_lead(message_text, history=history)

    await InstagramMessage.objects.acreate(lead=lead, role="ai", text=result["reply"])

    if result["handoff"]:
        lead.handoff_active = True
        await lead.asave()
        result["reply"] = result["reply"].rstrip() + "\n\nПередаю ваш вопрос менеджеру — он ответит в рабочее время 🙂"
        await _notify_order_bot(username, result["summary"], lead)

    return JsonResponse({"status": "ok", "reply": result["reply"], "handoff": result["handoff"]})


@csrf_exempt
async def resume_bot_api(request):
    """
    Менеджер закончил разговор с клиентом вручную — эта ручка возвращает
    управление обратно ИИ для этого лида (на случай, если клиент напишет
    снова через какое-то время). Не обязательно подключать сразу — можно
    просто менять флажок вручную в админке.
    """
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    contact_id = body.get("contact_id")

    lead = await InstagramLead.objects.filter(contact_id=contact_id).afirst()
    if not lead:
        return JsonResponse({"status": "not_found"}, status=404)

    lead.handoff_active = False
    await lead.asave()
    return JsonResponse({"status": "ok"})
