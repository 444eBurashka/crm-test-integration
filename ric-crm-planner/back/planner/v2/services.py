"""Операции записи v2 (контракт, разделы 5–8). Каждая выполняется в транзакции под блокировкой объекта.

Порядок проверок: права → версия → правила данных. Функции возвращают id изменённой сущности;
представление само загружает актуальное состояние.
"""

from django.db import IntegrityError, connection, transaction
from django.db.models import Count, F, Q
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from planner import kanban_sync
from planner.backlog.services import _apply_simple_fields, _check_date_order, _locked, _next_position, _team_member
from planner.models import (
    BacklogStage,
    BacklogSubtask,
    BacklogTask,
    BacklogWorkItem,
    KanbanBoard,
    KanbanColumn,
)

from . import inputs, selectors
from .access import FORBIDDEN, NOT_FOUND, PROTECTED_COLUMN, KanbanColumnRef, V2Access, get_v2_access
from .errors import V2Error
from .serializers import column_metadata, work_item_payload
from .statuses import COMPLETED

DONE = "done"  # BacklogStatus.DONE в БД; v2 отдаёт его как completed


class VersionConflict(V2Error):
    """409 `version_conflict`; актуальную сущность (`current`) добавляет представление."""

    def __init__(self, obj):
        super().__init__("version_conflict", "Объект уже изменён другим пользователем")
        self.obj = obj


# --- общие проверки --------------------------------------------------------------


def _lock(model, pk):
    return _locked(model.objects.select_for_update(), pk)


def _need(allowed: bool):
    if not allowed:
        raise PermissionDenied()


def _check_version(obj, version):
    if version != obj.version:
        raise VersionConflict(obj)


def _bump(obj):
    obj.version += 1
    obj.save()
    return obj.pk


def _member_or_none(access: V2Access, user_id, field):
    return None if user_id is None else _team_member(access, user_id, field)


def _require_open(status: str, message: str):
    if status == COMPLETED:
        raise V2Error("parent_completed", message)


# --- создание --------------------------------------------------------------------


STAGE_LOCK_NAMESPACE = 0x76320001  # первый ключ advisory-блокировки: «создание этапов v2»
INT4_MASK = 0x7FFFFFFF  # второй ключ — int4; редкое совпадение team_id лишь заставит две команды подождать друг друга


def _lock_team_stages(team_id: int):
    """Сериализует создание этапов одной команды: блокировка живёт до конца транзакции.

    Без неё два запроса читают одинаковый MAX(position) и получают одну позицию. На SQLite запись
    и так последовательна, поэтому SQL, специфичный для PostgreSQL, там не выполняется.
    """
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [STAGE_LOCK_NAMESPACE, team_id & INT4_MASK])


@transaction.atomic
def create_stage(access: V2Access, user, data) -> int:
    _need(access.can_create)
    _lock_team_stages(access.team_id)  # позицию считаем только после получения блокировки
    stage = BacklogStage.objects.create(
        team_id=access.team_id,
        title=data["title"],
        description=data.get("description", ""),
        position=_next_position(BacklogStage.objects.filter(team_id=access.team_id)),
        created_by=user,
    )
    return stage.pk


@transaction.atomic
def create_block(access: V2Access, user, stage_id: int, data) -> int:
    _need(access.can_create)
    stage = _lock(BacklogStage, stage_id)
    _require_open(selectors.load_stage(stage.pk).status, "Этап завершён: добавить блок нельзя")
    block = BacklogTask.objects.create(
        stage=stage,
        title=data["title"],
        description=data.get("description", ""),
        responsible=_member_or_none(access, data.get("responsible_id"), "responsible_id"),
        position=_next_position(BacklogTask.objects.filter(stage=stage)),
        created_by=user,
    )
    return block.pk


@transaction.atomic
def create_task(access: V2Access, user, block_id: int, data) -> int:
    _need(access.can_create)
    on_kanban = data.get("on_kanban", False)
    board = columns = None
    if on_kanban:  # порядок блокировок: доска → столбцы → родитель → задача (ТЗ Г5 §3.2)
        board, columns = _board_columns(access, create=True)
    block = _lock(BacklogTask, block_id)
    access = _recheck_access(access, user)
    _need(access.can_create)
    _require_open(selectors.load_block(block.pk).status, "Блок завершён: добавить задачу нельзя")
    _check_date_order(data.get("start_date"), data.get("end_date"))
    fields = dict(
        task=block,
        team_id=block.team_id,
        title=data["title"],
        description=data.get("description", ""),
        executor=_member_or_none(access, data.get("executor_id"), "executor_id"),
        start_date=data.get("start_date"),
        end_date=data.get("end_date"),
        position=_next_position(BacklogSubtask.objects.filter(task=block)),
        created_by=user,
    )
    if not on_kanban:
        return BacklogSubtask.objects.create(**fields).pk
    planned = next(item for item in columns if item.system_key == "planned")
    last = _last_position(planned, board.team_id)  # только задачи команды, без NULL (Г5-03)
    task = BacklogSubtask.objects.create(
        **fields, on_kanban=True, kanban_column=planned, kanban_position=0 if last is None else last + 1
    )
    _bump_membership(board, planned)
    return task.pk


@transaction.atomic
def create_work_item(access: V2Access, user, task_id: int, data) -> int:
    _need(access.can_create)
    # Состав работ карточки — часть сверяемого состава её столбца (ТЗ Г7 §2):
    # столбец захватывается до задачи, чтобы не создать цикл с путём доски.
    pre = BacklogSubtask.objects.filter(pk=task_id).first()
    if pre is None:
        raise Http404
    column = kanban_sync.lock_column_for_composition(pre.team_id, pre.kanban_column_id)
    task = _lock(BacklogSubtask, task_id)
    if (task.kanban_column_id or None) != (column.pk if column is not None else None):
        # Задачу перенесли на доску или сняли с неё между чтением и захватом:
        # безопасный отказ без частичных записей (паттерн Г5-07).
        raise VersionConflict(task)
    work = BacklogWorkItem.objects.create(
        subtask=task,
        title=data["title"],
        position=_next_position(BacklogWorkItem.objects.filter(subtask=task)),
        created_by=user,
    )
    if column is not None:
        kanban_sync.bump_membership(column)
    return work.pk


# --- изменение -------------------------------------------------------------------


@transaction.atomic
def update_stage(access: V2Access, stage_id: int, data) -> int:
    _need(access.can_edit)
    stage = _lock(BacklogStage, stage_id)
    _check_version(stage, data["version"])
    _apply_simple_fields(stage, data, ("title", "description"))
    return _bump(stage)


@transaction.atomic
def update_block(access: V2Access, block_id: int, data) -> int:
    _need(access.can_edit)
    block = _lock(BacklogTask, block_id)
    _check_version(block, data["version"])
    _apply_simple_fields(block, data, ("title", "description"))
    if "responsible_id" in data:
        block.responsible = _member_or_none(access, data["responsible_id"], "responsible_id")
    return _bump(block)


