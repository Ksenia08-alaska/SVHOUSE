from core.models import Task, User


class TaskPermissionError(Exception):
    """
    Единая ошибка для всех нарушений прав при смене статуса задачи.
    Хендлеры бота ловят её и показывают message пользователю через
    callback.answer(..., show_alert=True) — никакого HTTPException/FastAPI
    здесь нет, это чистая доменная логика, независимая от транспорта
    (вызывать её можно и из бота, и из будущего API, и из Mini App).
    """
    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class TaskService:
    @staticmethod
    async def update_task_status(user_id: int, task_id: int, new_status: str) -> Task:
        """
        Безопасное изменение статуса задачи с жёсткой проверкой прав и ролей.

        user_id — это внутренний id пользователя в нашей БД (User.id из Django,
        НЕ telegram_user_id). Вызывающий код (хендлер бота) сначала находит
        нужного User по telegram_user_id, как и раньше, и передаёт сюда user.id.

        Это единая точка правды: любое изменение статуса задачи в проекте —
        из бота, из будущего API, откуда угодно — должно идти через эту
        функцию, а не менять task.status напрямую в разных местах.
        """
        try:
            user = await User.objects.aget(id=user_id)
        except User.DoesNotExist:
            raise TaskPermissionError("Пользователь не найден")

        if not user.is_active:
            raise TaskPermissionError("Ваш аккаунт заблокирован")

        try:
            task = await Task.objects.select_related('project').aget(id=task_id)
        except Task.DoesNotExist:
            raise TaskPermissionError("Задача не найдена")

        # ── Правило 0: задача должна относиться к объекту, на котором сейчас
        # реально работает бригадир/технадзор. ──
        if user.role in ("foreman", "qa") and task.project_id != user.active_project_id:
            raise TaskPermissionError("Эта задача относится к другому объекту")

        # ── Правило 1: закрыть задачу в 'done' может только бригадир или владелец ──
        if new_status == "done":
            if user.role not in ("foreman", "owner"):
                raise TaskPermissionError(
                    "У вас нет прав для закрытия задачи. Это может сделать только бригадир."
                )
            task.closed_by = user

        # ── Правило 2: отправить на доработку может только бригадир или владелец ──
        if new_status == "rework":
            if user.role not in ("foreman", "owner"):
                raise TaskPermissionError("Только бригадир может отправить задачу на доработку.")

        # ── Правило 3: рабочий может двигать только СВОЮ задачу (он должен
        # быть среди её исполнителей — теперь их может быть несколько) и
        # только в 'in_progress' или 'ready_for_review' ──
        if user.role == "worker":
            is_assignee = await task.assignees.filter(id=user.id).aexists()
            if not is_assignee:
                raise TaskPermissionError("Вы не можете менять статус задачи, которая назначена не вам.")
            if new_status not in ("in_progress", "ready_for_review"):
                raise TaskPermissionError(
                    "Недопустимый статус. Вы можете только взять задачу в работу или отправить на проверку."
                )

        task.status = new_status
        await task.asave()
        print(f"[TaskService] Статус задачи {task.id} изменён на '{new_status}' пользователем {user.first_name} ({user.role})")
        return task
