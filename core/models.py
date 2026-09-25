from django.contrib.auth.models import AbstractUser
from django.db import models

# ==========================================
# 1. ПОЛЬЗОВАТЕЛЬ (Глобальный профиль и роль)
# ==========================================
class User(AbstractUser):
    ROLE_CHOICES = [
        ('client', 'Клиент (B2C)'),
        ('worker', 'Мастер'),
        ('foreman', 'Бригадир (Прораб)'),
        ('qa', 'Технадзор'),
        ('accountant', 'Бухгалтер'),
        ('manager', 'Менеджер проектов'),
    ]
    
    telegram_user_id = models.BigIntegerField(unique=True, null=True, blank=True, verbose_name="Telegram ID")
    phone = models.CharField(max_length=20, unique=True, db_index=True, verbose_name="Номер телефона")
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='worker', verbose_name="Роль в системе")
    address = models.CharField(max_length=255, null=True, blank=True, verbose_name="Домашний адрес")
    language = models.CharField(max_length=5, choices=[('ru', 'Русский'), ('en', 'English')], default='ru', verbose_name="Язык интерфейса")

    # НОВОЕ: доступ к функциям роли открыт только после того, как менеджер
    # проверил и одобрил анкету верификации (см. UserVerification ниже).
    # Не касается client/owner — им не нужна верификация в принципе.
    is_verified = models.BooleanField(default=False, verbose_name="Верифицирован (анкета одобрена)")
    
    active_project = models.ForeignKey(
        'Project', 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name="active_users",
        verbose_name="Текущий активный объект"
    )

    class Meta:
        verbose_name = "Пользователь"
        verbose_name_plural = "Пользователи"

    def __str__(self):
        return f"{self.first_name or self.username} ({self.get_role_display()})"


# ==========================================
# 2. СТРОИТЕЛЬНЫЙ ОБЪЕКТ (Project / "Комната")
# ==========================================
class Project(models.Model):
    STATUS_CHOICES = [
        ('active', 'Активен'),
        ('suspended', 'Приостановлен'),
        ('completed', 'Завершен'),
    ]
    name = models.CharField(max_length=255, verbose_name="Название объекта")
    address = models.CharField(max_length=255, verbose_name="Адрес")
    # НОВОЕ: фото объекта — крупная аватарка в кабинете клиента, на весь
    # блок (раньше не было вообще, показывалась только буква/иконка).
    avatar = models.ImageField(upload_to='project_avatars/%Y/%m/', null=True, blank=True, verbose_name="Фото объекта")
    customer_name = models.CharField(max_length=255, null=True, blank=True, verbose_name="Имя заказчика")
    budget_total = models.BigIntegerField(null=True, blank=True, verbose_name="Бюджет (BYN)")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active', verbose_name="Статус")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")

    # ── НОВОЕ: порог суммы счёта, выше которого одного бухгалтера мало —
    # нужно согласование владельца, прежде чем счёт станет "одобрен к оплате".
    large_invoice_threshold = models.DecimalField(
        max_digits=12, decimal_places=2, default=1000,
        verbose_name="Порог согласования владельцем (BYN)"
    )

    class Meta:
        verbose_name = "Строительный объект"
        verbose_name_plural = "Строительные объекты"

    def __str__(self):
        return self.name


# ==========================================
# 3. КОМАНДА ОБЪЕКТА (ProjectMember)
# ==========================================
class ProjectMember(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="members", verbose_name="Объект")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="projects_membership", verbose_name="Сотрудник / Клиент")
    created_at = models.DateTimeField(auto_now_add=True)

    # ── Доступ к услугам для клиента ──
    # Включается вручную менеджером в админке, именно на уровне связки
    # клиент↔объект (не на уровне User), потому что у одного клиента разные
    # объекты могут быть на разных условиях обслуживания.
    # По умолчанию доступа нет ни к чему — клиенту всегда доступны только
    # Главная, Поиск цен и Профиль, независимо от этих флагов.
    smeta_enabled = models.BooleanField(default=False, verbose_name="Доступна смета")
    control_enabled = models.BooleanField(default=False, verbose_name="Доступен контроль объекта")
    maintenance_enabled = models.BooleanField(default=False, verbose_name="Доступно обслуживание объекта")

    class Meta:
        verbose_name = "Участник объекта"
        verbose_name_plural = "Участники объектов"
        unique_together = ('project', 'user')

    def __str__(self):
        return f"{self.user.first_name} на объекте {self.project.name}"


# ==========================================
# 4. ЭТАП РАБОТ (Phase)
# ==========================================
class Phase(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Ожидает начала'),
        ('in_progress', 'В работе'),
        ('ready_for_review', 'Готово к приёмке технадзором'),  # НОВОЕ
        ('completed', 'Завершен'),
    ]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="phases", verbose_name="Объект")
    name = models.CharField(max_length=255, verbose_name="Название этапа")
    sequence = models.IntegerField(default=1, verbose_name="Порядковый номер")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name="Статус")

    # НОВОЕ: жёсткое правило по скрытым работам — если True, технадзор не
    # сможет утвердить этап без хотя бы одного фото среди отчётов по его
    # задачам. Ставит менеджер/прораб при создании этапа, не угадывается
    # автоматически по названию.
    requires_photo_proof = models.BooleanField(default=False, verbose_name="Требует фотофиксации (скрытые работы)")

    # НОВОЕ: кто утвердил этап — нужно для атрибуции в кабинете клиента
    # ("технадзор Иван утвердил этап"), не только сам факт "утверждён".
    approved_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="approved_phases", verbose_name="Кто утвердил (технадзор)"
    )

    # НОВОЕ: собственный срок этапа (то, что реально обещано клиенту по
    # договору) + резерв в днях — если задача внутри этапа просрочилась,
    # остальные задачи этого же этапа могут автоматически сдвинуться на
    # ту же задержку, ПОКА это укладывается в резерв. Сам срок этапа
    # (due_at) при этом не трогается автоматически — если сдвиг выходит
    # за пределы резерва, это уже отдельный вопрос, требующий решения
    # человека (юридический момент — перезаключение договора).
    due_at = models.DateTimeField(null=True, blank=True, verbose_name="Срок сдачи этапа (по договору)")
    reserve_days = models.IntegerField(default=28, verbose_name="Резерв в днях (не фиксированный, можно менять на этап)")

    class Meta:
        verbose_name = "Этап работ"
        verbose_name_plural = "Этапы работ"
        ordering = ['sequence']

    def __str__(self):
        return f"{self.project.name} - {self.name}"