@transaction.atomic
def update_task(access: V2Access, user, task_id: int, data) -> tuple[int, V2Access]:
    _need(access.can_edit)
    pre = BacklogSubtask.objects.filter(pk=task_id).first()
    if pre is None:
        raise Http404
    flag_request = "on_kanban" in data
    flag = data.get("on_kanban")
    board = columns = None
    if flag_request and flag:
        # Порядок блокировок: доска → столбцы → родитель → задачи по PK (ТЗ Г5 §3.2).
        board, columns = _board_columns(access, create=True)
    elif flag_request and (pre.on_kanban or pre.kanban_column_id is not None):
        # Исключение размещённой или переходной задачи: доска уже есть, не создаём (Г5-02).
        board, columns = _board_columns(access, create=False)
    # Согласованная задача вне доски: доска не создаётся и не блокируется.
    block = _lock(BacklogTask, pre.task_id)
    # Захват: задача плюс карточки её столбца по снимку, при включении — и «Запланировано».
    nodes = Q(pk=task_id)
    if pre.kanban_column_id is not None:
        nodes |= Q(kanban_column_id=pre.kanban_column_id)
    if flag_request and flag and columns is not None:
        planned = next(item for item in columns if item.system_key == "planned")
        if planned.pk != pre.kanban_column_id:
            nodes |= Q(kanban_column_id=planned.pk)
    rows = _capture_tasks(nodes)
    task = next((row for row in rows if row.pk == task_id), None)
    if task is None:
        raise Http404  # успели удалить между чтением и блокировкой
    # Порядок после ожидания блокировок: доступ и право, затем снимок и версия (Г5-07).
    access = _recheck_access(access, user)
    _need(access.can_edit)
    _require_fresh_snapshot(task, pre, board)
    _check_version(task, data["version"])
    if flag_request and flag and task.status == DONE:
        raise V2Error("invalid_state", "Завершённую задачу нельзя вернуть на доску")
    changed = False
    for field in ("title", "description", "start_date", "end_date"):
        if field in data and getattr(task, field) != data[field]:
            changed = True
    if "executor_id" in data and data["executor_id"] != task.executor_id:
        changed = True
    _apply_simple_fields(task, data, ("title", "description", "start_date", "end_date"))
    _check_date_order(task.start_date, task.end_date)
    if "executor_id" in data:
        task.executor = _member_or_none(access, data["executor_id"], "executor_id")
    placement_changed = False
    if flag_request:
        if flag:
            placement_changed = _enable_placement(task, board, columns, rows)
        else:
            # У завершённой задачи completed сохраняется; очищается только переходное размещение.
            placement_changed = _disable_placement(task, board, rows)
    # Повтор флага с прежними значениями остальных полей ничего не меняет:
    # версия задачи и updated_at сохраняются (Г5-02).
    if flag_request and not changed and not placement_changed:
        return task.pk, access
    return _bump(task), access


@transaction.atomic
def update_work_item(access: V2Access, work_id: int, data) -> int:
    _need(access.can_edit)
    work = _lock(BacklogWorkItem, work_id)
    if "version" in data:
        _check_version(work, data["version"])
    _apply_simple_fields(work, data, ("title", "is_done"))
    return _bump(work)


@transaction.atomic
def complete_task(access: V2Access, user, task_id: int, version: int) -> tuple[int, V2Access]:
    pre = BacklogSubtask.objects.filter(pk=task_id).first()
    if pre is None:
        raise Http404
    board = columns = None
    if pre.on_kanban or pre.kanban_column_id is not None:  # доска вне доски не создаётся (ТЗ Г5 §4)
        board, columns = _board_columns(access, create=False)
    block = _lock(BacklogTask, pre.task_id)  # сериализует проверку parent_completed с завершением
    # Захват: задача плюс карточки её столбца по снимку — одним запросом по PK.
    nodes = Q(pk=task_id)
    if pre.kanban_column_id is not None:
        nodes |= Q(kanban_column_id=pre.kanban_column_id)
    rows = _capture_tasks(nodes)
    task = next((row for row in rows if row.pk == task_id), None)
    if task is None:
        raise Http404
    # Порядок после ожидания блокировок: доступ и право, затем снимок и версия (Г5-07).
    access = _recheck_access(access, user)
    _need(access.can_complete_task(user, task))
    _require_fresh_snapshot(task, pre, board)
    _check_version(task, version)  # версия проверяется перед состоянием (ТЗ Г5 §3.3)
    if task.status == DONE:
        raise V2Error("invalid_state", "Задача уже завершена")
    task.status = DONE
    if task.on_kanban or task.kanban_column_id is not None:
        _disable_placement(task, board, rows)
    return _bump(task), access


# --- удаление --------------------------------------------------------------------


def _delete(access: V2Access, user, model, pk, version, *, children=None, not_empty=""):
    obj = _lock(model, pk)
    _need(access.can_delete(user, obj))
    if version is not None:
        _check_version(obj, version)
    if children is not None and children(obj).exists():
        raise V2Error("not_empty", not_empty)
    obj.delete()


@transaction.atomic
def delete_stage(access: V2Access, user, stage_id: int, version: int):
    _delete(
        access, user, BacklogStage, stage_id, version,
        children=lambda stage: BacklogTask.objects.filter(stage=stage),
        not_empty="Сначала удалите все блоки этапа",
    )


@transaction.atomic
def delete_block(access: V2Access, user, block_id: int, version: int):
    _delete(
        access, user, BacklogTask, block_id, version,
        children=lambda block: BacklogSubtask.objects.filter(task=block),
        not_empty="Сначала удалите все задачи блока",
    )


@transaction.atomic
def delete_task(access: V2Access, user, task_id: int, version: int):
    pre = BacklogSubtask.objects.filter(pk=task_id).first()
    if pre is None:
        raise Http404
    board = columns = None
    if pre.on_kanban or pre.kanban_column_id is not None:
        board, columns = _board_columns(access, create=False)
    block = _lock(BacklogTask, pre.task_id)  # состав блока сериализуется с созданием и завершением
    # Захват: задача плюс карточки её столбца по снимку — одним запросом по PK.
    nodes = Q(pk=task_id)
    if pre.kanban_column_id is not None:
        nodes |= Q(kanban_column_id=pre.kanban_column_id)
    rows = _capture_tasks(nodes)
    task = next((row for row in rows if row.pk == task_id), None)
    if task is None:
        raise Http404
    # Порядок после ожидания блокировок: доступ и право, затем снимок и версия (Г5-07).
    access = _recheck_access(access, user)
    _need(access.can_delete(user, task))
    _require_fresh_snapshot(task, pre, board)
    if version is not None:
        _check_version(task, version)
    if task.on_kanban or task.kanban_column_id is not None:
        # Та же очистка состава и порядка, что при исключении (ТЗ Г5 §1).
        _disable_placement(task, board, rows)
    task.delete()


