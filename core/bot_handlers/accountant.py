import asyncio
from aiogram import Router, F, types
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from django.utils import timezone

from core.models import User, Project, Supplier, Invoice, InvoiceItem, SupplierPriceEntry, SupplierPriceListUpload, Phase, Task, MaterialConsumption
from core.bot_keyboards import accountant_main_keyboard
from services.ai_service import analyze_invoice_photo

router = Router()


class InvoiceUpload(StatesGroup):
    waiting_for_file = State()
    waiting_for_fix_supplier = State()
    waiting_for_fix_doc_no = State()
    waiting_for_fix_amount = State()


class DisputeCorrection(StatesGroup):
    waiting_for_file = State()

class DisputeReason(StatesGroup):
    waiting_for_reason = State()


def cancel_reply_keyboard():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Отмена")]], resize_keyboard=True)


async def _get_accountant(tg_id: int):
    user = await User.objects.filter(telegram_user_id=tg_id).select_related('active_project').afirst()
    if not user or user.role != "accountant":
        return None, "Доступ ограничен. Функция только для бухгалтера."
    if not user.active_project:
        return None, "У вас не выбран активный объект."
    return user, None


@router.message(StateFilter(InvoiceUpload, DisputeCorrection, DisputeReason), F.text == "❌ Отмена")
async def cancel_invoice_wizard(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=accountant_main_keyboard())


# =========================================================================
# ЗАГРУЗКА СЧЁТА — реальное распознавание Claude вместо заглушки
# =========================================================================

@router.message(F.text == "\U0001F9FE Загрузить счет")
async def start_invoice_upload(message: types.Message, state: FSMContext):
    user, error = await _get_accountant(message.from_user.id)
    if error:
        await message.answer(error)
        return

    await state.set_state(InvoiceUpload.waiting_for_file)
    await message.answer(
        "🧾 Пришлите счёт от поставщика — подойдёт фото, PDF, Excel или Word:",
        reply_markup=cancel_reply_keyboard()
    )


@router.message(InvoiceUpload.waiting_for_file, F.photo | F.document)
async def process_invoice_file(message: types.Message, state: FSMContext):
    from services.file_parser import extract_text_excel, extract_text_docx

    file_id = message.photo[-1].file_id if message.photo else message.document.file_id
    filename = message.document.file_name if message.document else "invoice.jpg"
    lower = filename.lower()
    await state.update_data(file_id=file_id)

    await message.answer("⏳ ИИ распознаёт документ...")

    if lower.endswith((".xlsx", ".xls")) or lower.endswith(".docx"):
        file_obj = await message.bot.download(file_id)
        file_bytes = file_obj.read() if hasattr(file_obj, "read") else file_obj.getvalue()
        raw_text = extract_text_excel(file_bytes) if lower.endswith((".xlsx", ".xls")) else extract_text_docx(file_bytes)
        result = await analyze_invoice_photo(raw_text=raw_text)
    elif lower.endswith(".pdf"):
        file_obj = await message.bot.download(file_id)
        file_bytes = file_obj.read() if hasattr(file_obj, "read") else file_obj.getvalue()
        result = await analyze_invoice_photo(pdf_bytes=file_bytes, pdf_filename=filename)
    else:
        result = await analyze_invoice_photo(bot=message.bot, file_id=file_id)

    if result["status"] != "ok":
        await message.answer(
            "Не удалось распознать документ автоматически. Проверьте, что на фото/файле "
            "чётко видна сумма и название поставщика, попробуйте прислать заново, "
            "или введите данные вручную.\n\nНазвание поставщика:",
            reply_markup=cancel_reply_keyboard()
        )
        await state.update_data(supplier_name="", doc_no="", total_amount=0, items=[])
        await state.set_state(InvoiceUpload.waiting_for_fix_supplier)
        return

    await state.update_data(
        supplier_name=result.get("supplier_name") or "Не распознано",
        doc_no=result.get("doc_no") or "",
        doc_date=result.get("doc_date"),
        total_amount=float(result.get("total_amount") or 0),
        items=result.get("items", []),
    )

    items = result.get("items", [])
    items_text = "\n".join(f"  • {i.get('name','?')} — {i.get('quantity','?')} — {i.get('price','?')} BYN" for i in items) or "  (позиции не распознаны)"

    draft_text = (
        f"🤖 ИИ распознал документ:\n\n"
        f"Поставщик: {result.get('supplier_name') or 'не распознано'}\n"
        f"Номер: {result.get('doc_no') or 'не распознано'}\n"
        f"Дата: {result.get('doc_date') or 'не распознано'}\n"
        f"Сумма: {result.get('total_amount')} BYN\n\n"
        f"Позиции:\n{items_text}\n\n"
        f"Всё верно?"
    )
    buttons = [
        [InlineKeyboardButton(text="✅ Подтвердить", callback_data="inv_confirm")],
        [InlineKeyboardButton(text="✏️ Исправить", callback_data="inv_correct")],
    ]
    await message.answer(draft_text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


# ── Точечное исправление — поля предзаполнены тем, что распознал ИИ ──
@router.callback_query(F.data == "inv_correct")
async def start_invoice_correction(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await callback.answer()
    await callback.message.edit_text(f"Текущий поставщик: {data.get('supplier_name')}\n\nВведите правильное название:")
    await state.set_state(InvoiceUpload.waiting_for_fix_supplier)


@router.message(InvoiceUpload.waiting_for_fix_supplier)
async def fix_supplier(message: types.Message, state: FSMContext):
    await state.update_data(supplier_name=message.text)
    data = await state.get_data()
    await message.answer(f"Текущий номер документа: {data.get('doc_no') or '(пусто)'}\n\nВведите правильный номер:")
    await state.set_state(InvoiceUpload.waiting_for_fix_doc_no)


@router.message(InvoiceUpload.waiting_for_fix_doc_no)
async def fix_doc_no(message: types.Message, state: FSMContext):
    await state.update_data(doc_no=message.text)
    data = await state.get_data()
    await message.answer(f"Текущая сумма: {data.get('total_amount')} BYN\n\nВведите правильную сумму (числом):")
    await state.set_state(InvoiceUpload.waiting_for_fix_amount)


@router.message(InvoiceUpload.waiting_for_fix_amount)
async def fix_amount(message: types.Message, state: FSMContext):
    try:
        amount = float(message.text.replace(",", "."))
    except ValueError:
        await message.answer("Введите сумму числом, например: 1450.50")
        return

    await state.update_data(total_amount=amount)
    data = await state.get_data()
    items = data.get("items", [])
    items_text = "\n".join(f"  • {i.get('name','?')} — {i.get('quantity','?')}" for i in items) or "  (позиции не распознаны)"

    draft_text = (
        f"Проверьте ещё раз:\n\n"
        f"Поставщик: {data['supplier_name']}\n"
        f"Номер: {data['doc_no']}\n"
        f"Сумма: {data['total_amount']} BYN\n\n"
        f"Позиции:\n{items_text}"
    )
    buttons = [[InlineKeyboardButton(text="✅ Подтвердить и сохранить", callback_data="inv_confirm")]]
    await message.answer(draft_text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


# ── Подтверждение — проверка дубля, затем сохранение ──
@router.callback_query(F.data == "inv_confirm")
async def confirm_invoice(callback: types.CallbackQuery, state: FSMContext):
    await state.update_data(selected_phase_ids=[])
    await show_phase_selection(callback, state)


async def show_phase_selection(callback: types.CallbackQuery, state: FSMContext):
    user, error = await _get_accountant(callback.from_user.id)
    if error:
        await state.clear()
        await callback.answer(error, show_alert=True)
        return

    data = await state.get_data()
    selected = set(data.get("selected_phase_ids", []))
    phases = [p async for p in Phase.objects.filter(project=user.active_project).order_by("sequence")]

    buttons = []
    for p in phases:
        mark = "✅ " if p.id in selected else ""
        buttons.append([InlineKeyboardButton(text=f"{mark}{p.name}", callback_data=f"inv_phase_toggle:{p.id}")])
    buttons.append([InlineKeyboardButton(text="Готово", callback_data="inv_phase_done")])

    text = "К каким этапам относится этот счёт? Можно отметить несколько, или ни одного:"
    try:
        await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    except Exception:
        await callback.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()


@router.callback_query(F.data.startswith("inv_phase_toggle:"))
async def toggle_invoice_phase(callback: types.CallbackQuery, state: FSMContext):
    phase_id = int(callback.data.split(":")[1])
    data = await state.get_data()
    selected = set(data.get("selected_phase_ids", []))
    if phase_id in selected:
        selected.discard(phase_id)
    else:
        selected.add(phase_id)
    await state.update_data(selected_phase_ids=list(selected))
    await show_phase_selection(callback, state)


@router.callback_query(F.data == "inv_phase_done")
async def finalize_phase_selection(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    user, error = await _get_accountant(callback.from_user.id)
    if error:
        await state.clear()
        await callback.answer(error, show_alert=True)
        return

    supplier, _ = await Supplier.objects.aget_or_create(name=data["supplier_name"] or "Неизвестный поставщик")

    duplicate = await Invoice.objects.filter(
        project=user.active_project, supplier=supplier,
        doc_no=data.get("doc_no") or None, total_amount=data["total_amount"]
    ).exclude(status="disputed").afirst()

    if duplicate and not data.get("duplicate_confirmed"):
        await callback.answer()
        await callback.message.edit_text(
            f"⚠️ Похоже, такой счёт уже был загружен ранее (№{duplicate.id}, "
            f"статус «{duplicate.get_status_display()}», от {duplicate.created_at.strftime('%d.%m.%Y')}).\n\n"
            f"Точно продолжить и сохранить ещё раз?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Да, всё равно сохранить", callback_data="inv_confirm_dup")],
                [InlineKeyboardButton(text="Отмена", callback_data="inv_cancel")]
            ])
        )
        return

    await _save_invoice(callback, state, user, supplier, data)