# ==========================================
# 5. ЗАДАЧА (Task)
# ==========================================
class Task(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Ожидает начала'),
        ('in_progress', 'В работе'),
        ('ready_for_review', 'Готово к проверке'),
        ('done', 'Выполнено'),
        ('rework', 'На доработке'),
    ]
    # ИЗМЕНЕНО: убрали приоритет и объём — все задачи считаются одинаково
    # важными, а формат сдачи отчёта больше не зависит от объёма (теперь
    # один универсальный отчёт, а не промежуточный/финальный). Вместо этого
    # прогресс отслеживается через progress_pct — реальный процент
    # выполнения, который предлагает ИИ и подтверждает бригадир.
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="tasks", verbose_name="Объект")
    phase = models.ForeignKey(Phase, on_delete=models.CASCADE, related_name="tasks", verbose_name="Этап")
    title = models.CharField(max_length=255, verbose_name="Название задачи")
    description = models.TextField(null=True, blank=True, verbose_name="Описание")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name="Статус")

    # НОВОЕ: последний ПОДТВЕРЖДЁННЫЙ бригадиром процент выполнения задачи
    # (не то, что предложил ИИ по последнему отчёту — а то, что бригадир
    # реально согласовал). При достижении 100 задача закрывается сама.
    progress_pct = models.IntegerField(default=0, verbose_name="Подтверждённый % выполнения")

    assignees = models.ManyToManyField(
        User,
        blank=True,
        related_name="tasks",
        verbose_name="Исполнители (Мастера)"
    )
    closed_by = models.ForeignKey(
        User, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name="closed_tasks", 
        verbose_name="Кто закрыл (Бригадир)"
    )
    
    created_at = models.DateTimeField(auto_now_add=True)

    # ИЗМЕНЕНО: раньше был один дедлайн, теперь ещё и плановое начало —
    # позволяет видеть не только "к какому сроку сдать", но и "когда должны
    # были начать", и отдельно напоминать, если работа ещё не началась.
    planned_start_at = models.DateTimeField(null=True, blank=True, verbose_name="Плановое начало работы")
    due_at = models.DateTimeField(null=True, blank=True, verbose_name="Срок сдачи (Дедлайн)")

    class Meta:
        verbose_name = "Задача"
        verbose_name_plural = "Задачи"

    def __str__(self):
        return f"{self.title} ({self.get_status_display()})"


# ==========================================
# 6. ОТЧЕТ О ВЫПОЛНЕННОЙ РАБОТЕ (WorkReport)
# ==========================================
class WorkReport(models.Model):
    # ИЗМЕНЕНО: убрали деление на промежуточный/финальный — теперь просто
    # один отчёт, а прогресс задачи отслеживается через процент выполнения
    # (ai_suggested_pct/confirmed_pct ниже), а не через тип отчёта.
    AI_STATUS_CHOICES = [
        ('ok', 'Проанализировано'),
        ('failed', 'Не удалось получить анализ'),
    ]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="reports", verbose_name="Объект")
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="reports", verbose_name="Задача")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reports", verbose_name="Мастер")

    text = models.TextField(verbose_name="Что было сделано")
    hours_spent = models.DecimalField(max_digits=8, decimal_places=1, verbose_name="Потрачено часов")
    blocker_flag = models.BooleanField(default=False, verbose_name="Есть ли проблема (блокер)")
    blocker_text = models.TextField(null=True, blank=True, verbose_name="Описание проблемы")
    # НОВОЕ: мастер сообщает, решил ли он проблему сам по ходу работы —
    # если нет, бригадир обязательно должен оставить комментарий-решение
    # при отправке на доработку.
    blocker_resolved = models.BooleanField(null=True, blank=True, verbose_name="Проблема решена мастером")
    blocker_resolution_text = models.TextField(null=True, blank=True, verbose_name="Как мастер решил проблему")

    # НОВОЕ: вердикт и статус ИИ-анализа фото — храним в базе, а не только
    # показываем один раз в чате, чтобы потом собрать в агрегированную
    # сводку по всей задаче.
    ai_verdict = models.TextField(null=True, blank=True, verbose_name="Вердикт ИИ")
    ai_status = models.CharField(max_length=10, choices=AI_STATUS_CHOICES, null=True, blank=True, verbose_name="Статус анализа ИИ")

    # НОВОЕ: процент выполнения задачи, который ПРЕДЛОЖИЛ ИИ по этому
    # конкретному отчёту (ориентир, не факт) — и то, что реально
    # ПОДТВЕРДИЛ бригадир (может отличаться от предложенного ИИ).
    ai_suggested_pct = models.IntegerField(null=True, blank=True, verbose_name="% предложенный ИИ")
    confirmed_pct = models.IntegerField(null=True, blank=True, verbose_name="% подтверждённый бригадиром")

    # НОВОЕ: текст не прошёл ИИ-проверку 2 раза подряд, но был пропущен
    # принудительно — бригадир должен обратить на него особое внимание.
    flagged_for_foreman = models.BooleanField(default=False, verbose_name="Требует внимания бригадира")

    # Помечается True, когда бригадир принял решение по отчёту (подтвердил
    # процент, отправил на доработку, или написал мастеру) — нужно, чтобы
    # структурированный раздел "Проверить отчеты" знал, что уже разобрано,
    # а что ещё ждёт внимания.
    acknowledged = models.BooleanField(default=False, verbose_name="Просмотрено бригадиром")

    submitted_at = models.DateTimeField(auto_now_add=True, verbose_name="Время отправки отчета")
    # НОВОЕ: мастер вручную указывает, когда реально начал и закончил
    # работу — отчёт мог быть отправлен сегодня, а работа сделана вчера.
    # submitted_at остаётся автоматической фиксацией момента отправки,
    # эти два поля — честное время самой работы, со слов мастера.
    work_started_at = models.DateTimeField(null=True, blank=True, verbose_name="Реальное начало работы (со слов мастера)")
    work_finished_at = models.DateTimeField(null=True, blank=True, verbose_name="Реальное окончание работы (со слов мастера)")

    class Meta:
        verbose_name = "Отчет о работе"
        verbose_name_plural = "Отчеты о работе"


class ReportProblem(models.Model):
    """
    НОВОЕ: мастер может указать НЕСКОЛЬКО проблем в одном отчёте, не одну.
    blocker_flag/blocker_text на самом WorkReport оставлены для обратной
    совместимости (первая проблема дублируется туда же), но реальный
    список — здесь.
    """
    report = models.ForeignKey(WorkReport, on_delete=models.CASCADE, related_name="problems", verbose_name="Отчёт")
    text = models.TextField(verbose_name="Описание проблемы")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Проблема в отчёте"
        verbose_name_plural = "Проблемы в отчётах"

    def __str__(self):
        return f"Проблема по отчёту #{self.report_id}: {self.text[:50]}"


