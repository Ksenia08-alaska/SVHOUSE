import json
from django.conf import settings
from django.db.models import Sum, Q, Avg
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone

from core.models import User, Project, ProjectMember, Phase, Task, WorkReport, MediaAsset, Alert, Invoice, SmetaUpload, ClientMessage, UserVerification, MaterialConsumption, EmployeeContractCheck, ClientAiChatMessage, PurchaseDocument, SmetaChatMessage, StaffChatMessage, ManagerChatMessage, MaintenanceServiceSelection, MaintenanceTask
from core.telegram_auth import verify_telegram_init_data


def _resolve_tg_user_id(body: dict) -> int | None:
    """
    Общая точка проверки личности для всех защищённых API-эндпоинтов.
    Боевой путь — проверенная подпись Telegram. DEV-путь — только при DEBUG=True.
    """
    verified = verify_telegram_init_data(body.get("initData", ""))
    if verified:
        return verified["user"]["id"]

    if settings.DEBUG and body.get("dev_tg_id"):
        return body["dev_tg_id"]

    return None


def _parse_json_body(request) -> dict:
    try:
        return json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return {}


async def _verified_name(user) -> str | None:
    """
    НОВОЕ: единое место для получения имени сотрудника — если у него есть
    ОДОБРЕННАЯ верификация, показываем ФИО оттуда (настоящее, проверенное
    имя), а не имя из профиля Telegram (которое человек может указать
    любым, вплоть до никнейма или чужого имени). Раньше в разных местах
    системы использовалось то одно, то другое — теперь везде одинаково.
    """
    if not user:
        return None
    verif = await UserVerification.objects.filter(user=user).afirst()
    if verif and verif.status == "approved" and verif.full_name:
        return verif.full_name
    return user.first_name


def _verified_name_sync(user) -> str | None:
    """Та же логика, что и _verified_name, но для синхронных view (без async/await)."""
    if not user:
        return None
    verif = UserVerification.objects.filter(user=user).first()
    if verif and verif.status == "approved" and verif.full_name:
        return verif.full_name
    return user.first_name