@router.callback_query(F.data == "inv_confirm_dup")
async def confirm_invoice_duplicate(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    user, error = await _get_accountant(callback.from_user.id)
    if error:
        await state.clear()
        await callback.answer(error, show_alert=True)
        return
    supplier, _ = await Supplier.objects.aget_or_create(name=data["supplier_name"] or "Неизвестный поставщик")
    await _save_invoice(callback, state, user, supplier, data)


@router.callback_query(F.data == "inv_cancel")
async def cancel_invoice_confirm(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer()
    await callback.message.edit_text("Загрузка счёта отменена.")
    await callback.message.answer("Меню:", reply_markup=accountant_main_keyboard())


async def _save_invoice(callback: types.CallbackQuery, state: FSMContext, user, supplier, data):
    from datetime import date as date_cls
    doc_date = None
    if data.get("doc_date"):
        try:
            doc_date = date_cls.fromisoformat(data["doc_date"])
        except Exception:
            doc_date = None

    invoice = await Invoice.objects.acreate(
        project=user.active_project,
        supplier=supplier,
        doc_no=data.get("doc_no") or None,
        doc_date=doc_date or timezone.now().date(),
        total_amount=data["total_amount"],
        status="verified",
        telegram_file_id=data["file_id"],
        corrected_from_id=data.get("correcting_invoice_id"),
    )

    selected_phase_ids = data.get("selected_phase_ids", [])
    if selected_phase_ids:
        await invoice.phases.aset(selected_phase_ids)

    # НОВОЕ: реально скачиваем документ на сервер — не полагаемся только
    # на telegram_file_id для финансово значимого документа.
    from services.telegram_files import download_telegram_photo
    try:
        invoice.document_file = await download_telegram_photo(
            callback.bot, data["file_id"], filename_prefix=f"invoice_{invoice.id}"
        )
        await invoice.asave()
    except Exception as e:
        print(f"[Accountant] Не удалось скачать документ счёта в постоянное хранилище: {e}")

    for item in data.get("items", []):
        await InvoiceItem.objects.acreate(
            invoice=invoice,
            name=item.get("name", "Не распознано"),
            quantity=item.get("quantity", "не указано"),
            price=item.get("price"),
        )

    try:
        import asyncio
        from services.receipts_sheet import append_invoice_row
        from config import WEB_APP_URL
        file_url = f"{WEB_APP_URL.rstrip('/')}{invoice.document_file.url}" if invoice.document_file else None
        is_image = bool(invoice.document_file and invoice.document_file.name.lower().endswith((".jpg", ".jpeg", ".png")))
        await asyncio.to_thread(
            append_invoice_row,
            invoice.project.name, supplier.name, invoice.doc_no,
            float(invoice.total_amount), invoice.get_status_display(),
            user.first_name if user else "",
            file_url, is_image,
        )
    except Exception as e:
        print(f"[Accountant] Не удалось записать счёт в Google Таблицу: {e}")

    if data.get("correcting_invoice_id"):
        old_invoice = await Invoice.objects.filter(id=data["correcting_invoice_id"]).afirst()
        if old_invoice:
            old_invoice.status = "disputed"  # оставляем как есть, для истории
            await old_invoice.asave()

    await state.clear()
    await callback.answer("Счёт сохранён!", show_alert=True)
    await callback.message.edit_text(
        f"✅ Счёт сохранён (№{invoice.id}).\n"
        f"Поставщик: {supplier.name}\n"
        f"Сумма: {invoice.total_amount} BYN\n"
        f"Статус: {invoice.get_status_display()}"
    )
    next_step_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отправить к оплате", callback_data=f"send_payment:{invoice.id}")]
    ])
    await callback.message.answer("Дальше:", reply_markup=next_step_kb)
    await callback.message.answer("Меню:", reply_markup=accountant_main_keyboard())