# ==========================================
# НОВОЕ: ЗАМЕТКА БРИГАДИРА К ПРОМЕЖУТОЧНОМУ ОТЧЁТУ
# Отдельная модель, а не поле в WorkReport — бригадир технически может
# оставить больше одной заметки по одному отчёту со временем.
# ==========================================
class ForemanNote(models.Model):
    report = models.ForeignKey(WorkReport, on_delete=models.CASCADE, related_name="foreman_notes", verbose_name="Отчёт")
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name="foreman_notes", verbose_name="Бригадир")
    text = models.TextField(verbose_name="Текст сообщения")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Время")

    class Meta:
        verbose_name = "Заметка бригадира к отчёту"
        verbose_name_plural = "Заметки бригадира к отчётам"
        ordering = ['created_at']

    def __str__(self):
        return f"Заметка бригадира к отчёту #{self.report_id}"


# ==========================================
# 7. МЕДИА-АКТИВЫ / ФОТОГРАФИИ (MediaAsset)
# ==========================================
class MediaAsset(models.Model):
    report = models.ForeignKey(WorkReport, on_delete=models.CASCADE, related_name="assets", verbose_name="Отчет")
    telegram_file_id = models.CharField(max_length=255, verbose_name="Telegram File ID")
    # НОВОЕ: реальный файл на нашем сервере — не зависит от того, будет ли
    # действовать telegram_file_id вечно (Telegram не даёт такой гарантии).
    image = models.ImageField(upload_to='reports/%Y/%m/', null=True, blank=True, verbose_name="Фото (файл)")
    uploaded_at = models.DateTimeField(auto_now_add=True, verbose_name="Время загрузки")

    class Meta:
        verbose_name = "Медиа-файл"
        verbose_name_plural = "Медиа-файлы"

    def __str__(self):
        return f"Фото #{self.id} к отчету #{self.report.id}"


# ==========================================
# 8. СИСТЕМА ОПОВЕЩЕНИЙ И ЭСКАЛАЦИЙ (Alert)
# ==========================================
class Alert(models.Model):
    ALERT_TYPES = [
        ('missed_report', 'Просрочен отчет'),
        ('blocker', 'Зафиксирован блокер (проблема)'),
        ('delay_risk', 'Риск отставания от графика'),
        ('overdue_payment', 'Просрочена оплата счёта'),   # НОВОЕ
        ('budget_risk', 'Риск превышения бюджета'),        # НОВОЕ
    ]
    ALERT_LEVELS = [
        (1, 'Уровень 1 (Бригадир)'),
        (2, 'Уровень 2 (Менеджер проектов)'),
        (3, 'Уровень 3 (Владелец бизнеса)'),
    ]
    STATUS_CHOICES = [
        ('active', 'Активно'),
        ('resolved', 'Решено'),
    ]
    
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="alerts", verbose_name="Объект")
    task = models.ForeignKey(Task, on_delete=models.CASCADE, null=True, blank=True, related_name="alerts", verbose_name="Задача")
    
    type = models.CharField(max_length=20, choices=ALERT_TYPES, verbose_name="Тип предупреждения")
    level = models.IntegerField(choices=ALERT_LEVELS, default=1, verbose_name="Уровень важности")
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='active', verbose_name="Статус")
    
    description = models.TextField(verbose_name="Описание инцидента")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Время возникновения")
    escalated_at = models.DateTimeField(null=True, blank=True, verbose_name="Время следующей эскалации")

    # НОВОЕ: кто решил проблему — для атрибуции в кабинете клиента.
    # Может остаться пустым, если проблема закрылась автоматически (например,
    # рабочий просто сдал отчёт, и check_escalations.py сам погасил алерт).
    resolved_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="resolved_alerts", verbose_name="Кто решил"
    )

    class Meta:
        verbose_name = "Предупреждение (Алерт)"
        verbose_name_plural = "Предупреждения (Алерты)"

    def __str__(self):
        return f"[{self.get_type_display()}] Уровень {self.level} - {self.project.name}"

# ==========================================
# 10. РАСХОД / ПОСТАВКА МАТЕРИАЛОВ (MaterialConsumption)
# ==========================================
class MaterialConsumption(models.Model):
    RECORD_TYPE_CHOICES = [
        ('consumption', 'Списание (расход рабочим)'),
        ('delivery', 'Поставка (приход, фиксирует прораб)'),
    ]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="material_consumptions", verbose_name="Объект")
    # ИЗМЕНЕНО: task теперь необязателен — поставка материала (приход от
    # поставщика) прорабом не всегда привязана к конкретной задаче.
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="material_consumptions",
        verbose_name="Задача", null=True, blank=True
    )
    # НОВОЕ: прямая связь с этапом — если конкретная задача не выбрана
    # (например, расход общий по этапу), расход всё равно должен быть
    # привязан хотя бы к этапу, а не "висеть в воздухе" без всякого
    # контекста в разделе "Бюджет".
    phase = models.ForeignKey(
        Phase, on_delete=models.SET_NULL, related_name="material_consumptions",
        verbose_name="Этап (если задача не указана)", null=True, blank=True
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="material_consumptions", verbose_name="Кто внёс запись")

    # НОВОЕ: поставщик — используется только для record_type='delivery'.
    # Та же таблица Supplier, что видит бухгалтер (см. класс ниже в этом же
    # файле, поэтому ссылка строкой) — это даёт возможность сверки поставки
    # со счётом бухгалтера позже (одна и та же сущность поставщика в базе).
    supplier = models.ForeignKey(
        'Supplier', on_delete=models.SET_NULL, null=True, blank=True,
        related_name="deliveries", verbose_name="Поставщик (для прихода)"
    )

    # ИЗМЕНЕНО: тип записи — расход (как было, рабочий в отчёте) или
    # приход/поставка (новое — прораб принимает материалы на объект).
    record_type = models.CharField(max_length=20, choices=RECORD_TYPE_CHOICES, default='consumption', verbose_name="Тип записи")

    material_name = models.CharField(max_length=255, verbose_name="Название материала")
    quantity = models.CharField(max_length=100, verbose_name="Количество")
    # НОВОЕ: цена — чтобы расходы мастера реально складывались в бюджет
    # объекта (раньше было просто текстом, невозможно посчитать в деньгах).
    price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, verbose_name="Цена (BYN)")
    telegram_file_id = models.CharField(max_length=255, null=True, blank=True, verbose_name="Фото накладной/товара (Telegram ID)")
    photo_image = models.ImageField(upload_to='materials/%Y/%m/', null=True, blank=True, verbose_name="Фото накладной/товара (файл)")
    # НОВОЕ: PDF/Excel/Word чек не пройдёт валидацию ImageField (это не
    # картинка) — отдельное поле для любых документов, не только фото.
    document_file = models.FileField(upload_to='materials/documents/%Y/%m/', null=True, blank=True, verbose_name="Документ чека (PDF/Excel/Word)")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Время списания/поставки")

    class Meta:
        verbose_name = "Расход/поставка материала"
        verbose_name_plural = "Расход/поставка материалов"

    def __str__(self):
        return f"[{self.get_record_type_display()}] {self.material_name}: {self.quantity} на объекте {self.project.name}"
    

