"""Права планировщика v2: роли admin / curator / member (ФТ-07…ФТ-10, НФТ-08, НФТ-09).

Поверх `planner.backlog.access`: роль «организатор» в v2 отдаётся как `admin`;
администратор, который одновременно куратор команды, остаётся `admin`.
"""

from dataclasses import dataclass
from enum import Enum

from planner.backlog.access import _is_admin, find_team, resolve_role, BacklogRole
from planner.v2.models import SYSTEM_COLUMN_KEYS  # канонические ключи системных столбцов (Г2)

_MOVABLE_SYSTEM_KEYS = SYSTEM_COLUMN_KEYS - {"planned"}

# Причины отказа — совпадают с кодами ошибок контракта: обработчик различает
# 404 not_found, 403 forbidden и 409 protected_column без повторной реализации
# матрицы. Приоритет: доступ к команде (not_found при role=None и для объекта
# другой команды) → право (forbidden) → состояние (protected_column).
# Аутентификация (401) — обязанность HTTP-слоя; роль None здесь означает
# «пользователь не имеет доступа к команде» и даёт not_found, как и чужой объект.
FORBIDDEN = "forbidden"
PROTECTED_COLUMN = "protected_column"
NOT_FOUND = "not_found"


class V2Role(str, Enum):
    ADMIN = "admin"
    CURATOR = "curator"
    MEMBER = "member"


@dataclass(frozen=True)
class KanbanColumnRef:
    """Ссылка на столбец доски без модели (модели появятся в Г2).

    system_key — ключ системного столбца (SYSTEM_COLUMN_KEYS) или None
    для пользовательского; тип определяется только ключом, не заголовком.
    has_tasks — сведения о наличии задач: False — точно пуст, True — есть
    задачи, None — состав неизвестен (отсутствие сведений не доказывает пустоту).
    """

    team_id: int
    system_key: str | None = None
    has_tasks: bool | None = None


@dataclass(frozen=True)
class V2Access:
    team_id: int
    team: dict
    role: V2Role | None

    @property
    def can_view(self) -> bool:
        return self.role is not None

    @property
    def can_create(self) -> bool:
        return self.role is not None

    @property
    def can_edit(self) -> bool:
        return self.role is not None

    def can_delete(self, user, obj) -> bool:
        """Админ удаляет всё; куратор не удаляет (ФТ-09);
        участник — только созданное им [врем.: ТЗ права участника на удаление не определяет]."""
        if self.role is V2Role.ADMIN:
            return True
        if self.role is V2Role.MEMBER:
            return obj.created_by_id is not None and obj.created_by_id == user.id
        return False

    def can_complete_task(self, user, task) -> bool:
        """Завершает исполнитель задачи, куратор или админ."""
        if self.role in (V2Role.ADMIN, V2Role.CURATOR):
            return True
        return self.role is V2Role.MEMBER and task.executor_id is not None and task.executor_id == user.id

    # --- Канбан, шаг Г1: настройка доски (этап Г, §2; контракт §13) ----------

    @property
    def can_manage_columns(self) -> bool:
        """Создание пользовательских столбцов, их название и цвет: админ и куратор."""
        return self.role in (V2Role.ADMIN, V2Role.CURATOR)

    def _column_rejection(self, column: KanbanColumnRef) -> str | None:
        """Общий префикс проверок столбца: доступ к команде и принадлежность объекта."""
        if self.role is None or column.team_id != self.team_id:
            return NOT_FOUND
        return None

    def column_edit_rejection(self, column: KanbanColumnRef) -> str | None:
        """Переименование и перекраска. None — разрешено, иначе причина отказа.

        Порядок: принадлежность (not_found) → право роли (forbidden) →
        ограничение состояния (protected_column).
        """
        common = self._column_rejection(column)
        if common is not None:
            return common
        if not self.can_manage_columns:
            return FORBIDDEN
        if column.system_key is not None:  # системный или неизвестный ключ
            return PROTECTED_COLUMN
        return None

    def can_edit_column(self, column: KanbanColumnRef) -> bool:
        return self.column_edit_rejection(column) is None

    def column_move_rejection(self, column: KanbanColumnRef, position: int | None = None) -> str | None:
        """Перестановка столбца. «Запланировано» не переставляется и всегда первая."""
        common = self._column_rejection(column)
        if common is not None:
            return common
        if not self.can_manage_columns:
            return FORBIDDEN
        if column.system_key is not None and column.system_key not in _MOVABLE_SYSTEM_KEYS:
            return PROTECTED_COLUMN
        if position == 0:
            return PROTECTED_COLUMN
        return None

    def can_move_column(self, column: KanbanColumnRef, position: int | None = None) -> bool:
        return self.column_move_rejection(column, position) is None

    def column_delete_rejection(self, column: KanbanColumnRef) -> str | None:
        """Удаление пользовательского столбца: пустой — админ и куратор,
        с задачами — только админ; системные не удаляются никем."""
        common = self._column_rejection(column)
        if common is not None:
            return common
        if not self.can_manage_columns:
            return FORBIDDEN
        if column.system_key is not None:  # системный или неизвестный ключ
            return PROTECTED_COLUMN
        if self.role is V2Role.ADMIN:
            return None
        if column.has_tasks is False:
            return None
        return FORBIDDEN

    def can_delete_column(self, column: KanbanColumnRef) -> bool:
        return self.column_delete_rejection(column) is None

    def card_move_rejection(self, task, target_column: KanbanColumnRef) -> str | None:
        """Перенос карточки (этап Г): команда задачи и команда целевого столбца
        обязаны совпадать с командой доступа, иначе not_found — в том числе для
        администратора, имеющего доступ к обеим командам. Перестановка самих
        столбцов к переносу карточки не применяется: участник с правом
        редактирования задачи может поставить её в любой столбец своей команды,
        включая системный «Запланировано». Ограничения состояния (завершённая
        задача, версия, идемпотентность) проверяет обработчик записи в Г5–Г6."""
        if task.team_id != self.team_id or target_column.team_id != self.team_id or self.role is None:
            return NOT_FOUND
        if not self.can_edit:
            return FORBIDDEN
        return None

    def can_move_card(self, task, target_column: KanbanColumnRef) -> bool:
        return self.card_move_rejection(task, target_column) is None


def _v2_role(user, team: dict) -> V2Role | None:
    role = resolve_role(user, team)
    if role is None:
        return None
    if role is BacklogRole.MEMBER:
        return V2Role.MEMBER
    if role is BacklogRole.CURATOR and not _is_admin(user):
        return V2Role.CURATOR
    return V2Role.ADMIN


def get_v2_access(user, team_id) -> V2Access | None:
    """Права пользователя в команде; None, если такой команды нет."""
    team = find_team(team_id)
    if team is None:
        return None
    return V2Access(team_id=int(team_id), team=team, role=_v2_role(user, team))