@transaction.atomic
def delete_work_item(access: V2Access, user, work_id: int):
    pre = BacklogWorkItem.objects.select_related("subtask").filter(pk=work_id).first()
    if pre is None:
        raise Http404
    # Состав работ карточки — часть сверяемого состава её столбца (ТЗ Г7 §2).
    # Порядок захвата — как на пути доски: столбец → задача → работа.
    column = kanban_sync.lock_column_for_composition(pre.subtask.team_id, pre.subtask.kanban_column_id)
    task = _lock(BacklogSubtask, pre.subtask_id)
    if task.team_id != access.team_id:
        # Совпадение id с работой другой команды (повреждённая ссылка): чужие
        # данные не отличаем от отсутствующих и ничего не раскрываем (Г7-ревью №1).
        raise Http404
    work = _lock(BacklogWorkItem, work_id)
    _need(access.can_delete(user, work))
    if work.subtask_id != task.pk or (task.kanban_column_id or None) != (
        column.pk if column is not None else None
    ):
        # Размещение изменилось между чтением и захватом: безопасный отказ до
        # записи. `current` — данные только запрошенной работы, снятые здесь же
        # под блокировками; совпадение id с работой другой команды ничего не
        # раскрывает, отсутствие работы не даёт 500 (Г7-ревью №1).
        conflict = VersionConflict(work)
        conflict.extra = {"current": work_item_payload(work)}
        raise conflict
    work.delete()
    if column is not None:
        kanban_sync.bump_membership(column)


# --- перенос --------------------------------------------------------------------


def _ordered(model, **filters):
    """Захват блокируемого набора по PK; позиционный порядок применяется после
    захвата, в памяти (Г5-04/Г5-06) — единый порядок с канбан-операциями."""
    items = list(model.objects.select_for_update().filter(**filters).order_by("pk"))
    items.sort(key=lambda item: (item.position, item.pk))
    return items


def _store_position(model, item, position):
    """Сдвиг позиции — это изменение сущности: версия растёт, как при PATCH."""
    item.position = position
    item.version += 1
    model.objects.filter(pk=item.pk).update(position=position, version=F("version") + 1, updated_at=timezone.now())


def _compact(model, items=None, **filters):
    """Убирает дыры в позициях после ухода элемента; версия растёт только у сдвинутых."""
    if items is None:
        items = _ordered(model, **filters)
    for index, item in enumerate(items):
        if item.position != index:
            _store_position(model, item, index)


def _reorder(model, moving_pk, position, items=None, **filters) -> list[dict]:
    """Ставит элемент на `position` среди соседей (слишком большое значение — в конец) и перенумерует всех.

    Версия переносимого растёт всегда, соседей — только при смене позиции.
    Возвращает `[{id, position, version}]` в итоговом порядке.
    """
    if items is None:
        items = _ordered(model, **filters)
    mover = next(item for item in items if item.pk == moving_pk)
    peers = [item for item in items if item.pk != moving_pk]
    peers.insert(min(position, len(peers)), mover)
    for index, item in enumerate(peers):
        if item is mover or item.position != index:
            _store_position(model, item, index)
    return [{"id": item.pk, "position": item.position, "version": item.version} for item in peers]


def _lock_blocks(block_ids) -> dict[int, BacklogTask]:
    """Блокирует блоки и возвращает те, что реально получены: удалённые к этому моменту в результат не попадают.

    Порядок — по возрастанию id: встречные переносы A→B и B→A не ждут друг друга.
    """
    blocks = BacklogTask.objects.select_for_update().filter(pk__in=block_ids).order_by("pk")
    return {block.pk: block for block in blocks}


@transaction.atomic
def move_task(access: V2Access, task_id: int, data) -> list[dict]:
    _need(access.can_edit)
    current = BacklogSubtask.objects.filter(pk=task_id).first()
    target = BacklogTask.objects.filter(pk=data["parent_id"], team_id=access.team_id).first()
    if current is None or target is None:
        raise Http404  # чужой блок не отличаем от несуществующего (НФТ-09)
    target = _lock_blocks({current.task_id, target.pk}).get(target.pk)
    if target is None:
        raise Http404  # блок-цель удалили между чтением и блокировкой
    # Весь набор затронутых задач (старый и целевой блоки) захватывается одним
    # запросом по PK до изменения любой из них — единый порядок с канбан-путём (Г5-06).
    # Захват только своих строк (`of=("self",)` внутри `_capture_tasks`): JOIN-блокировка
    # строк столбцов здесь дала бы цикл с канбан-переносом карточки — он держит столбцы
    # (`_lock_columns`, FOR NO KEY UPDATE) и ждёт родительский блок, а этот путь держит
    # блоки (Г6-ревью №1). FK-проверка на COMMIT берёт KEY SHARE на строку родительского
    # блока — она уже удерживается этой же транзакцией, цикла нет.
    affected = _capture_tasks(Q(task_id=current.task_id) | Q(task_id=target.pk))
    task = next((item for item in affected if item.pk == task_id), None)
    if task is None:
        # Задача вышла из ранее выбранного набора строк: её успели перенести или удалить.
        task = BacklogSubtask.objects.filter(pk=task_id).first()
        if task is None or task.team_id != access.team_id:
            raise Http404  # удалена или недоступна пользователю
        raise VersionConflict(task)  # перенесена в другой блок: 409 с актуальной задачей (Г5-04)
    _check_version(task, data["version"])
    if task.task_id != current.task_id:
        raise VersionConflict(task)  # задачу успели перенести между чтением и блокировкой
    _require_open(selectors.load_block(target.pk).status, "Блок завершён: перенести задачу нельзя")

    moved = task.task_id != target.pk
    if moved:
        BacklogSubtask.objects.filter(pk=task_id).update(task_id=target.pk)
        task.task_id = target.pk
        old_items = [item for item in affected if item.pk != task_id and item.task_id == current.task_id]
        old_items.sort(key=lambda item: (item.position, item.pk))
        _compact(BacklogSubtask, items=old_items)
    target_items = [item for item in affected if item.pk != task_id and item.task_id == target.pk]
    target_items.append(task)
    target_items.sort(key=lambda item: (item.position, item.pk))
    return _reorder(BacklogSubtask, task_id, data["position"], items=target_items)


@transaction.atomic
def move_block(access: V2Access, block_id: int, data) -> list[dict]:
    _need(access.can_edit)
    current = BacklogTask.objects.filter(pk=block_id).first()
    if current is None:
        raise Http404
    if data["parent_id"] != current.stage_id:
        raise ValidationError({"parent_id": ["Блок можно переставить только внутри своего этапа"]})
    stage = _lock(BacklogStage, current.stage_id)  # общая точка сериализации для блоков этапа
    block = _lock(BacklogTask, block_id)
    _check_version(block, data["version"])
    _require_open(selectors.load_stage(stage.pk).status, "Этап завершён: переставить блок нельзя")
    return _reorder(BacklogTask, block_id, data["position"], stage_id=stage.pk)