# ==========================================
# 11. ПОСТАВЩИК / КОНТРАГЕНТ (Supplier)
# ==========================================
class Supplier(models.Model):
    name = models.CharField(max_length=255, verbose_name="Название поставщика")
    legal_id = models.CharField(max_length=50, null=True, blank=True, verbose_name="УНН/ИНН")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Поставщик"
        verbose_name_plural = "Поставщики"

    def __str__(self):
        return self.name


# ==========================================
# 12. ПЕРВИЧНЫЙ ДОКУМЕНТ / СЧЕТ (Invoice)
# ==========================================
class Invoice(models.Model):
    STATUS_CHOICES = [
        ('draft', 'Черновик (ИИ)'),
        ('verified', 'Проверен бухгалтером'),
        ('pending_owner', 'Ждёт согласования владельца'),
        ('approved_for_payment', 'Одобрен к оплате'),
        ('paid', 'Оплачен'),
        ('disputed', 'Спорный / Ошибка'),
    ]
    
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="invoices", verbose_name="Объект")
    phases = models.ManyToManyField(Phase, blank=True, related_name="invoices", verbose_name="Этапы")
    supplier = models.ForeignKey(Supplier, on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices", verbose_name="Поставщик")
    
    doc_no = models.CharField(max_length=100, null=True, blank=True, verbose_name="Номер документа")
    doc_date = models.DateField(null=True, blank=True, verbose_name="Дата документа")
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Сумма (BYN)")
    
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='draft', verbose_name="Статус оплаты")
    telegram_file_id = models.CharField(max_length=255, verbose_name="Telegram File ID документа")
    # ИСПРАВЛЕНО: было ImageField — но бухгалтер может прислать счёт и как
    # PDF, не только фото, а ImageField физически отказался бы сохранить
    # не-изображение. Нужен универсальный FileField.
    document_file = models.FileField(upload_to='invoices/%Y/%m/', null=True, blank=True, verbose_name="Скан/фото документа (файл)")

    # НОВОЕ: причина, по которой владелец пометил счёт спорным — чтобы
    # бухгалтер понимал, что именно исправлять, а не гадал.
    dispute_comment = models.TextField(null=True, blank=True, verbose_name="Комментарий владельца (спорный счёт)")

    # НОВОЕ: если это исправленная версия спорного счёта — ссылка на оригинал,
    # чтобы не терять историю (не правим старую запись, а создаём новую).
    corrected_from = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name="corrections", verbose_name="Исправление счёта №"
    )

    # НОВОЕ: когда счёт реально перешёл в "одобрен к оплате" — нужно для
    # проверки просрочки оплаты (см. check_escalations.py).
    approved_for_payment_at = models.DateTimeField(null=True, blank=True, verbose_name="Когда одобрен к оплате")
    
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Счет / Накладная"
        verbose_name_plural = "Счета и Накладные"

    def __str__(self):
        return f"Счет {self.doc_no or 'Б/Н'} от {self.supplier.name if self.supplier else 'Неизвестно'} на сумму {self.total_amount} BYN"


# ==========================================
# НОВОЕ: ПОЗИЦИИ СЧЁТА
# Раньше хранилась только общая сумма — теперь виден и состав закупки,
# что именно куплено, а не только итоговая цифра.
# ==========================================
class InvoiceItem(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="items", verbose_name="Счёт")
    name = models.CharField(max_length=255, verbose_name="Наименование")
    quantity = models.CharField(max_length=100, verbose_name="Количество")
    price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, verbose_name="Цена (BYN)")

    class Meta:
        verbose_name = "Позиция счёта"
        verbose_name_plural = "Позиции счёта"

    def __str__(self):
        return f"{self.name} — {self.quantity}"


# ==========================================
# ==========================================
# 13. ЗАГРУЖЕННАЯ СМЕТА КЛИЕНТА (SmetaUpload)
# ==========================================
class SmetaUpload(models.Model):
    """
    Файл сметы, загруженный клиентом или менеджером (через бота) для
    проверки ИИ. ИИ сам читает документ и сам анализирует цены — по
    своим знаниям и по нашей базе поставщиков (см. services/ai_service.py,
    analyze_smeta_document).

    raw_extracted_text хранится специально для того, чтобы человек мог
    вернуться и задать уточняющий вопрос по этой же смете позже, не
    загружая файл заново — ИИ отвечает, опираясь на уже сохранённый текст
    и предыдущий анализ.
    """
    STATUS_CHOICES = [
        ('pending', 'Ожидает анализа'),
        ('processing', 'Анализируется'),
        ('processed', 'Проанализирована'),
        ('failed', 'Не удалось разобрать файл'),
    ]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="smeta_uploads", verbose_name="Объект")
    uploaded_by = models.ForeignKey(User, on_delete=models.CASCADE, verbose_name="Кто загрузил")
    file = models.FileField(upload_to='smeta_uploads/%Y/%m/', null=True, blank=True, verbose_name="Файл сметы")
    original_name = models.CharField(max_length=255, blank=True, verbose_name="Исходное имя файла")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name="Статус")
    uploaded_at = models.DateTimeField(auto_now_add=True, verbose_name="Время загрузки")

    # НОВОЕ: итоговый текстовый разбор от ИИ + исходный текст сметы (для
    # продолжения диалога без повторной загрузки файла).
    analysis_summary = models.TextField(null=True, blank=True, verbose_name="Разбор от ИИ")
    raw_extracted_text = models.TextField(null=True, blank=True, verbose_name="Исходный текст сметы (для уточняющих вопросов)")
    analyzed_at = models.DateTimeField(null=True, blank=True, verbose_name="Когда проанализирована")
    # НОВОЕ: помним, что предложение "составить идеальную смету" уже
    # делалось — чтобы человек мог согласиться даже спустя время, просто
    # написав "составь мне смету", без повторного показа предложения.
    ideal_smeta_offered = models.BooleanField(default=False, verbose_name="Предложение составить идеальную смету было сделано")
    # НОВОЕ: сам сгенерированный файл "идеальной сметы" — чтобы в Mini App
    # можно было дать ссылку на скачивание (в боте файл просто отправляется
    # сообщением, тут нужно постоянное место хранения).
    ideal_smeta_file = models.FileField(upload_to='ideal_smeta/%Y/%m/', null=True, blank=True, verbose_name="Файл идеальной сметы")

    # Оставлено для обратной совместимости, реально не используется дальше —
    # позиции теперь хранятся отдельной моделью SmetaLineItem ниже.
    analysis_result = models.JSONField(null=True, blank=True, verbose_name="Результат анализа (устарело)")

    class Meta:
        verbose_name = "Загруженная смета"
        verbose_name_plural = "Загруженные сметы"
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"Смета «{self.original_name or self.file.name}» — {self.project.name} ({self.get_status_display()})"

