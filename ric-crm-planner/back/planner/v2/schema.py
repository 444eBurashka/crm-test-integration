"""Описание v2 для Swagger (контракт, разделы 5, 8, 9). Только документация, на поведение не влияет."""

from django.utils.decorators import method_decorator
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema

ERRORS = {
    400: "validation_error",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    409: "version_conflict, not_empty, parent_completed, idempotency_conflict, "
         "protected_column, confirmation_required, column_contents_changed, invalid_state",
    500: "server_error",
}

IDEMPOTENCY_KEY = openapi.Parameter(
    "Idempotency-Key",
    openapi.IN_HEADER,
    description="UUID действия пользователя. Повтор с тем же телом вернёт тот же ответ с `Idempotency-Replayed: true`; "
    "с другим телом — 409 `idempotency_conflict`. Хранится 24 часа.",
    type=openapi.TYPE_STRING,
    format=openapi.FORMAT_UUID,
)
VERSION = openapi.Parameter(
    "version", openapi.IN_QUERY, description="Текущая версия сущности", type=openapi.TYPE_INTEGER, required=True
)
TREE_FILTERS = [
    openapi.Parameter("status", openapi.IN_QUERY, description="`new`, `completed`; несколько через запятую", type=openapi.TYPE_STRING),
    openapi.Parameter("executor", openapi.IN_QUERY, description="id исполнителя; несколько через запятую", type=openapi.TYPE_STRING),
    openapi.Parameter("date_from", openapi.IN_QUERY, description="YYYY-MM-DD", type=openapi.TYPE_STRING, format=openapi.FORMAT_DATE),
    openapi.Parameter("date_to", openapi.IN_QUERY, description="YYYY-MM-DD", type=openapi.TYPE_STRING, format=openapi.FORMAT_DATE),
    openapi.Parameter("on_kanban", openapi.IN_QUERY, description="`true` / `false`", type=openapi.TYPE_STRING),
    openapi.Parameter("column_id", openapi.IN_QUERY, description="id столбца Канбана; несколько через запятую", type=openapi.TYPE_STRING),
]
KANBAN_FILTERS = [
    openapi.Parameter("executor", openapi.IN_QUERY, description="id исполнителя; несколько через запятую", type=openapi.TYPE_STRING),
    openapi.Parameter("column_id", openapi.IN_QUERY, description="id столбца; несколько через запятую; список столбцов в ответе сохраняется", type=openapi.TYPE_STRING),
    openapi.Parameter("date_from", openapi.IN_QUERY, description="YYYY-MM-DD, включительно", type=openapi.TYPE_STRING, format=openapi.FORMAT_DATE),
    openapi.Parameter("date_to", openapi.IN_QUERY, description="YYYY-MM-DD, включительно", type=openapi.TYPE_STRING, format=openapi.FORMAT_DATE),
]

_USER_REF = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["id", "name"],
    properties={
        "id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "name": openapi.Schema(type=openapi.TYPE_STRING),
    },
)

_STATUS = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["type", "column_id", "title"],
    properties={
        "type": openapi.Schema(type=openapi.TYPE_STRING, enum=["new", "completed", "column"]),
        "column_id": openapi.Schema(type=openapi.TYPE_INTEGER, x_nullable=True),
        "title": openapi.Schema(type=openapi.TYPE_STRING),
    },
)

_BOARD_CARD = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["id", "title", "block_id", "block_title", "executor", "start_date", "end_date", "position",
              "version", "can_edit", "can_complete"],
    properties={
        "id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "title": openapi.Schema(type=openapi.TYPE_STRING),
        "block_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "block_title": openapi.Schema(type=openapi.TYPE_STRING),
        "executor": openapi.Schema(type=openapi.TYPE_OBJECT, x_nullable=True, properties=_USER_REF.properties, required=_USER_REF.required),
        "start_date": openapi.Schema(type=openapi.TYPE_STRING, format=openapi.FORMAT_DATE, x_nullable=True),
        "end_date": openapi.Schema(type=openapi.TYPE_STRING, format=openapi.FORMAT_DATE, x_nullable=True),
        "position": openapi.Schema(type=openapi.TYPE_INTEGER, description="kanban_position"),
        "version": openapi.Schema(type=openapi.TYPE_INTEGER),
        "can_edit": openapi.Schema(type=openapi.TYPE_BOOLEAN),
        "can_complete": openapi.Schema(type=openapi.TYPE_BOOLEAN),
    },
)