# =========================================================
# КЛИЕНТ
# =========================================================
@csrf_exempt
async def client_dashboard_api(request):
    """
    Собирает все данные по объектам клиента и отдаёт их в Mini App.
    Личность клиента подтверждается через initData — не через открытый параметр.
    """
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)

    if not tg_user_id:
        return JsonResponse(
            {"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"},
            status=403
        )

    try:
        user = await User.objects.select_related('active_project').aget(telegram_user_id=tg_user_id)
    except User.DoesNotExist:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден в базе"}, status=404)

    # Находим все объекты, к которым привязан этот клиент
    memberships = ProjectMember.objects.filter(user=user).select_related('project')

    # Автовыбор активного объекта, если он ещё не выбран
    active_project = user.active_project
    if not active_project and await memberships.aexists():
        first_membership = await memberships.select_related('project').afirst()
        active_project = first_membership.project
        user.active_project = active_project
        await user.asave()

    projects_data = []

    async for member in memberships:
        proj = member.project

        # 1. Расчёт общей готовности объекта — ИЗМЕНЕНО: раньше считали по
        # закрытым задачам (что подтвердил бригадир), теперь по этапам,
        # реально принятым технадзором — это честнее показывает готовность,
        # а не просто "бригадир согласился со всеми процентами".
        total_phases = await Phase.objects.filter(project=proj).acount()
        completed_phases = await Phase.objects.filter(project=proj, status='completed').acount()
        progress_pct = int((completed_phases / total_phases * 100)) if total_phases > 0 else 0

        total_tasks = await Task.objects.filter(project=proj).acount()
        done_tasks = await Task.objects.filter(project=proj, status='done').acount()

        # 2. Текущий активный этап
        active_phase = await Phase.objects.filter(project=proj, status='in_progress').afirst()
        stage_name = active_phase.name if active_phase else "Ожидает начала"

        # 3. Финансы (бюджет и траты — счета Invoice + расходы, внесённые
        # бухгалтером через MaterialConsumption). ИЗМЕНЕНО: раньше считали
        # только счета, расходы из "Внести расход" никак не учитывались —
        # "Потрачено" было неполным.
        budget_total = proj.budget_total or 0
        invoices_agg = await Invoice.objects.filter(
            project=proj, status__in=['verified', 'approved_for_payment', 'paid']
        ).aaggregate(Sum('total_amount'))
        invoices_spent = invoices_agg['total_amount__sum'] or 0

        materials_agg = await MaterialConsumption.objects.filter(
            project=proj, price__isnull=False
        ).aaggregate(Sum('price'))
        materials_spent = materials_agg['price__sum'] or 0

        spent_total = invoices_spent + materials_spent

        # НОВОЕ: честный риск — сравниваем реальный % потраченного бюджета
        # с реальной готовностью (по этапам, принятым технадзором). Раньше
        # тут была грубая догадка "есть проблемы = средний риск", вообще
        # без связи с деньгами.
        spent_pct = (float(spent_total) / float(budget_total) * 100) if budget_total else 0
        spend_vs_progress_gap = spent_pct - progress_pct
        if spend_vs_progress_gap > 15:
            finance_risk = "высокий"
        elif spend_vs_progress_gap > 5:
            finance_risk = "средний"
        else:
            finance_risk = "низкий"

        # НОВОЕ: честный прогноз — если тратить дальше в том же темпе
        # относительно готовности, хватит ли бюджета на оставшиеся этапы.
        # Считаем от РЕАЛЬНЫХ цифр (потрачено / готовность), а не гадаем —
        # но явно как ориентир, не гарантированный факт (готовность по
        # этапам не всегда линейно соответствует затратам).
        projected_total_cost = None
        projected_shortfall = None
        if progress_pct > 0:
            projected_total_cost = float(spent_total) / progress_pct * 100
            if projected_total_cost > float(budget_total):
                projected_shortfall = projected_total_cost - float(budget_total)

        # 4. Проблемы — не только активные алерты, но и превышение бюджета,
        # и нерешённые технические проблемы из отчётов мастеров. Раньше
        # блок "Проблемы" на вкладке "Объект" учитывал только алерты и мог
        # честно писать "нет", даже если по факту бюджет уже превышен или
        # есть нерешённая проблема у мастера.
        problems_count = await Alert.objects.filter(project=proj, status='active').acount()

        budget_exceeded = float(spent_total) > float(budget_total) if budget_total else False
        overspend_amount = float(spent_total) - float(budget_total) if budget_exceeded else 0.0

        unresolved_worker_problems = 0
        async for r in WorkReport.objects.filter(project=proj, blocker_flag=True, blocker_resolved=False):
            has_foreman_note = await r.foreman_notes.aexists()
            if not has_foreman_note:
                unresolved_worker_problems += 1

        proj_dict = {
            "id": proj.id,
            "name": proj.name,
            "address": proj.address,
            "avatarUrl": proj.avatar.url if proj.avatar else None,
            "updated": "сегодня",

            # ── НОВОЕ: доступ к услугам именно для ЭТОЙ связки клиент↔объект.
            # Фронтенд по этим двум флагам решает, показывать ли вкладки
            # "Кабинет" и "Смета" в таббаре, когда выбран этот объект.
            "controlEnabled": member.control_enabled or (user.role == "manager"),
            "smetaEnabled": member.smeta_enabled or (user.role == "manager"),
            "maintenanceEnabled": member.maintenance_enabled or (user.role == "manager"),

            "risk": {
                "text": "Риск -2 дня" if problems_count > 0 else "В лимите",
                "ok": problems_count == 0
            },
            "readiness": progress_pct,
            "stage": stage_name,
            "budget": float(budget_total),
            "spent": float(spent_total),
            "tasksTotal": total_tasks,
            "tasksDone": done_tasks,
            "problemsActive": problems_count,
            "budgetExceeded": budget_exceeded,
            "overspendAmount": overspend_amount,
            "unresolvedWorkerProblems": unresolved_worker_problems,
            "pendingApproval": None,
            "progress": [],
            "photosCount": 0,
            "photosTags": "электрика, стены",
            "photos": [],
            "photoComment": "На объекте ведутся активные общестроительные работы согласно графику.",
            "tasks": [],
            "problems": [],
            "financeStart": float(budget_total),
            "financeRisk": finance_risk,
            "projectedTotalCost": projected_total_cost,
            "projectedShortfall": projected_shortfall,
            "financePaid": float(spent_total),
            "financeLeft": float(budget_total - spent_total),
            "financeByPhase": [],  # НОВОЕ: заполняется ниже — реальные траты по этапам
            "budgetDetail": [],  # НОВОЕ: детальный разбор этап→задача→расходы для страницы "Бюджет"
            "phasesSpentBeforeStart": [],  # НОВОЕ: этапы, где уже есть расход, хотя работы ещё не начаты
            "pendingPurchase": None,
            "smeta": {"total": float(budget_total), "items": []},
            "smetaUploads": [],  # список файлов, загруженных клиентом на анализ (см. ниже)
        }

        # Закупки на согласовании (счета в статусе draft)
        pending_inv = await Invoice.objects.filter(project=proj, status='draft').afirst()
        if pending_inv:
            proj_dict["pendingApproval"] = {"title": f"{pending_inv.doc_no or 'Закупка'}, {pending_inv.total_amount} BYN"}
            proj_dict["pendingPurchase"] = {
                "name": pending_inv.doc_no or "Строительные материалы",
                "sub": f"{pending_inv.total_amount} BYN · цена в рынке"
            }

        # Этапы и их прогресс
        async for phase in Phase.objects.filter(project=proj).select_related('approved_by').order_by('sequence'):
            p_total = await Task.objects.filter(phase=phase).acount()
            p_done = await Task.objects.filter(phase=phase, status='done').acount()

            # ИЗМЕНЕНО: раньше процент этапа считался как "доля ПОЛНОСТЬЮ
            # закрытых задач" — если задачи ещё не закрыты, но реально уже
            # выполнены наполовину (57%, 11% и т.п.), это никак не влияло
            # на процент этапа — получался честный 0%, хотя работа явно
            # идёт. Теперь берём среднее по РЕАЛЬНОМУ проценту всех задач
            # этапа — это отражает фактическое положение дел.
            avg_progress_agg = await Task.objects.filter(phase=phase).aaggregate(avg=Avg('progress_pct'))
            avg_progress = int(avg_progress_agg['avg'] or 0)

            # ИЗМЕНЕНО: раньше 'ready_for_review' (все задачи закрыты
            # бригадиром, но технадзор ещё не принял) никак не учитывался
            # и по ошибке попадал в "ожидает начала" — путаница. Теперь
            # отдельное явное состояние: 100%, но серым и с явной пометкой.
            if phase.status == 'completed':
                p_status = 'done'
                p_pct = 100
            elif phase.status == 'ready_for_review':
                p_status = 'awaiting_review'
                p_pct = 100
            elif phase.status == 'in_progress':
                p_status = 'progress'
                p_pct = avg_progress
            else:
                p_status = 'pending'
                p_pct = 0

            # НОВОЕ: реальные названия задач этого этапа — убрали отдельный
            # "План на неделю" (было непонятно, откуда цифры), вместо этого
            # задачи привязаны напрямую к своему этапу и видны ИИ при
            # пояснении по тапу.
            # НОВОЕ: не только названия — сразу и процент выполнения каждой
            # задачи, чтобы при тапе на этап показать список задач со
            # шкалой готовности, без отдельного похода за данными.
            phase_tasks_data = []
            async for t in Task.objects.filter(phase=phase).prefetch_related('assignees__verification'):
                assignees_data = []
                async for a in t.assignees.all():
                    averif = getattr(a, 'verification', None)
                    assignees_data.append({
                        "userId": a.id,
                        "name": (averif.full_name if averif and averif.status == "approved" else a.first_name) or a.first_name,
                        "phone": a.phone,
                    })
                phase_tasks_data.append({
                    "id": t.id, "title": t.title, "progressPct": t.progress_pct, "status": t.get_status_display(),
                    "description": t.description or "",
                    "assignees": assignees_data,
                    "startDate": t.created_at.strftime("%d.%m.%Y"),
                    "dueDate": t.due_at.strftime("%d.%m.%Y") if t.due_at else None,
                })

            # НОВОЕ: реальная сумма расходов, привязанных к задачам этого
            # этапа (через MaterialConsumption.price) — для графика в
            # разделе "Деньги". Счета (Invoice) не разбиты по этапам в
            # принципе, поэтому в этот график попадают только расходы через
            # материалы — честно, без придумывания несуществующей разбивки.
            # ИЗМЕНЕНО: раньше считались только расходы, привязанные через
            # ЗАДАЧУ — расходы, привязанные напрямую к этапу (без конкретной
            # задачи), не попадали в сумму вообще, из-за чего этап мог
            # показывать 0, хотя расход реально был внесён.
            phase_spend_agg = await MaterialConsumption.objects.filter(
                Q(task__phase=phase) | Q(task__isnull=True, phase=phase), price__isnull=False
            ).aaggregate(Sum('price'))
            phase_spent = float(phase_spend_agg['price__sum'] or 0)

            proj_dict["progress"].append({
                "name": phase.name,
                "pct": p_pct,
                "status": p_status,
                "tasks": phase_tasks_data,
                # НОВОЕ: атрибуция — кто и когда утвердил этап (технадзор),
                # верифицированное имя, не из Telegram.
                "approvedBy": await _verified_name(phase.approved_by),
                "approvedById": phase.approved_by_id,
                "approvedByPhone": phase.approved_by.phone if phase.approved_by else None,
            })

            if phase_spent > 0:
                proj_dict["financeByPhase"].append({"name": phase.name, "spent": phase_spent})

                # НОВОЕ: этап ещё не начат (работы не идут), но по нему уже
                # есть внесённый расход — стоит отдельно отметить клиенту,
                # это не ошибка само по себе, но необычная ситуация (деньги
                # потрачены/зарезервированы раньше самой работы).
                if phase.status == "pending":
                    proj_dict["phasesSpentBeforeStart"].append({
                        "phaseName": phase.name, "amount": phase_spent,
                    })

            # НОВОЕ: детальный разбор трат этой фазы — этап → задача →
            # конкретные расходы с суммой, датой, кто внёс, и прикреплёнными
            # документами (чек/договор), для страницы "Бюджет".
            phase_tasks_with_expenses = []
            for task_data in phase_tasks_data:
                task_expenses = []
                async for m in MaterialConsumption.objects.filter(task_id=task_data["id"], price__isnull=False).select_related('user'):
                    docs = []
                    async for d in m.documents.all():
                        docs.append({"id": d.id, "docType": d.get_doc_type_display(), "url": d.file.url})
                    task_expenses.append({
                        "id": m.id,
                        "name": m.material_name,
                        "amount": float(m.price),
                        "date": m.created_at.strftime("%d.%m.%Y"),
                        "enteredBy": await _verified_name(m.user),
                        "photoUrl": m.photo_image.url if m.photo_image else None,
                        "documents": docs,
                    })

                # НОВОЕ: расходные материалы, которые указывает МАСТЕР при
                # сдаче отчёта (название + количество, без цены — цену
                # выставляет отдельно бухгалтер через "Внести расход",
                # это уже попадает в task_expenses выше). Раньше это нигде
                # не показывалось клиенту вообще.
                worker_materials = []
                async for m in MaterialConsumption.objects.filter(task_id=task_data["id"], price__isnull=True).select_related('user'):
                    worker_materials.append({
                        "name": m.material_name,
                        "quantity": m.quantity,
                        "date": m.created_at.strftime("%d.%m.%Y"),
                        "enteredBy": await _verified_name(m.user),
                    })

                if task_expenses or worker_materials:
                    phase_tasks_with_expenses.append({
                        "taskId": task_data["id"], "taskTitle": task_data["title"],
                        "expenses": task_expenses, "workerMaterials": worker_materials,
                    })
            if phase_tasks_with_expenses:
                proj_dict["budgetDetail"].append({"phaseName": phase.name, "tasks": phase_tasks_with_expenses})

        # ИЗМЕНЕНО: расходы без конкретной задачи раньше висели совсем без
        # контекста — теперь группируем их по этапу (phase FK), раз
        # бухгалтер всё равно указывает этап даже когда задача не выбрана.
        proj_dict["budgetUnassigned"] = []
        unassigned_by_phase = {}
        async for m in MaterialConsumption.objects.filter(project=proj, task__isnull=True, price__isnull=False).select_related('user', 'phase'):
            docs = []
            async for d in m.documents.all():
                docs.append({"id": d.id, "docType": d.get_doc_type_display(), "url": d.file.url})
            phase_name = m.phase.name if m.phase else "Без привязки к этапу"
            unassigned_by_phase.setdefault(phase_name, []).append({
                "id": m.id, "name": m.material_name, "amount": float(m.price),
                "date": m.created_at.strftime("%d.%m.%Y"),
                "enteredBy": await _verified_name(m.user),
                "photoUrl": m.photo_image.url if m.photo_image else None,
                "documents": docs,
            })
        for phase_name, items in unassigned_by_phase.items():
            proj_dict["budgetUnassigned"].append({"phaseName": phase_name, "expenses": items})

        # НОВОЕ: история по счетам поставщикам (Invoice) — для "Бюджета",
        # с прикреплёнными документами (скан счёта + договоры, если есть).
        proj_dict["invoiceHistory"] = []
        async for inv in Invoice.objects.filter(project=proj).select_related('supplier').order_by('-created_at')[:50]:
            docs = []
            async for d in inv.documents.all():
                docs.append({"id": d.id, "docType": d.get_doc_type_display(), "url": d.file.url})
            proj_dict["invoiceHistory"].append({
                "id": inv.id,
                "supplier": inv.supplier.name if inv.supplier else "Не указан",
                "amount": float(inv.total_amount),
                "date": inv.created_at.strftime("%d.%m.%Y"),
                "status": inv.get_status_display(),
                "statusCode": inv.status,
                "documentUrl": inv.document_file.url if inv.document_file else None,
                "documents": docs,
            })

        proj_dict["maintenanceSelections"] = []
        async for sel in MaintenanceServiceSelection.objects.filter(project=proj, client=user):
            proj_dict["maintenanceSelections"].append({
                "serviceType": sel.service_type,
                "status": sel.status,
            })

        proj_dict["maintenanceTasks"] = []
        approved_types = [s["serviceType"] for s in proj_dict["maintenanceSelections"] if s["status"] == "approved"]
        if approved_types or user.role == "manager":
            async for mt in MaintenanceTask.objects.filter(project=proj).prefetch_related('assignees', 'reports').order_by('-created_at')[:50]:
                assignee_names = [a.first_name async for a in mt.assignees.all()]
                reports = []
                async for r in mt.reports.all():
                    reports.append({
                        "workerName": r.worker.first_name,
                        "photoUrl": r.photo.url if r.photo else None,
                        "comment": r.comment,
                        "submittedAt": r.submitted_at.strftime("%d.%m.%Y %H:%M"),
                    })
                proj_dict["maintenanceTasks"].append({
                    "id": mt.id,
                    "title": mt.title,
                    "description": mt.description,
                    "serviceTypes": mt.get_service_types_display(),
                    "assignees": assignee_names,
                    "dueAt": mt.due_at.strftime("%d.%m.%Y %H:%M"),
                    "status": mt.status,
                    "statusLabel": mt.get_status_display(),
                    "reports": reports,
                })

        # Фотографии — с полным контекстом отчёта, чтобы разворот фото
        # показывал не просто картинку, а что реально было сделано.
        photos_count = 0
        async for asset in MediaAsset.objects.filter(report__project=proj).select_related('report__task__phase', 'report__user').order_by('-report__submitted_at'):
            photos_count += 1
            report = asset.report
            proj_dict["photos"].append({
                "id": asset.id,
                "file_id": asset.telegram_file_id,
                "phaseName": report.task.phase.name,
                "taskTitle": report.task.title,
                "reportText": report.text,
                "workerName": report.user.first_name,
                "hasProblem": report.blocker_flag,
                "problemText": report.blocker_text or "",
                "date": report.submitted_at.strftime("%d.%m.%Y %H:%M"),
            })
        proj_dict["photosCount"] = photos_count

        # Последний комментарий прораба
        last_report = await WorkReport.objects.filter(project=proj).order_by('-submitted_at').afirst()
        if last_report:
            proj_dict["photoComment"] = last_report.text

        # Задачи
        proj_dict["overdueTasks"] = []
        now_ts = timezone.now()

        # НОВОЕ: бригадир этого объекта — для отображения "кто ведёт задачу"
        # в сводке просроченных задач и кнопки "Связаться".
        foreman_member = await ProjectMember.objects.filter(
            project=proj, user__role="foreman"
        ).select_related('user', 'user__verification').afirst()
        foreman_info = None
        if foreman_member:
            fu = foreman_member.user
            fverif = getattr(fu, 'verification', None)
            foreman_info = {
                "userId": fu.id,
                "name": (fverif.full_name if fverif and fverif.status == "approved" else fu.first_name) or fu.first_name,
                "phone": fu.phone,
            }

        async for t in Task.objects.filter(project=proj).select_related('closed_by', 'phase'):
            assignee_names = [a.first_name async for a in t.assignees.all()]

            # НОВОЕ: список ВСЕХ отчётов по этой задаче (их реально может
            # быть несколько — мастер сдаёт по мере продвижения работы),
            # с реальным временем начала/конца работы (со слов мастера) и
            # автоматической датой сдачи самого отчёта.
            task_reports = []
            task_problem_text = None
            task_resolution_text = None
            async for r in WorkReport.objects.filter(task=t).select_related('user').prefetch_related('foreman_notes').order_by('submitted_at'):
                task_reports.append({
                    "workerName": await _verified_name(r.user),
                    "workStarted": r.work_started_at.strftime("%d.%m.%Y %H:%M") if r.work_started_at else None,
                    "workFinished": r.work_finished_at.strftime("%d.%m.%Y %H:%M") if r.work_finished_at else None,
                    "submittedAt": r.submitted_at.strftime("%d.%m.%Y %H:%M"),
                    "text": r.text,
                })
                # Для карточки "Проблемные" — берём проблему из последнего
                # отчёта с нерешённой проблемой (самое актуальное).
                if r.blocker_flag and not r.blocker_resolved:
                    task_problem_text = r.blocker_text
                    foreman_note = None
                    async for note in r.foreman_notes.all():
                        foreman_note = note.text
                    task_resolution_text = foreman_note

            proj_dict["tasks"].append({
                "title": t.title,
                "sub": t.description or "Нет описания",
                "rawStatus": t.status,  # pending | in_progress | ready_for_review | done | rework
                "status": {"pending": "pending", "in_progress": "progress", "ready_for_review": "progress", "done": "done", "rework": "rework"}.get(t.status, "progress"),
                "hl": t.status == "rework",
                # НОВОЕ: атрибуция — кто выполняет и кто закрыл (бригадир)
                "assignees": assignee_names,
                "closedBy": await _verified_name(t.closed_by),
                # НОВОЕ: порядковый номер этапа (для сортировки "Выполненные"
                # по порядку этапов, не как попало) и дата окончания задачи.
                "phaseSequence": t.phase.sequence,
                "dueDate": t.due_at.strftime("%d.%m.%Y") if t.due_at else None,
                "reports": task_reports,
                "problemText": task_problem_text,
                "resolutionText": task_resolution_text,
                # НОВОЕ: тот же признак просрочки, что и в сводке готовности —
                # чтобы можно было отфильтровать такие задачи прямо во
                # вкладке "Задачи", не только смотреть в сводке.
                "isOverdue": bool(t.status in ("in_progress", "rework") and t.due_at and t.due_at < now_ts),
            })

            # ИЗМЕНЕНО: сюда должна попадать только задача, которая РЕАЛЬНО
            # сейчас в работе (in_progress), и по ней — либо срок уже
            # истёк, либо подходит к концу (3 дня и меньше). Не "На очереди"
            # (до неё ещё не дошли) и не уже закрытые.
            # ИЗМЕНЕНО: "На доработке" (rework) — это ТОЖЕ активная незакрытая
            # работа (мастер должен переделать), а не "ещё не начатая" —
            # значит тоже должна учитываться как просроченная, если срок
            # прошёл. Раньше считали только "в работе", из-за чего задачи
            # на доработке с прошедшим сроком не попадали в просрочку.
            if t.status in ("in_progress", "rework") and t.due_at:
                days_left = (t.due_at - now_ts).days
                if t.due_at < now_ts:
                    proj_dict["overdueTasks"].append({
                        "taskId": t.id, "title": t.title, "assignees": assignee_names,
                        "daysOverdue": (now_ts - t.due_at).days, "approaching": False,
                        "foreman": foreman_info,
                    })
                elif days_left <= 3:
                    proj_dict["overdueTasks"].append({
                        "taskId": t.id, "title": t.title, "assignees": assignee_names,
                        "daysOverdue": days_left, "approaching": True,
                        "foreman": foreman_info,
                    })

        # НОВОЕ: сотрудники, у которых договор уже истёк, но остались
        # незакрытые задачи по этому объекту — отдельный, более серьёзный
        # сигнал, чем просто просроченная задача.
        proj_dict["expiredContractPeople"] = []
        async for member in ProjectMember.objects.filter(project=proj).exclude(user__role="client").select_related('user', 'user__verification'):
            verif = getattr(member.user, 'verification', None)
            if verif and verif.contract_end_date and verif.contract_end_date < now_ts.date():
                has_unfinished = await Task.objects.filter(project=proj, assignees=member.user).exclude(status="done").aexists()
                if has_unfinished:
                    proj_dict["expiredContractPeople"].append({
                        "name": verif.full_name,
                        "contractEndDate": verif.contract_end_date.strftime("%d.%m.%Y"),
                    })

        # Проблемы — активные и недавно решённые (за последние 14 дней), с
        # явным статусом, чтобы клиент видел не только "что горит сейчас",
        # но и что было решено, а не просто исчезло из виду.
        from datetime import timedelta
        recent_threshold = timezone.now() - timedelta(days=14)
        async for alert in Alert.objects.filter(project=proj).filter(
            Q(status='active') | Q(status='resolved', created_at__gte=recent_threshold)
        ).order_by('-created_at'):
            proj_dict["problems"].append({
                "id": alert.id,  # НОВОЕ: нужен, чтобы привязать сообщение клиента к этой проблеме
                "level": "crit" if alert.level >= 2 else "med",
                "title": alert.get_type_display(),
                "problemText": alert.description,
                "resolutionText": None,
                "resolvedBy": None,
                "status": "active" if alert.status == "active" else "resolved",
                "source": "alert",
            })

        # НОВОЕ: проблемы, которые мастер указал прямо в отчёте (не системные
        # алерты) — с решением: либо мастер решил сам по ходу работы, либо
        # бригадир отправил на доработку с комментарием-решением.
        async for report in WorkReport.objects.filter(
            project=proj, blocker_flag=True
        ).select_related('task', 'user').prefetch_related('foreman_notes').order_by('-submitted_at')[:20]:
            resolution_text = None
            resolved_by = None
            if report.blocker_resolved:
                resolution_text = report.blocker_resolution_text
                resolved_by = "Мастер (решил сам по ходу работы)"
                p_status = "resolved"
            else:
                foreman_note = None
                async for note in report.foreman_notes.all():
                    foreman_note = note.text
                if foreman_note:
                    resolution_text = foreman_note
                    resolved_by = "Бригадир"
                    p_status = "resolved"
                elif report.task.status == "done":
                    # ИЗМЕНЕНО: если саму задачу уже приняли выполненной
                    # (100%), а явного "решения" проблемы никто не отметил
                    # (ни мастер, ни бригадир) — работа всё равно была
                    # завершена и принята, значит проблема по факту решена,
                    # даже без явной пометки. Раньше это висело как "активная"
                    # бесконечно, что сбивало с толку — задача готова, а
                    # проблема "не решена".
                    resolution_text = "Задача выполнена и принята — проблема снята по факту завершения работы."
                    resolved_by = "Автоматически (задача закрыта)"
                    p_status = "resolved"
                else:
                    p_status = "active"

            proj_dict["problems"].append({
                "id": f"report-{report.id}",
                "level": "med",
                "title": f"Проблема от мастера — «{report.task.title}»",
                # НОВОЕ: раньше текст проблемы и решение были склеены в одну
                # строку одним куском — теперь честные отдельные поля,
                # фронтенд показывает их визуально раздельно.
                "problemText": report.blocker_text,
                "resolutionText": resolution_text,
                "resolvedBy": resolved_by,
                "status": p_status,
                "source": "report",  # НОВОЕ: кнопки звонка/несогласия скрыты для этого источника
            })

        # Позиции сметы (пока черновая заглушка по задачам — заменится реальным
        # разбором загруженного файла, когда подключим анализ)
        async for task in Task.objects.filter(project=proj):
            proj_dict["smeta"]["items"].append({
                "name": task.title,
                "qty": "1 услуга",
                "price": 150.0
            })

        # Загруженные клиентом файлы смет — только статус, без анализа
        if member.smeta_enabled:
            async for upload in SmetaUpload.objects.filter(project=proj).order_by('-uploaded_at')[:10]:
                proj_dict["smetaUploads"].append({
                    "id": upload.id,
                    "name": upload.original_name or upload.file.name.split('/')[-1],
                    "status": upload.status,
                    "uploadedAt": upload.uploaded_at.strftime("%d.%m.%Y %H:%M"),
                })

        # НОВОЕ: история сообщений этого клиента по объекту (отправленные +
        # ответы) — чтобы клиент видел не только "отправил", но и что ему
        # ответили, прямо в кабинете, не дожидаясь чата бота.
        proj_dict["messages"] = []
        async for m in ClientMessage.objects.filter(project=proj, client=user).order_by('-created_at')[:20]:
            proj_dict["messages"].append({
                "id": m.id,
                "targetRole": m.target_role,
                "text": m.text,
                "status": m.status,
                "createdAt": m.created_at.strftime("%d.%m.%Y %H:%M"),
                "replyText": m.reply_text,
                "repliedAt": m.replied_at.strftime("%d.%m.%Y %H:%M") if m.replied_at else None,
            })

        # НОВОЕ: "Команда" — участники объекта с карточками (из анкеты
        # верификации, если она есть и одобрена). Не показываем других
        # клиентов друг другу — только сотрудников.
        # НОВОЕ: реальная история ИИ-чата этого пользователя по этому
        # объекту — теперь из базы, не из localStorage браузера.
        proj_dict["aiChatHistory"] = []
        async for m in ClientAiChatMessage.objects.filter(project=proj, user=user).order_by('created_at')[:100]:
            proj_dict["aiChatHistory"].append({"role": m.role, "text": m.text})

        # НОВОЕ: вкладка "Смета" в Mini App — показывается только если у
        # этого клиента реально включена галочка "Доступна смета" на этом
        # объекте (та же проверка, что и в боте).
        proj_dict["smetaEnabled"] = await ProjectMember.objects.filter(user=user, project=proj, smeta_enabled=True).aexists()
        proj_dict["smetaChatHistory"] = []
        async for m in SmetaChatMessage.objects.filter(project=proj, user=user).order_by('created_at')[:100]:
            proj_dict["smetaChatHistory"].append({"role": m.role, "text": m.text, "fileName": m.file_name, "fileUrl": m.attached_file_url or None})

        proj_dict["team"] = []
        async for member in ProjectMember.objects.filter(project=proj).exclude(user__role="client").exclude(user=user).select_related('user', 'user__verification'):
            member_user = member.user
            verif = getattr(member_user, 'verification', None)

            # НОВОЕ: какие задачи на этом объекте выполняет — для описания
            # "работы, которые выполняет в нашем проекте" вместо оценок.
            assigned_titles = [t.title async for t in Task.objects.filter(project=proj, assignees=member_user).exclude(status="done")]

            # НОВОЕ: сколько непрочитанных сообщений от ЭТОГО сотрудника —
            # для метки на кнопке чата в "Команде".
            unread_from_staff = await StaffChatMessage.objects.filter(
                project=proj, client=user, staff=member_user, is_read=False
            ).exclude(sender=user).acount()

            proj_dict["team"].append({
                "userId": member_user.id,
                "name": (verif.full_name if verif and verif.status == "approved" else member_user.first_name) or member_user.first_name,
                "role": member_user.get_role_display(),
                "phone": member_user.phone,
                "photoId": verif.id if (verif and verif.status == "approved" and verif.photo_file_id) else None,
                "skillClass": verif.skill_class if (verif and verif.status == "approved" and verif.skill_class) else None,
                "experienceYears": verif.experience_years if (verif and verif.status == "approved") else None,
                "education": verif.education if (verif and verif.status == "approved") else None,
                "assignedTasks": assigned_titles,
                "unreadMessages": unread_from_staff,
            })

        # НОВОЕ: в "Проблемы" попадали только то, что мастер написал в
        # отчёте, и системные алерты — но превышение бюджета, риск нехватки
        # и просроченные задачи тоже реальные проблемы объекта, просто
        # раньше показывались только в других местах (сводка "Объект",
        # "Бюджет"). Добавляем их сюда же, с переходом в нужный раздел.
        if proj_dict.get("budgetExceeded"):
            proj_dict["problems"].append({
                "id": "budget-overspend",
                "level": "crit",
                "title": "Превышение бюджета",
                "problemText": f"Бюджет объекта превышен на {proj_dict.get('overspendAmount', 0):.2f} BYN.",
                "resolutionText": None,
                "resolvedBy": None,
                "status": "active",
                "source": "budget",
                "actionTab": "money",
            })
        if proj_dict.get("projectedShortfall"):
            proj_dict["problems"].append({
                "id": "budget-shortfall",
                "level": "med",
                "title": "Возможна нехватка бюджета",
                "problemText": (
                    f"По текущему темпу расходов относительно готовности прогнозируемая "
                    f"итоговая стоимость ~{proj_dict.get('projectedTotalCost', 0):.2f} BYN — "
                    f"это может превысить бюджет примерно на {proj_dict.get('projectedShortfall', 0):.2f} BYN. "
                    f"Это ориентир по текущим цифрам, не гарантированный факт."
                ),
                "resolutionText": None,
                "resolvedBy": None,
                "status": "active",
                "source": "budget",
                "actionTab": "money",
            })
        overdue_list = proj_dict.get("overdueTasks") or []
        if overdue_list:
            overdue_names = "; ".join(t["title"] for t in overdue_list[:5])
            more_suffix = f" и ещё {len(overdue_list) - 5}" if len(overdue_list) > 5 else ""
            proj_dict["problems"].append({
                "id": "overdue-tasks",
                "level": "med",
                "title": f"Просроченные задачи ({len(overdue_list)})",
                "problemText": f"Есть задачи с истёкшим или подходящим к концу сроком: {overdue_names}{more_suffix}.",
                "resolutionText": None,
                "resolvedBy": None,
                "status": "active",
                "source": "overdue",
                "actionTab": "tasks",
                "actionFilter": "overdue",
            })

        projects_data.append(proj_dict)

    return JsonResponse({
        "status": "ok",
        "active_project_id": active_project.id if active_project else None,
        "language": user.language,
        "projects": projects_data
    })


