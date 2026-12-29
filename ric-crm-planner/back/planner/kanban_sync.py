"""Синхронизация состава столбцов Канбана со старыми маршрутами бэклога (ТЗ Г7 §2).

Старые операции записи не знают о доске v2: удаление подзадачи (старым
`?confirm=true`) или создание/удаление работы меняют состав столбца, не повышая
его `membership_version`, — предпросмотр удаления столбца устаревает незаметно.
Решение: старые пути синхронизированы с v2 — блокировки берутся в том же порядке
(доска → столбцы по PK → задачи → работы), состав меняется теми же помощниками
v2, `membership_version` растёт и при изменении числа работ карточек столбца.

Вызовы помощников v2 (`_capture_tasks`, `_compact_cards`, `_bump_memberships`)
отложены в тела функций: `planner.v2.services` импортирует
`planner.backlog.services`, поэтому прямой импорт на уровне модуля дал бы цикл.
"""

from planner.models import BacklogSubtask
from planner.v2.models import KanbanBoard, KanbanColumn


def lock_column_for_composition(team_id: int, column_id: int | None) -> KanbanColumn | None:
    """Столбец состава под блокировкой: строка доски и столбца (порядок Г5).

    `None` — задача вне доски, доски нет или ссылка ведёт на чужую доску
    (повреждённая строка; чужой состав не трогается — Г5-03).
    """
    if column_id is None:
        return None
    board = KanbanBoard.objects.select_for_update().filter(team_id=team_id).first()
    if board is None:
        return None
    return (
        KanbanColumn.objects.select_for_update(no_key=True)
        .filter(pk=column_id, board=board)
        .select_related("board")
        .first()
    )


def lock_column(board: KanbanBoard, column_id: int | None) -> KanbanColumn | None:
    """Дополнительный столбец состава под уже захваченной доской (порядок Г5).

    `None` — вне доски или ссылка на чужую доску (Г5-03)."""
    if column_id is None:
        return None
    return (
        KanbanColumn.objects.select_for_update(no_key=True)
        .filter(pk=column_id, board=board)
        .select_related("board")
        .first()
    )


def lock_placement(team_id: int, column_id: int | None) -> tuple[KanbanBoard | None, KanbanColumn | None]:
    """Доска и столбец размещения для завершения/удаления старым маршрутом (ТЗ Г7 §2).

    Доска захватывается первой — общий порядок с v2: доска → столбцы."""
    board = KanbanBoard.objects.select_for_update().filter(team_id=team_id).first()
    if board is None:
        return None, None
    return board, lock_column(board, column_id)


def capture_column_cards(column: KanbanColumn, team_id: int, exclude=None) -> list[BacklogSubtask]:
    """Карточки столбца одной команды под блокировками, по возрастанию PK.

    Порядок позиций применяется после захвата, в памяти (Г5-04/Г5-06)."""
    from planner.v2 import services as v2_services

    node = v2_services.Q(kanban_column_id=column.pk, team_id=team_id)
    if exclude is not None:
        node &= ~v2_services.Q(pk=exclude)
    return v2_services._capture_tasks(node)


def bump_membership(column: KanbanColumn) -> None:
    """Число работ в карточках столбца изменилось: `membership_version` и доска растут.

    Позиции и версии карточек не меняются; строка доски уже заблокирована
    первой (порядок Г5), поэтому повышение версии безопасно (ТЗ Г7 §2)."""
    from planner.v2 import services as v2_services

    board = KanbanBoard.objects.select_for_update().get(pk=column.board_id)
    v2_services._bump_memberships(board, [column])


def sync_removed_cards(board: KanbanBoard, affected: dict) -> None:
    """Карточки ушли из нескольких столбцов: уплотнение каждого и версии состава.

    `affected` — {столбец: оставшиеся карточки}; каждый затронутый
    `membership_version` растёт на один, `board_version` — один раз за операцию
    (ТЗ Г7 §2, Г7-ревью №4)."""
    from planner.v2 import services as v2_services

    for column, remaining in affected.items():
        v2_services._compact_cards(column, remaining)
    v2_services._bump_memberships(board, list(affected.keys()))


def drop_card_placement(board: KanbanBoard | None, card: BacklogSubtask) -> KanbanColumn | None:
    """Снять размещение завершаемой карточки и уплотнить её столбец (ТЗ Г7 §2).

    Возвращает затронутый столбец или None (вне доски либо чужая доска — Г5-03).
    Уплотнение выполняется по фактическому составу столбца; версия самой
    карточки повышает вызывающий код — ровно один раз."""
    from planner.v2 import services as v2_services

    column = card.kanban_column
    placed = card.on_kanban or column is not None or card.kanban_position is not None
    if not placed:
        return None
    own = column is not None and column.board.team_id == card.team_id
    card.on_kanban, card.kanban_column_id, card.kanban_position = False, None, None
    card.save(update_fields=["on_kanban", "kanban_column", "kanban_position", "updated_at"])
    if not own:
        return None
    v2_services._compact_cards(column, capture_column_cards(column, card.team_id, exclude=card.pk))
    return column
