from django import forms
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.utils.html import format_html
from .models import User, Project, ProjectMember, Phase, Task, WorkReport, MediaAsset, Alert


def _file_preview_html(file_field, empty_text="Файл не загружен"):
    """
    Общая функция для админки: если файл — картинка (по расширению),
    показывает превью прямо в карточке; для любого другого формата
    (PDF, Excel, Word) — просто рабочую ссылку "Скачать файл". Один и тот
    же код переиспользуется везде, где в модели есть FileField с файлом
    произвольного формата (счета, сметы, прайс-листы поставщиков).
    """
    if not file_field:
        return empty_text
    name_lower = file_field.name.lower()
    if name_lower.endswith(('.jpg', '.jpeg', '.png', '.webp', '.gif')):
        return format_html(
            '<img src="{}" style="max-height:300px; border-radius:8px;"><br>'
            '<a href="{}" target="_blank">Открыть в полном размере</a>',
            file_field.url, file_field.url
        )
    return format_html('<a href="{}" target="_blank">📎 Скачать файл ({})</a>', file_field.url, file_field.name.rsplit('/', 1)[-1])


# Форма создания пользователя без паролей
class UserCreationFormWithoutPassword(forms.ModelForm):
    class Meta:
        model = User
        fields = ["first_name", "phone", "role"]

    def save(self, commit=True):
        user = super().save(commit=False)
        user.username = self.cleaned_data["phone"]
        user.set_unusable_password()
        if commit:
            user.save()
        return user


# =========================================================================
# ИНЛАЙН-ВЫБОР УЧАСТНИКОВ ОБЪЕКТА (Добавление команды на одной странице)
# Чекбоксы "Доступна смета" / "Доступен контроль объекта" — это то самое
# место, где менеджер включает клиенту нужные разделы Mini App прямо при
# добавлении его на объект.
# =========================================================================
class ProjectMemberInline(admin.TabularInline):
    model = ProjectMember
    extra = 3  # Показывает сразу 3 пустые строки для быстрого выбора команды
    fields = ["user", "smeta_enabled", "control_enabled"]


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    add_form = UserCreationFormWithoutPassword
    add_fieldsets = (
        ("Быстрое заведение сотрудника SV House", {
            "fields": ("first_name", "phone", "role")
        }),
    )
    fieldsets = (
        ("Основное", {"fields": ("username", "first_name", "last_name")}),
        ("Дополнительные поля SV House", {"fields": ("telegram_user_id", "phone", "role", "language", "address", "active_project")}),
        ("Права доступа (Только для Администрации)", {"fields": ("is_active", "is_staff", "is_superuser")}),
    )
    list_display = ["first_name", "phone", "role", "language", "is_active", "active_project"]
    list_editable = ["language"]
    list_filter = ["role", "is_active", "language"]


# ==========================================
# ОБНОВЛЕННАЯ АДМИНКА ОБЪЕКТОВ (С инлайнами)
# ИЗМЕНЕНО: добавлен budget_total в список — раньше бюджет был виден
# только внутри объекта, теперь виден сразу в общем списке.
# ==========================================
@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = ["name", "address", "customer_name", "budget_total", "large_invoice_threshold", "status", "created_at"]
    list_filter = ["status"]
    readonly_fields = ["avatar_preview"]

    def avatar_preview(self, obj):
        return _file_preview_html(obj.avatar, "Фото объекта не загружено")
    avatar_preview.short_description = "Фото объекта"

    # ПОДКЛЮЧАЕМ ИНЛАЙНЫ: Теперь команда объекта выбирается прямо на странице объекта!
    inlines = [ProjectMemberInline]


