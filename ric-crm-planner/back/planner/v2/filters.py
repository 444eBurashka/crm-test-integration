"""Фильтры дерева v2 (контракт, раздел 5): внутри одного фильтра ИЛИ, между фильтрами И."""

from dataclasses import dataclass, field
from datetime import date

from rest_framework.exceptions import ValidationError

from .statuses import COMPLETED, NEW

STATUS_VALUES = frozenset({NEW, COMPLETED})
BOOL_VALUES = {"true": True, "false": False}


@dataclass(frozen=True)
class TreeFilters:
    statuses: frozenset[str] = field(default_factory=frozenset)
    executor_ids: frozenset[int] = field(default_factory=frozenset)
    date_from: date | None = None
    date_to: date | None = None
    on_kanban: bool | None = None
    column_ids: frozenset[int] = field(default_factory=frozenset)

    @property
    def is_empty(self) -> bool:
        return not (
            self.statuses or self.executor_ids or self.date_from or self.date_to
            or self.on_kanban is not None or self.column_ids
        )

    def matches(
        self, status_type: str, executor_id: int | None, start: date | None, end: date | None,
        on_kanban: bool, column_id: int | None = None,
    ) -> bool:
        if self.statuses and status_type not in self.statuses:
            return False
        if self.executor_ids and executor_id not in self.executor_ids:
            return False
        if self.on_kanban is not None and on_kanban is not self.on_kanban:
            return False
        if self.column_ids and column_id not in self.column_ids:
            return False
        return self._overlaps(start, end)

    def _overlaps(self, start: date | None, end: date | None) -> bool:
        """Интервал задачи пересекается с диапазоном; у задачи с одной датой интервал — эта дата;
        задача без дат при заданном диапазоне не попадает [врем.]."""
        if not (self.date_from or self.date_to):
            return True
        first, last = start or end, end or start
        if first is None:
            return False
        return (self.date_to is None or first <= self.date_to) and (self.date_from is None or last >= self.date_from)


def _csv(params, name) -> list[str]:
    return [item.strip() for item in (params.get(name) or "").split(",") if item.strip()]


def _statuses(params, errors) -> frozenset[str]:
    values = set(_csv(params, "status"))
    unknown = values - STATUS_VALUES
    if unknown:
        errors["status"] = [f"Допустимые значения: {', '.join(sorted(STATUS_VALUES))}"]
    return frozenset(values & STATUS_VALUES)


def _executors(params, errors) -> frozenset[int]:
    try:
        return frozenset(int(item) for item in _csv(params, "executor"))
    except ValueError:
        errors["executor"] = ["Ожидаются числовые идентификаторы через запятую"]
        return frozenset()


def _ids(params, name, errors) -> frozenset[int]:
    try:
        return frozenset(int(item) for item in _csv(params, name))
    except ValueError:
        errors[name] = ["Ожидаются числовые идентификаторы через запятую"]
        return frozenset()


def _date(params, name, errors) -> date | None:
    raw = (params.get(name) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        errors[name] = ["Ожидается дата в формате ГГГГ-ММ-ДД"]
        return None


def _on_kanban(params, errors) -> bool | None:
    raw = (params.get("on_kanban") or "").strip().lower()
    if not raw:
        return None
    if raw not in BOOL_VALUES:
        errors["on_kanban"] = ["Ожидается true или false"]
        return None
    return BOOL_VALUES[raw]


def parse_tree_filters(params) -> TreeFilters:
    errors: dict[str, list[str]] = {}
    filters = TreeFilters(
        statuses=_statuses(params, errors),
        executor_ids=_executors(params, errors),
        date_from=_date(params, "date_from", errors),
        date_to=_date(params, "date_to", errors),
        on_kanban=_on_kanban(params, errors),
        column_ids=_ids(params, "column_id", errors),
    )
    if filters.date_from and filters.date_to and filters.date_to < filters.date_from:
        errors["date_to"] = ["Конец диапазона раньше начала"]
    if errors:
        raise ValidationError(errors)
    return filters


def parse_board_filters(params) -> TreeFilters:
    """Фильтры доски Канбана (контракт §13.2): executor, column_id, date_from, date_to.

    Синтаксис проверяется до инициализации доски: неверный запрос даёт 400 и не
    создаёт строк. `status` и `on_kanban` на доске не действуют: парсер их не
    читает — лишний параметр игнорируется, как и неизвестные для дерева.
    """
    errors: dict[str, list[str]] = {}
    filters = TreeFilters(
        executor_ids=_executors(params, errors),
        date_from=_date(params, "date_from", errors),
        date_to=_date(params, "date_to", errors),
        column_ids=_ids(params, "column_id", errors),
    )
    if filters.date_from and filters.date_to and filters.date_to < filters.date_from:
        errors["date_to"] = ["Конец диапазона раньше начала"]
    if errors:
        raise ValidationError(errors)
    return filters
