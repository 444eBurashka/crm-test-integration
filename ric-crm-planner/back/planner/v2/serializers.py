"""Представление сущностей v2 словарями (контракт, раздел 4). Только чтение."""

from planner.backlog.serializers import user_ref

from .access import V2Access
from .selectors import BlockNode, BoardColumn, BoardSnapshot, StageNode, TaskNode
from .statuses import COMPLETED


def _date(value):
    return value.isoformat() if value else None


def stage_payload(node: StageNode, access: V2Access, user, with_blocks: bool = True) -> dict:
    stage = node.obj
    payload = {
        "id": stage.id,
        "team_id": stage.team_id,
        "version": stage.version,
        "position": stage.position,
        "title": stage.title,
        "description": stage.description,
        "start_date": _date(node.start_date),
        "end_date": _date(node.end_date),
        "status": node.status,
        "status_title": node.status_title,
        "permissions": {"can_edit": access.can_edit, "can_delete": access.can_delete(user, stage)},
    }
    if with_blocks:
        payload["blocks"] = [block_payload(block, access, user) for block in node.blocks]
    return payload


def block_payload(node: BlockNode, access: V2Access, user) -> dict:
    block = node.obj
    return {
        "id": block.id,
        "team_id": block.team_id,
        "stage_id": block.stage_id,
        "version": block.version,
        "position": block.position,
        "title": block.title,
        "description": block.description,
        "responsible": user_ref(block.responsible),
        "start_date": _date(node.start_date),
        "end_date": _date(node.end_date),
        "status": node.status,
        "status_title": node.status_title,
        "permissions": {"can_edit": access.can_edit, "can_delete": access.can_delete(user, block)},
        "tasks": [task_payload(task, access, user) for task in node.tasks],
    }


def task_payload(node: TaskNode, access: V2Access, user) -> dict:
    task = node.obj
    return {
        "id": task.id,
        "team_id": task.team_id,
        "block_id": task.task_id,
        "version": task.version,
        "position": task.position,
        "title": task.title,
        "description": task.description,
        "executor": user_ref(task.executor),
        "start_date": _date(task.start_date),
        "end_date": _date(task.end_date),
        "on_kanban": task.on_kanban,
        "column_id": node.status["column_id"],
        "kanban_position": node.kanban_position,
        "status": node.status,
        "work_items_done": node.work_items_done,
        "work_items_total": node.work_items_total,
        "permissions": {
            "can_edit": access.can_edit,
            "can_delete": access.can_delete(user, task),
            "can_complete": node.status["type"] != COMPLETED and access.can_complete_task(user, task),
        },
    }


def work_item_payload(work) -> dict:
    return {
        "id": work.id,
        "task_id": work.subtask_id,
        "version": work.version,
        "title": work.title,
        "is_done": work.is_done,
        "position": work.position,
    }


def tree_payload(stages: list[StageNode], access: V2Access, user) -> dict:
    return {
        "role": access.role.value,
        "permissions": {"can_create_stage": access.can_create},
        "stages": [stage_payload(stage, access, user) for stage in stages],
    }


def task_detail_payload(node: TaskNode, work_items: list, access: V2Access, user) -> dict:
    return {**task_payload(node, access, user), "work_items": [work_item_payload(work) for work in work_items]}


def kanban_card_payload(node: TaskNode, access: V2Access, user) -> dict:
    """Мини-карточка доски (контракт §13.2): без списка работ; позиция — kanban_position."""
    task = node.obj
    return {
        "id": task.id,
        "title": task.title,
        "block_id": task.task_id,
        "block_title": task.task.title,
        "executor": user_ref(task.executor),
        "start_date": _date(task.start_date),
        "end_date": _date(task.end_date),
        "position": task.kanban_position,
        "version": task.version,
        "can_edit": access.can_edit,
        "can_complete": access.can_complete_task(user, task),
    }


def kanban_column_payload(column: BoardColumn, access: V2Access, user) -> dict:
    obj = column.obj
    return {
        "id": obj.id,
        "system_key": obj.system_key,
        "title": obj.title,
        "color": obj.color,
        "position": obj.position,
        "version": obj.version,
        "can_delete": column.can_delete,
        "count": len(column.tasks),
        "cards": [kanban_card_payload(node, access, user) for node in column.tasks],
    }


def board_payload(snapshot: BoardSnapshot, access: V2Access, user) -> dict:
    return {
        "team_id": snapshot.team_id,
        "board_version": snapshot.version,
        "role": access.role.value,
        "permissions": {"can_manage_columns": access.can_manage_columns},
        "columns": [kanban_column_payload(column, access, user) for column in snapshot.columns],
    }


def column_metadata(column) -> dict:
    """Метаданные столбца в ответах записи Г4 (контракт §13.3): без can_delete, count и cards."""
    return {
        "id": column.id,
        "system_key": column.system_key,
        "title": column.title,
        "color": column.color,
        "position": column.position,
        "version": column.version,
    }


def column_write_payload(column, board_version: int) -> dict:
    """Ответ создания и изменения столбца (ТЗ Г4 §1): `{column, board_version}`."""
    return {"column": column_metadata(column), "board_version": board_version}


def columns_move_payload(columns, board_version: int) -> dict:
    """Ответ перестановки: итоговый список всех столбцов и версия доски."""
    return {
        "columns": [{"id": item.id, "position": item.position, "version": item.version} for item in columns],
        "board_version": board_version,
    }


def cards_move_payload(task: dict, board_version: int, columns) -> dict:
    """Ответ перемещения карточки (ТЗ Г6 §1): актуальная задача, версия доски и
    затронутые столбцы с полным итоговым списком карточек `{id, position, version}`.
    `columns` — пары `(KanbanColumn, [BacklogSubtask])` в итоговом порядке."""
    return {
        "task": task,
        "board_version": board_version,
        "columns": [
            {
                "id": column.pk,
                "cards": [
                    {"id": card.pk, "position": card.kanban_position, "version": card.version}
                    for card in cards
                ],
            }
            for column, cards in columns
        ],
    }


def column_deletion_preview_payload(preview: dict) -> dict:
    """Ответ предпросмотра удаления столбца (ТЗ Г7 §1; контракт §13.5.1)."""
    return {
        "column_id": preview["column_id"],
        "version": preview["version"],
        "membership_version": preview["membership_version"],
        "task_count": preview["task_count"],
        "work_count": preview["work_count"],
        "can_delete": preview["can_delete"],
    }


def column_delete_payload(result: dict) -> dict:
    """Ответ удаления столбца (ТЗ Г7 §1; контракт §13.5.4) — из фактического результата транзакции."""
    return {
        "deleted_column_id": result["deleted_column_id"],
        "deleted_tasks": result["deleted_tasks"],
        "deleted_work_items": result["deleted_work_items"],
        "board_version": result["board_version"],
    }