# =========================================================================
# ЦЕПОЧКА СОГЛАСОВАНИЯ ОПЛАТЫ (без изменений в логике — уже работало правильно)
# =========================================================================

@router.callback_query(F.data.startswith("send_payment:"))
async def process_send_payment(callback: types.CallbackQuery):
    invoice_id = int(callback.data.split(":")[1])
    accountant = await User.objects.filter(telegram_user_id=callback.from_user.id).afirst()
    if not accountant or accountant.role != "accountant":
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    invoice = await Invoice.objects.filter(id=invoice_id).select_related('project', 'supplier').afirst()
    if not invoice or invoice.status != "verified":
        await callback.answer("Счёт не найден или уже обработан", show_alert=True)
        return

    if invoice.total_amount < invoice.project.large_invoice_threshold:
        invoice.status = "approved_for_payment"
        invoice.approved_for_payment_at = timezone.now()
        await invoice.asave()
        await callback.answer("Счёт одобрен к оплате", show_alert=True)
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(
            f"💳 Счёт {invoice.doc_no or 'Б/Н'} на {invoice.total_amount} BYN одобрен к оплате "
            f"(сумма ниже порога {invoice.project.large_invoice_threshold} BYN)."
        )
        return

    invoice.status = "pending_owner"
    await invoice.asave()
    await callback.answer("Счёт отправлен на согласование владельцу", show_alert=True)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        f"⏳ Счёт {invoice.doc_no or 'Б/Н'} на {invoice.total_amount} BYN превышает порог "
        f"{invoice.project.large_invoice_threshold} BYN — отправлен владельцу."
    )

    owner_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Одобрить", callback_data=f"owner_invoice:approve:{invoice.id}"),
        InlineKeyboardButton(text="Отклонить (спорный)", callback_data=f"owner_invoice:reject:{invoice.id}")
    ]])
    owner_text = (
        f"💰 Требуется согласование крупного счёта\n\n"
        f"Объект: {invoice.project.name}\n"
        f"Поставщик: {invoice.supplier.name if invoice.supplier else 'Не указан'}\n"
        f"Документ: {invoice.doc_no or 'Б/Н'}\n"
        f"Сумма: {invoice.total_amount} BYN\n"
        f"Порог согласования: {invoice.project.large_invoice_threshold} BYN"
    )
    async for owner in User.objects.filter(role="manager"):
        if owner.telegram_user_id:
            try:
                await callback.bot.send_message(chat_id=owner.telegram_user_id, text=owner_text, reply_markup=owner_kb)
            except Exception as e:
                print(f"Не удалось уведомить владельца {owner.id}: {e}")


@router.callback_query(F.data.startswith("owner_invoice:"))
async def process_owner_invoice_decision(callback: types.CallbackQuery, state: FSMContext):
    _, decision, invoice_id = callback.data.split(":")
    invoice_id = int(invoice_id)

    owner = await User.objects.filter(telegram_user_id=callback.from_user.id).afirst()
    if not owner or owner.role != "manager":
        await callback.answer("Ошибка доступа. Решение доступно только владельцу.", show_alert=True)
        return

    invoice = await Invoice.objects.filter(id=invoice_id).select_related('project').afirst()
    if not invoice or invoice.status != "pending_owner":
        await callback.answer("Счёт не найден или уже обработан", show_alert=True)
        return

    if decision == "approve":
        invoice.status = "approved_for_payment"
        invoice.approved_for_payment_at = timezone.now()
        await invoice.asave()
        await callback.answer("Решение зафиксировано", show_alert=True)
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(f"✅ Владелец одобрил счёт {invoice.doc_no or 'Б/Н'} на {invoice.total_amount} BYN.")
        return

    # Отклонение — спрашиваем причину, чтобы бухгалтер понимал, что чинить
    await state.update_data(dispute_invoice_id=invoice.id)
    await state.set_state(DisputeReason.waiting_for_reason)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("Опишите, что не так со счётом (это увидит бухгалтер):")


@router.message(DisputeReason.waiting_for_reason, F.text)
async def process_dispute_reason(message: types.Message, state: FSMContext):
    data = await state.get_data()
    invoice = await Invoice.objects.filter(id=data["dispute_invoice_id"]).select_related('project', 'supplier').afirst()
    if not invoice:
        await state.clear()
        return

    invoice.status = "disputed"
    invoice.dispute_comment = message.text
    await invoice.asave()
    await state.clear()

    await message.answer(f"❌ Счёт {invoice.doc_no or 'Б/Н'} помечен спорным.")

    # Уведомляем бухгалтеров этого объекта с причиной и кнопкой исправить
    async for acc in User.objects.filter(role="accountant"):
        if acc.telegram_user_id:
            try:
                await message.bot.send_message(
                    chat_id=acc.telegram_user_id,
                    text=(
                        f"⚠️ Владелец отклонил счёт №{invoice.id} ({invoice.supplier.name if invoice.supplier else '?'}, "
                        f"{invoice.total_amount} BYN) — {invoice.project.name}.\n\n"
                        f"Причина: {message.text}"
                    ),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="Загрузить исправленный счёт", callback_data=f"fix_invoice:{invoice.id}")
                    ]])
                )
            except Exception as e:
                print(f"Не удалось уведомить бухгалтера {acc.id}: {e}")