_BOARD_COLUMN = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["id", "system_key", "title", "color", "position", "version", "can_delete", "count", "cards"],
    properties={
        "id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "system_key": openapi.Schema(type=openapi.TYPE_STRING, x_nullable=True,
                                     description="null у пользовательских столбцов"),
        "title": openapi.Schema(type=openapi.TYPE_STRING),
        "color": openapi.Schema(type=openapi.TYPE_STRING),
        "position": openapi.Schema(type=openapi.TYPE_INTEGER),
        "version": openapi.Schema(type=openapi.TYPE_INTEGER),
        "can_delete": openapi.Schema(type=openapi.TYPE_BOOLEAN),
        "count": openapi.Schema(type=openapi.TYPE_INTEGER, description="число видимых после фильтров карточек"),
        "cards": openapi.Schema(type=openapi.TYPE_ARRAY, items=_BOARD_CARD),
    },
)

BOARD_RESPONSE = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["team_id", "board_version", "role", "permissions", "columns"],
    properties={
        "team_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "board_version": openapi.Schema(type=openapi.TYPE_INTEGER),
        "role": openapi.Schema(type=openapi.TYPE_STRING, enum=["admin", "curator", "member"]),
        "permissions": openapi.Schema(
            type=openapi.TYPE_OBJECT, required=["can_manage_columns"],
            properties={"can_manage_columns": openapi.Schema(type=openapi.TYPE_BOOLEAN)},
        ),
        "columns": openapi.Schema(type=openapi.TYPE_ARRAY, items=_BOARD_COLUMN),
    },
)

_COLUMN_META = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["id", "system_key", "title", "color", "position", "version"],
    properties={
        "id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "system_key": openapi.Schema(type=openapi.TYPE_STRING, x_nullable=True,
                                     description="null у пользовательских столбцов"),
        "title": openapi.Schema(type=openapi.TYPE_STRING),
        "color": openapi.Schema(type=openapi.TYPE_STRING),
        "position": openapi.Schema(type=openapi.TYPE_INTEGER),
        "version": openapi.Schema(type=openapi.TYPE_INTEGER),
    },
)

_COLUMN_ORDER = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["id", "position", "version"],
    properties={
        "id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "position": openapi.Schema(type=openapi.TYPE_INTEGER),
        "version": openapi.Schema(type=openapi.TYPE_INTEGER),
    },
)

COLUMN_WRITE_RESPONSE = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["column", "board_version"],
    properties={"column": _COLUMN_META, "board_version": openapi.Schema(type=openapi.TYPE_INTEGER)},
)

COLUMN_MOVE_RESPONSE = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["columns", "board_version"],
    properties={
        "columns": openapi.Schema(type=openapi.TYPE_ARRAY, items=_COLUMN_ORDER),
        "board_version": openapi.Schema(type=openapi.TYPE_INTEGER),
    },
)

DELETION_PREVIEW_RESPONSE = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["column_id", "version", "membership_version", "task_count", "work_count", "can_delete"],
    properties={
        "column_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "version": openapi.Schema(type=openapi.TYPE_INTEGER),
        "membership_version": openapi.Schema(type=openapi.TYPE_INTEGER),
        "task_count": openapi.Schema(type=openapi.TYPE_INTEGER, description="полный состав, без фильтров"),
        "work_count": openapi.Schema(type=openapi.TYPE_INTEGER, description="работы всех задач столбца"),
        "can_delete": openapi.Schema(type=openapi.TYPE_BOOLEAN),
    },
)

COLUMN_DELETE_RESPONSE = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["deleted_column_id", "deleted_tasks", "deleted_work_items", "board_version"],
    properties={
        "deleted_column_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "deleted_tasks": openapi.Schema(type=openapi.TYPE_INTEGER),
        "deleted_work_items": openapi.Schema(type=openapi.TYPE_INTEGER),
        "board_version": openapi.Schema(type=openapi.TYPE_INTEGER),
    },
)