# --- Канбан: доска команды (этап Г2, ТЗ §4) ---------------------------------------

#: Системные столбцы: ключ, название, цвет. Значения зафиксированы; цвета —
#: техническое допущение из примеров контракта §13.2, палитра — на сверке с фронтендером.
SYSTEM_COLUMNS = (
    ("planned", "Запланировано", "#D9D9D9"),
    ("in_progress", "В работе", "#DDEBFF"),
    ("review", "На проверке", "#FFEFC7"),
)


def column_title_key(title: str) -> str:
    """Нормализация названия для рабочих путей: trim + casefold. Копия в миграции 0007
    (исторический код самодостаточен); совпадение проверяет тест схемы."""
    return title.strip().casefold()


def ensure_board(access: V2Access) -> KanbanBoard:
    """Доска доступной команды: возвращает существующую или атомарно создаёт
    вместе с тремя системными столбцами.

    Доступ проверяется по контексту Г1: недоступная или отсутствующая команда
    не создаёт строк (PermissionDenied/Http404 отдаёт HTTP-слой). Доска и
    столбцы создаются в одной транзакции: сбой на любом столбце откатывает и
    доску. Гонка двух первых обращений разруливается уникальностью team_id
    (проигравший get_or_create перечитывает строку) и блокировкой строки доски:
    второй вызов ждёт, перечитывает столбцы и дополняет недостающие.
    """
    if access is None or not access.can_view:
        raise PermissionDenied()

    with transaction.atomic():
        board, _ = KanbanBoard.objects.get_or_create(team_id=access.team_id)
        # Блокировка строки сериализует заполнение столбцов: конкурентный вызов
        # ждёт и после снятия блокировки видит уже созданные столбцы.
        board = KanbanBoard.objects.select_for_update().get(pk=board.pk)
        present = set(
            board.columns.exclude(system_key__isnull=True).values_list("system_key", flat=True)
        )
        for position, (key, title, color) in enumerate(SYSTEM_COLUMNS):
            if key not in present:
                KanbanColumn.objects.create(
                    board=board,
                    system_key=key,
                    title=title,
                    title_key=column_title_key(title),
                    color=color,
                    position=position,
                )
    board.refresh_from_db()
    return board


# --- Канбан: связь с бэклогом (этап Г5) ---------------------------------------------
#
# Направление блокировок (ТЗ Г5 §3.2): доска → столбцы по PK → родитель (блок) →
# задачи по PK. ensure_board не вызывается после захвата родителя или задачи.


def _recheck_access(access: V2Access, user) -> V2Access:
    """Роль разрешается заново после блокировок и до первой мутации (ТЗ Г5 §3.3).
    Полный отзыв доступа к команде — 404; потеря права при сохранении доступа — 403."""
    fresh = get_v2_access(user, access.team_id)
    if fresh is None or not fresh.can_view:
        raise Http404
    return fresh


def _require_fresh_snapshot(task: BacklogSubtask, pre: BacklogSubtask, board: KanbanBoard | None) -> None:
    """Сверка снимка, по которому выбирались блокировки, с состоянием после захвата (Г5-04).

    Расхождение означает, что параллельная операция изменила родителя или размещение
    между предварительным чтением и блокировкой: безопасный отказ 409 `version_conflict`
    без частичных записей — клиент повторит запрос по свежим данным."""
    if task.task_id != pre.task_id:
        raise VersionConflict(task)
    if board is None and not (pre.on_kanban or pre.kanban_column_id is not None) and (
        task.on_kanban or task.kanban_column_id is not None
    ):
        raise VersionConflict(task)


def _board_columns(access: V2Access, *, create: bool):
    """Доска и все её столбцы под блокировками. При create=False доска не создаётся:
    операции вне доски не инициализируют её (ТЗ Г5 §2)."""
    if create:
        board = ensure_board(access)
    else:
        board = KanbanBoard.objects.select_for_update().filter(team_id=access.team_id).first()
    if board is None:
        return None, None
    return board, _lock_columns(board)


def _capture_tasks(node) -> list[BacklogSubtask]:
    """Захват всего набора затронутых задач одним запросом по PK (Г5-04/Г5-06):
    до изменения любой из них и в одном порядке с путём переноса в бэклоге.
    Строки задач блокируются через of=("self",) на PostgreSQL (Г5-01): nullable-связь
    со столбцом читается обычным JOIN и не блокируется. Сортировка по позиции
    выполняется после захвата, в памяти."""
    qs = BacklogSubtask.objects.filter(node).order_by("pk")
    if connection.vendor == "postgresql":
        qs = qs.select_for_update(of=("self",))
    else:
        qs = qs.select_for_update()
    return list(qs.select_related("kanban_column__board"))


def _is_own_column(task) -> bool:
    """Столбец задачи принадлежит доске её команды; чужая ссылка — повреждённая строка (ТЗ Г5 §2)."""
    column = task.kanban_column
    return column is not None and column.board.team_id == task.team_id


def _bump_membership(board: KanbanBoard, column: KanbanColumn) -> None:
    """Состав одного столбца изменился: membership_version столбца и версия доски растут один раз."""
    _bump_memberships(board, [column])


def _bump_memberships(board: KanbanBoard, columns) -> None:
    """Состав изменился: membership_version каждого затронутого столбца — на один,
    версия доски — один раз за операцию, даже если затронуты два столбца (Г5-02)."""
    for column in columns:
        column.membership_version += 1
        KanbanColumn.objects.filter(pk=column.pk).update(membership_version=F("membership_version") + 1)
    _bump_board(board)


def _compact_cards(column: KanbanColumn, cards: list[BacklogSubtask]) -> None:
    """Плотные позиции по уже захваченным карточкам столбца; сортировка (kanban_position, id)
    в памяти после захвата (Г5-04), версия растёт только у сдвинутых карточек.

    Участвуют только задачи команды этой доски: повреждённая ссылка чужой задачи
    не уплотняется и не получает изменений (Г5-03)."""
    own = [card for card in cards if card.team_id == column.board.team_id]
    own.sort(key=lambda card: (card.kanban_position if card.kanban_position is not None else -1, card.pk))
    for index, card in enumerate(own):
        if card.kanban_position != index:
            card.kanban_position = index
            BacklogSubtask.objects.filter(pk=card.pk).update(
                kanban_position=index, version=F("version") + 1, updated_at=timezone.now()
            )