# ==========================================
# НОВОЕ: КОММЕНТАРИЙ БРИГАДИРА К ЗАДАЧЕ
# Не привязан к конкретному отчёту (в отличие от ForemanNote) — это
# свободная заметка бригадира по задаче в целом, видимая исполнителям,
# необязательная функция.
# ==========================================
class TaskComment(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="comments", verbose_name="Задача")
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name="task_comments", verbose_name="Автор (бригадир)")
    text = models.TextField(verbose_name="Текст комментария")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Время")

    class Meta:
        verbose_name = "Комментарий бригадира к задаче"
        verbose_name_plural = "Комментарии бригадира к задачам"
        ordering = ['created_at']

    def __str__(self):
        return f"Комментарий к задаче #{self.task_id}"


# ==========================================
# НОВОЕ: ЖУРНАЛ НАПОМИНАНИЙ (для эскалации "рабочий → бригадир → менеджер")
# Нужен, чтобы фоновая проверка знала: уже отправляли мягкое напоминание
# рабочему по этой задаче, или ещё нет — и сколько времени прошло с тех пор.
# ==========================================
class ReminderLog(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="reminders", verbose_name="Задача")
    worker = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reminders_received", verbose_name="Кому напомнили")
    sent_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда отправлено")

    class Meta:
        verbose_name = "Напоминание мастеру"
        verbose_name_plural = "Напоминания мастерам"
        ordering = ['-sent_at']

    def __str__(self):
        return f"Напоминание {self.worker.first_name} по задаче #{self.task_id} — {self.sent_at:%d.%m %H:%M}"


# ==========================================
# НОВОЕ: ПОЗИЦИИ РАЗБОРА СМЕТЫ КЛИЕНТА
# Одна строка = одна позиция из загруженного файла сметы, с результатом
# сравнения (рынок / прайс поставщика). ИИ ничего здесь не считает —
# все числа посчитаны кодом заранее, ИИ только видит уже готовую таблицу.
# ==========================================
class SmetaLineItem(models.Model):
    upload = models.ForeignKey(SmetaUpload, on_delete=models.CASCADE, related_name="items", verbose_name="Смета")
    name = models.CharField(max_length=255, verbose_name="Наименование")
    quantity = models.CharField(max_length=100, blank=True, verbose_name="Количество")
    client_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, verbose_name="Цена в смете клиента")
    market_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, verbose_name="Найденная цена на рынке")
    supplier_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, verbose_name="Цена у наших поставщиков")
    diff_pct = models.FloatField(null=True, blank=True, verbose_name="Отклонение от рынка, %")
    note = models.CharField(max_length=255, blank=True, verbose_name="Примечание (напр. «не найдено на рынке»)")

    class Meta:
        verbose_name = "Позиция сметы (разбор)"
        verbose_name_plural = "Позиции сметы (разбор)"

    def __str__(self):
        return f"{self.name} — {self.client_price} BYN"


# ==========================================
# НОВОЕ: ПРАЙС-ЛИСТ ПОСТАВЩИКОВ (загружает бухгалтер)
# Компанейский справочник, не привязан к одному объекту — второй источник
# сравнения цен при анализе сметы клиента, наравне с открытым рынком.
# ==========================================
class SupplierPriceListUpload(models.Model):
    """
    НОВОЕ: сам факт загрузки прайс-листа (с реальным файлом) — отдельно от
    SupplierPriceEntry, потому что из одного файла получается много строк
    позиций, и дублировать файл в каждой из них не имеет смысла.
    """
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name="price_list_uploads", verbose_name="Поставщик")
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="Кто загрузил")
    file = models.FileField(upload_to='supplier_pricelists/%Y/%m/', null=True, blank=True, verbose_name="Файл прайс-листа")
    original_name = models.CharField(max_length=255, blank=True, verbose_name="Исходное имя файла")
    uploaded_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда загружено")

    class Meta:
        verbose_name = "Загрузка прайс-листа (файл)"
        verbose_name_plural = "Загрузки прайс-листов (файлы)"
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"{self.original_name or 'без имени'} — {self.supplier.name}"


class SupplierPriceEntry(models.Model):
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name="price_entries", verbose_name="Поставщик")
    material_name = models.CharField(max_length=255, verbose_name="Материал")
    price = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Цена (BYN)")
    unit = models.CharField(max_length=50, blank=True, verbose_name="Единица измерения")
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="Кто загрузил")
    source_file = models.CharField(max_length=255, blank=True, verbose_name="Из какого файла (имя)")
    # НОВОЕ: ссылка на реальный файл загрузки (может быть null для старых
    # записей, созданных до этой правки).
    source_upload = models.ForeignKey(
        SupplierPriceListUpload, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="entries", verbose_name="Загрузка (файл)"
    )
    uploaded_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда загружено")

    class Meta:
        verbose_name = "Цена поставщика (справочник)"
        verbose_name_plural = "Цены поставщиков (справочник)"
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"{self.material_name} — {self.price} BYN ({self.supplier.name})"