# На всякий случай оставляем отдельную таблицу, но заходить в нее больше не нужно
# Добавлены те же 2 флага услуг в list_display/list_filter, чтобы было видно
# и с этой стороны, кому что открыто, без захода в каждый объект.
@admin.register(ProjectMember)
class ProjectMemberAdmin(admin.ModelAdmin):
    list_display = ["project", "user", "smeta_enabled", "control_enabled", "maintenance_enabled", "created_at"]
    list_filter = ["project", "user__role", "smeta_enabled", "control_enabled", "maintenance_enabled"]
    list_editable = ["smeta_enabled", "control_enabled", "maintenance_enabled"]


@admin.register(Phase)
class PhaseAdmin(admin.ModelAdmin):
    list_display = ["name", "project", "sequence", "status"]
    list_filter = ["project", "status"]
    ordering = ["project", "sequence"]
    actions = ["send_to_qa_review"]

    @admin.action(description="Отправить на приёмку технадзору (вручную, с уведомлением)")
    def send_to_qa_review(self, request, queryset):
        # НОВОЕ: аварийный путь для случаев, когда обычная кнопка "Сдать этап"
        # у рабочего почему-то не сработала — менеджер/владелец может
        # вручную протолкнуть этап на приёмку прямо из админки, и технадзор
        # всё равно получит уведомление сразу, как при обычном сценарии.
        import requests
        from .models import ProjectMember
        from config import BOT_TOKEN

        notified_count = 0
        for phase in queryset:
            phase.status = "ready_for_review"
            phase.save()

            qa_members = ProjectMember.objects.filter(project=phase.project, user__role="qa").select_related('user')
            for member in qa_members:
                qa_user = member.user
                if qa_user.telegram_user_id:
                    try:
                        requests.post(
                            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                            json={
                                "chat_id": qa_user.telegram_user_id,
                                "text": (
                                    f"🏗 Этап «{phase.name}» готов к приёмке — {phase.project.name} "
                                    f"(отправлено вручную).\nПерейдите в «Приёмка этапов»."
                                ),
                            },
                            timeout=10,
                        )
                        notified_count += 1
                    except Exception as e:
                        self.message_user(request, f"Не удалось уведомить {qa_user.first_name}: {e}", level="warning")

        self.message_user(request, f"Этапов отправлено на приёмку: {queryset.count()}. Уведомлений отправлено: {notified_count}.")


# ИЗМЕНЕНО: добавлен due_at — дедлайны раньше не были видны в общем списке.
@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ["title", "project", "phase", "assignees_list", "status", "progress_pct", "due_at"]
    list_filter = ["status", "project"]

    def assignees_list(self, obj):
        return ", ".join(u.first_name or u.username for u in obj.assignees.all())
    assignees_list.short_description = "Исполнители"


@admin.register(WorkReport)
class WorkReportAdmin(admin.ModelAdmin):
    list_display = ["id", "user", "project", "task", "hours_spent", "blocker_flag", "submitted_at"]
    list_filter = ["blocker_flag", "project", "user"]


@admin.register(MediaAsset)
class MediaAssetAdmin(admin.ModelAdmin):
    list_display = ["id", "report", "uploaded_at"]
    readonly_fields = ["photo_preview"]

    def photo_preview(self, obj):
        return _file_preview_html(obj.image, "Фото не скачано (есть только Telegram ID)")
    photo_preview.short_description = "Фото"


@admin.register(Alert)
class AlertAdmin(admin.ModelAdmin):
    list_display = ["project", "type", "level", "status", "created_at", "escalated_at"]
    list_filter = ["level", "status", "type", "project"]


# Добавьте в конец core/admin.py:
from .models import Supplier, Invoice, InvoiceItem, SmetaUpload, MaterialConsumption, WorkerMaterialConsumption, AccountantExpense, SupplierPriceEntry, SupplierPriceListUpload

@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ["name", "legal_id", "created_at"]