# =========================================================
# МЕНЕДЖЕР / ВЛАДЕЛЕЦ
# =========================================================
@csrf_exempt
def manager_dashboard_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)

    if not tg_user_id:
        return JsonResponse(
            {"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"},
            status=403
        )

    user = User.objects.filter(telegram_user_id=tg_user_id).first()
    if not user or user.role != "manager":
        return JsonResponse(
            {"status": "forbidden", "message": "Доступ только для менеджеров и владельца"},
            status=403
        )

    projects_qs = Project.objects.all()

    # НОВОЕ: раньше объект отдавался только именем/статусом/бюджетом —
    # менеджер не мог раскрыть его на этапы и задачи, как это уже
    # умеет клиент. Теперь по каждому объекту сразу собираем ту же
    # глубину данных: этапы с реальным прогрессом, задачи внутри каждого,
    # и проблемы (системные алерты + то, что реально писали мастера).
    projects = []
    worker_problem_alerts = []
    for project in projects_qs:
        foreman_member = ProjectMember.objects.filter(project=project, user__role="foreman").select_related('user', 'user__verification').first()
        foreman_name = None
        foreman_phone = None
        if foreman_member:
            fverif = getattr(foreman_member.user, 'verification', None)
            foreman_name = fverif.full_name if (fverif and fverif.status == "approved" and fverif.full_name) else foreman_member.user.first_name
            foreman_phone = foreman_member.user.phone

        total_phases = Phase.objects.filter(project=project).count()
        done_phases = Phase.objects.filter(project=project, status='completed').count()
        readiness_pct = int(done_phases / total_phases * 100) if total_phases else 0

        phases_data = []
        for phase in Phase.objects.filter(project=project).order_by('sequence'):
            p_total = Task.objects.filter(phase=phase).count()
            p_done = Task.objects.filter(phase=phase, status='done').count()
            # ИЗМЕНЕНО: тот же баг, что и в кабинете клиента — среднее по
            # реальному проценту задач, а не доля полностью закрытых.
            avg_progress_agg = Task.objects.filter(phase=phase).aggregate(avg=Avg('progress_pct'))
            avg_progress = int(avg_progress_agg['avg'] or 0)
            if phase.status == 'completed':
                p_status, p_pct = 'done', 100
            elif phase.status == 'ready_for_review':
                p_status, p_pct = 'awaiting_review', 100
            elif phase.status == 'in_progress':
                p_status = 'progress'
                p_pct = avg_progress
            else:
                p_status, p_pct = 'pending', 0

            tasks_data = [
                {"id": t.id, "title": t.title, "progressPct": t.progress_pct, "status": t.get_status_display()}
                for t in Task.objects.filter(phase=phase)
            ]
            phases_data.append({
                "name": phase.name, "status": p_status, "pct": p_pct, "tasks": tasks_data,
                "approvedBy": _verified_name_sync(phase.approved_by),
            })

        # Проблемы — алерты + то, что мастера писали в отчётах, с решением
        project_problems = []
        for a in Alert.objects.filter(project=project, status='active'):
            project_problems.append({
                "title": a.get_type_display(), "desc": a.description, "resolved": False,
            })
        for r in WorkReport.objects.filter(project=project, blocker_flag=True).select_related('task').prefetch_related('foreman_notes'):
            if r.blocker_resolved:
                resolution = f"Мастер решил сам: {r.blocker_resolution_text}"
                resolved = True
            else:
                note = r.foreman_notes.first()
                if note:
                    resolution = f"Решение бригадира: {note.text}"
                    resolved = True
                elif r.task.status == "done":
                    # ИЗМЕНЕНО: та же логика, что и в кабинете клиента — если
                    # задача уже выполнена и принята, проблема считается
                    # решённой по факту, даже без явной пометки от бригадира.
                    resolution = "Задача выполнена и принята — проблема снята по факту завершения работы."
                    resolved = True
                else:
                    resolution = "Пока без решения"
                    resolved = False
            project_problems.append({
                "title": f"Проблема — «{r.task.title}»", "desc": f"{r.blocker_text}\n{resolution}", "resolved": resolved,
            })
            assignee_list = list(r.task.assignees.all())
            assignee_names = ", ".join(_verified_name_sync(a) for a in assignee_list) or "не назначен"
            first_assignee = assignee_list[0] if assignee_list else None
            worker_problem_alerts.append({
                "id": f"worker-problem-{r.id}", "type": "worker_problem", "level": 1,
                "description": f"«{r.task.title}»: {r.blocker_text}. Исполнитель: {assignee_names}.\n{resolution}",
                "project__name": project.name, "project__id": project.id, "created_at": r.submitted_at,
                "task_id": r.task_id, "foreman_name": foreman_name, "foreman_id": foreman_member.user_id if foreman_member else None,
                "foreman_phone": foreman_phone, "resolved": resolved,
                "assignee_id": first_assignee.id if first_assignee else None,
                "assignee_name": _verified_name_sync(first_assignee) if first_assignee else None,
                "assignee_phone": first_assignee.phone if first_assignee else None,
                })

        projects.append({
            "id": project.id,
            "name": project.name,
            "status": project.status,
            "budget_total": float(project.budget_total) if project.budget_total else None,
            "readiness_pct": readiness_pct,
            "phases": phases_data,
            "problems": project_problems,
        })

    alerts = list(
        Alert.objects.filter(status="active")
        .select_related("project")
        .values("id", "type", "level", "description", "project__name", "project__id", "created_at")
        .order_by("-level", "-created_at")
    )
    for a in alerts:
        a["resolved"] = False
    alerts.extend(worker_problem_alerts)

    # НОВОЕ: команда — кто на каком объекте, сгруппировано по ролям, с
    # рейтингом (для возможности менеджеру оценить прямо из Mini App), и
    # теперь с реальными данными анкеты (фото, класс мастерства, опыт) —
    # раньше карточка была голой, только имя и роль.
    team = []
    for project in projects_qs:
        members = list(
            ProjectMember.objects.filter(project=project)
            .exclude(user__role="client")
            .select_related('user', 'user__verification')
        )
        member_list = []
        for member in members:
            member_user = member.user
            verif = getattr(member_user, 'verification', None)
            is_verified = bool(verif and verif.status == "approved")
            assigned_titles = list(
                Task.objects.filter(project=project, assignees=member_user).exclude(status="done").values_list("title", flat=True)
            )
            member_list.append({
                "userId": member_user.id,
                "name": (verif.full_name if is_verified else member_user.first_name) or member_user.first_name,
                "role": member_user.role,
                "phone": member_user.phone,
                "photoId": verif.id if (is_verified and verif.photo_file_id) else None,
                "skillClass": verif.skill_class if (is_verified and verif.skill_class) else None,
                "experienceYears": verif.experience_years if is_verified else None,
                "education": verif.education if is_verified else None,
                "assignedTasks": assigned_titles,
            })
        team.append({
            "project_id": project.id,
            "project_name": project.name,
            "members": member_list,
        })

    # НОВОЕ: финансы — смета/факт/план-факт/объёмы/график платежей по каждому объекту.
    # "График платежей" здесь — это честная хронология реальных счетов
    # (когда созданы/одобрены/оплачены), а не заранее спланированный график,
    # которого в системе пока не существует как отдельной сущности.
    finance = []
    for project in projects_qs:
        spent_agg = Invoice.objects.filter(
            project=project, status__in=["verified", "approved_for_payment", "paid"]
        ).aggregate(Sum("total_amount"))
        spent = float(spent_agg["total_amount__sum"] or 0)
        budget = float(project.budget_total or 0)
        variance_pct = round((spent / budget * 100), 1) if budget else 0

        # НОВОЕ: сколько реально ещё должны поставщикам (согласовано/одобрено,
        # но деньги ещё не ушли) — отдельно от "потрачено" (это освоенный
        # бюджет, включая уже оплаченное). Разные вопросы: "сколько мы уже
        # потратили" vs "сколько нам ещё надо заплатить прямо сейчас".
        outstanding_agg = Invoice.objects.filter(
            project=project, status__in=["verified", "pending_owner", "approved_for_payment"]
        ).aggregate(Sum("total_amount"))
        outstanding = float(outstanding_agg["total_amount__sum"] or 0)

        total_tasks = Task.objects.filter(project=project).count()
        done_tasks = Task.objects.filter(project=project, status="done").count()
        total_phases = Phase.objects.filter(project=project).count()
        done_phases = Phase.objects.filter(project=project, status="completed").count()
        # ИЗМЕНЕНО: готовность теперь считается по этапам, реально принятым
        # технадзором — не по задачам, которые просто подтвердил бригадир
        # (тот же принцип, что и в кабинете клиента, для консистентности).
        readiness_pct = round((done_phases / total_phases * 100), 1) if total_phases else 0

        # НОВОЕ: расход относительно физического прогресса — если потрачено
        # заметно больше, чем реально сделано (например, потрачено 60% денег,
        # а готовность только 30%) — это самый важный тревожный сигнал для
        # менеджера, важнее, чем просто "% бюджета освоено" сам по себе.
        cost_progress_gap = round(variance_pct - readiness_pct, 1)
        cost_progress_warning = cost_progress_gap > 20

        overdue_tasks_qs = Task.objects.filter(
            project=project, status__in=["in_progress", "rework"], due_at__lt=timezone.now()
        ).select_related('phase').prefetch_related('assignees')

        if cost_progress_warning:
            alerts.append({
                "id": f"budget-{project.id}", "type": "budget", "level": 2,
                "description": f"Потрачено {variance_pct}% сметы, а готовность объекта только {readiness_pct}%.",
                "project__name": project.name, "project__id": project.id, "created_at": timezone.now(),
                "resolved": False,
            })
        for t in overdue_tasks_qs:
            assignee_list = list(t.assignees.all())
            assignee_names = ", ".join(_verified_name_sync(a) for a in assignee_list) or "не назначен"
            first_assignee = assignee_list[0] if assignee_list else None
            days_overdue = (timezone.now() - t.due_at).days
            alerts.append({
                "id": f"overdue-{t.id}", "type": "overdue", "level": 1,
                "description": f"«{t.title}» (этап: {t.phase.name if t.phase else 'без этапа'}) — просрочка {days_overdue} дн. Исполнитель: {assignee_names}.",
                "project__name": project.name, "project__id": project.id, "created_at": timezone.now(),
                "task_id": t.id, "foreman_name": foreman_name, "foreman_id": foreman_member.user_id if foreman_member else None,
                "foreman_phone": foreman_phone,
                "assignee_id": first_assignee.id if first_assignee else None,
                "assignee_name": _verified_name_sync(first_assignee) if first_assignee else None,
                "assignee_phone": first_assignee.phone if first_assignee else None,
                "resolved": False,
            })

        invoices = list(
            Invoice.objects.filter(project=project)
            .select_related('supplier')
            .order_by('-created_at')[:20]
            .values("id", "doc_no", "supplier__name", "total_amount", "status", "created_at", "approved_for_payment_at")
        )

        finance.append({
            "project_id": project.id,
            "project_name": project.name,
            "budget_total": budget,
            "spent": spent,
            "outstanding": outstanding,
            "remaining": budget - spent,
            "variance_pct": variance_pct,
            "readiness_pct": readiness_pct,
            "cost_progress_gap": cost_progress_gap,
            "cost_progress_warning": cost_progress_warning,
            "tasks_done": done_tasks,
            "tasks_total": total_tasks,
            "phases_done": done_phases,
            "phases_total": total_phases,
            "invoices": [
                {
                    "id": inv["id"],
                    "doc_no": inv["doc_no"],
                    "supplier": inv["supplier__name"],
                    "amount": float(inv["total_amount"]),
                    "status": inv["status"],
                    "date": inv["created_at"].strftime("%d.%m.%Y") if inv["created_at"] else None,
                } for inv in invoices
            ]
        })

    return JsonResponse({
        "status": "ok",
        "manager_name": user.first_name or user.username,
        "role": user.role,
        "projects": projects,
        "alerts": alerts,
        "team": team,
        "finance": finance,
    })