# ==========================================
# НОВОЕ: СООБЩЕНИЯ КЛИЕНТ → БРИГАДИР/МЕНЕДЖЕР
# Два входа с одной и той же моделью: контекстное (привязано к конкретной
# проблеме через related_alert) и общее (клиент сам выбирает получателя).
# ==========================================
class ClientMessage(models.Model):
    TARGET_ROLE_CHOICES = [
        ('foreman', 'Бригадиру'),
        ('manager', 'Менеджеру'),
    ]
    STATUS_CHOICES = [
        ('unread', 'Не прочитано'),
        ('read', 'Прочитано'),
        ('replied', 'Есть ответ'),
    ]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="client_messages", verbose_name="Объект")
    client = models.ForeignKey(User, on_delete=models.CASCADE, related_name="sent_messages", verbose_name="Клиент (отправитель)")
    target_role = models.CharField(max_length=10, choices=TARGET_ROLE_CHOICES, blank=True, verbose_name="Кому адресовано (роль)")
    # НОВОЕ: адресация конкретному человеку (вкладка "Команда") — не только
    # роли. Если заполнено — это приоритет над target_role.
    target_user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="received_client_messages", verbose_name="Кому адресовано (конкретный человек)"
    )
    related_alert = models.ForeignKey(
        Alert, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="client_messages", verbose_name="Привязано к проблеме (если контекстное)"
    )
    text = models.TextField(verbose_name="Текст сообщения")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='unread', verbose_name="Статус")
    # НОВОЕ: ответ сотрудника клиенту — простая переписка в один ответ на
    # сообщение (если нужен более длинный диалог, клиент просто пишет
    # новое сообщение той же кнопкой).
    reply_text = models.TextField(null=True, blank=True, verbose_name="Ответ сотрудника")
    replied_at = models.DateTimeField(null=True, blank=True, verbose_name="Когда ответили")
    replied_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="replied_client_messages", verbose_name="Кто ответил"
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда отправлено")

    reply_text = models.TextField(null=True, blank=True, verbose_name="Текст ответа")
    replied_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="message_replies", verbose_name="Кто ответил"
    )
    replied_at = models.DateTimeField(null=True, blank=True, verbose_name="Когда ответили")

    class Meta:
        verbose_name = "Сообщение клиента"
        verbose_name_plural = "Сообщения клиентов"
        ordering = ['-created_at']

    def __str__(self):
        return f"От {self.client.first_name} ({self.get_target_role_display()}) — {self.project.name}"


# =========================================================================
# НОВОЕ: ВЕРИФИКАЦИЯ СОТРУДНИКОВ — мастер, бригадир, технадзор, бухгалтер,
# менеджер должны заполнить анкету и получить одобрение менеджера, прежде
# чем получат доступ к функциям своей роли. Не касается client/owner.
# =========================================================================
class UserVerification(models.Model):
    STATUS_CHOICES = [
        ('pending', 'На рассмотрении'),
        ('approved', 'Одобрено'),
        ('rejected', 'Отклонено'),
    ]
    # Класс мастерства — только для ролей, где реально имеет смысл (мастер,
    # бригадир, технадзор). У бухгалтера/менеджера остаётся пустым.
    SKILL_CLASS_CHOICES = [
        ('A', 'A — начальный (менее 2 лет опыта)'),
        ('B', 'B — средний (2–5 лет опыта)'),
        ('C', 'C — высокий (более 5 лет опыта)'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="verification", verbose_name="Пользователь")

    # НОВОЕ: срок действия договора с этим сотрудником — для сводки "кто не
    # выполнил свою работу" в кабинете клиента (если срок договора истёк, а
    # у человека ещё есть незакрытые задачи — это отдельный тревожный сигнал,
    # не то же самое, что просто просроченная задача).
    contract_end_date = models.DateField(null=True, blank=True, verbose_name="Дата окончания договора")

    full_name = models.CharField(max_length=255, verbose_name="ФИО")
    photo_file_id = models.CharField(max_length=255, blank=True, verbose_name="Фото для карточки (Telegram ID)")
    photo_image = models.ImageField(upload_to='verification/profile/%Y/%m/', null=True, blank=True, verbose_name="Фото для карточки (файл)")
    address = models.CharField(max_length=500, verbose_name="Адрес по прописке")
    tax_number = models.CharField(max_length=100, blank=True, verbose_name="Налоговый номер (если есть)")
    education = models.TextField(verbose_name="Образование")
    experience_years = models.PositiveIntegerField(verbose_name="Опыт работы, лет")

    # Фото документа — ИИ проверяет только "похоже ли это на документ",
    # не подлинность (см. ai_service.py, check_document_photo).
    passport_photo_file_id = models.CharField(max_length=255, verbose_name="Фото документа (Telegram ID)")
    passport_image = models.ImageField(upload_to='verification/passport/%Y/%m/', null=True, blank=True, verbose_name="Фото документа (файл)")
    passport_ai_check_passed = models.BooleanField(null=True, blank=True, verbose_name="ИИ: похоже на документ")
    passport_ai_check_note = models.CharField(max_length=255, blank=True, verbose_name="Комментарий ИИ по документу")

    skill_class = models.CharField(max_length=1, choices=SKILL_CLASS_CHOICES, blank=True, verbose_name="Класс мастерства")

    consent_given = models.BooleanField(default=False, verbose_name="Согласие на хранение данных")

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name="Статус проверки")
    reviewed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="reviewed_verifications", verbose_name="Кто проверил"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True, verbose_name="Когда проверено")
    rejection_reason = models.TextField(blank=True, verbose_name="Причина отклонения")

    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда подана анкета")

    class Meta:
        verbose_name = "Анкета верификации"
        verbose_name_plural = "Анкеты верификации"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.full_name} ({self.user.get_role_display()}) — {self.get_status_display()}"


class VerificationWorkPhoto(models.Model):
    """До 10 фото прошлых работ — необязательно, но рекомендуется. Только
    для ролей, где это имеет смысл (мастер, бригадир, технадзор)."""
    verification = models.ForeignKey(UserVerification, on_delete=models.CASCADE, related_name="work_photos", verbose_name="Анкета")
    telegram_file_id = models.CharField(max_length=255, verbose_name="Telegram File ID")
    image = models.ImageField(upload_to='verification/work/%Y/%m/', null=True, blank=True, verbose_name="Фото (файл)")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Фото прошлой работы (анкета)"
        verbose_name_plural = "Фото прошлых работ (анкеты)"


# =========================================================================
# НОВОЕ: ОЦЕНКА СОТРУДНИКА — ставит клиент или менеджер, накапливается в
# карточке "Команда". Доступна в любой момент из кабинета (не привязана
# жёстко к конкретному событию вроде закрытия этапа).
# =========================================================================
class StaffRating(models.Model):
    RATER_ROLE_CHOICES = [
        ('client', 'Клиент'),
        ('manager', 'Менеджер'),
    ]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="staff_ratings", verbose_name="Объект")
    rater = models.ForeignKey(User, on_delete=models.CASCADE, related_name="given_ratings", verbose_name="Кто оценил")
    rater_role = models.CharField(max_length=10, choices=RATER_ROLE_CHOICES, verbose_name="Роль оценившего")
    ratee = models.ForeignKey(User, on_delete=models.CASCADE, related_name="received_ratings", verbose_name="Кого оценили")

    score = models.PositiveSmallIntegerField(verbose_name="Оценка (1-5)")
    comment = models.TextField(blank=True, verbose_name="Комментарий")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Оценка сотрудника"
        verbose_name_plural = "Оценки сотрудников"
        ordering = ['-created_at']
        # Один и тот же человек не может оценить одного и того же
        # сотрудника дважды по одному объекту — повторная оценка обновляет
        # существующую, не плодит дубли (см. update_or_create в views.py).
        constraints = [
            models.UniqueConstraint(fields=['project', 'rater', 'ratee'], name='unique_rating_per_project')
        ]

    def __str__(self):
        return f"{self.rater.first_name} → {self.ratee.first_name}: {self.score}/5"