# ── Загрузка исправленного счёта взамен спорного ──
@router.callback_query(F.data.startswith("fix_invoice:"))
async def start_invoice_fix(callback: types.CallbackQuery, state: FSMContext):
    invoice_id = int(callback.data.split(":")[1])
    user, error = await _get_accountant(callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return

    await state.update_data(correcting_invoice_id=invoice_id)
    await state.set_state(InvoiceUpload.waiting_for_file)
    await callback.answer()
    await callback.message.answer(
        "Пришлите фото или PDF исправленного счёта:",
        reply_markup=cancel_reply_keyboard()
    )


# =========================================================================
# СЧЕТА К ОПЛАТЕ
# =========================================================================

@router.message(F.text == "\U0001F4B3 Счета к оплате")
async def show_invoices_to_pay(message: types.Message):
    user, error = await _get_accountant(message.from_user.id)
    if error:
        await message.answer(error)
        return

    not_sent = []
    async for inv in Invoice.objects.filter(project=user.active_project, status="verified").select_related('supplier'):
        not_sent.append(inv)

    approved = []
    async for inv in Invoice.objects.filter(project=user.active_project, status="approved_for_payment").select_related('supplier'):
        approved.append(inv)

    if not not_sent and not approved:
        await message.answer("Нет счетов, ожидающих отправки или оплаты.")
        return

    if not_sent:
        await message.answer(f"⚠️ Подтверждены, но ещё не отправлены к оплате ({len(not_sent)}):")
        for inv in not_sent:
            text = (
                f"🧾 Счёт №{inv.id} — {inv.doc_no or 'Б/Н'}\n"
                f"Поставщик: {inv.supplier.name if inv.supplier else 'Не указан'}\n"
                f"Сумма: {inv.total_amount} BYN"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Отправить к оплате", callback_data=f"send_payment:{inv.id}")]])
            await message.answer(text, reply_markup=kb)

    if approved:
        await message.answer(f"💳 Одобрены, ждут оплаты ({len(approved)}):")
        for inv in approved:
            text = (
                f"💳 Счёт №{inv.id} — {inv.doc_no or 'Б/Н'}\n"
                f"Поставщик: {inv.supplier.name if inv.supplier else 'Не указан'}\n"
                f"Сумма: {inv.total_amount} BYN"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Отметить оплаченным", callback_data=f"mark_paid:{inv.id}")]])
            await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("mark_paid:"))
async def process_mark_paid(callback: types.CallbackQuery):
    invoice_id = int(callback.data.split(":")[1])
    accountant = await User.objects.filter(telegram_user_id=callback.from_user.id).afirst()
    if not accountant or accountant.role != "accountant":
        await callback.answer("Ошибка доступа", show_alert=True)
        return

    invoice = await Invoice.objects.filter(id=invoice_id).afirst()
    if not invoice or invoice.status != "approved_for_payment":
        await callback.answer("Счёт не найден или уже обработан", show_alert=True)
        return

    invoice.status = "paid"
    await invoice.asave()
    await callback.answer("Счёт отмечен оплаченным", show_alert=True)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(f"✅ Счёт {invoice.doc_no or 'Б/Н'} оплачен.")


# =========================================================================
# ИСТОРИЯ СЧЕТОВ (новое)
# =========================================================================

@router.message(F.text == "\U0001F4C2 История счетов")
async def show_invoice_history(message: types.Message):
    user, error = await _get_accountant(message.from_user.id)
    if error:
        await message.answer(error)
        return

    invoices = []
    async for inv in Invoice.objects.filter(project=user.active_project).select_related('supplier').order_by('-created_at')[:15]:
        invoices.append(inv)

    if not invoices:
        await message.answer("По этому объекту ещё нет ни одного счёта.")
        return

    for inv in invoices:
        text = (
            f"№{inv.id} · {inv.get_status_display()}\n"
            f"{inv.supplier.name if inv.supplier else 'Без поставщика'} — {inv.total_amount} BYN\n"
            f"{inv.created_at.strftime('%d.%m.%Y')}"
        )
        buttons = []
        if inv.status not in ("paid",):
            buttons.append([InlineKeyboardButton(text="✏️ Исправить сумму", callback_data=f"edit_invoice:{inv.id}")])
        await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None)


class InvoiceEdit(StatesGroup):
    waiting_for_new_amount = State()


@router.callback_query(F.data.startswith("edit_invoice:"))
async def start_edit_invoice(callback: types.CallbackQuery, state: FSMContext):
    invoice_id = int(callback.data.split(":")[1])
    invoice = await Invoice.objects.filter(id=invoice_id).afirst()
    if not invoice or invoice.status == "paid":
        await callback.answer("Этот счёт уже нельзя редактировать", show_alert=True)
        return

    await state.update_data(edit_invoice_id=invoice_id)
    await state.set_state(InvoiceEdit.waiting_for_new_amount)
    await callback.answer()
    await callback.message.answer(
        f"Текущая сумма: {invoice.total_amount} BYN\n\nВведите новую сумму:",
        reply_markup=cancel_reply_keyboard()
    )


@router.message(StateFilter(InvoiceEdit), F.text == "❌ Отмена")
async def cancel_edit_invoice(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=accountant_main_keyboard())


@router.message(InvoiceEdit.waiting_for_new_amount)
async def process_edit_invoice(message: types.Message, state: FSMContext):
    data = await state.get_data()
    try:
        new_amount = float(message.text.replace(",", "."))
    except ValueError:
        await message.answer("Введите сумму числом.")
        return

    invoice = await Invoice.objects.filter(id=data["edit_invoice_id"]).afirst()
    if not invoice:
        await state.clear()
        await message.answer("Счёт не найден.", reply_markup=accountant_main_keyboard())
        return

    invoice.total_amount = new_amount
    await invoice.asave()
    await state.clear()
    await message.answer(f"✅ Сумма счёта №{invoice.id} обновлена: {new_amount} BYN", reply_markup=accountant_main_keyboard())

# =========================================================================
# ПРАЙС-ЛИСТ ПОСТАВЩИКА (новое) — бухгалтер загружает справочные цены,
# компанейские (не привязаны к объекту), используются при анализе сметы
# клиента (второй источник сравнения, наравне с рынком).
# =========================================================================

class SupplierPriceUpload(StatesGroup):
    waiting_for_supplier_name = State()
    waiting_for_file = State()


@router.message(StateFilter(SupplierPriceUpload), F.text == "\u274c \u041e\u0442\u043c\u0435\u043d\u0430")
async def cancel_supplier_price_upload(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=accountant_main_keyboard())


@router.message(F.text == "\U0001F4CB Прайс-лист поставщика")
async def start_supplier_price_upload(message: types.Message, state: FSMContext):
    user, error = await _get_accountant(message.from_user.id)
    if error:
        await message.answer(error)
        return

    await state.set_state(SupplierPriceUpload.waiting_for_supplier_name)
    await message.answer(
        "\U0001F4CB Загрузка прайс-листа поставщика\n\n"
        "Как называется поставщик?",
        reply_markup=cancel_reply_keyboard()
    )


@router.message(SupplierPriceUpload.waiting_for_supplier_name)
async def process_supplier_price_name(message: types.Message, state: FSMContext):
    await state.update_data(supplier_name=message.text.strip())
    await state.set_state(SupplierPriceUpload.waiting_for_file)
    await message.answer(
        "Пришлите прайс-лист файлом — фото, PDF, Excel (.xlsx/.xls) или Word (.docx):",
        reply_markup=cancel_reply_keyboard()
    )


@router.message(SupplierPriceUpload.waiting_for_file, F.photo | F.document)
async def process_supplier_price_file(message: types.Message, state: FSMContext):
    from services.file_parser import extract_text_excel, extract_text_docx, extract_text_pdf
    from services.ai_service import extract_supplier_items

    if message.photo:
        file_id = message.photo[-1].file_id
        kind = "photo"
    else:
        doc = message.document
        file_id = doc.file_id
        filename = (doc.file_name or "").lower()
        if filename.endswith((".xlsx", ".xls")):
            kind = "excel"
        elif filename.endswith(".docx"):
            kind = "docx"
        elif filename.endswith(".pdf"):
            kind = "pdf"
        elif filename.endswith((".jpg", ".jpeg", ".png")):
            kind = "photo"
        else:
            await message.answer(
                "Такой формат не подходит. Пришлите, пожалуйста, фото, PDF, "
                "Excel (.xlsx/.xls) или Word (.docx)."
            )
            return

    tg_file = await message.bot.get_file(file_id)
    file_bytes_io = await message.bot.download_file(tg_file.file_path)
    file_bytes = file_bytes_io.read()

    await message.answer("\u23f3 ИИ распознаёт прайс-лист...")

    if kind == "excel":
        result = await extract_supplier_items(raw_text=extract_text_excel(file_bytes))
    elif kind == "docx":
        result = await extract_supplier_items(raw_text=extract_text_docx(file_bytes))
    elif kind == "pdf":
        pdf_result = extract_text_pdf(file_bytes)
        if pdf_result["status"] == "text":
            result = await extract_supplier_items(raw_text=pdf_result["text"])
        else:
            await state.clear()
            await message.answer(
                "Похоже, это скан без текстового слоя. Пришлите, пожалуйста, "
                "фото страниц вместо PDF.",
                reply_markup=accountant_main_keyboard()
            )
            return
    else:  # photo
        result = await extract_supplier_items(file_bytes=file_bytes, mime_type="image/jpeg")

    if result["status"] != "ok" or not result["items"]:
        await state.clear()
        await message.answer(
            "Не удалось распознать позиции с ценами в этом файле. Попробуйте "
            "другой файл или более чёткое фото.",
            reply_markup=accountant_main_keyboard()
        )
        return

    data = await state.get_data()
    accountant = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    supplier, _ = await Supplier.objects.aget_or_create(name=data["supplier_name"])

    # НОВОЕ: реально сохраняем сам файл прайс-листа — один раз на всю
    # загрузку, а не дублируем по каждой позиции.
    from services.telegram_files import download_telegram_photo
    upload_filename = filename if kind != "photo" else "photo.jpg"
    price_upload = await SupplierPriceListUpload.objects.acreate(
        supplier=supplier, uploaded_by=accountant, original_name=upload_filename
    )
    try:
        price_upload.file = await download_telegram_photo(message.bot, file_id, filename_prefix=f"pricelist_{price_upload.id}")
        await price_upload.asave()
    except Exception as e:
        print(f"[Accountant] Не удалось скачать файл прайс-листа в постоянное хранилище: {e}")

    count = 0
    for item in result["items"]:
        price = item.get("price")
        name = item.get("name")
        if not name or price is None:
            continue
        try:
            price_val = float(price)
        except (TypeError, ValueError):
            continue
        if price_val <= 0:
            continue
        await SupplierPriceEntry.objects.acreate(
            supplier=supplier,
            material_name=name,
            price=price_val,
            unit=item.get("unit") or "",
            uploaded_by=accountant,
            source_file=upload_filename,
            source_upload=price_upload,
        )
        count += 1

    await state.clear()

    if count == 0:
        await message.answer(
            "Файл распознан, но ни одной позиции с корректной ценой сохранить не удалось.",
            reply_markup=accountant_main_keyboard()
        )
        return

    await message.answer(
        f"\u2705 Загружено {count} позиций от поставщика «{supplier.name}».",
        reply_markup=accountant_main_keyboard()
    )


@router.message(SupplierPriceUpload.waiting_for_file)
async def process_supplier_price_wrong_type(message: types.Message, state: FSMContext):
    await message.answer(
        "Пришлите, пожалуйста, файл — фото, PDF, Excel или Word, не текст.",
        reply_markup=cancel_reply_keyboard()
    )



# =========================================================================
# ВНЕСТИ РАСХОД (новое) — бухгалтер выбирает объект → этап → задачу
# кнопками (безопасно, без гадания ИИ), затем присылает расход в любом
# формате — фото чека, документ, или просто текстом. ИИ достаёт название
# и сумму из того, что реально прислали.
# =========================================================================

class ExpenseEntry(StatesGroup):
    waiting_for_project = State()
    waiting_for_phase = State()
    waiting_for_task = State()
    waiting_for_expense = State()

@router.message(StateFilter(ExpenseEntry), F.text == "\u274c \u041e\u0442\u043c\u0435\u043d\u0430")
async def cancel_expense_entry(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=accountant_main_keyboard())


@router.message(F.text == "\U0001F4B8 Внести расход")
async def start_expense_entry(message: types.Message, state: FSMContext):
    user = await User.objects.filter(telegram_user_id=message.from_user.id, role="accountant").afirst()
    if not user:
        await message.answer("Доступ ограничен. Функция только для бухгалтера.")
        return

    projects = [p async for p in Project.objects.all().order_by("name")]
    if not projects:
        await message.answer("В системе пока нет ни одного объекта.")
        return

    await state.set_state(ExpenseEntry.waiting_for_project)
    buttons = [[InlineKeyboardButton(text=p.name, callback_data=f"exp_proj:{p.id}")] for p in projects]
    await message.answer("На каком объекте расход?", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(ExpenseEntry.waiting_for_project, F.data.startswith("exp_proj:"))
async def expense_choose_phase(callback: types.CallbackQuery, state: FSMContext):
    project_id = int(callback.data.split(":")[1])
    await state.update_data(expense_project_id=project_id)

    phases = [p async for p in Phase.objects.filter(project_id=project_id).order_by("sequence")]
    await callback.answer()
    if not phases:
        await state.set_state(ExpenseEntry.waiting_for_expense)
        await callback.message.edit_text("На этом объекте пока нет этапов — расход будет привязан только к объекту.")
        await callback.message.answer(
            "Пришлите расход — фото чека, PDF, Excel, Word, или просто текстом (например: "
            "«цемент 10 мешков, потрачено 185»):",
            reply_markup=_expense_cancel_kb()
        )
        return

    await state.set_state(ExpenseEntry.waiting_for_phase)
    buttons = [[InlineKeyboardButton(text=p.name, callback_data=f"exp_phase:{p.id}")] for p in phases]
    await callback.message.edit_text("На каком этапе?", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(ExpenseEntry.waiting_for_phase, F.data.startswith("exp_phase:"))
async def expense_choose_task(callback: types.CallbackQuery, state: FSMContext):
    phase_id = int(callback.data.split(":")[1])
    await state.update_data(expense_phase_id=phase_id)

    # ИЗМЕНЕНО: раньше исключали уже выполненные задачи (.exclude(status="done"))
    # — но расход (например, счёт от поставщика) может прийти уже ПОСЛЕ того,
    # как задача закрыта, и его всё равно нужно привязать именно к ней, а не
    # только к этапу в целом.
    tasks = [t async for t in Task.objects.filter(phase_id=phase_id)]
    await callback.answer()
    if not tasks:
        await state.set_state(ExpenseEntry.waiting_for_expense)
        await callback.message.edit_text("На этом этапе нет активных задач — расход будет привязан только к этапу.")
        await callback.message.answer(
            "Пришлите расход — фото чека (можно несколько подряд, затем «✅ Готово»), "
            "PDF, Excel, Word, или просто текстом (например: «цемент 10 мешков, потрачено 185»):",
            reply_markup=_expense_cancel_kb()
        )
        return

    await state.set_state(ExpenseEntry.waiting_for_task)
    buttons = [[InlineKeyboardButton(text=t.title, callback_data=f"exp_task:{t.id}")] for t in tasks]
    buttons.append([InlineKeyboardButton(text="📝 Опишу текстом для нескольких задач", callback_data="exp_task:multi")])
    buttons.append([InlineKeyboardButton(text="Без привязки к задаче", callback_data="exp_task:none")])
    await callback.message.edit_text("На какой задаче?", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(ExpenseEntry.waiting_for_task, F.data == "exp_task:multi")
async def expense_multi_task_mode(callback: types.CallbackQuery, state: FSMContext):
    """НОВОЕ: не выбираем задачу кнопкой — бухгалтер описывает расходы сразу
    по нескольким задачам этого этапа одним свободным текстом, ИИ разбирает
    на отдельные записи, сопоставляя с реальными названиями задач."""
    await state.update_data(expense_multi_mode=True)
    await state.set_state(ExpenseEntry.waiting_for_expense)
    await callback.answer()
    await callback.message.edit_text(
        "Опишите расходы по задачам одним сообщением, например:\n"
        "«на задаче Кладка стен потратили 200, на Кровле — 350»"
    )
    await callback.message.answer("👇", reply_markup=_expense_cancel_kb())


@router.callback_query(ExpenseEntry.waiting_for_task, F.data.startswith("exp_task:"))
async def expense_ask_for_input(callback: types.CallbackQuery, state: FSMContext):
    task_part = callback.data.split(":")[1]
    task_id = None if task_part == "none" else int(task_part)
    await state.update_data(expense_task_id=task_id, expense_multi_mode=False)

    await state.set_state(ExpenseEntry.waiting_for_expense)
    await callback.answer()
    await callback.message.edit_text("Выбор сохранён.")
    await callback.message.answer(
        "Пришлите расход — фото чека (можно несколько подряд, затем «✅ Готово»), "
        "PDF, Excel, Word, или просто текстом (например: «цемент 10 мешков, потрачено 185»):",
        reply_markup=_expense_cancel_kb()
    )


def _expense_cancel_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="\u274c \u041e\u0442\u043c\u0435\u043d\u0430")]], resize_keyboard=True)