# =========================================================
# НОВОЕ: ЧАТ С ИИ ПО ОБЪЕКТАМ (менеджер) — tool-calling, без предзагрузки
# всех данных компании разом (см. services/ai_service.py::answer_manager_question)
# =========================================================
@csrf_exempt
async def manager_chat_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user or user.role != "manager":
        return JsonResponse({"status": "forbidden", "message": "Доступ только для менеджеров и владельца"}, status=403)

    question = (body.get("question") or "").strip()
    if not question:
        return JsonResponse({"status": "error", "message": "Пустой вопрос"}, status=400)

    await ManagerChatMessage.objects.acreate(user=user, role="user", text=question)

    history = []
    async for m in ManagerChatMessage.objects.filter(user=user).order_by('created_at'):
        history.append({"role": "user" if m.role == "user" else "assistant", "content": m.text})
    history = history[:-1] if history else []

    from services.ai_service import answer_manager_question
    answer = await answer_manager_question(question, history=history)

    if answer is None:
        answer = "⚠️ ИИ временно недоступен, попробуйте ещё раз чуть позже."

    await ManagerChatMessage.objects.acreate(user=user, role="ai", text=answer)

    return JsonResponse({"status": "ok", "answer": answer})


@csrf_exempt
async def manager_explain_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user or user.role != "manager":
        return JsonResponse({"status": "forbidden", "message": "Доступ только для менеджеров и владельца"}, status=403)

    question = (body.get("question") or "").strip()
    if not question:
        return JsonResponse({"status": "error", "message": "Пустой вопрос"}, status=400)

    from services.ai_service import answer_manager_question
    answer = await answer_manager_question(question)

    if answer is None:
        answer = "⚠️ ИИ временно недоступен, попробуйте ещё раз чуть позже."

    return JsonResponse({"status": "ok", "answer": answer})