# =========================================================================
# НОВОЕ: ДОГОВОРЫ И ДОКУМЕНТЫ ПО ЗАКУПКАМ — раздел "Бюджет" у клиента.
# Прикрепляется либо к счёту (Invoice), либо к расходу (MaterialConsumption)
# — можно несколько файлов на одну закупку (договор + фото + другой документ).
# =========================================================================
class PurchaseDocument(models.Model):
    DOC_TYPE_CHOICES = [
        ('contract', 'Договор'),
        ('photo', 'Фото'),
        ('other', 'Другой документ'),
    ]
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, null=True, blank=True, related_name="documents", verbose_name="Счёт")
    material_consumption = models.ForeignKey(MaterialConsumption, on_delete=models.CASCADE, null=True, blank=True, related_name="documents", verbose_name="Расход")
    doc_type = models.CharField(max_length=20, choices=DOC_TYPE_CHOICES, default='other', verbose_name="Тип документа")
    file = models.FileField(upload_to='purchase_documents/%Y/%m/', verbose_name="Файл")
    original_name = models.CharField(max_length=255, blank=True, verbose_name="Исходное имя файла")
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="Кто загрузил")
    uploaded_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда загружено")

    class Meta:
        verbose_name = "Документ по закупке"
        verbose_name_plural = "Документы по закупкам"
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"{self.get_doc_type_display()} — {self.original_name or 'без имени'}"


# =========================================================================
# НОВОЕ: ПРОВЕРКА ДОГОВОРА СОТРУДНИКА ЧЕРЕЗ ИИ — вкладка "Команда".
# ВАЖНО: это НЕ юридическая проверка подлинности (ИИ не может гарантировать
# это) — только базовая, честная проверка "похоже ли это на настоящий
# трудовой договор" (формат, наличие подписей/дат/печатей). Итоговое
# решение всегда за человеком.
# =========================================================================
class EmployeeContractCheck(models.Model):
    employee = models.ForeignKey(User, on_delete=models.CASCADE, related_name="contract_checks", verbose_name="Сотрудник")
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="uploaded_contract_checks", verbose_name="Кто загрузил")
    file = models.FileField(upload_to='contract_checks/%Y/%m/', verbose_name="Файл договора")
    looks_legitimate = models.BooleanField(null=True, blank=True, verbose_name="ИИ: похоже на настоящий документ")
    ai_note = models.TextField(blank=True, verbose_name="Комментарий ИИ")
    uploaded_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда загружено")

    class Meta:
        verbose_name = "Проверка договора сотрудника"
        verbose_name_plural = "Проверки договоров сотрудников"
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"Договор {self.employee.first_name} — {'похож на настоящий' if self.looks_legitimate else 'требует внимания'}"


# =========================================================================
# НОВОЕ: ПОСТОЯННАЯ ИСТОРИЯ ЧАТА С ИИ — раньше хранилась только в
# localStorage браузера (не по-настоящему на сервере, терялась при смене
# устройства) и, что важнее, сам ИИ НЕ получал прошлые сообщения при
# новом вопросе — реальной памяти не было вообще, только визуальная
# иллюзия истории на экране. Теперь и хранение, и передача контекста ИИ —
# по-настоящему.
# =========================================================================
class ClientAiChatMessage(models.Model):
    ROLE_CHOICES = [
        ('user', 'Пользователь'),
        ('ai', 'ИИ'),
    ]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="ai_chat_messages", verbose_name="Объект")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="ai_chat_messages", verbose_name="Пользователь (клиент/менеджер)")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, verbose_name="Роль сообщения")
    text = models.TextField(verbose_name="Текст")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда")

    class Meta:
        verbose_name = "Сообщение ИИ-чата"
        verbose_name_plural = "Сообщения ИИ-чата"
        ordering = ['created_at']


# =========================================================================
# НОВОЕ: РАЗДЕЛЕНИЕ В АДМИНКЕ — материалы, которые списывает мастер (без
# цены), и расходы, которые вводит бухгалтер (с ценой), физически лежат в
# одной таблице MaterialConsumption (цена — единственное, что их отличает
# технически), но в админке это две РАЗНЫЕ, не связанные по смыслу вещи —
# неудобно смотреть их вперемешку. Через proxy-модели показываем их как
# два отдельных раздела в админке, не меняя саму базу данных и не трогая
# кабинет клиента ("Бюджет") — там они как и раньше показываются вместе.
# =========================================================================
class WorkerMaterialConsumption(MaterialConsumption):
    class Meta:
        proxy = True
        verbose_name = "Материал (списание мастера)"
        verbose_name_plural = "Материалы (списания мастеров)"


class AccountantExpense(MaterialConsumption):
    class Meta:
        proxy = True
        verbose_name = "Расход (внесён бухгалтером)"
        verbose_name_plural = "Расходы (внесены бухгалтером)"


# =========================================================================
# НОВОЕ: ПЕРЕПИСКА ПО СМЕТЕ В MINI APP — та же логика, что у бота (промпт,
# принцип общения, живой веб-поиск, предложение "идеальной сметы"), но
# доступна прямо в кабинете клиента как отдельная вкладка-чат. История
# сохраняется по-настоящему (не localStorage) — ИИ видит весь прошлый
# разговор, включая предыдущие загруженные сметы этого клиента по объекту.
# =========================================================================
class SmetaChatMessage(models.Model):
    ROLE_CHOICES = [
        ('user', 'Пользователь'),
        ('ai', 'ИИ'),
    ]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="smeta_chat_messages", verbose_name="Объект")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="smeta_chat_messages", verbose_name="Пользователь")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, verbose_name="Роль сообщения")
    text = models.TextField(verbose_name="Текст")
    file_name = models.CharField(max_length=255, blank=True, verbose_name="Имя файла (если это была загрузка сметы)")
    # НОВОЕ: ссылка на сгенерированный файл "идеальной сметы" — чтобы кнопка
    # скачивания оставалась в истории даже после перезагрузки страницы,
    # не только в текущей сессии в браузере.
    attached_file_url = models.URLField(max_length=500, blank=True, verbose_name="Ссылка на прикреплённый файл")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда")

    class Meta:
        verbose_name = "Сообщение чата по смете"
        verbose_name_plural = "Сообщения чата по смете"
        ordering = ['created_at']