_expense_photo_locks_per_user = {}


def _expense_photo_done_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="✅ Готово")], [KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True
    )


@router.message(ExpenseEntry.waiting_for_expense, F.text)
async def process_expense_text(message: types.Message, state: FSMContext):
    from services.ai_service import extract_expense_from_input, extract_multi_task_expenses

    if message.text == "✅ Готово":
        await _finalize_expense_photos(message, state)
        return

    data = await state.get_data()
    accountant = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()

    # НОВОЕ: режим "несколько задач текстом" — не выбирали задачу кнопкой,
    # описываем расходы сразу по нескольким задачам этапа одним сообщением.
    if data.get("expense_multi_mode"):
        phase_id = data["expense_phase_id"]
        real_tasks = [t async for t in Task.objects.filter(phase_id=phase_id)]
        task_names = [t.title for t in real_tasks]

        await message.answer("⏳ ИИ разбирает расходы по задачам...")
        result = await extract_multi_task_expenses(task_names, message.text)

        if result["status"] != "ok" or not result["items"]:
            await message.answer(
                "Не удалось разобрать расходы по задачам. Попробуйте переформулировать, "
                "например: «на задаче Кладка стен потратили 200»:",
                reply_markup=_expense_cancel_kb()
            )
            return

        saved_lines = []
        unmatched_lines = []
        for item in result["items"]:
            amount = item.get("amount")
            if amount is None:
                continue
            task_name = (item.get("task_name") or "").strip()
            matched_task = next((t for t in real_tasks if t.title.strip().lower() == task_name.lower()), None) if task_name else None

            await MaterialConsumption.objects.acreate(
                project_id=data["expense_project_id"],
                task=matched_task,
                phase_id=data.get("expense_phase_id"),
                user=accountant,
                record_type="consumption",
                material_name=item.get("material_name", "Расход"),
                quantity="",
                price=amount,
            )
            if matched_task:
                saved_lines.append(f"«{matched_task.title}» — {item.get('material_name')}: {amount} BYN")
            else:
                unmatched_lines.append(f"{item.get('material_name')}: {amount} BYN (задача не распознана — привязано только к этапу)")

        await state.clear()
        summary = "✅ Сохранено:\n" + "\n".join(saved_lines + unmatched_lines)
        await message.answer(summary, reply_markup=accountant_main_keyboard())
        return

    # Обычный режим — свободный текст, может быть несколько отдельных сумм
    await message.answer("⏳ ИИ распознаёт расход...")
    result = await extract_expense_from_input(raw_text=message.text)

    if result["status"] != "ok":
        await message.answer(
            "Не удалось точно распознать сумму. Попробуйте переформулировать "
            "текстом, например: «цемент 10 мешков, сумма 185»:",
            reply_markup=_expense_cancel_kb()
        )
        return

    saved_lines = []
    project_obj = await Project.objects.filter(id=data["expense_project_id"]).afirst()
    for item in result["items"]:
        await MaterialConsumption.objects.acreate(
            project_id=data["expense_project_id"],
            task_id=data.get("expense_task_id"),
            phase_id=data.get("expense_phase_id"),
            user=accountant,
            record_type="consumption",
            material_name=item["material_name"],
            quantity="",
            price=item["amount"],
        )
        # НОВОЕ: та же запись — в Google Таблицу (без фото, раз расход
        # внесён текстом, а не чеком). Сбой записи не должен ронять
        # основное сохранение — оно уже прошло успешно к этому моменту.
        try:
            import asyncio
            from services.receipts_sheet import append_receipt_row
            await asyncio.to_thread(
                append_receipt_row,
                project_obj.name if project_obj else "",
                item["material_name"], item["amount"],
                accountant.first_name if accountant else "",
                None,
            )
        except Exception as e:
            print(f"[Accountant] Не удалось записать расход в Google Таблицу: {e}")
        saved_lines.append(f"{item['material_name']} — {item['amount']} BYN")

    await state.clear()
    await message.answer(
        f"✅ Сохранено записей: {len(saved_lines)}\n" + "\n".join(saved_lines),
        reply_markup=accountant_main_keyboard()
    )