MEMBERSHIP_VERSION = openapi.Parameter(
    "membership_version",
    openapi.IN_QUERY,
    description="Версия состава карточек столбца на момент предпросмотра",
    type=openapi.TYPE_INTEGER,
    required=True,
)
CONFIRM = openapi.Parameter(
    "confirm",
    openapi.IN_QUERY,
    description="`true` — удалить непустой столбец вместе с задачами, работами и комментариями",
    type=openapi.TYPE_STRING,
)

_TASK = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["id", "team_id", "block_id", "version", "position", "title", "description", "executor",
              "start_date", "end_date", "on_kanban", "column_id", "kanban_position", "status",
              "work_items_done", "work_items_total", "permissions"],
    properties={
        "id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "team_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "block_id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "version": openapi.Schema(type=openapi.TYPE_INTEGER),
        "position": openapi.Schema(type=openapi.TYPE_INTEGER),
        "title": openapi.Schema(type=openapi.TYPE_STRING),
        "description": openapi.Schema(type=openapi.TYPE_STRING),
        "executor": openapi.Schema(type=openapi.TYPE_OBJECT, x_nullable=True,
                                   properties=_USER_REF.properties, required=_USER_REF.required),
        "start_date": openapi.Schema(type=openapi.TYPE_STRING, format=openapi.FORMAT_DATE, x_nullable=True),
        "end_date": openapi.Schema(type=openapi.TYPE_STRING, format=openapi.FORMAT_DATE, x_nullable=True),
        "on_kanban": openapi.Schema(type=openapi.TYPE_BOOLEAN),
        "column_id": openapi.Schema(type=openapi.TYPE_INTEGER, x_nullable=True),
        "kanban_position": openapi.Schema(type=openapi.TYPE_INTEGER, x_nullable=True),
        "status": _STATUS,
        "work_items_done": openapi.Schema(type=openapi.TYPE_INTEGER),
        "work_items_total": openapi.Schema(type=openapi.TYPE_INTEGER),
        "permissions": openapi.Schema(
            type=openapi.TYPE_OBJECT, required=["can_edit", "can_delete", "can_complete"],
            properties={
                "can_edit": openapi.Schema(type=openapi.TYPE_BOOLEAN),
                "can_delete": openapi.Schema(type=openapi.TYPE_BOOLEAN),
                "can_complete": openapi.Schema(type=openapi.TYPE_BOOLEAN),
            },
        ),
    },
)

_CARD_MOVE_ITEM = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["id", "position", "version"],
    properties={
        "id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "position": openapi.Schema(type=openapi.TYPE_INTEGER),
        "version": openapi.Schema(type=openapi.TYPE_INTEGER),
    },
)

_MOVED_COLUMN = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["id", "cards"],
    properties={
        "id": openapi.Schema(type=openapi.TYPE_INTEGER),
        "cards": openapi.Schema(type=openapi.TYPE_ARRAY, items=_CARD_MOVE_ITEM),
    },
)

CARD_MOVE_RESPONSE = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    required=["task", "board_version", "columns"],
    properties={
        "task": _TASK,
        "board_version": openapi.Schema(type=openapi.TYPE_INTEGER),
        "columns": openapi.Schema(type=openapi.TYPE_ARRAY, items=_MOVED_COLUMN),
    },
)


def document(name, *, summary, ok=200, body=None, params=(), idempotent=False, response=None):
    """Декоратор класса представления: описывает метод `name` (`get`, `post`, `patch`, `delete`).
    `response` — схема тела ответа `ok` (openapi.Schema)."""
    parameters = [*params, *([IDEMPOTENCY_KEY] if idempotent else [])]
    success = openapi.Response("Успех", schema=response) if response is not None else "Успех"
    responses = {ok: success, **{code: f"Ошибка `{codes}`" for code, codes in ERRORS.items()}}
    schema = swagger_auto_schema(
        operation_summary=summary, request_body=body, manual_parameters=parameters, responses=responses
    )
    return method_decorator(schema, name=name)