# =========================================================================
# НОВОЕ: ПОЛНОЦЕННАЯ ПЕРЕПИСКА КЛИЕНТ ↔ СОТРУДНИК — раньше ClientMessage
# поддерживал только "одно сообщение клиента + один ответ сотрудника", что
# не давало вести настоящий диалог. Теперь это обычный тред сообщений,
# определяется парой (объект, клиент, сотрудник) — не важно, из какого
# раздела кабинета его открыли ("Готовность" или "Команда"), это один и
# тот же тред. Каждая запись — ОДНО сообщение от ОДНОГО автора (либо
# клиент, либо сотрудник), в хронологическом порядке.
# =========================================================================
class StaffChatMessage(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="staff_chat_messages", verbose_name="Объект")
    client = models.ForeignKey(User, on_delete=models.CASCADE, related_name="staff_chat_as_client", verbose_name="Клиент (сторона треда)")
    staff = models.ForeignKey(User, on_delete=models.CASCADE, related_name="staff_chat_as_staff", verbose_name="Сотрудник (сторона треда)")
    sender = models.ForeignKey(User, on_delete=models.CASCADE, related_name="staff_chat_sent", verbose_name="Кто реально отправил это сообщение")
    text = models.TextField(verbose_name="Текст")
    is_read = models.BooleanField(default=False, verbose_name="Прочитано получателем")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Когда")

    class Meta:
        verbose_name = "Сообщение переписки клиент-сотрудник"
        verbose_name_plural = "Сообщения переписки клиент-сотрудник"
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['project', 'client', 'staff']),
        ]


class ManagerChatMessage(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="manager_chat_messages")
    role = models.CharField(max_length=10)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


MAINTENANCE_SERVICE_CHOICES = [
    ('cleaning', 'Уборка'),
    ('sewage', 'Канализация'),
    ('lawn_snow', 'Стрижка газона / уборка снега'),
    ('trash', 'Вывоз мусора'),
    ('emergency', 'Экстренный мастер'),
    ('equipment', 'Обслуживание техники и оборудования'),
    ('utilities', 'Обслуживание коммуникаций (сантехника/электрика)'),
    ('minor_repair', 'Небольшой ремонт'),
]


class MaintenanceServiceSelection(models.Model):
    """
    Клиент выбирает, какие виды обслуживания хочет подключить — но
    активными они становятся только после одобрения менеджером. Клиент
    видит ВСЕ возможные виды, но реально работать с объектом смогут только
    те, что менеджер одобрил.
    """
    STATUS_CHOICES = [
        ('requested', 'Запрошено клиентом'),
        ('approved', 'Одобрено менеджером'),
        ('declined', 'Отклонено менеджером'),
    ]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="maintenance_selections", verbose_name="Объект")
    client = models.ForeignKey(User, on_delete=models.CASCADE, related_name="maintenance_selections", verbose_name="Клиент")
    service_type = models.CharField(max_length=20, choices=MAINTENANCE_SERVICE_CHOICES, verbose_name="Вид обслуживания")
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='requested', verbose_name="Статус")
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Выбор вида обслуживания"
        verbose_name_plural = "Выбор видов обслуживания (клиенты)"
        unique_together = ('project', 'client', 'service_type')
        ordering = ['-requested_at']

    def __str__(self):
        return f"{self.get_service_type_display()} — {self.project.name} ({self.get_status_display()})"


class MaintenanceTask(models.Model):
    """
    Реальная задача по обслуживанию — заводит менеджер, когда клиенту
    одобрен нужный вид обслуживания. Похоже на обычную Task, но намеренно
    отдельная модель — чтобы ничего не задеть в существующей логике
    задач/этапов стройки.
    """
    STATUS_CHOICES = [
        ('pending', 'Назначена'),
        ('in_progress', 'В работе'),
        ('done', 'Выполнена'),
        ('problem', 'Просрочена / проблема'),
    ]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="maintenance_tasks", verbose_name="Объект")
    service_types = models.CharField(max_length=255, verbose_name="Виды обслуживания (через запятую)")
    title = models.CharField(max_length=255, verbose_name="Что нужно сделать")
    description = models.TextField(blank=True, verbose_name="Подробности")
    assignees = models.ManyToManyField(User, related_name="maintenance_tasks", verbose_name="Исполнители")
    due_at = models.DateTimeField(verbose_name="Срок выполнения")
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='pending', verbose_name="Статус")
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="created_maintenance_tasks", verbose_name="Создал")
    created_at = models.DateTimeField(auto_now_add=True)
    reminder_sent = models.BooleanField(default=False, verbose_name="Напоминание отправлено")
    problem_notified = models.BooleanField(default=False, verbose_name="Менеджер уведомлён о просрочке")

    class Meta:
        verbose_name = "Задача по обслуживанию"
        verbose_name_plural = "Задачи по обслуживанию"
        ordering = ['-created_at']

    def get_service_types_display(self):
        labels = dict(MAINTENANCE_SERVICE_CHOICES)
        return ", ".join(labels.get(s.strip(), s.strip()) for s in self.service_types.split(",") if s.strip())

    def __str__(self):
        return f"{self.title} — {self.project.name}"


class MaintenanceReport(models.Model):
    """
    Фотоотчёт по задаче обслуживания — обязателен для сдачи задачи
    (по аналогии с фотоотчётами по обычным задачам, но отдельно, чтобы
    не завязываться на существующую модель WorkReport).
    """
    task = models.ForeignKey(MaintenanceTask, on_delete=models.CASCADE, related_name="reports", verbose_name="Задача")
    worker = models.ForeignKey(User, on_delete=models.CASCADE, related_name="maintenance_reports", verbose_name="Исполнитель")
    photo = models.ImageField(upload_to='maintenance/reports/%Y/%m/', verbose_name="Фото выполненной работы")
    comment = models.TextField(blank=True, verbose_name="Комментарий исполнителя")
    submitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Фотоотчёт по обслуживанию"
        verbose_name_plural = "Фотоотчёты по обслуживанию"
        ordering = ['-submitted_at']

    def __str__(self):
        return f"Отчёт по «{self.task.title}» от {self.worker.first_name}"

