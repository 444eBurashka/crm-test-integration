"""Описание v2 для Swagger (контракт, разделы 5, 8, 9). Только документация, на поведение не влияет."""

from django.utils.decorators import method_decorator
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema

ERRORS = {
    400: "validation_error",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    409: "version_conflict, not_empty, parent_completed, idempotency_conflict",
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