def _last_position(column: KanbanColumn, team_id: int) -> int | None:
    """Числовая позиция последней карточки столбца команды: NULL не учитывается (Г5-03)."""
    return (
        BacklogSubtask.objects.filter(
            kanban_column=column, team_id=team_id, kanban_position__isnull=False
        )
        .order_by("-kanban_position", "-id")
        .values_list("kanban_position", flat=True)
        .first()
    )


def _disable_placement(task: BacklogSubtask, board: KanbanBoard | None, rows: list[BacklogSubtask]) -> bool:
    """Единая операция размещения «вне доски»: флаг, столбец и одиночная позиция
    снимаются совместно (Г5-06). Состав берётся из захваченного набора `rows`.

    Согласованная задача вне доски не пишется вовсе (Г5-02). Ссылку на чужую доску
    (повреждённая строка) операция затирает, но чужой состав не уплотняет и не
    повышает его версии (ТЗ Г5 §2, Г5-03). Возвращает True, если задача изменилась;
    версию задачи повышает вызывающий код — ровно один раз."""
    column, own = task.kanban_column, _is_own_column(task)
    if not task.on_kanban and column is None and task.kanban_position is None:
        return False  # уже вне доски: ни записи в задачу, ни изменения версии
    task.on_kanban, task.kanban_column_id, task.kanban_position = False, None, None
    task.save(update_fields=["on_kanban", "kanban_column", "kanban_position", "updated_at"])
    if own:
        _compact_cards(column, [
            row for row in rows if row.pk != task.pk and row.kanban_column_id == column.pk
        ])
        _bump_membership(board, column)
    return True


def _enable_placement(
    task: BacklogSubtask, board: KanbanBoard, columns, rows: list[BacklogSubtask]
) -> bool:
    """Включение на доску (Г5-06). Уже стоящая на доске (любой свой столбец) задача
    место сохраняет (ТЗ Г5 §1). Переходное `on_kanban=false` с «Запланировано» —
    только флаг. Из другого своего столбца — уход с уплотнением прежнего столбца
    и обновлением версий состава и доски; в «Запланировано» — в конец полного
    списка команды (ТЗ Г5 §2). Возвращает True, если задача изменилась."""
    planned = next(item for item in columns if item.system_key == "planned")
    previous = task.kanban_column
    own_previous = _is_own_column(task)
    if own_previous and task.on_kanban:
        return False  # повтор true у размещённой задачи: столбец и позиция сохраняются
    if own_previous and previous.pk == planned.pk:
        task.on_kanban = True  # переходные данные: столбец «Запланировано» без флага
        task.save(update_fields=["on_kanban", "updated_at"])
        return True
    planned_cards = [
        row for row in rows
        if row.pk != task.pk and row.kanban_column_id == planned.pk and row.team_id == board.team_id
        and row.kanban_position is not None
    ]
    last = max((card.kanban_position for card in planned_cards), default=None)
    task.on_kanban = True
    task.kanban_column = planned
    task.kanban_position = 0 if last is None else last + 1
    task.save(update_fields=["on_kanban", "kanban_column", "kanban_position", "updated_at"])
    touched = [planned]
    if own_previous:  # уход из прежнего столбца: уплотнение и версии состава
        _compact_cards(previous, [
            row for row in rows if row.pk != task.pk and row.kanban_column_id == previous.pk
        ])
        touched.insert(0, previous)
    _bump_memberships(board, touched)  # каждый столбец — на один, доска — один раз (Г5-02)
    return True


# --- Канбан: столбцы доски (этап Г4, ТЗ §2–3) --------------------------------------
#
# Порядок проверок: право (403, в представлении и здесь, перед мутацией) →
# состояние (409 protected_column) → диапазон (400) → версии (409 version_conflict)
# → правила данных (409 duplicate_column_title). Порядок зафиксирован тестами.
# Замки: сначала доска (ensure_board Г2), затем затрагиваемые столбцы по PK.


def _lock_columns(board: KanbanBoard) -> list[KanbanColumn]:
    # (Г6-фикс №1) no_key=True -> FOR NO KEY UPDATE: режим несовместим с
    # конкурентными FOR UPDATE/NO KEY UPDATE (сериализация изменений столбцов
    # сохраняется), но совместим с FOR KEY SHARE, который PostgreSQL берёт на
    # строку столбца при FK-проверке kanban_column_id (на COMMIT и при UPDATE
    # ссылки). Ровно этот KEY SHARE на COMMIT move_task дал цикл с FOR UPDATE:
    # move_card держал столбцы и ждал родительский блок, move_task держал блоки
    # и ждал KEY SHARE столбца.
    return list(board.columns.select_for_update(no_key=True).order_by("pk"))


def _recheck_role(access: V2Access, user) -> V2Access:
    """Г4-02: повторное разрешение роли после захвата блокировок и до первой мутации.

    Предварительная проверка права остаётся в представлении (до идемпотентного
    повтора); здесь роль берётся заново из текущего состояния команды.
    """
    fresh = get_v2_access(user, access.team_id)
    if fresh is None or not fresh.can_view:
        raise Http404
    if not fresh.can_manage_columns:
        raise PermissionDenied()
    return fresh


def _column_ref(access: V2Access, column: KanbanColumn, has_tasks: bool | None = None) -> KanbanColumnRef:
    return KanbanColumnRef(team_id=access.team_id, system_key=column.system_key, has_tasks=has_tasks)


def _bump_board(board: KanbanBoard) -> None:
    board.version += 1
    board.save(update_fields=["version"])


def _check_column_versions(board: KanbanBoard, column: KanbanColumn, data) -> None:
    """Совпадение версий после блокировки; при расхождении — актуальные метаданные (ТЗ Г4 §3.2)."""
    if data["board_version"] != board.version or data["version"] != column.version:
        raise V2Error(
            "version_conflict",
            "Объект уже изменён другим пользователем",
            current={"board_version": board.version, "column": column_metadata(column)},
        )


def _check_board_version(board: KanbanBoard, data) -> None:
    if data["board_version"] != board.version:
        raise V2Error(
            "version_conflict",
            "Объект уже изменён другим пользователем",
            current={"board_version": board.version},
        )


def _save_column(column: KanbanColumn) -> None:
    """Сохранение; ошибку ограничения уникальности названия превращает в 409 (ТЗ Г4 §2)."""
    try:
        with transaction.atomic():
            column.save()
    except IntegrityError as error:
        if "title_key" in str(error).lower():  # SQLite: колонки; PostgreSQL: имя ограничения
            raise V2Error(
                "duplicate_column_title", "Столбец с таким названием уже есть на доске"
            ) from None
        raise


def _duplicate_in(columns, title_key, skip=None) -> bool:
    return any(item.title_key == title_key and item.pk != skip for item in columns)