class InvoiceItemInline(admin.TabularInline):
    model = InvoiceItem
    extra = 0


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ["doc_no", "project", "supplier", "total_amount", "status", "phases_list", "created_at", "corrected_from"]
    list_filter = ["status", "project"]
    list_editable = ["status"]
    filter_horizontal = ["phases"]
    inlines = [InvoiceItemInline]
    readonly_fields = ["document_preview"]
    actions = ["action_send_to_payment", "action_approve", "action_mark_paid"]

    def document_preview(self, obj):
        return _file_preview_html(obj.document_file, "Документ не скачан (есть только Telegram ID)")
    document_preview.short_description = "Скан/фото документа"

    def phases_list(self, obj):
        return ", ".join(p.name for p in obj.phases.all())
    phases_list.short_description = "Этапы"

    def action_send_to_payment(self, request, queryset):
        from django.utils import timezone as tz
        for invoice in queryset:
            if invoice.total_amount < invoice.project.large_invoice_threshold:
                invoice.status = "approved_for_payment"
                invoice.approved_for_payment_at = tz.now()
            else:
                invoice.status = "pending_owner"
            invoice.save()
    action_send_to_payment.short_description = "Отправить к оплате"

    def action_approve(self, request, queryset):
        from django.utils import timezone as tz
        queryset.update(status="approved_for_payment", approved_for_payment_at=tz.now())
    action_approve.short_description = "Одобрить к оплате"

    def action_mark_paid(self, request, queryset):
        queryset.update(status="paid")
    action_mark_paid.short_description = "Отметить оплаченным"


# ==========================================
# НОВОЕ: АДМИНКА ЗАГРУЖЕННЫХ СМЕТ КЛИЕНТОВ
# ==========================================
@admin.register(SmetaUpload)
class SmetaUploadAdmin(admin.ModelAdmin):
    list_display = ["id", "project", "uploaded_by", "original_name", "status", "uploaded_at"]
    list_filter = ["status", "project"]
    list_editable = ["status"]  # менеджер сможет вручную пометить "Проанализирована", пока нет ИИ
    readonly_fields = ["file_preview"]

    def file_preview(self, obj):
        return _file_preview_html(obj.file, "Файл не загружен")
    file_preview.short_description = "Файл сметы"


# ==========================================
# НОВОЕ: АДМИНКА РАСХОДА/ПОСТАВКИ МАТЕРИАЛОВ
# Раньше модель существовала, данные в неё писались из отчёта рабочего,
# но посмотреть их можно было только прямым запросом к базе — не было
# зарегистрировано в админке вообще.
# ==========================================
@admin.register(WorkerMaterialConsumption)
class WorkerMaterialConsumptionAdmin(admin.ModelAdmin):
    """НОВОЕ: только то, что мастер списывает в отчёте (без цены) —
    отдельно от расходов бухгалтера, для удобства в админке."""
    list_display = ["material_name", "quantity", "project", "task", "user", "created_at"]
    list_filter = ["project"]
    readonly_fields = ["photo_preview"]

    def get_queryset(self, request):
        return super().get_queryset(request).filter(price__isnull=True)

    def photo_preview(self, obj):
        return _file_preview_html(obj.photo_image, "Фото не загружено")
    photo_preview.short_description = "Фото накладной/товара"


@admin.register(AccountantExpense)
class AccountantExpenseAdmin(admin.ModelAdmin):
    """НОВОЕ: только расходы, внесённые бухгалтером (с ценой) — отдельно
    от материалов, которые списывает мастер."""
    list_display = ["material_name", "quantity", "price", "project", "task", "phase", "user", "created_at"]
    list_filter = ["project"]
    readonly_fields = ["photo_preview", "document_link"]

    def get_queryset(self, request):
        return super().get_queryset(request).filter(price__isnull=False)

    def photo_preview(self, obj):
        return _file_preview_html(obj.photo_image, "Фото не загружено")
    photo_preview.short_description = "Фото чека"

    def document_link(self, obj):
        # НОВОЕ: PDF/Excel/Word чек хранится отдельно от фото (photo_image
        # это ImageField, документ туда физически не проходит).
        if obj.document_file:
            return format_html('<a href="{}" target="_blank">Открыть документ</a>', obj.document_file.url)
        return "Документ не загружен"
    document_link.short_description = "Документ чека (PDF/Excel/Word)"