@router.message(ExpenseEntry.waiting_for_expense, F.document)
async def process_expense_document(message: types.Message, state: FSMContext):
    """
    НОВОЕ: раньше это была просто заглушка ("не поддерживается"). Теперь
    реально читает PDF, Excel, Word — тем же способом, что уже проверен
    и работает в разделе "Смета" (PDF напрямую модели, Excel/Word через
    извлечение текста).
    """
    from services.ai_service import extract_expense_from_input
    from services.file_parser import extract_text_excel, extract_text_docx
    from django.core.files.base import ContentFile
    from config import WEB_APP_URL
    import io

    data = await state.get_data()
    doc = message.document
    filename = doc.file_name or "document"
    lower = filename.lower()

    await message.answer("⏳ ИИ распознаёт документ...")

    file_obj = await message.bot.download(doc.file_id)
    file_bytes = file_obj.read() if hasattr(file_obj, "read") else file_obj.getvalue()

    accountant = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()

    if lower.endswith((".xlsx", ".xls")):
        raw_text = extract_text_excel(file_bytes)
        result = await extract_expense_from_input(raw_text=raw_text)
    elif lower.endswith(".docx"):
        raw_text = extract_text_docx(file_bytes)
        result = await extract_expense_from_input(raw_text=raw_text)
    elif lower.endswith(".pdf"):
        # PDF — напрямую модели (та же надёжная логика, что уже работает
        # в "Смете"), читает и текстовые, и отсканированные PDF.
        result = await extract_expense_from_input(pdf_bytes=file_bytes, pdf_filename=filename)
    elif lower.endswith((".jpg", ".jpeg", ".png")):
        # Картинка, присланная как файл (не как фото) — читаем как фото.
        result = await extract_expense_from_input(bot=message.bot, photo_file_id=doc.file_id)
    else:
        await message.answer(
            "Формат не подходит — пришлите PDF, Excel, Word, фото или опишите расход текстом.",
            reply_markup=_expense_cancel_kb()
        )
        return

    if result["status"] != "ok":
        await message.answer(
            "Не удалось распознать расход в этом документе. Попробуйте другой файл или опишите текстом:",
            reply_markup=_expense_cancel_kb()
        )
        return

    saved_lines = []
    project_obj = await Project.objects.filter(id=data["expense_project_id"]).afirst()
    for item in result["items"]:
        entry = await MaterialConsumption.objects.acreate(
            project_id=data["expense_project_id"],
            task_id=data.get("expense_task_id"),
            phase_id=data.get("expense_phase_id"),
            user=accountant,
            record_type="consumption",
            material_name=item["material_name"],
            quantity="",
            price=item["amount"],
        )
        # Сохраняем сам документ — для картинок в photo_image (превью в
        # админке), для остальных форматов в отдельное поле document_file.
        if lower.endswith((".jpg", ".jpeg", ".png")):
            entry.photo_image = ContentFile(file_bytes, name=filename)
        else:
            entry.document_file = ContentFile(file_bytes, name=filename)
        await entry.asave()

        try:
            import asyncio
            from services.receipts_sheet import append_receipt_row
            is_image = lower.endswith((".jpg", ".jpeg", ".png"))
            file_url = f"{WEB_APP_URL.rstrip('/')}{(entry.photo_image.url if is_image else entry.document_file.url)}"
            await asyncio.to_thread(
                append_receipt_row,
                project_obj.name if project_obj else "",
                item["material_name"], item["amount"],
                accountant.first_name if accountant else "",
                file_url, is_image,
            )
        except Exception as e:
            print(f"[Accountant] Не удалось записать расход в Google Таблицу: {e}")

        saved_lines.append(f"{item['material_name']} — {item['amount']} BYN")

    await state.clear()
    await message.answer(
        f"✅ Сохранено записей: {len(saved_lines)}\n" + "\n".join(saved_lines),
        reply_markup=accountant_main_keyboard()
    )