@csrf_exempt
async def manager_chat_history_api(request):
    if request.method != "GET":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    init_data = request.GET.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=verified["user"]["id"]).afirst()
    if not user or user.role != "manager":
        return JsonResponse({"status": "forbidden", "message": "Доступ только для менеджеров и владельца"}, status=403)

    messages = []
    async for m in ManagerChatMessage.objects.filter(user=user).order_by('created_at'):
        messages.append({"role": m.role, "text": m.text})

    return JsonResponse({"status": "ok", "messages": messages})


@csrf_exempt
async def manager_chat_clear_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user or user.role != "manager":
        return JsonResponse({"status": "forbidden", "message": "Доступ только для менеджеров и владельца"}, status=403)

    await ManagerChatMessage.objects.filter(user=user).adelete()
    return JsonResponse({"status": "ok"})


# =========================================================
# НОВОЕ: ФОТООТЧЁТЫ ДЛЯ МЕНЕДЖЕРА — список по объектам, и отдельно сама
# картинка через сервер (токен бота никогда не уходит на фронтенд напрямую).
# =========================================================
@csrf_exempt
def manager_photos_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = User.objects.filter(telegram_user_id=tg_user_id).first()
    if not user or user.role != "manager":
        return JsonResponse({"status": "forbidden", "message": "Доступ только для менеджеров и владельца"}, status=403)

    photos_by_project = []
    for project in Project.objects.all():
        assets = list(
            MediaAsset.objects.filter(report__project=project)
            .select_related('report__task__phase', 'report__user')
            .order_by('-uploaded_at')
            .values("id", "uploaded_at", "report__task__title", "report__task__phase__name", "report__user__first_name")
        )
        if not assets:
            continue
        photos_by_project.append({
            "project_id": project.id,
            "project_name": project.name,
            "photos": [
                {
                    "id": a["id"],
                    "task_title": a["report__task__title"],
                    "phase_name": a["report__task__phase__name"],
                    "worker_name": a["report__user__first_name"],
                    "uploaded_at": a["uploaded_at"].strftime("%d.%m.%Y %H:%M"),
                } for a in assets
            ]
        })

    return JsonResponse({"status": "ok", "photos_by_project": photos_by_project})


def manager_photo_image_api(request, media_asset_id):
    """
    Отдаёт саму картинку по её id — токен бота используется только здесь,
    на сервере, и никогда не попадает во фронтенд (в отличие от прямой
    ссылки вида api.telegram.org/file/bot<TOKEN>/..., которую нельзя
    безопасно встраивать в HTML на клиенте).
    """
    import httpx
    from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotFound
    from config import BOT_TOKEN

    init_data = request.GET.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return HttpResponseForbidden("Не удалось подтвердить личность через Telegram")

    tg_user_id = verified["user"]["id"]
    user = User.objects.filter(telegram_user_id=tg_user_id).first()
    if not user or user.role != "manager":
        return HttpResponseForbidden("Доступ только для менеджеров и владельца")

    asset = MediaAsset.objects.filter(id=media_asset_id).first()
    if not asset:
        return HttpResponseNotFound("Фото не найдено")

    try:
        with httpx.Client(timeout=10) as client:
            file_info = client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getFile", params={"file_id": asset.telegram_file_id}).json()
            file_path = file_info["result"]["file_path"]
            image_resp = client.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}")
        return HttpResponse(image_resp.content, content_type="image/jpeg")
    except Exception as e:
        return HttpResponseNotFound(f"Не удалось загрузить фото: {e}")


# =========================================================
# НОВОЕ: ЗАГРУЗКА СМЕТЫ КЛИЕНТОМ
# =========================================================
@csrf_exempt
async def smeta_upload_api(request):
    """
    Принимает файл сметы от клиента и сохраняет его со статусом "Ожидает
    анализа". Реальный разбор (парсинг форматов + сравнение с рынком +
    текст от ИИ) подключим отдельным этапом — здесь только приём файла.

    Это multipart/form-data (не JSON), поэтому initData/dev_tg_id читаем
    из request.POST, а не из тела запроса.
    """
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    init_data = request.POST.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    tg_user_id = None
    if verified:
        tg_user_id = verified["user"]["id"]
    elif settings.DEBUG and request.POST.get("dev_tg_id"):
        tg_user_id = request.POST["dev_tg_id"]

    if not tg_user_id:
        return JsonResponse(
            {"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"},
            status=403
        )

    user = User.objects.filter(telegram_user_id=tg_user_id).first()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = request.POST.get("project_id")
    project = Project.objects.filter(id=project_id).first()
    if not project:
        return JsonResponse({"status": "error", "message": "Объект не найден"}, status=404)

    member = ProjectMember.objects.filter(project=project, user=user).first()
    if not member or not member.smeta_enabled:
        return JsonResponse(
            {"status": "forbidden", "message": "Раздел сметы недоступен для этого объекта"},
            status=403
        )

    uploaded_file = request.FILES.get("file")
    if not uploaded_file:
        return JsonResponse({"status": "error", "message": "Файл не передан"}, status=400)

    upload = SmetaUpload.objects.create(
        project=project,
        uploaded_by=user,
        file=uploaded_file,
        original_name=uploaded_file.name,
    )

    return JsonResponse({
        "status": "ok",
        "upload_id": upload.id,
        "message": "Смета загружена и ожидает анализа"
    })


# =========================================================================
# НОВОЕ: ОТПРАВКА СООБЩЕНИЯ КЛИЕНТОМ (бригадиру или менеджеру)
# Два входа с одной моделью: контекстное (related_alert_id передан — с
# конкретной карточки проблемы) и общее (клиент сам выбрал получателя).
# =========================================================================
@csrf_exempt
async def client_send_message_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = body.get("project_id")
    project = await Project.objects.filter(id=project_id).afirst()
    if not project:
        return JsonResponse({"status": "error", "message": "Объект не найден"}, status=404)

    is_member = await ProjectMember.objects.filter(user=user, project=project).aexists()
    if not is_member:
        return JsonResponse({"status": "forbidden", "message": "Этот объект вам не принадлежит"}, status=403)

    target_role = body.get("target_role")
    if target_role not in ("foreman", "manager"):
        return JsonResponse({"status": "error", "message": "Некорректный получатель"}, status=400)

    text = (body.get("text") or "").strip()
    if not text:
        return JsonResponse({"status": "error", "message": "Пустое сообщение"}, status=400)

    related_alert = None
    related_alert_id = body.get("related_alert_id")
    if related_alert_id:
        related_alert = await Alert.objects.filter(id=related_alert_id, project=project).afirst()

    msg = await ClientMessage.objects.acreate(
        project=project, client=user, target_role=target_role,
        related_alert=related_alert, text=text,
    )

    # Лёгкий пинг получателю — без содержания сообщения, только куда идти
    from config import BOT_TOKEN
    from aiogram import Bot
    bot = Bot(token=BOT_TOKEN)
    try:
        if target_role == "foreman":
            foreman_ids = ProjectMember.objects.filter(
                project=project, user__role="foreman"
            ).values_list('user_id', flat=True)
            recipients_qs = User.objects.filter(id__in=foreman_ids)
        else:
            recipients_qs = User.objects.filter(role="manager")

        async for r in recipients_qs:
            if r.telegram_user_id:
                try:
                    await bot.send_message(
                        chat_id=r.telegram_user_id,
                        text=(
                            f"💬 Новое сообщение от {user.first_name} — объект «{project.name}». "
                            f"Перейдите в «Сообщения», чтобы ответить."
                        )
                    )
                except Exception as e:
                    print(f"[ClientMessage] Не удалось уведомить {r.id}: {e}")
    finally:
        await bot.session.close()

    return JsonResponse({"status": "ok", "message_id": msg.id})


# =========================================================================
# НОВОЕ: ФОТО ДЛЯ КЛИЕНТА (прокси, тот же принцип, что и у менеджера) —
# токен бота используется только на сервере, никогда не уходит в браузер.
# Проверяем, что клиент реально участник ИМЕННО ТОГО объекта, которому
# принадлежит фото — не просто "залогинен как клиент".
# =========================================================================
def client_photo_image_api(request, media_asset_id):
    import httpx
    from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotFound
    from config import BOT_TOKEN

    init_data = request.GET.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return HttpResponseForbidden("Не удалось подтвердить личность через Telegram")

    tg_user_id = verified["user"]["id"]
    user = User.objects.filter(telegram_user_id=tg_user_id).first()
    if not user:
        return HttpResponseForbidden("Пользователь не найден")

    asset = MediaAsset.objects.filter(id=media_asset_id).select_related('report__project').first()
    if not asset:
        return HttpResponseNotFound("Фото не найдено")

    is_member = ProjectMember.objects.filter(user=user, project=asset.report.project).exists()
    if not is_member:
        return HttpResponseForbidden("Это фото относится к другому объекту")

    # НОВОЕ: сначала пробуем настоящий файл на нашем сервере — быстрее и не
    # зависит от Telegram. В Telegram идём, только если файл ещё не скачан
    # (старые записи до этой правки, либо скачивание тогда не удалось).
    if asset.image:
        try:
            with asset.image.open('rb') as f:
                return HttpResponse(f.read(), content_type="image/jpeg")
        except Exception as e:
            print(f"[Photo] Не удалось прочитать локальный файл, пробуем Telegram: {e}")

    try:
        with httpx.Client(timeout=10) as client:
            file_info = client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getFile", params={"file_id": asset.telegram_file_id}).json()
            file_path = file_info["result"]["file_path"]
            image_resp = client.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}")
        return HttpResponse(image_resp.content, content_type="image/jpeg")
    except Exception as e:
        return HttpResponseNotFound(f"Не удалось загрузить фото: {e}")


# =========================================================================
# НОВОЕ: ЧАТ С ИИ ДЛЯ КЛИЕНТА — строго по ЕГО объекту (project_id берём из
# проверенного членства в объекте, а не из того, что "попросил" вопрос).
# =========================================================================
@csrf_exempt
async def client_chat_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = body.get("project_id")
    is_member = await ProjectMember.objects.filter(user=user, project_id=project_id).aexists()
    if not is_member:
        return JsonResponse({"status": "forbidden", "message": "Этот объект вам не принадлежит"}, status=403)

    question = (body.get("question") or "").strip()
    if not question:
        return JsonResponse({"status": "error", "message": "Пустой вопрос"}, status=400)

    # НОВОЕ: реальная память — сохраняем в базу и подгружаем последние
    # сообщения ЭТОГО пользователя по ЭТОМУ объекту, передаём их ИИ как
    # настоящий контекст разговора (раньше история была только на экране,
    # ИИ её вообще не видел).
    from core.models import ClientAiChatMessage
    from services.ai_service import answer_client_question, sanitize_client_response

    history = []
    async for m in ClientAiChatMessage.objects.filter(project_id=project_id, user=user).order_by('-created_at')[:20]:
        history.append(m)
    history.reverse()
    history_for_ai = [{"role": "user" if m.role == "user" else "assistant", "content": m.text} for m in history]

    await ClientAiChatMessage.objects.acreate(project_id=project_id, user=user, role="user", text=question)

    answer = await answer_client_question(int(project_id), question, history=history_for_ai, is_manager=(user.role == "manager"))

    if answer is None:
        answer = "⚠️ ИИ временно недоступен, попробуйте ещё раз чуть позже."
    else:
        answer = sanitize_client_response(answer)

    await ClientAiChatMessage.objects.acreate(project_id=project_id, user=user, role="ai", text=answer)

    return JsonResponse({"status": "ok", "answer": answer})


