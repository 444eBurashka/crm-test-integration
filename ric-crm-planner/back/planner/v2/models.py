"""Модели v2: ключи идемпотентности (НФТ-19) и Канбан команды (этап Г, §5 ТЗ Г2).

Имена существующих таблиц не меняются; новые — `CRM_PLANNER_V2_*`.
Системные ключи столбцов совпадают с константами прав Г1 (`v2.access.SYSTEM_COLUMN_KEYS`);
канонический источник — здесь, access.py переэкспортирует его.
"""

from django.conf import settings
from django.db import models

#: Ключи обязательных системных столбцов (контракт §13.1). NULL — пользовательский.
SYSTEM_COLUMN_KEYS = frozenset({"planned", "in_progress", "review"})

#: Максимальная длина нормализованного названия (trim + casefold). Название ≤255
#: символов; casefold может расширить строку до трёх символов на один (лигатура
#: «ﬃ» → «ffi»), поэтому ёмкость 3×255 = 765, с запасом до 768 — тихого усечения нет.
TITLE_KEY_MAX_LENGTH = 768


class V2IdempotencyKey(models.Model):
    """Ключ `Idempotency-Key` пользователя. Строка вставляется первой, в одной транзакции с действием
    (`idempotency.run_idempotent`), поэтому видна другим только вместе с ответом; при ошибке откатывается.
    Хранится 24 часа."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    key = models.UUIDField()
    # SHA-256 от метода, пути и тела запроса: тот же ключ с другим запросом — конфликт.
    request_hash = models.CharField(max_length=64)
    response_status = models.PositiveSmallIntegerField(null=True, blank=True)
    response_body = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "CRM_PLANNER_V2_IDEMPOTENCY_KEY"
        constraints = [
            models.UniqueConstraint(fields=("user", "key"), name="planner_v2_idempotency_user_key"),
        ]

    def __str__(self):
        return f"Ключ {self.key} пользователя #{self.user_id}"


class KanbanBoard(models.Model):
    """Доска Канбана команды. Команды пока живут в JSON (`PlannerWorkspaceState.teams`),
    поэтому здесь — только числовой team_id. Версия структуры и размещения доски."""

    team_id = models.BigIntegerField(unique=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = "CRM_PLANNER_V2_KANBAN_BOARD"

    def __str__(self):
        return f"Доска команды #{self.team_id}"


class KanbanColumn(models.Model):
    """Столбец доски. `system_key` — ключ системного столбца или NULL для пользовательского;
    тип определяется ключом, не заголовком. Порядок с нуля; вторичная сортировка по id."""

    board = models.ForeignKey(KanbanBoard, on_delete=models.CASCADE, related_name="columns", db_index=False)
    system_key = models.CharField(max_length=20, null=True, blank=True)
    title = models.CharField(max_length=255)
    # Нормализованное название (trim + casefold) для проверки уникальности.
    title_key = models.CharField(max_length=TITLE_KEY_MAX_LENGTH)
    color = models.CharField(max_length=7)  # #RRGGBB
    position = models.PositiveIntegerField(default=0)
    version = models.PositiveIntegerField(default=1)
    # Версия состава карточек: растёт при входе и выходе задачи (включая завершение и удаление).
    membership_version = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = "CRM_PLANNER_V2_KANBAN_COLUMN"
        ordering = ("position", "id")
        indexes = [
            models.Index(fields=["board", "position", "id"], name="v2_kanban_column_board_pos"),
        ]
        constraints = [
            # Ровно один столбец каждого системного ключа на доску.
            models.UniqueConstraint(
                fields=["board", "system_key"],
                condition=models.Q(system_key__isnull=False),
                name="v2_kanban_column_system_key",
            ),
            # Название уникально в команде без учёта регистра, включая системные названия.
            models.UniqueConstraint(fields=["board", "title_key"], name="v2_kanban_column_title_key"),
            # Допустимые ключи — только системные или NULL. sorted() фиксирует порядок
            # для стабильной деконструкции (совпадение состояния с миграцией 0006).
            models.CheckConstraint(
                check=models.Q(system_key__isnull=True) | models.Q(system_key__in=sorted(SYSTEM_COLUMN_KEYS)),
                name="v2_kanban_column_system_key_allowed",
            ),
        ]

    def __str__(self):
        return f"{self.title} (доска #{self.board_id})"

# Журнал переноса CRM_PLANNER_V2_KANBAN_BACKFILL (Г2-01) — модель только миграций
# (historical в 0007, CreateModel в 0006, вывод из состояния в 0008): скалярный
# subtask_id без FK, was_on_kanban. В живых моделях не объявляется — состояние
# после 0008 не должно её содержать.
