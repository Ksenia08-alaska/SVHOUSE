"""
Общий движок фоновых проверок (эскалация).

ВАЖНО: это НЕ функция конкретной роли — это сквозной механизм, нужный
сразу нескольким ролям (сейчас: рабочий → бригадир → менеджер по
просроченным отчётам; позже сюда же добавятся просрочка оплаты у
бухгалтера, риск превышения бюджета и т.д. — без переделки основы,
просто новые правила внутри той же команды).

Запускать по расписанию, например через cron каждый час:
    0 * * * * cd /var/www/sv_house_bot && venv/bin/python manage.py check_escalations

Никакого ИИ здесь нет и не должно быть — чистая логика по датам/времени.
"""
from django.core.management.base import BaseCommand
from django.utils import timezone
from datetime import timedelta

from core.models import Task, WorkReport, Alert, ReminderLog, ProjectMember
from config import BOT_TOKEN
from aiogram import Bot
import asyncio


# ИЗМЕНЕНО: раньше зависело от приоритета задачи (убрали — все задачи
# считаются равнозначными). Теперь один общий интервал для всех.
# Через сколько часов БЕЗДЕЙСТВИЯ (без отчёта) отправляем мастеру первое
# мягкое напоминание.
REMINDER_AFTER_HOURS = 20

# Через сколько часов ПОСЛЕ напоминания, если отчёта всё ещё нет —
# эскалируем бригадиру (создаём Alert уровня 1).
ESCALATE_TO_FOREMAN_AFTER_HOURS = 12

# Через сколько часов после создания алерта уровня 1, если бригадир не
# отреагировал (алерт всё ещё активен) — эскалируем менеджеру (уровень 2).
ESCALATE_TO_MANAGER_AFTER_HOURS = 24

# НОВОЕ: через сколько дней после "одобрен к оплате", если счёт всё ещё не
# оплачен — считаем оплату просроченной и уведомляем бухгалтера.
OVERDUE_PAYMENT_AFTER_DAYS = 5

# НОВОЕ: при каком проценте использования бюджета объекта поднимаем алерт
# риска превышения (0.9 = 90%).
BUDGET_RISK_THRESHOLD = 0.9

# НОВОЕ: за сколько часов до срока напоминать исполнителю по задаче
# обслуживания, если фотоотчёт ещё не сдан.
MAINTENANCE_REMINDER_BEFORE_HOURS = 3