# =========================================================================
# НОВОЕ: УДАЛЕНИЕ ЗАГРУЖЕННОЙ СМЕТЫ — клиент может убрать ненужный файл
# из списка ("+", чтобы добавить ещё, и крестик, чтобы убрать лишнее).
# =========================================================================
@csrf_exempt
async def client_delete_smeta_api(request, upload_id):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    upload = await SmetaUpload.objects.filter(id=upload_id, uploaded_by=user).afirst()
    if not upload:
        return JsonResponse({"status": "not_found", "message": "Файл не найден"}, status=404)

    await upload.adelete()
    return JsonResponse({"status": "ok"})


# =========================================================================
# НОВОЕ: ФОТО УЧАСТНИКА КОМАНДЫ (для карточки в разделе "Команда") —
# тот же принцип прокси, что и у фото отчётов: токен бота не уходит в
# браузер. Доступ только если запрашивающий клиент реально состоит
# в ТОМ ЖЕ объекте, что и участник, чья фотография запрашивается.
# =========================================================================
def client_team_photo_api(request, verification_id):
    import httpx
    from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotFound
    from config import BOT_TOKEN

    init_data = request.GET.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return HttpResponseForbidden("Не удалось подтвердить личность через Telegram")

    tg_user_id = verified["user"]["id"]
    requester = User.objects.filter(telegram_user_id=tg_user_id).first()
    if not requester:
        return HttpResponseForbidden("Пользователь не найден")

    verif = UserVerification.objects.filter(id=verification_id, status="approved").first()
    if not verif or (not verif.photo_file_id and not verif.photo_image):
        return HttpResponseNotFound("Фото не найдено")

    # Общий ли объект у запрашивающего и у владельца карточки
    requester_projects = set(ProjectMember.objects.filter(user=requester).values_list('project_id', flat=True))
    target_projects = set(ProjectMember.objects.filter(user=verif.user).values_list('project_id', flat=True))
    if not (requester_projects & target_projects):
        return HttpResponseForbidden("Этот участник не относится к вашему объекту")

    if verif.photo_image:
        try:
            with verif.photo_image.open('rb') as f:
                return HttpResponse(f.read(), content_type="image/jpeg")
        except Exception as e:
            print(f"[TeamPhoto] Не удалось прочитать локальный файл, пробуем Telegram: {e}")

    try:
        with httpx.Client(timeout=10) as client:
            file_info = client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getFile", params={"file_id": verif.photo_file_id}).json()
            file_path = file_info["result"]["file_path"]
            image_resp = client.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}")
        return HttpResponse(image_resp.content, content_type="image/jpeg")
    except Exception as e:
        return HttpResponseNotFound(f"Не удалось загрузить фото: {e}")


def manager_team_photo_api(request, verification_id):
    """Фото участника команды для менеджера — тот же принцип прокси, что
    и у клиента, но без проверки "тот же объект" (менеджер видит всех)."""
    import httpx
    from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotFound
    from config import BOT_TOKEN

    init_data = request.GET.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return HttpResponseForbidden("Не удалось подтвердить личность через Telegram")

    tg_user_id = verified["user"]["id"]
    requester = User.objects.filter(telegram_user_id=tg_user_id).first()
    if not requester or requester.role != "manager":
        return HttpResponseForbidden("Доступ только для менеджеров")

    verif = UserVerification.objects.filter(id=verification_id, status="approved").first()
    if not verif or (not verif.photo_file_id and not verif.photo_image):
        return HttpResponseNotFound("Фото не найдено")

    if verif.photo_image:
        try:
            with verif.photo_image.open('rb') as f:
                return HttpResponse(f.read(), content_type="image/jpeg")
        except Exception as e:
            print(f"[ManagerTeamPhoto] Не удалось прочитать локальный файл: {e}")

    try:
        with httpx.Client(timeout=10) as client:
            file_info = client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getFile", params={"file_id": verif.photo_file_id}).json()
            file_path = file_info["result"]["file_path"]
            image_resp = client.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}")
        return HttpResponse(image_resp.content, content_type="image/jpeg")
    except Exception as e:
        return HttpResponseNotFound(f"Не удалось загрузить фото: {e}")


# =========================================================================
# НОВОЕ: сообщение конкретному участнику проекта (вкладка "Команда") — не
# только роли (бригадир/менеджер), а любому сотруднику на объекте.
# =========================================================================
@csrf_exempt
async def client_message_to_staff_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    client_user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not client_user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = body.get("project_id")
    to_user_id = body.get("to_user_id")
    text = (body.get("text") or "").strip()
    if not text:
        return JsonResponse({"status": "error", "message": "Пустое сообщение"}, status=400)

    is_member = await ProjectMember.objects.filter(user=client_user, project_id=project_id).aexists()
    if not is_member:
        return JsonResponse({"status": "forbidden", "message": "Этот объект вам не принадлежит"}, status=403)

    target_user = await User.objects.filter(id=to_user_id).afirst()
    if not target_user:
        return JsonResponse({"status": "not_found", "message": "Сотрудник не найден"}, status=404)

    is_target_member = await ProjectMember.objects.filter(user=target_user, project_id=project_id).aexists()
    if not is_target_member:
        return JsonResponse({"status": "forbidden", "message": "Этот сотрудник не относится к вашему объекту"}, status=403)

    message = await ClientMessage.objects.acreate(
        project_id=project_id, client=client_user, target_user=target_user, text=text,
    )

    # Уведомляем адресата прямо в Telegram
    if target_user.telegram_user_id:
        try:
            import requests
            from config import BOT_TOKEN
            requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": target_user.telegram_user_id,
                    "text": f"Сообщение от клиента ({client_user.first_name}):\n\n{text}",
                },
                timeout=10,
            )
        except Exception as e:
            print(f"[ClientMessage] Не удалось уведомить {target_user.id}: {e}")

    return JsonResponse({"status": "ok"})


# =========================================================================
# НОВОЕ: проверка договора сотрудника через ИИ (вкладка "Команда"). ЧЕСТНО:
# это НЕ юридическая проверка подлинности — только базовая проверка "похоже
# ли это на настоящий документ" (см. ai_service.py:check_employee_contract).
# =========================================================================
@csrf_exempt
async def client_check_contract_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    init_data = request.POST.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    tg_user_id = verified["user"]["id"]
    client_user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not client_user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = request.POST.get("project_id")
    employee_id = request.POST.get("employee_id")
    uploaded_file = request.FILES.get("file")

    if not uploaded_file:
        return JsonResponse({"status": "error", "message": "Файл не прислан"}, status=400)

    is_member = await ProjectMember.objects.filter(user=client_user, project_id=project_id).aexists()
    if not is_member:
        return JsonResponse({"status": "forbidden", "message": "Этот объект вам не принадлежит"}, status=403)

    employee = await User.objects.filter(id=employee_id).afirst()
    if not employee:
        return JsonResponse({"status": "not_found", "message": "Сотрудник не найден"}, status=404)

    check = await EmployeeContractCheck.objects.acreate(
        employee=employee, uploaded_by=client_user, file=uploaded_file,
    )

    # ИИ-проверка "похоже ли на настоящий документ" — честно, без притязаний
    # на юридическую подлинность.
    try:
        from services.ai_service import check_employee_contract
        from config import BOT_TOKEN
        import httpx

        # Для vision-модели нужна прямая ссылка — используем нашу же
        # сохранённую копию файла (обходим Telegram, раз файл уже у нас).
        file_url = request.build_absolute_uri(check.file.url)
        # check_employee_contract ожидает telegram file_id — у нас его нет,
        # т.к. файл пришёл напрямую через веб-форму. Анализируем напрямую
        # по ссылке через vision-модель, минуя Telegram.
        from services.ai_client import call_vision_model
        system_prompt = (
            "Тебе показывают документ, присланный как трудовой договор с сотрудником "
            "строительной компании. ВАЖНО: ты НЕ можешь и не должен определять "
            "юридическую подлинность — только базовую проверку: похоже ли это "
            "ВООБЩЕ на настоящий трудовой договор (формат, стороны, даты, подписи) "
            "— а не на случайную картинку или другой документ. Ответь СТРОГО:\n"
            "ПОХОЖЕ: да / нет\nКОММЕНТАРИЙ: [одно короткое предложение]"
        )
        raw = await call_vision_model(system_prompt, "Проверь этот документ.", file_url, max_tokens=200)
        looks_legitimate = None
        note = ""
        if raw:
            for line in raw.split("\n"):
                if line.strip().upper().startswith("ПОХОЖЕ:"):
                    looks_legitimate = "да" in line.lower()
                elif line.strip().upper().startswith("КОММЕНТАРИЙ:"):
                    note = line.split(":", 1)[1].strip()
        check.looks_legitimate = looks_legitimate
        check.ai_note = note
        await check.asave()
    except Exception as e:
        print(f"[ContractCheck] Не удалось проверить документ через ИИ: {e}")
        check.ai_note = "Не удалось проверить через ИИ — проверьте вручную."
        await check.asave()

    return JsonResponse({
        "status": "ok",
        "looks_legitimate": check.looks_legitimate,
        "note": check.ai_note,
    })


# =========================================================================
# НОВОЕ: загрузка документа (договор/фото/другое) к конкретной закупке —
# счёту (Invoice) или расходу (MaterialConsumption). Раздел "Бюджет".
# =========================================================================
@csrf_exempt
async def client_upload_purchase_document_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    init_data = request.POST.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    tg_user_id = verified["user"]["id"]
    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = request.POST.get("project_id")
    invoice_id = request.POST.get("invoice_id") or None
    expense_id = request.POST.get("expense_id") or None
    doc_type = request.POST.get("doc_type", "other")
    uploaded_file = request.FILES.get("file")

    if not uploaded_file:
        return JsonResponse({"status": "error", "message": "Файл не прислан"}, status=400)
    if not invoice_id and not expense_id:
        return JsonResponse({"status": "error", "message": "Не указана закупка"}, status=400)

    is_member = await ProjectMember.objects.filter(user=user, project_id=project_id).aexists()
    if not is_member:
        return JsonResponse({"status": "forbidden", "message": "Этот объект вам не принадлежит"}, status=403)

    doc = await PurchaseDocument.objects.acreate(
        invoice_id=invoice_id,
        material_consumption_id=expense_id,
        doc_type=doc_type,
        file=uploaded_file,
        original_name=uploaded_file.name,
        uploaded_by=user,
    )

    return JsonResponse({"status": "ok", "documentId": doc.id, "url": doc.file.url, "docType": doc.get_doc_type_display()})


# =========================================================================
# НОВОЕ: "Смета" как отдельная вкладка-чат в Mini App — та же логика, что
# уже работает в боте (тот же промпт, тот же принцип общения, живой
# веб-поиск, "идеальная смета"), просто доступна прямо в кабинете клиента.
# Показывается только если у объекта включена галочка smeta_enabled.
# =========================================================================

def _resize_image_for_ai(file_bytes: bytes, max_side: int = 1600, quality: int = 85) -> bytes:
    """
    НОВОЕ: сжимает фото перед отправкой в ИИ. Необработанное фото с
    телефона может весить 8-15+ МБ при разрешении, которое избыточно для
    того, чтобы модель прочитала текст/детали на чертеже — это просто
    делало сам запрос к ИИ намного дольше (вплоть до принудительного
    убийства процесса по тайм-ауту при нескольких таких фото разом).
    Разумный размер (1600px по длинной стороне) сохраняет читаемость, но
    в разы уменьшает вес файла и время обработки.

    При любой ошибке (повреждённый файл и т.п.) — честно возвращаем
    исходные байты как есть, не роняем всю загрузку из-за сжатия.
    """
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(file_bytes))
        img = img.convert("RGB")
        w, h = img.size
        if max(w, h) > max_side:
            scale = max_side / max(w, h)
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()
    except Exception as e:
        print(f"[Smeta] Не удалось сжать фото, используем оригинал: {e}")
        return file_bytes


