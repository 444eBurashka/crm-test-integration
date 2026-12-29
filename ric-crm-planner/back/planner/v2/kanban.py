"""Чтение доски Канбана (ТЗ Г3 §2–3; контракт §13.2).

Запросы к БД фиксированы и не растут с числом строк: доска (ensure_board Г2),
столбцы, один набор карточек с группировкой по столбцам и отдельный расчёт
занятости. Занятость столбца считается по всем связанным задачам без фильтров —
включая возможную рассогласованную запись, на которую действует PROTECT, — и
отдельно от выдачи карточек, поэтому скрытый фильтром элемент сохраняет запрет
на удаление куратору. Формирование ответа — в serializers (board_payload).
"""

from django.db.models import Count

from planner.backlog.statuses import BacklogStatus
from planner.models import BacklogSubtask, KanbanColumn

from . import selectors, services
from .access import KanbanColumnRef, V2Access
from .filters import TreeFilters
from .selectors import BoardColumn, BoardSnapshot, build_task_node


def load_board(access: V2Access, filters: TreeFilters) -> BoardSnapshot:
    """Доска доступной команды: создаётся при первом обращении уполномоченного
    пользователя (ensure_board Г2), права и фильтры применяются в памяти.
    Карточка — незавершённая задача команды с активным флагом и размещением в
    столбце этой же доски; проверка канонична проекции статуса (ТЗ Г3 §5)."""
    board = services.ensure_board(access)
    team_id = access.team_id

    columns = list(KanbanColumn.objects.filter(board_id=board.pk).order_by("position", "id"))

    cards = (
        selectors.task_queryset()
        .select_related("task")  # block_title мини-карточки
        .filter(team_id=team_id, on_kanban=True, kanban_column__board_id=board.pk)
        .exclude(status=BacklogStatus.DONE)
        .order_by("kanban_position", "id")
    )
    cards_by_column: dict[int, list] = {}
    for task in cards:
        node = build_task_node(task)
        if filters.matches(
            node.status["type"], task.executor_id, task.start_date, task.end_date, task.on_kanban,
            node.status["column_id"],
        ):
            cards_by_column.setdefault(task.kanban_column_id, []).append(node)

    # Занятость для can_delete: все задачи, ссылающиеся на столбец доски, без
    # ограничений по команде, флагу и статусу (PROTECT учитывает каждую ссылку).
    occupancy = dict(
        BacklogSubtask.objects.filter(kanban_column__board_id=board.pk)
        .values_list("kanban_column_id")
        .annotate(total=Count("id"))
    )

    snapshot = []
    for column in columns:
        ref = KanbanColumnRef(
            team_id=team_id,
            system_key=column.system_key,
            has_tasks=occupancy.get(column.pk, 0) > 0,
        )
        snapshot.append(
            BoardColumn(
                obj=column,
                tasks=tuple(cards_by_column.get(column.pk, ())),
                can_delete=access.column_delete_rejection(ref) is None,
            )
        )
    return BoardSnapshot(team_id=team_id, version=board.version, columns=tuple(snapshot))