@admin.register(SupplierPriceEntry)
class SupplierPriceEntryAdmin(admin.ModelAdmin):
    list_display = ["material_name", "price", "supplier", "unit", "uploaded_by", "source_upload", "uploaded_at"]
    list_filter = ["supplier"]
    search_fields = ["material_name"]


@admin.register(SupplierPriceListUpload)
class SupplierPriceListUploadAdmin(admin.ModelAdmin):
    list_display = ["original_name", "supplier", "uploaded_by", "uploaded_at"]
    list_filter = ["supplier"]
    readonly_fields = ["file_preview"]

    def file_preview(self, obj):
        return _file_preview_html(obj.file, "Файл не загружен")
    file_preview.short_description = "Файл прайс-листа"


# ==========================================
# НОВОЕ: ВЕРИФИКАЦИЯ СОТРУДНИКОВ
# ==========================================
from .models import UserVerification, VerificationWorkPhoto


class VerificationWorkPhotoInline(admin.TabularInline):
    model = VerificationWorkPhoto
    extra = 0
    readonly_fields = ["image_preview", "uploaded_at"]
    fields = ["image_preview", "uploaded_at"]

    def image_preview(self, obj):
        return _file_preview_html(obj.image, "Фото не скачано")
    image_preview.short_description = "Фото"


@admin.register(UserVerification)
class UserVerificationAdmin(admin.ModelAdmin):
    list_display = ["full_name", "user", "status", "skill_class", "experience_years", "created_at"]
    list_filter = ["status", "skill_class"]
    search_fields = ["full_name"]
    readonly_fields = ["passport_preview", "photo_preview"]
    inlines = [VerificationWorkPhotoInline]
    actions = ["approve_selected"]

    def passport_preview(self, obj):
        return _file_preview_html(obj.passport_image, "Фото документа не скачано (есть только Telegram ID)")
    passport_preview.short_description = "Фото документа"

    def photo_preview(self, obj):
        return _file_preview_html(obj.photo_image, "Фото для карточки не загружено")
    photo_preview.short_description = "Фото для карточки"

    def _notify_user(self, verification, text):
        """Уведомление сотруднику напрямую через Telegram API — админка
        синхронная, поэтому не через aiogram Bot, а простым HTTP-запросом."""
        import requests
        from config import BOT_TOKEN
        if not verification.user.telegram_user_id:
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json={"chat_id": verification.user.telegram_user_id, "text": text},
                timeout=10,
            )
        except Exception as e:
            print(f"[Admin] Не удалось уведомить сотрудника {verification.user_id}: {e}")

    def save_model(self, request, obj, form, change):
        """
        НОВОЕ: проверка анкет теперь ТОЛЬКО через админку — просто открываете
        запись, меняете статус на "Одобрено"/"Отклонено" (для отклонения
        заполните поле "Причина отклонения"), сохраняете обычной кнопкой
        Django — уведомление сотруднику и открытие доступа происходят
        автоматически, без отдельной кнопки в боте.
        """
        was_pending = False
        if change:
            was_pending = UserVerification.objects.filter(pk=obj.pk, status="pending").exists()

        if was_pending and obj.status in ("approved", "rejected"):
            obj.reviewed_by = request.user
            from django.utils import timezone
            obj.reviewed_at = timezone.now()

        super().save_model(request, obj, form, change)

        if was_pending and obj.status == "approved":
            obj.user.is_verified = True
            obj.user.save()
            self._notify_user(obj, "🎉 Ваша анкета одобрена! Напишите /start, чтобы начать пользоваться системой.")
        elif was_pending and obj.status == "rejected":
            reason = obj.rejection_reason or "не указана"
            self._notify_user(
                obj,
                f"❌ Ваша анкета отклонена.\n\nПричина: {reason}\n\n"
                "Можете заполнить анкету заново через /start."
            )

    @admin.action(description="Одобрить выбранные анкеты")
    def approve_selected(self, request, queryset):
        from django.utils import timezone
        count = 0
        for verification in queryset.filter(status="pending"):
            verification.status = "approved"
            verification.reviewed_by = request.user
            verification.reviewed_at = timezone.now()
            verification.save()

            verification.user.is_verified = True
            verification.user.save()

            self._notify_user(verification, "🎉 Ваша анкета одобрена! Напишите /start, чтобы начать пользоваться системой.")
            count += 1

        self.message_user(request, f"Одобрено анкет: {count}.")