@csrf_exempt
async def client_smeta_upload_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    init_data = request.POST.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    tg_user_id = verified["user"]["id"]
    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = request.POST.get("project_id")
    # ИЗМЕНЕНО: раньше принимали ровно один файл (request.FILES.get("file")).
    # Теперь — до 10 файлов разом (например, несколько страниц чертежа), и
    # необязательный текстовый запрос клиента вместе с ними (например,
    # "составь мне смету по этому проекту" или уточнение).
    uploaded_files = request.FILES.getlist("files") or ([request.FILES.get("file")] if request.FILES.get("file") else [])
    user_instruction = (request.POST.get("instruction") or "").strip() or None
    if not uploaded_files:
        return JsonResponse({"status": "error", "message": "Файл не прислан"}, status=400)
    # ИЗМЕНЕНО: временно снизили с 10 до 5 — пока разбираемся с зависанием
    # при составлении сметы с нуля по нескольким фото чертежа, меньше фото
    # за раз снижает нагрузку на запрос к ИИ.
    uploaded_files = uploaded_files[:5]

    is_enabled = await ProjectMember.objects.filter(user=user, project_id=project_id, smeta_enabled=True).aexists()
    if not is_enabled:
        return JsonResponse({"status": "forbidden", "message": "Смета недоступна для этого объекта"}, status=403)

    from services.file_parser import extract_text_excel, extract_text_docx
    from services.ai_service import analyze_smeta_document, sanitize_client_response
    from django.core.files.base import ContentFile
    import time as _time
    _t0 = _time.monotonic()

    # НОВОЕ: если среди присланных файлов есть хотя бы одно фото/скан —
    # считаем всю пачку фото-документом (несколько страниц чертежа/сметы
    # разом уходят модели ОДНИМ запросом). Если это ровно один файл
    # Excel/Word/PDF с текстовым слоем — как раньше, через извлечение текста.
    image_exts = (".jpg", ".jpeg", ".png")
    any_images = any(f.name.lower().endswith(image_exts) for f in uploaded_files)

    filenames = [f.name for f in uploaded_files]
    filename = filenames[0]
    print(f"[Smeta timing] Файлы получены ({len(uploaded_files)} шт., {[f.size for f in uploaded_files]} байт) — {_time.monotonic()-_t0:.1f}с")

    raw_text = None
    if any_images:
        import asyncio
        raw_image_bytes = [f.read() for f in uploaded_files if f.name.lower().endswith(image_exts)]
        print(f"[Smeta timing] Файлы прочитаны в память — {_time.monotonic()-_t0:.1f}с")
        file_bytes_list = await asyncio.gather(*[asyncio.to_thread(_resize_image_for_ai, b) for b in raw_image_bytes])
        print(f"[Smeta timing] Сжатие фото завершено (итоговые размеры: {[len(b) for b in file_bytes_list]} байт) — {_time.monotonic()-_t0:.1f}с")
        first_file_bytes = file_bytes_list[0]

        # ИЗМЕНЕНО: раньше отправляли фото модели заново на КАЖДОЕ сообщение
        # в разговоре — медленно, дорого, и на нескольких фото сразу (много
        # изображений в одном content-массиве) не поддерживает живой поиск
        # одновременно. Теперь превращаем фото в подробный текст ОДИН РАЗ,
        # дальше весь разговор — обычный надёжный текстовый чат с живым
        # поиском (как для Excel/Word).
        from services.ai_service import describe_project_document
        raw_text = await describe_project_document(file_bytes_list[0], filenames[0], is_pdf=False)
        print(f"[Smeta timing] Фото описано текстом — {_time.monotonic()-_t0:.1f}с")
        if raw_text is None:
            return JsonResponse({"status": "error", "message": "ИИ временно недоступен, попробуйте ещё раз чуть позже."}, status=503)
        summary = await analyze_smeta_document(raw_text=raw_text, user_instruction=user_instruction)
        print(f"[Smeta timing] Ответ от ИИ получен (или None при сбое) — {_time.monotonic()-_t0:.1f}с")
    else:
        uploaded_file = uploaded_files[0]
        lower = filename.lower()
        first_file_bytes = uploaded_file.read()
        print(f"[Smeta timing] Документ прочитан в память ({lower}) — {_time.monotonic()-_t0:.1f}с")

        if lower.endswith((".xlsx", ".xls")):
            raw_text = extract_text_excel(first_file_bytes)
            print(f"[Smeta timing] Excel текст извлечён — {_time.monotonic()-_t0:.1f}с")
            summary = await analyze_smeta_document(raw_text=raw_text, user_instruction=user_instruction)
            print(f"[Smeta timing] Ответ от ИИ получен (или None) — {_time.monotonic()-_t0:.1f}с")
        elif lower.endswith(".docx"):
            raw_text = extract_text_docx(first_file_bytes)
            print(f"[Smeta timing] Word текст извлечён — {_time.monotonic()-_t0:.1f}с")
            summary = await analyze_smeta_document(raw_text=raw_text, user_instruction=user_instruction)
            print(f"[Smeta timing] Ответ от ИИ получен (или None) — {_time.monotonic()-_t0:.1f}с")
        elif lower.endswith(".pdf"):
            # ИЗМЕНЕНО: PDF теперь тоже сначала превращается в подробный
            # текст ОДИН РАЗ (модель читает PDF напрямую для ЭТОГО шага —
            # тут это надёжно работает, мы уже проверили), а весь дальнейший
            # разговор идёт по обычному надёжному текстовому пути с живым
            # поиском — не нужно заново слать тяжёлый файл на каждое
            # сообщение, и веб-поиск теперь доступен на любом шаге разговора.
            from services.ai_service import describe_project_document
            raw_text = await describe_project_document(first_file_bytes, filename, is_pdf=True)
            print(f"[Smeta timing] PDF описан текстом — {_time.monotonic()-_t0:.1f}с")
            if raw_text is None:
                return JsonResponse({"status": "error", "message": "ИИ временно недоступен, попробуйте ещё раз чуть позже."}, status=503)
            summary = await analyze_smeta_document(raw_text=raw_text, user_instruction=user_instruction)
            print(f"[Smeta timing] Ответ от ИИ получен (или None) — {_time.monotonic()-_t0:.1f}с")
        else:
            return JsonResponse({"status": "error", "message": "Формат не подходит — пришлите фото, PDF, Excel или Word."}, status=400)

    if summary is None:
        return JsonResponse({"status": "error", "message": "ИИ временно недоступен, попробуйте ещё раз чуть позже."}, status=503)

    summary = sanitize_client_response(summary)

    # ИЗМЕНЕНО: "хотите скорректированную смету?" имеет смысл только когда
    # у нас есть РЕАЛЬНЫЙ текст сметы (Excel/Word) — эта функция рассчитана
    # на сравнение "было/стало" по конкретным позициям с ценами. Для PDF и
    # фото у raw_text теперь просто заглушка (мы больше не разбираем их
    # сами) — предлагать этот сценарий там нечестно, он всё равно сломается
    # без реальных данных. Для PDF/фото первый же ответ УЖЕ содержит
    # построенную смету (если это был проект) — отдельного "улучшения" не
    # требуется.
    has_real_text = bool(raw_text) and not raw_text.startswith("[")

    upload = await SmetaUpload.objects.acreate(
        project_id=project_id, uploaded_by=user,
        original_name=filename, status="processed",
        analysis_summary=summary, raw_extracted_text=raw_text,
        analyzed_at=timezone.now(), ideal_smeta_offered=has_real_text,
    )
    upload.file = ContentFile(first_file_bytes, name=filename)
    await upload.asave()

    files_label = f"{len(uploaded_files)} файлов" if len(uploaded_files) > 1 else filename
    user_message_text = f"Загружено: {files_label}"
    if user_instruction:
        user_message_text += f"\n{user_instruction}"

    await SmetaChatMessage.objects.acreate(project_id=project_id, user=user, role="user", text=user_message_text, file_name=filename)
    await SmetaChatMessage.objects.acreate(project_id=project_id, user=user, role="ai", text=summary)

    return JsonResponse({"status": "ok", "answer": summary})


@csrf_exempt
async def client_smeta_message_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = body.get("project_id")
    question = (body.get("question") or "").strip()
    if not question:
        return JsonResponse({"status": "error", "message": "Пустой вопрос"}, status=400)

    upload = await SmetaUpload.objects.filter(
        project_id=project_id, uploaded_by=user, status="processed"
    ).order_by('-analyzed_at').afirst()
    if not upload:
        return JsonResponse({"status": "error", "message": "Сначала загрузите смету файлом."}, status=400)

    # ИЗМЕНЕНО: полностью убрали пересылку самого файла (PDF/фото) на каждое
    # сообщение — документ уже превращён в подробный текст ОДИН РАЗ при
    # загрузке (describe_project_document). Теперь весь разговор — обычный
    # надёжный текстовый чат с живым поиском (тот же путь, что уже хорошо
    # работает для Excel/Word) — свободный, без принудительных сценариев.
    from services.ai_service import (
        answer_smeta_followup_question, extract_materials_from_project,
        find_real_prices_for_materials, build_project_smeta_excel, sanitize_client_response,
    )

    await SmetaChatMessage.objects.acreate(project_id=project_id, user=user, role="user", text=question)

    history_qs = SmetaChatMessage.objects.filter(
        project_id=project_id, user=user
    ).order_by('created_at')
    chat_history = []
    async for m in history_qs:
        chat_history.append({"role": "user" if m.role == "user" else "assistant", "content": m.text})
    chat_history = chat_history[:-1] if chat_history else []

    # НОВОЕ: если клиент просит именно ФАЙЛ/точные цены — отдельный, более
    # тщательный путь: список материалов (из уже готового текстового
    # описания) → реальные цены живым поиском → настоящий Excel-файл.
    # Расширенный список слов + признак "клиент отвечает на уточняющий
    # вопрос" — ловит естественные формулировки, не только точные фразы.
    file_request_keywords = [
        "файл", "excel", "эксель", "скачать", "точные цены", "точную смету",
        "полную смету", "с ссылками", "со ссылками", "настоящие цены",
        "реальные цены", "найти цены", "найди цены", "построй смету",
        "составь смету", "начина", "смету стро", "с ценами",
    ]
    wants_file = any(kw in question.lower() for kw in file_request_keywords)

    if not wants_file and chat_history:
        last_ai_message = next((m["content"] for m in reversed(chat_history) if m["role"] == "assistant"), "")
        looks_like_clarifying_question = "?" in last_ai_message or "уточнени" in last_ai_message.lower()
        if looks_like_clarifying_question:
            wants_file = True

    file_url = None

    if wants_file:
        recent_user_messages = [m["content"] for m in chat_history if m["role"] == "user"][-4:]
        combined_instruction = "\n".join(recent_user_messages + [question])
        materials_result = await extract_materials_from_project(upload.raw_extracted_text or "", combined_instruction)
        if materials_result["status"] != "ok":
            answer = "Не удалось составить список материалов — попробуйте переформулировать запрос или чуть позже."
        else:
            pricing_result = await find_real_prices_for_materials(materials_result["items"])
            if pricing_result["status"] != "ok":
                answer = "Не удалось найти актуальные цены — попробуйте ещё раз чуть позже."
            else:
                import os
                import tempfile
                from django.core.files.base import ContentFile as _CF

                with tempfile.TemporaryDirectory() as tmp_dir:
                    file_path = os.path.join(tmp_dir, "smeta_proekta.xlsx")
                    build_project_smeta_excel(pricing_result["items"], pricing_result["total"], file_path)
                    with open(file_path, 'rb') as f:
                        excel_bytes = f.read()

                upload.ideal_smeta_file = _CF(excel_bytes, name="Смета_по_проекту.xlsx")
                await upload.asave()
                file_url = request.build_absolute_uri(upload.ideal_smeta_file.url)

                answer = (
                    f"Смета готова — можете скачать файл с полным списком материалов, "
                    f"количеством, реальными ценами и ссылками.\n\n"
                    f"Позиций: {len(pricing_result['items'])}\n"
                    f"ИТОГО: {pricing_result['total']:.2f} BYN"
                )
    else:
        answer = await answer_smeta_followup_question(
            upload.raw_extracted_text or "", upload.analysis_summary or "", question
        )

    if answer is None:
        answer = "⚠️ ИИ временно недоступен, попробуйте ещё раз чуть позже."
    else:
        answer = sanitize_client_response(answer)

    await SmetaChatMessage.objects.acreate(project_id=project_id, user=user, role="ai", text=answer, attached_file_url=file_url or "")

    return JsonResponse({"status": "ok", "answer": answer, "fileUrl": file_url})