class Command(BaseCommand):
    help = "Проверка просроченных отчётов и эскалация рабочий → бригадир → менеджер"

    def handle(self, *args, **options):
        asyncio.run(self._run())

    async def _run(self):
        from core.models import User

        bot = Bot(token=BOT_TOKEN)
        now = timezone.now()

        try:
            async for task in Task.objects.filter(status="in_progress").select_related('project').prefetch_related('assignees'):
                async for worker in task.assignees.all():
                    await self._check_worker_task(bot, task, worker, now)

            await self._check_foreman_escalations(bot, now)
            await self._check_overdue_payments(bot, now)
            await self._check_budget_risk(bot, now)
            await self._check_maintenance_reminders(bot, now)
            await self._check_maintenance_overdue(bot, now)
        finally:
            await bot.session.close()

    async def _check_worker_task(self, bot: Bot, task: Task, worker, now):
        last_report = await WorkReport.objects.filter(task=task, user=worker).order_by('-submitted_at').afirst()
        reported_today = last_report and last_report.submitted_at.date() == now.date()

        if reported_today:
            return  # правило ежедневной видимости соблюдено, всё в порядке

        last_reminder = await ReminderLog.objects.filter(task=task, worker=worker).order_by('-sent_at').afirst()
        remind_threshold = REMINDER_AFTER_HOURS
        escalate_threshold = ESCALATE_TO_FOREMAN_AFTER_HOURS

        if not last_reminder:
            # Ещё ни разу не напоминали — смотрим, сколько прошло с начала работы
            # (или с последнего отчёта, если он был не сегодня).
            reference_time = last_report.submitted_at if last_report else task.created_at
            if (now - reference_time).total_seconds() >= remind_threshold * 3600:
                await self._send_soft_reminder(bot, task, worker)
            return

        hours_since_reminder = (now - last_reminder.sent_at).total_seconds() / 3600
        if hours_since_reminder >= escalate_threshold:
            await self._escalate_to_foreman(bot, task, worker)

    async def _send_soft_reminder(self, bot: Bot, task: Task, worker):
        await ReminderLog.objects.acreate(task=task, worker=worker)
        if not worker.telegram_user_id:
            return
        try:
            await bot.send_message(
                chat_id=worker.telegram_user_id,
                text=f"👋 Как продвигается задача «{task.title}»? Не забудьте сдать отчёт за сегодня."
            )
        except Exception as e:
            print(f"[Escalation] Не удалось напомнить рабочему {worker.id}: {e}")

    async def _escalate_to_foreman(self, bot: Bot, task: Task, worker):
        # Один активный алерт на задачу (не дублируем, если уже есть)
        existing = await Alert.objects.filter(task=task, type="missed_report", status="active").afirst()
        if existing:
            return

        alert = await Alert.objects.acreate(
            project=task.project,
            task=task,
            type="missed_report",
            level=1,
            description=f"Рабочий {worker.first_name} не сдаёт отчёт по задаче «{task.title}» больше суток.",
            escalated_at=timezone.now() + timedelta(hours=ESCALATE_TO_MANAGER_AFTER_HOURS),
        )

        async for member in ProjectMember.objects.filter(project=task.project, user__role="foreman").select_related('user'):
            foreman = member.user
            if foreman.telegram_user_id:
                try:
                    await bot.send_message(
                        chat_id=foreman.telegram_user_id,
                        text=f"⚠️ {alert.description}"
                    )
                except Exception as e:
                    print(f"[Escalation] Не удалось уведомить бригадира {foreman.id}: {e}")

    async def _check_foreman_escalations(self, bot: Bot, now):
        """Алерты уровня 1, которые всё ещё активны дольше отведённого
        времени — поднимаем менеджеру (уровень 2)."""
        async for alert in Alert.objects.filter(status="active", level=1, escalated_at__lte=now).select_related('project', 'task'):
            alert.level = 2
            alert.escalated_at = None
            await alert.asave()

            from core.models import User
            async for manager in User.objects.filter(role__in=["manager", "owner"]):
                if manager.telegram_user_id:
                    try:
                        await bot.send_message(
                            chat_id=manager.telegram_user_id,
                            text=(
                                f"🚨 Бригадир не отреагировал вовремя.\n\n"
                                f"Объект: {alert.project.name}\n"
                                f"{alert.description}"
                            )
                        )
                    except Exception as e:
                        print(f"[Escalation] Не удалось уведомить менеджера {manager.id}: {e}")

    async def _check_overdue_payments(self, bot: Bot, now):
        """Счета в статусе 'approved_for_payment' дольше отведённого срока —
        считаем оплату просроченной. Чистая логика по датам, без ИИ."""
        from core.models import Invoice, User
        from datetime import timedelta

        threshold_date = now - timedelta(days=OVERDUE_PAYMENT_AFTER_DAYS)

        async for invoice in Invoice.objects.filter(
            status="approved_for_payment",
            approved_for_payment_at__lte=threshold_date
        ).select_related('project', 'supplier'):

            existing = await Alert.objects.filter(
                project=invoice.project, type="overdue_payment", status="active",
                description__contains=f"№{invoice.id}"
            ).afirst()
            if existing:
                continue

            await Alert.objects.acreate(
                project=invoice.project,
                type="overdue_payment",
                level=1,
                description=(
                    f"Счёт №{invoice.id} ({invoice.supplier.name if invoice.supplier else '?'}, "
                    f"{invoice.total_amount} BYN) одобрен к оплате больше {OVERDUE_PAYMENT_AFTER_DAYS} дней "
                    f"назад и всё ещё не оплачен."
                ),
            )

            async for accountant in User.objects.filter(role="accountant"):
                if accountant.telegram_user_id:
                    try:
                        await bot.send_message(
                            chat_id=accountant.telegram_user_id,
                            text=(
                                f"⚠️ Просроченная оплата — {invoice.project.name}\n"
                                f"Счёт №{invoice.id}, {invoice.total_amount} BYN — пора оплатить "
                                f"(«💳 Счета к оплате»)."
                            )
                        )
                    except Exception as e:
                        print(f"[Escalation] Не удалось уведомить бухгалтера {accountant.id}: {e}")

    async def _check_budget_risk(self, bot: Bot, now):
        """Если сумма одобренных/оплаченных счетов приближается к бюджету
        объекта — уведомляем менеджера/владельца. Чистая логика, без ИИ."""
        from core.models import Invoice, Project, User
        from django.db.models import Sum

        async for project in Project.objects.filter(status="active"):
            if not project.budget_total:
                continue

            spent_agg = await Invoice.objects.filter(
                project=project, status__in=["verified", "approved_for_payment", "paid"]
            ).aaggregate(Sum("total_amount"))
            spent = spent_agg["total_amount__sum"] or 0

            ratio = float(spent) / float(project.budget_total)
            if ratio < BUDGET_RISK_THRESHOLD:
                continue

            existing = await Alert.objects.filter(
                project=project, type="budget_risk", status="active"
            ).afirst()
            if existing:
                continue

            await Alert.objects.acreate(
                project=project,
                type="budget_risk",
                level=2,
                description=(
                    f"Потрачено {spent:.0f} из {project.budget_total} BYN "
                    f"({ratio*100:.0f}% бюджета) — риск превышения."
                ),
            )

            async for user in User.objects.filter(role__in=["manager", "owner"]):
                if user.telegram_user_id:
                    try:
                        await bot.send_message(
                            chat_id=user.telegram_user_id,
                            text=(
                                f"🚨 Риск превышения бюджета — {project.name}\n"
                                f"Потрачено {spent:.0f} из {project.budget_total} BYN ({ratio*100:.0f}%)."
                            )
                        )
                    except Exception as e:
                        print(f"[Escalation] Не удалось уведомить {user.id}: {e}")

    async def _check_maintenance_reminders(self, bot: Bot, now):
        """Напоминание исполнителю за несколько часов до дедлайна задачи
        обслуживания, если фотоотчёт ещё не сдан."""
        from core.models import MaintenanceTask
        from datetime import timedelta

        threshold = now + timedelta(hours=MAINTENANCE_REMINDER_BEFORE_HOURS)

        async for task in MaintenanceTask.objects.filter(
            status__in=["pending", "in_progress"],
            reminder_sent=False,
            due_at__lte=threshold,
            due_at__gt=now,
        ).select_related('project').prefetch_related('assignees'):

            task.reminder_sent = True
            await task.asave()

            async for worker in task.assignees.all():
                if worker.telegram_user_id:
                    try:
                        await bot.send_message(
                            chat_id=worker.telegram_user_id,
                            text=(
                                f"⏰ Скоро дедлайн по обслуживанию!\n\n"
                                f"Задача: {task.title}\n"
                                f"Объект: {task.project.name}\n"
                                f"Срок: {task.due_at.strftime('%d.%m.%Y %H:%M')}\n\n"
                                f"Не забудьте сдать фотоотчёт."
                            )
                        )
                    except Exception as e:
                        print(f"[Maintenance] Не удалось напомнить {worker.id}: {e}")

    async def _check_maintenance_overdue(self, bot: Bot, now):
        """Срок задачи обслуживания прошёл, а фотоотчёта всё ещё нет —
        помечаем как проблему и уведомляем менеджера с данными исполнителя."""
        from core.models import MaintenanceTask, User

        async for task in MaintenanceTask.objects.filter(
            status__in=["pending", "in_progress"],
            problem_notified=False,
            due_at__lt=now,
        ).select_related('project').prefetch_related('assignees'):

            task.status = "problem"
            task.problem_notified = True
            await task.asave()

            assignee_names = ", ".join([w.first_name async for w in task.assignees.all()]) or "не назначен"

            async for manager in User.objects.filter(role__in=["manager", "owner"], is_active=True):
                if manager.telegram_user_id:
                    try:
                        await bot.send_message(
                            chat_id=manager.telegram_user_id,
                            text=(
                                f"🚨 Просрочена задача по обслуживанию!\n\n"
                                f"Объект: {task.project.name}\n"
                                f"Задача: {task.title}\n"
                                f"Срок был: {task.due_at.strftime('%d.%m.%Y %H:%M')}\n"
                                f"Исполнитель: {assignee_names}\n\n"
                                f"Свяжитесь с исполнителем и решите вопрос."
                            )
                        )
                    except Exception as e:
                        print(f"[Maintenance] Не удалось уведомить менеджера {manager.id}: {e}")