@transaction.atomic
def create_column(access: V2Access, user, data) -> tuple[KanbanColumn, int]:
    """Пользовательский столбец последним; version и membership_version равны 1,
    версия доски растёт на один (ТЗ Г4 §3.3). Возвращает (столбец, board_version)."""
    _need(access.can_manage_columns)
    board = ensure_board(access)
    columns = _lock_columns(board)
    access = _recheck_role(access, user)
    _check_board_version(board, data)
    title, title_key = data["title"].strip(), column_title_key(data["title"])
    if _duplicate_in(columns, title_key):
        raise V2Error("duplicate_column_title", "Столбец с таким названием уже есть на доске")
    column = KanbanColumn(
        board=board, system_key=None, title=title, title_key=title_key,
        color=data["color"].upper(), position=len(columns),
    )
    _save_column(column)
    _bump_board(board)
    return column, board.version


@transaction.atomic
def update_column(access: V2Access, user, column_id: int, data) -> tuple[KanbanColumn, int]:
    """Название и/или цвет: одно повышение version столбца и версии доски за запрос;
    нормализованный повтор версий не меняет (ТЗ Г4 §3.3)."""
    _need(access.can_manage_columns)
    board = ensure_board(access)
    columns = _lock_columns(board)
    access = _recheck_role(access, user)
    column = next((item for item in columns if item.pk == column_id), None)
    if column is None:
        raise Http404
    rejection = access.column_edit_rejection(_column_ref(access, column))
    if rejection is not None:  # после проверки права остаётся только protected_column
        raise V2Error(PROTECTED_COLUMN, "Системный столбец нельзя переименовать или перекрасить")
    _check_column_versions(board, column, data)
    changed = False
    if "title" in data and data["title"] != column.title:  # смена регистра — тоже изменение
        if _duplicate_in(columns, column_title_key(data["title"]), skip=column.pk):
            raise V2Error("duplicate_column_title", "Столбец с таким названием уже есть на доске")
        column.title = data["title"]
        column.title_key = column_title_key(column.title)
        changed = True
    if "color" in data and data["color"].upper() != column.color:
        column.color = data["color"].upper()
        changed = True
    if changed:
        column.version += 1
        _save_column(column)
        _bump_board(board)
    return column, board.version


@transaction.atomic
def move_column(access: V2Access, user, column_id: int, data) -> tuple[list[KanbanColumn], int]:
    """Плотная перенумерация после извлечения перемещаемого; версии растут только у
    столбцов с изменившейся позицией, версия доски — один раз (ТЗ Г4 §3.4)."""
    _need(access.can_manage_columns)
    board = ensure_board(access)
    columns = _lock_columns(board)
    access = _recheck_role(access, user)
    # Г4-01: порядок списка — текущие позиции, а не PK; иначе при перестановках,
    # изменивших позиции, извлечение и вставка опираются на устаревший порядок.
    columns.sort(key=lambda item: (item.position, item.pk))
    column = next((item for item in columns if item.pk == column_id), None)
    if column is None:
        raise Http404
    rejection = access.column_move_rejection(_column_ref(access, column), data["position"])
    if rejection is not None:  # «Запланировано» и позиция 0 защищены у любого столбца
        raise V2Error(PROTECTED_COLUMN, "«Запланировано» всегда первым, позиция 0 занята им")
    limit = len(columns) - 1
    if data["position"] < 0 or data["position"] > limit:
        raise ValidationError({"position": [f"Ожидается позиция от 0 до {limit}"]})
    _check_column_versions(board, column, data)

    peers = [item for item in columns if item.pk != column.pk]
    peers.insert(min(data["position"], len(peers)), column)
    moved = False
    for index, item in enumerate(peers):
        if item.position != index:
            item.position, item.version = index, item.version + 1
            KanbanColumn.objects.filter(pk=item.pk).update(position=index, version=item.version)
            moved = True
    if moved:
        _bump_board(board)
    return peers, board.version


# --- Канбан: удаление столбца (этап Г7, ТЗ §1–2) ------------------------------------
#
# Порядок отказов записи: 401 → 404 (доступ/чужой id) → 403 → 409 protected_column →
# 409 column_contents_changed → 409 version_conflict → 409 confirmation_required.
# Конфликт состава проверяется после прав и до повторного подтверждения (ТЗ Г7 §1).
# Порядок блокировок — общий с Г5–Г6: доска → столбцы по PK → родительские блоки →
# задачи по PK → работы (удаление каскадом).


def column_deletion_preview(access: V2Access, user, column_id: int) -> dict:
    """Предпросмотр удаления столбца (ТЗ Г7 §1; контракт §13.5.1).

    Полный состав без фильтров: только задачи команды (повреждённые ссылки
    чужих задач не раскрываются и не считаются). Право — тем же правилом, что
    удаление: `can_delete` отражает и запрет системного столбца, и запрет
    куратора на непустой столбец."""
    # Версии и счётчики — из согласованного снимка (Г7-ревью №5): строка
    # столбца берётся под блокировкой (состав изменить нельзя — все мутации
    # берут тот же замок), состав задач и работ считается одним запросом.
    with transaction.atomic():
        column = (
            KanbanColumn.objects.select_for_update(no_key=True)
            .select_related("board")
            .filter(pk=column_id)
            .first()
        )
        if column is None or column.board.team_id != access.team_id:
            raise Http404  # чужой столбец не отличаем от несуществующего
        annotated = BacklogSubtask.objects.filter(kanban_column=column).annotate(
            work_total=Count("work_items")
        )
        task_count = sum(1 for row in annotated if row.team_id == access.team_id)
        work_count = sum(row.work_total for row in annotated if row.team_id == access.team_id)
        blocked_by_foreign = any(row.team_id != access.team_id for row in annotated)
    rejection = access.column_delete_rejection(
        _column_ref(access, column, has_tasks=task_count > 0)
    )
    return {
        "column_id": column.pk,
        "version": column.version,
        "membership_version": column.membership_version,
        "task_count": task_count,
        "work_count": work_count,
        "can_delete": rejection is None and not blocked_by_foreign,
    }


def _contents_current(column: KanbanColumn, task_count: int, work_count: int) -> dict:
    return {
        "column_id": column.pk,
        "task_count": task_count,
        "work_count": work_count,
        "membership_version": column.membership_version,
        "version": column.version,
    }