from .models import MaintenanceServiceSelection, MaintenanceTask, MaintenanceReport
from django.utils import timezone as _tz

@admin.register(MaintenanceServiceSelection)
class MaintenanceServiceSelectionAdmin(admin.ModelAdmin):
    list_display = ["service_type", "project", "client", "status", "requested_at"]
    list_filter = ["status", "service_type", "project"]
    actions = ["approve_selected", "decline_selected"]

    @admin.action(description="✅ Одобрить выбранные виды обслуживания")
    def approve_selected(self, request, queryset):
        queryset.update(status="approved", decided_at=_tz.now())

    @admin.action(description="❌ Отклонить выбранные виды обслуживания")
    def decline_selected(self, request, queryset):
        queryset.update(status="declined", decided_at=_tz.now())


class MaintenanceReportInline(admin.TabularInline):
    model = MaintenanceReport
    extra = 0
    readonly_fields = ["worker", "photo_preview", "comment", "submitted_at"]
    fields = ["worker", "photo_preview", "comment", "submitted_at"]

    def photo_preview(self, obj):
        return _file_preview_html(obj.photo, "Фото не прикреплено")
    photo_preview.short_description = "Фото"


@admin.register(MaintenanceTask)
class MaintenanceTaskAdmin(admin.ModelAdmin):
    list_display = ["title", "project", "service_types", "status", "due_at", "created_at"]
    list_filter = ["status", "project"]
    filter_horizontal = ["assignees"]
    inlines = [MaintenanceReportInline]
    fields = ["project", "service_types", "title", "description", "assignees", "due_at", "status", "created_by"]

    def save_model(self, request, obj, form, change):
        if not obj.created_by_id:
            obj.created_by = request.user
        self._prev_assignee_ids = set(obj.assignees.values_list('id', flat=True)) if change else set()
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        new_assignees = obj.assignees.exclude(id__in=getattr(self, '_prev_assignee_ids', set()))
        if new_assignees.exists():
            self._notify_assignees(obj, new_assignees)

    def _notify_assignees(self, task, assignees_qs):
        import asyncio
        from config import BOT_TOKEN
        from aiogram import Bot

        async def _send():
            bot = Bot(token=BOT_TOKEN)
            try:
                for worker in assignees_qs:
                    if worker.telegram_user_id:
                        await bot.send_message(
                            chat_id=worker.telegram_user_id,
                            text=(
                                f"🔧 Вам назначена задача по обслуживанию\n\n"
                                f"Объект: {task.project.name}\n"
                                f"Задача: {task.title}\n"
                                f"Срок: {task.due_at.strftime('%d.%m.%Y %H:%M')}\n\n"
                                f"Перейдите в раздел «Обслуживание» в меню бота."
                            )
                        )
            finally:
                await bot.session.close()

        try:
            asyncio.run(_send())
        except Exception as e:
            print(f"[MaintenanceTask] Не удалось уведомить исполнителей: {e}")


@admin.register(MaintenanceReport)
class MaintenanceReportAdmin(admin.ModelAdmin):
    list_display = ["task", "worker", "submitted_at"]
    list_filter = ["submitted_at"]
    readonly_fields = ["photo_preview"]
    fields = ["task", "worker", "photo_preview", "comment", "submitted_at"]

    def photo_preview(self, obj):
        return _file_preview_html(obj.photo, "Фото не прикреплено")
    photo_preview.short_description = "Фото"

