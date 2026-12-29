"""Проверка тела запроса записи v2: формы и типы. Правила, зависящие от данных, — в services."""

import re
from collections.abc import Mapping

from rest_framework import serializers
from rest_framework.exceptions import ValidationError

REQUIRED_MESSAGE = "Обязательное поле"
VERSION_MESSAGE = "Укажите версию объекта целым числом"
POSITION_MESSAGE = "Укажите позицию целым числом"
COLOR_MESSAGE = "Ожидается цвет в формате #RRGGBB"
UNKNOWN_FIELD_MESSAGE = "Неизвестное поле"
NOT_OBJECT_MESSAGE = "Тело запроса должно быть JSON-объектом"
QUERY_INTEGER = re.compile(r"[0-9]+")


class VersionField(serializers.IntegerField):
    """Версия объекта: целое не меньше 1 без округления. Единственное место, где это проверяется.

    В JSON-теле принимается только число типа int (`True`, `1.0`, `"1"` — нет: `bool` — подкласс `int`, а DRF
    молча приводит `1.0` и `"1"`). Из query-параметра значение всегда строка, поэтому `allow_string` разрешает
    строку из одних цифр.
    """

    default_error_messages = {"invalid": VERSION_MESSAGE, "min_value": VERSION_MESSAGE}

    def __init__(self, *, allow_string=False, **kwargs):
        self.allow_string = allow_string
        super().__init__(min_value=1, **kwargs)

    def to_internal_value(self, data):
        is_query_digits = self.allow_string and isinstance(data, str) and QUERY_INTEGER.fullmatch(data)
        if not is_query_digits and (isinstance(data, bool) or not isinstance(data, int)):
            self.fail("invalid")
        return super().to_internal_value(data)


class PositionField(serializers.IntegerField):
    """Позиция в списке (ТЗ Г4 §1): только число типа int; `True`, `1.0`, `"1"` — 400."""

    default_error_messages = {"invalid": POSITION_MESSAGE}

    def to_internal_value(self, data):
        if isinstance(data, bool) or not isinstance(data, int):
            self.fail("invalid")
        return super().to_internal_value(data)


def _title(**extra):
    # Текст обязательности — как в примере контракта (раздел 9), а не перевод DRF с точкой на конце.
    return serializers.CharField(max_length=255, error_messages={"required": REQUIRED_MESSAGE}, **extra)


class StageInput(serializers.Serializer):
    title = _title()
    description = serializers.CharField(required=False, allow_blank=True)


class BlockInput(StageInput):
    responsible_id = serializers.IntegerField(required=False, allow_null=True)


class TaskInput(StageInput):
    executor_id = serializers.IntegerField(required=False, allow_null=True)
    start_date = serializers.DateField(required=False, allow_null=True)
    end_date = serializers.DateField(required=False, allow_null=True)
    on_kanban = serializers.BooleanField(required=False)  # Г5: создание сразу на доске


class TaskUpdateInput(TaskInput):
    pass


class WorkItemInput(serializers.Serializer):
    title = _title()


class WorkItemUpdateInput(serializers.Serializer):
    title = _title(required=False)
    is_done = serializers.BooleanField(required=False)


class VersionInput(serializers.Serializer):
    version = VersionField()


class MoveInput(serializers.Serializer):
    parent_id = serializers.IntegerField()
    position = serializers.IntegerField(min_value=0)
    version = VersionField()


class ColumnCreateInput(serializers.Serializer):
    """Создание столбца доски (ТЗ Г4 §1): название после обрезки, цвет #RRGGBB, версия доски."""

    title = _title()
    color = serializers.RegexField(regex=r"^#[0-9a-fA-F]{6}$", error_messages={"invalid": COLOR_MESSAGE})
    board_version = VersionField()


class ColumnUpdateInput(serializers.Serializer):
    """Переименование и перекраска: хотя бы одно изменяемое поле; версии обязательны."""

    title = _title(required=False)
    color = serializers.RegexField(regex=r"^#[0-9a-fA-F]{6}$", error_messages={"invalid": COLOR_MESSAGE}, required=False)
    version = VersionField(required=False)
    board_version = VersionField(required=False)

    def validate(self, attrs):
        if "title" not in attrs and "color" not in attrs:
            raise ValidationError({"non_field_errors": ["Укажите хотя бы одно изменяемое поле"]})
        return attrs


class ColumnMoveInput(serializers.Serializer):
    """Перестановка столбца; допустимый диапазон проверяется в services по числу столбцов."""

    position = PositionField()
    version = VersionField(required=False)
    board_version = VersionField(required=False)


class CardMoveInput(serializers.Serializer):
    """Перемещение карточки (ТЗ Г6 §1): столбец обязателен, позиция опциональна; диапазон — в services."""

    column_id = serializers.IntegerField()
    position = PositionField(required=False)
    version = VersionField()
    board_version = VersionField()


def require_object(data) -> None:
    """Тело запроса — JSON-объект; иначе 400 (раньше любого обращения к его полям)."""
    if not isinstance(data, Mapping):
        raise ValidationError([NOT_OBJECT_MESSAGE])


def parse_input(serializer_class, data, *, update=False, version=True, strict=False,
                required_fields=(), version_fields=("version",)) -> dict:
    """Проверяет тело. При `update` поля необязательны, а версии из `version_fields` обязательны
    (если `version=True`). Явно переданная версия проверяется всегда. Лишние поля игнорируются;
    со `strict=True` (новые операции Г4) — отклоняются как `Неизвестное поле`. `required_fields` —
    обязательные при любом режиме (например, позиция и версии в POST-перестановке)."""
    require_object(data)
    if strict:
        unknown = [name for name in data if name not in serializer_class().fields]
        if unknown:
            raise ValidationError({name: [UNKNOWN_FIELD_MESSAGE] for name in unknown})
    serializer = serializer_class(data=data, partial=update)
    serializer.is_valid()
    errors = dict(serializer.errors)
    cleaned = dict(serializer.validated_data)
    for name in version_fields:
        if update and name in data:
            try:
                cleaned[name] = parse_version(data, name=name)
            except ValidationError as error:
                errors.update(error.detail)
        elif update and version:
            errors[name] = [REQUIRED_MESSAGE]
    for name in required_fields:
        if name not in data and name not in errors:
            errors[name] = [REQUIRED_MESSAGE]
    if errors:
        raise ValidationError(errors)
    return cleaned


def parse_version(params, *, query=False, name="version") -> int:
    """Версия из тела (`query=False`) или из query-параметра DELETE (`query=True`)."""
    try:
        return VersionField(allow_string=query).run_validation(params.get(name))
    except ValidationError:
        raise ValidationError({name: [VERSION_MESSAGE]}) from None


def parse_column_delete_query(params) -> dict:
    """Query-параметры удаления столбца (ТЗ Г7 §1; контракт §13.5.3): версии
    столбца и состава обязательны; `confirm` — явная строка `true`, иное
    значение (включая отсутствие) подтверждением не считается."""
    return {
        "version": parse_version(params, query=True),
        "membership_version": parse_version(params, query=True, name="membership_version"),
        "confirm": params.get("confirm") == "true",
    }


# Имена этих классов совпадают с классами старого API бэклога; без своего ref_name Swagger не строится.
for _input in (StageInput, BlockInput, TaskInput, TaskUpdateInput, WorkItemInput, WorkItemUpdateInput,
               VersionInput, MoveInput, ColumnCreateInput, ColumnUpdateInput, ColumnMoveInput, CardMoveInput):
    _input.Meta = type("Meta", (), {"ref_name": f"V2{_input.__name__}"})