@transaction.atomic
def delete_column(access: V2Access, user, column_id: int, query_params) -> dict:
    """Удаление пользовательского столбца (ТЗ Г7 §2; контракт §13.5). Возвращает
    `{deleted_column_id, deleted_tasks, deleted_work_items, board_version}`;
    ответ строится из фактического результата той же транзакции."""
    _need(access.can_manage_columns)  # 403 раньше разбора query-параметров (ТЗ Г7 §1)
    data = inputs.parse_column_delete_query(query_params)
    pre = KanbanColumn.objects.select_related("board").filter(pk=column_id).first()
    if pre is None or pre.board.team_id != access.team_id:
        raise Http404  # чужой столбец не отличаем от несуществующего
    board, columns = _board_columns(access, create=False)
    if board is None:
        raise Http404
    column = next((item for item in columns if item.pk == column_id), None)
    if column is None:
        raise Http404  # столбец удалили между чтением и блокировкой
    access = _recheck_role(access, user)
    task_count = BacklogSubtask.objects.filter(kanban_column=column, team_id=access.team_id).count()
    work_count = BacklogWorkItem.objects.filter(
        subtask__kanban_column=column, subtask__team_id=access.team_id
    ).count()
    rejection = access.column_delete_rejection(
        _column_ref(access, column, has_tasks=task_count > 0)
    )
    if rejection == NOT_FOUND:
        raise Http404
    if rejection == FORBIDDEN:
        raise PermissionDenied()
    if rejection == PROTECTED_COLUMN:
        raise V2Error(PROTECTED_COLUMN, "Системный столбец нельзя удалить")
    _lock_blocks(
        set(BacklogSubtask.objects.filter(kanban_column=column, team_id=access.team_id)
            .values_list("task_id", flat=True))
    )
    rows = _capture_tasks(Q(kanban_column_id=column.pk, team_id=access.team_id))
    # Повреждённая ссылка задачи другой команды мешает удалению (PROTECT):
    # проверяется под блокировками, вся операция отклоняется без раскрытия
    # чужих данных (ТЗ Г7 §2). До захвата проверка не спасает: чужая строка
    # может появиться в ожидании и превратить отказ в IntegrityError.
    if BacklogSubtask.objects.filter(kanban_column=column).exclude(team_id=access.team_id).exists():
        raise V2Error("invalid_state", "Столбец нельзя удалить сейчас")
    # Повторная проверка доступа, права и состава после захвата блоков и задач,
    # перед первой записью (Г7-ревью №2; §13.6 «перечитать доступ… после ожидания»):
    # полный отзыв доступа — 404, понижение до куратора непустого столбца — 403,
    # конкурентное изменение состава — column_contents_changed / version_conflict.
    access = _recheck_role(access, user)
    # Версии и счётчики — из согласованного снимка, захваченного под
    # блокировками (Г7-ревью №5): отдельные запросы между чтениями могли бы
    # увидеть состав, рассинхронизированный с захваченными строками.
    task_count = len(rows)
    work_count = BacklogWorkItem.objects.filter(subtask__in=rows).count()
    rejection = access.column_delete_rejection(
        _column_ref(access, column, has_tasks=task_count > 0)
    )
    if rejection == NOT_FOUND:
        raise Http404
    if rejection == FORBIDDEN:
        raise PermissionDenied()
    if rejection == PROTECTED_COLUMN:
        raise V2Error(PROTECTED_COLUMN, "Системный столбец нельзя удалить")
    # Состав проверяется до повторного подтверждения (ТЗ Г7 §1): расхождение
    # membership_version ловит и замену карточки при равном числе задач, и
    # изменение числа работ (состав работ включён в проверяемую версию).
    if data["membership_version"] != column.membership_version:
        raise V2Error(
            "column_contents_changed",
            "Состав столбца изменился. Подтвердите удаление заново.",
            current=_contents_current(column, task_count, work_count),
        )
    if data["version"] != column.version:
        raise V2Error(
            "version_conflict",
            "Объект уже изменён другим пользователем",
            current={"board_version": board.version, "column": column_metadata(column)},
        )
    if task_count and not data["confirm"]:
        raise V2Error("confirmation_required", "Непустой столбец удаляется вместе с задачами")
    deleted_work = BacklogWorkItem.objects.filter(subtask__in=rows).count()
    column_id = column.pk  # после delete() Django обнуляет pk — id нужен для ответа
    # Оставшиеся столбцы фиксируются до delete(): удалённый экземпляр остаётся
    # в списке с pk=None, и фильтр по pk его больше не исключает.
    remaining = sorted(
        (item for item in columns if item.pk != column_id),
        key=lambda item: (item.position, item.pk),
    )
    BacklogSubtask.objects.filter(pk__in=[row.pk for row in rows]).delete()
    column.delete()
    # Уплотнение позиций оставшихся столбцов: версия растёт только у сдвинутых,
    # версия доски — один раз за операцию (ТЗ Г7 §2). Блоки и этапы сохраняются;
    # их статусы пересчитываются чтением полного состава (контракт §13.4).
    for index, item in enumerate(remaining):
        if item.position != index:
            item.position, item.version = index, item.version + 1
            KanbanColumn.objects.filter(pk=item.pk).update(position=index, version=item.version)
    _bump_board(board)
    return {
        "deleted_column_id": column_id,
        "deleted_tasks": len(rows),
        "deleted_work_items": deleted_work,
        "board_version": board.version,
    }


# --- Канбан: перемещение карточек (этап Г6, ТЗ §1–2) --------------------------------
#
# Порядок блокировок согласован с Г5 и переносом бэклога:
# доска → столбцы по PK → родительский блок → задачи по PK (один запрос, сортировка
# по позиции — после захвата, в памяти). После ожидания: доступ и право → снимок →
# версии → состояние → позиция.


def _card_conflict(task: BacklogSubtask, access: V2Access) -> VersionConflict:
    """409 `version_conflict` с актуальной задачей и версией доски; контекст прав —
    перечитанный после блокировок (Г5-07, Г6 §2)."""
    error = VersionConflict(task)
    error.access = access
    return error


def _card_order(cards) -> list[BacklogSubtask]:
    """Порядок столбца: (kanban_position, id), в памяти после захвата строк."""
    return sorted(
        cards,
        key=lambda card: (card.kanban_position if card.kanban_position is not None else -1, card.pk),
    )


def _place_existing_card(card: BacklogSubtask, position: int) -> None:
    """Сдвиг позиции существующей карточки: версия растёт один раз за операцию."""
    card.kanban_position = position
    card.version += 1
    BacklogSubtask.objects.filter(pk=card.pk).update(
        kanban_position=position, version=F("version") + 1, updated_at=timezone.now()
    )


def _renumber_cards(cards: list[BacklogSubtask], skip: BacklogSubtask | None = None) -> int | None:
    """Плотная перенумерация итогового списка; `skip` — переносимая карточка, её позицию
    возвращаем и записываем отдельно (одна версия за операцию)."""
    skip_index = None
    for index, card in enumerate(cards):
        if card is skip:
            skip_index = index
        elif card.kanban_position != index:
            _place_existing_card(card, index)
    return skip_index


def _place_moved_card(task: BacklogSubtask, column: KanbanColumn, position: int) -> None:
    """Размещение/перенос самой карточки: одна запись и одно повышение версии."""
    task.on_kanban = True
    task.kanban_column = column
    task.kanban_position = position
    task.version += 1
    task.save(update_fields=["on_kanban", "kanban_column", "kanban_position", "version", "updated_at"])