# =========================================================================
# НОВОЕ: ПОЛНОЦЕННАЯ ПЕРЕПИСКА КЛИЕНТ ↔ СОТРУДНИК (StaffChatMessage) — не
# важно, из какого раздела кабинета клиент открыл чат ("Готовность" или
# "Команда") — это всегда один и тот же тред, определяется парой
# (объект, клиент, сотрудник).
# =========================================================================
@csrf_exempt
async def client_staff_chat_history_api(request):
    if request.method != "GET":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    init_data = request.GET.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    tg_user_id = verified["user"]["id"]
    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = request.GET.get("project_id")
    staff_id = request.GET.get("staff_id")
    if not project_id or not staff_id:
        return JsonResponse({"status": "error", "message": "Не хватает параметров"}, status=400)

    staff_user = await User.objects.filter(id=staff_id).afirst()
    if not staff_user:
        return JsonResponse({"status": "not_found", "message": "Сотрудник не найден"}, status=404)

    is_member = await ProjectMember.objects.filter(project_id=project_id, user=user).aexists()
    if not is_member:
        return JsonResponse({"status": "forbidden", "message": "Нет доступа к этому объекту"}, status=403)

    messages = []
    async for m in StaffChatMessage.objects.filter(
        project_id=project_id, client=user, staff=staff_user
    ).select_related('sender').order_by('created_at'):
        messages.append({
            "id": m.id,
            "text": m.text,
            "fromMe": m.sender_id == user.id,
            "createdAt": m.created_at.strftime("%d.%m.%Y %H:%M"),
        })

    # Отмечаем сообщения ОТ сотрудника прочитанными — клиент их сейчас видит.
    await StaffChatMessage.objects.filter(
        project_id=project_id, client=user, staff=staff_user, is_read=False
    ).exclude(sender=user).aupdate(is_read=True)

    staff_verif = await UserVerification.objects.filter(user=staff_user).afirst()
    staff_name = staff_verif.full_name if (staff_verif and staff_verif.status == "approved" and staff_verif.full_name) else staff_user.first_name

    return JsonResponse({"status": "ok", "messages": messages, "staffName": staff_name})


@csrf_exempt
async def client_staff_chat_send_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = body.get("project_id")
    staff_id = body.get("staff_id")
    text = (body.get("text") or "").strip()
    if not project_id or not staff_id or not text:
        return JsonResponse({"status": "error", "message": "Не хватает данных"}, status=400)

    staff_user = await User.objects.filter(id=staff_id).afirst()
    if not staff_user:
        return JsonResponse({"status": "not_found", "message": "Сотрудник не найден"}, status=404)

    project = await Project.objects.filter(id=project_id).afirst()
    is_member = await ProjectMember.objects.filter(project_id=project_id, user=user).aexists()
    if not is_member:
        return JsonResponse({"status": "forbidden", "message": "Нет доступа к этому объекту"}, status=403)

    msg = await StaffChatMessage.objects.acreate(
        project=project, client=user, staff=staff_user, sender=user, text=text,
    )

    # Уведомляем сотрудника в Telegram — с кнопкой "Ответить" прямо здесь,
    # без необходимости отдельно заходить в раздел "Сообщения".
    try:
        from config import BOT_TOKEN
        from aiogram import Bot
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        bot = Bot(token=BOT_TOKEN)
        client_name = user.first_name or "Клиент"
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Ответить", callback_data=f"reply_staffchat:{staff_user.id}:{user.id}:{project.id}")
        ]])
        await bot.send_message(
            chat_id=staff_user.telegram_user_id,
            text=f"💬 Новое сообщение от {client_name} по объекту «{project.name}»:\n\n{text}",
            reply_markup=kb,
        )
        await bot.session.close()
    except Exception as e:
        print(f"[StaffChat] Не удалось уведомить сотрудника: {e}")

    return JsonResponse({"status": "ok", "messageId": msg.id, "createdAt": msg.created_at.strftime("%d.%m.%Y %H:%M")})


@csrf_exempt
async def manager_invoice_decision_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user or user.role != "manager":
        return JsonResponse({"status": "forbidden", "message": "Нет доступа"}, status=403)

    invoice_id = body.get("invoice_id")
    decision = body.get("decision")
    reason = (body.get("reason") or "").strip()

    invoice = await Invoice.objects.filter(id=invoice_id).select_related('project', 'supplier').afirst()
    if not invoice or invoice.status != "pending_owner":
        return JsonResponse({"status": "error", "message": "Счёт не найден или уже обработан"}, status=400)

    if decision == "approve":
        invoice.status = "approved_for_payment"
        invoice.approved_for_payment_at = timezone.now()
        await invoice.asave()
        return JsonResponse({"status": "ok"})

    if decision == "reject":
        invoice.status = "disputed"
        invoice.dispute_comment = reason
        await invoice.asave()

        accountants = User.objects.filter(role="accountant")
        try:
            from config import BOT_TOKEN
            from aiogram import Bot
            bot = Bot(token=BOT_TOKEN)
            async for acc in accountants:
                if acc.telegram_user_id:
                    await bot.send_message(
                        chat_id=acc.telegram_user_id,
                        text=f"⚠️ Счёт {invoice.doc_no or 'Б/Н'} на {invoice.total_amount} BYN отклонён владельцем.\n\nПричина: {reason or 'не указана'}"
                    )
            await bot.session.close()
        except Exception as e:
            print(f"[ManagerInvoice] Не удалось уведомить бухгалтера: {e}")

        return JsonResponse({"status": "ok"})

    return JsonResponse({"status": "error", "message": "Неизвестное решение"}, status=400)


@csrf_exempt
async def manager_staff_chat_history_api(request):
    if request.method != "GET":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    init_data = request.GET.get("initData", "")
    verified = verify_telegram_init_data(init_data)
    if not verified:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=verified["user"]["id"]).afirst()
    if not user or user.role != "manager":
        return JsonResponse({"status": "forbidden", "message": "Доступ только для менеджеров и владельца"}, status=403)

    project_id = request.GET.get("project_id")
    staff_id = request.GET.get("staff_id")
    staff_user = await User.objects.filter(id=staff_id).afirst()
    if not staff_user:
        return JsonResponse({"status": "not_found", "message": "Сотрудник не найден"}, status=404)

    messages = []
    async for m in StaffChatMessage.objects.filter(
        project_id=project_id, client=user, staff=staff_user
    ).select_related('sender').order_by('created_at'):
        messages.append({
            "id": m.id,
            "text": m.text,
            "fromMe": m.sender_id == user.id,
            "createdAt": m.created_at.strftime("%d.%m.%Y %H:%M"),
        })

    await StaffChatMessage.objects.filter(
        project_id=project_id, client=user, staff=staff_user, is_read=False
    ).exclude(sender=user).aupdate(is_read=True)

    return JsonResponse({"status": "ok", "messages": messages})


@csrf_exempt
async def manager_staff_chat_send_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user or user.role != "manager":
        return JsonResponse({"status": "forbidden", "message": "Доступ только для менеджеров и владельца"}, status=403)

    project_id = body.get("project_id")
    staff_id = body.get("staff_id")
    text = (body.get("text") or "").strip()
    if not project_id or not staff_id or not text:
        return JsonResponse({"status": "error", "message": "Не хватает данных"}, status=400)

    staff_user = await User.objects.filter(id=staff_id).afirst()
    project = await Project.objects.filter(id=project_id).afirst()
    if not staff_user or not project:
        return JsonResponse({"status": "not_found", "message": "Не найдено"}, status=404)

    msg = await StaffChatMessage.objects.acreate(
        project=project, client=user, staff=staff_user, sender=user, text=text,
    )

    try:
        from config import BOT_TOKEN
        from aiogram import Bot
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        bot = Bot(token=BOT_TOKEN)
        manager_name = user.first_name or "Менеджер"
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Ответить", callback_data=f"reply_staffchat:{staff_user.id}:{user.id}:{project.id}")
        ]])
        await bot.send_message(
            chat_id=staff_user.telegram_user_id,
            text=f"💬 Сообщение от менеджера {manager_name} по объекту «{project.name}»:\n\n{text}",
            reply_markup=kb,
        )
        await bot.session.close()
    except Exception as e:
        print(f"[ManagerStaffChat] Не удалось уведомить сотрудника: {e}")

    return JsonResponse({"status": "ok", "messageId": msg.id, "createdAt": msg.created_at.strftime("%d.%m.%Y %H:%M")})


@csrf_exempt
async def client_set_language_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    language = body.get("language")
    if language not in ("ru", "en"):
        return JsonResponse({"status": "error", "message": "Некорректный язык"}, status=400)

    user.language = language
    await user.asave()

    return JsonResponse({"status": "ok", "language": language})


@csrf_exempt
async def client_select_maintenance_services_api(request):
    if request.method != "POST":
        return JsonResponse({"status": "error", "message": "Метод не поддерживается"}, status=405)

    body = _parse_json_body(request)
    tg_user_id = _resolve_tg_user_id(body)
    if not tg_user_id:
        return JsonResponse({"status": "forbidden", "message": "Не удалось подтвердить личность через Telegram"}, status=403)

    user = await User.objects.filter(telegram_user_id=tg_user_id).afirst()
    if not user:
        return JsonResponse({"status": "not_found", "message": "Пользователь не найден"}, status=404)

    project_id = body.get("project_id")
    service_types = body.get("service_types") or []

    valid_types = {c[0] for c in MaintenanceServiceSelection._meta.get_field('service_type').choices}
    service_types = [s for s in service_types if s in valid_types]
    if not service_types:
        return JsonResponse({"status": "error", "message": "Не выбрано ни одного вида обслуживания"}, status=400)

    is_member = await ProjectMember.objects.filter(user=user, project_id=project_id, maintenance_enabled=True).aexists()
    if not is_member:
        return JsonResponse({"status": "forbidden", "message": "Обслуживание недоступно для этого объекта"}, status=403)

    project = await Project.objects.aget(id=project_id)

    created_labels = []
    for service_type in service_types:
        obj, created = await MaintenanceServiceSelection.objects.aget_or_create(
            project=project, client=user, service_type=service_type,
            defaults={"status": "requested"},
        )
        if created:
            created_labels.append(obj.get_service_type_display())

    if created_labels:
        try:
            from config import BOT_TOKEN
            from aiogram import Bot
            bot = Bot(token=BOT_TOKEN)
            async for mgr in User.objects.filter(role="manager", is_active=True):
                if mgr.telegram_user_id:
                    await bot.send_message(
                        chat_id=mgr.telegram_user_id,
                        text=(
                            f"🔧 Клиент запросил обслуживание\n\n"
                            f"Объект: {project.name}\n"
                            f"Клиент: {user.first_name}\n"
                            f"Виды: {', '.join(created_labels)}\n\n"
                            f"Одобрить можно через админку."
                        )
                    )
            await bot.session.close()
        except Exception as e:
            print(f"[MaintenanceSelection] Не удалось уведомить менеджера: {e}")

    return JsonResponse({"status": "ok"})