@router.message(ExpenseEntry.waiting_for_expense, F.photo)
async def process_expense_photo(message: types.Message, state: FSMContext):
    """
    НОВОЕ: можно прислать НЕСКОЛЬКО фото подряд (несколько чеков разом) —
    каждое станет отдельной записью расхода при нажатии "Готово". Та же
    защита от гонки состояний, что и у мастера — иначе часть фото из
    альбома может "потеряться" при параллельной обработке.
    """
    user_id = message.from_user.id
    lock = _expense_photo_locks_per_user.setdefault(user_id, asyncio.Lock())

    async with lock:
        data = await state.get_data()
        photo_ids = data.get("expense_photo_ids", [])
        if len(photo_ids) >= 10:
            await message.answer("Уже собрано 10 фото — максимум. Нажмите «✅ Готово».")
            return
        photo_ids.append(message.photo[-1].file_id)
        await state.update_data(expense_photo_ids=photo_ids)

    await message.answer(
        f"Фото получено ({len(photo_ids)}). Пришлите ещё чек, или нажмите «✅ Готово»:",
        reply_markup=_expense_photo_done_kb()
    )


async def _finalize_expense_photos(message: types.Message, state: FSMContext):
    from services.ai_service import extract_expense_from_input
    from services.telegram_files import download_telegram_photo

    data = await state.get_data()
    photo_ids = data.get("expense_photo_ids", [])
    if not photo_ids:
        await message.answer("Сначала пришлите хотя бы одно фото чека, или напишите расход текстом.")
        return

    accountant = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    await message.answer(f"⏳ ИИ распознаёт {len(photo_ids)} фото...")

    saved_lines = []
    failed_count = 0
    for file_id in photo_ids:
        result = await extract_expense_from_input(bot=message.bot, photo_file_id=file_id)
        if result["status"] != "ok":
            failed_count += 1
            continue

        # Скачиваем файл чека ОДИН раз на фото — если распозналось
        # несколько отдельных сумм на одном чеке, каждая запись получит
        # свежую копию того же файла (см. ниже), не переиспользуя
        # "истощённый" объект повторно.
        photo_bytes = None
        photo_filename = None
        try:
            downloaded = await download_telegram_photo(message.bot, file_id, filename_prefix="expense")
            photo_bytes = downloaded.read()
            photo_filename = downloaded.name
        except Exception as e:
            print(f"[Accountant] Не удалось скачать фото расхода в постоянное хранилище: {e}")

        for item in result["items"]:
            entry = await MaterialConsumption.objects.acreate(
                project_id=data["expense_project_id"],
                task_id=data.get("expense_task_id"),
                phase_id=data.get("expense_phase_id"),
                user=accountant,
                record_type="consumption",
                material_name=item["material_name"],
                quantity="",
                price=item["amount"],
                telegram_file_id=file_id,
            )
            # НОВОЕ: реально скачиваем и сохраняем сам файл чека — раньше это
            # поле в модели существовало, но никогда не заполнялось, поэтому
            # в админке ничего не было видно.
            if photo_bytes:
                from django.core.files.base import ContentFile
                entry.photo_image = ContentFile(photo_bytes, name=photo_filename)
                await entry.asave()

            # НОВОЕ: та же запись дублируется в Google Таблицу — ИИ уже
            # распознал чек, здесь просто сохраняем результат в удобном для
            # бухгалтера виде (таблица + сама фотография чека по ссылке).
            # Сбой записи в таблицу не должен ронять сохранение расхода —
            # оно к этому моменту уже прошло успешно.
            try:
                import asyncio
                from services.receipts_sheet import append_receipt_row
                from config import WEB_APP_URL
                project_obj = await Project.objects.filter(id=data["expense_project_id"]).afirst()
                photo_url = f"{WEB_APP_URL.rstrip('/')}{entry.photo_image.url}" if photo_bytes else None
                await asyncio.to_thread(
                    append_receipt_row,
                    project_obj.name if project_obj else "",
                    item["material_name"], item["amount"],
                    accountant.first_name if accountant else "",
                    photo_url, True,
                )
            except Exception as e:
                print(f"[Accountant] Не удалось записать чек в Google Таблицу: {e}")

            saved_lines.append(f"{item['material_name']} — {item['amount']} BYN")

    await state.clear()
    summary = f"✅ Сохранено записей: {len(saved_lines)}\n" + "\n".join(saved_lines)
    if failed_count:
        summary += f"\n\n⚠️ Не удалось распознать {failed_count} фото — пропущены."
    await message.answer(summary, reply_markup=accountant_main_keyboard())


# =========================================================================
# НОВОЕ: "Сообщения" — см. подробный комментарий в worker.py, тот же принцип.
# =========================================================================
@router.message(F.text.startswith("\u2709 Сообщения"))
async def list_client_messages_accountant(message: types.Message):
    from core.models import ClientMessage

    user = await User.objects.filter(telegram_user_id=message.from_user.id).afirst()
    if not user:
        return

    messages = [m async for m in ClientMessage.objects.filter(
        target_user=user
    ).exclude(status="replied").select_related('client').order_by('-created_at')]

    if not messages:
        await message.answer("Нет новых сообщений от клиентов.")
        return

    await message.answer(f"Сообщений, ожидающих ответа: {len(messages)}")

    for m in messages:
        text = f"💬 От {m.client.first_name}\n\n{m.text}"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Ответить", callback_data=f"reply_msg:{m.id}")]])
        await message.answer(text, reply_markup=kb)
        if m.status == "unread":
            m.status = "read"
            await m.asave()