@transaction.atomic
def move_card(
    access: V2Access, user, task_id: int, data
) -> tuple[int, V2Access, int, list[tuple[KanbanColumn, list[BacklogSubtask]]]]:
    """Перемещение карточки (ТЗ Г6). Возвращает (id задачи, свежий доступ, board_version,
    затронутые столбцы с полным итоговым списком карточек в итоговом порядке); ответ
    собирается до снятия блокировок. Прямое помещение задачи вне доски без position
    включает её на доску в конец выбранного столбца через инварианты Г5."""
    _need(access.can_edit)
    pre = BacklogSubtask.objects.filter(pk=task_id).first()
    if pre is None or pre.team_id != access.team_id:
        raise Http404  # чужая задача не отличается от несуществующей
    board, columns = _board_columns(access, create=False)
    if board is None:
        raise Http404  # без доски нет и целевого столбца команды
    target = next((column for column in columns if column.pk == data["column_id"]), None)
    if target is None:
        raise Http404  # столбец не этой доски: чужая команда или не существует
    _lock(BacklogTask, pre.task_id)  # сериализует статусы родителя с завершением/удалением
    source_pre_id = next((column.pk for column in columns if column.pk == pre.kanban_column_id), None)
    nodes = Q(pk=task_id) | Q(kanban_column_id=target.pk)
    if source_pre_id is not None and source_pre_id != target.pk:
        nodes |= Q(kanban_column_id=source_pre_id)
    rows = _capture_tasks(nodes)
    task = next((row for row in rows if row.pk == task_id), None)
    if task is None:
        # Задача вышла из ранее выбранного набора строк: перечитываем и отдаём конфликт/404.
        task = BacklogSubtask.objects.select_related("kanban_column__board").filter(pk=task_id).first()
        if task is None or task.team_id != access.team_id:
            raise Http404
        access = _recheck_access(access, user)
        rejection = access.card_move_rejection(task, _column_ref(access, target))
        if rejection == NOT_FOUND:
            raise Http404
        if rejection == FORBIDDEN:
            raise PermissionDenied()
        raise _card_conflict(task, access)
    # После ожидания блокировок: доступ и право, затем снимок, версии, состояние, позиция.
    access = _recheck_access(access, user)
    rejection = access.card_move_rejection(task, _column_ref(access, target))
    if rejection == NOT_FOUND:
        raise Http404
    if rejection == FORBIDDEN:
        raise PermissionDenied()
    if rejection is not None:
        raise V2Error(rejection, "Перенос карточки запрещён")
    if (task.task_id, task.kanban_column_id, task.on_kanban, task.kanban_position) != (
        pre.task_id, pre.kanban_column_id, pre.on_kanban, pre.kanban_position
    ):
        raise _card_conflict(task, access)
    if data["version"] != task.version or data["board_version"] != board.version:
        raise _card_conflict(task, access)
    if task.status == DONE:
        raise V2Error("invalid_state", "Завершённую задачу нельзя переместить")

    source = task.kanban_column
    own_source = source if source is not None and source.board_id == board.pk else None
    # Валидная карточка — активный флаг и собственный столбец доски; переходные
    # записи без столбца или с чужой ссылкой карточкой не считаются (ТЗ Г6 §1).
    # Позиция None у валидной карточки чинится уплотнением при записи.
    placed = task.on_kanban and own_source is not None
    position = data.get("position")
    if position is not None and not placed:
        raise V2Error("invalid_state", "Карточка не размещена на доске")
    team_id = board.team_id

    def other_cards(column_id: int) -> list[BacklogSubtask]:
        """Карточки столбца команды по снимку строк, кроме переносимой (Г5-03: только своя команда)."""
        return _card_order([
            row for row in rows
            if row.pk != task.pk and row.kanban_column_id == column_id and row.team_id == team_id
        ])

    if own_source is not None and own_source.pk == target.pk:
        # Тот же столбец: валидная карточка (с позицией или без) либо переходная
        # запись «флаг выключен, столбец свой». Новый порядок — вставка после извлечения.
        cards = other_cards(target.pk)
        if placed and position is not None:
            if position < 0 or position > len(cards):  # позиция после извлечения карточки
                raise ValidationError({"position": [f"Ожидается позиция от 0 до {len(cards)}"]})
            new_order = cards[:position] + [task] + cards[position:]
        elif placed:
            # Валидная карточка без позиции: текущий порядок столбца сохраняется.
            new_order = _card_order(cards + [task])
        else:
            # Переходная запись без позиции: в конец столбца, как прямое помещение
            # (Г6-ревью №2); явная позиция у неё отклонена выше как invalid_state.
            new_order = cards + [task]
        if placed and all(card.kanban_position == index for index, card in enumerate(new_order)):
            return task.pk, access, board.version, [(target, new_order)]
        task_index = None
        changed = False
        entered = not task.on_kanban  # переходная запись входит в состав столбца
        for index, card in enumerate(new_order):
            if card is task:
                task_index = index
            elif card.kanban_position != index:
                _place_existing_card(card, index)
                changed = True
        if not task.on_kanban or task.kanban_position != task_index:
            if task.kanban_position != task_index:
                changed = True
            _place_moved_card(task, target, task_index)
        if entered:
            _bump_memberships(board, [target])  # состав столбца изменился: столбец и доска — по одному
        elif changed:
            _bump_board(board)  # состав столбца не меняется, размещение изменилось
        return task.pk, access, board.version, [(target, new_order)]

    if own_source is not None:
        # Переход между столбцами (валидная карточка или переходная запись со
        # своим столбцом): исходный уплотняется, целевой принимает карточку.
        source_cards = other_cards(own_source.pk)
        target_cards = other_cards(target.pk)
        if position is not None and (position < 0 or position > len(target_cards)):
            raise ValidationError({"position": [f"Ожидается позиция от 0 до {len(target_cards)}"]})
        index = len(target_cards) if position is None else position
        _renumber_cards(source_cards)
        new_target = target_cards[:index] + [task] + target_cards[index:]
        task_index = _renumber_cards(new_target, skip=task)
        _place_moved_card(task, target, task_index)
        _bump_memberships(board, [own_source, target])  # оба столбца — на один, доска — один раз
        return task.pk, access, board.version, [(own_source, source_cards), (target, new_target)]

    # Вне доски / переходная запись без своего столбца (в т.ч. чужая ссылка):
    # прямое помещение в конец выбранного столбца по инвариантам Г5. Чужой
    # состав не уплотняется и его версии не меняются (Г5-03).
    target_cards = other_cards(target.pk)
    new_target = target_cards + [task]
    task_index = _renumber_cards(new_target, skip=task)
    _place_moved_card(task, target, task_index)
    _bump_memberships(board, [target])
    return task.pk, access, board.version, [(target, new_target)]
