"""Этап Г2: перенос данных Канбана (ТЗ Г2 §3).

Вперёд:
- доска и три системных столбца для каждой команды, у которой есть задачи;
- незавершённые (status != done) с on_kanban=True → столбец planned своей команды,
  непрерывная нумерация по возрастанию PK с нуля, в границах команды;
- завершённые (done) с on_kanban=True → флаг снят, исходный флаг записан в
  журнал CRM_PLANNER_V2_KANBAN_BACKFILL (скалярный PK без FK — удаление
  мигрированной задачи не блокируется, Г2-01) для точного обратного хода;
- остальные задачи не трогаются.

Обратный ход восстанавливает флаги оставшихся задач пакетами (один UPDATE на
пакет, удалённые PK просто не совпадают) и снимает размещения. Журнал очищается.
Изменения пользователей после применения (столбцы, перемещения) обратным ходом
не сохраняются — они теряются вместе со схемой 0006; выгрузка настроек перед
откатом обязательна (ТЗ Г2 §3.5).

PK, родители, исполнители, статусы, даты, версии, позиции бэклога, работы и
комментарии не изменяются. Все чтения и записи — через alias из
schema_editor.connection.alias (Г2-04). Значения системных столбцов
зафиксированы в этом историческом коде; совпадение с рабочей инициализацией
проверяет тест схемы. Обработка пакетами (BATCH_SIZE): bulk-записи, никаких
неограниченных списков в памяти и отдельного UPDATE на задачу (Г2-05).
"""

from django.db import migrations

BATCH_SIZE = 500

# Значения зафиксированы внутри исторического кода (ТЗ Г2 §4); цвета — техническое
# допущение из примеров контракта §13.2, точная палитра — на сверке с фронтендером.
SYSTEM_COLUMNS = (
    ("planned", "Запланировано", "#D9D9D9"),
    ("in_progress", "В работе", "#DDEBFF"),
    ("review", "На проверке", "#FFEFC7"),
)

DONE = "done"


def _title_key(title: str) -> str:
    """Нормализация названия для рабочих путей: trim + casefold (та же функция в сервисе v2)."""
    return title.strip().casefold()


def create_board_with_system_columns(board_model, column_model, alias, team_id):
    """Доска и ровно три системных столбца; одинаково для миграции и рабочей
    инициализации. При повторном применении (цикл 0008 → 0006 → 0008) доска уже
    существует — досоздаются только недостающие столбцы, без конфликта
    уникальности team_id (Г2-05)."""
    board, _ = board_model.objects.using(alias).get_or_create(team_id=team_id)
    present = set(
        column_model.objects.using(alias)
        .filter(board=board, system_key__isnull=False)
        .values_list("system_key", flat=True)
    )
    for position, (key, title, color) in enumerate(SYSTEM_COLUMNS):
        if key not in present:
            column_model.objects.using(alias).create(
                board=board,
                system_key=key,
                title=title,
                title_key=_title_key(title),
                color=color,
                position=position,
            )
    planned = column_model.objects.using(alias).get(board=board, system_key="planned")
    return board, planned


def _batches(queryset, fields, size):
    """Итератор по срезам queryset; сама выборка идёт итератором без буфера."""
    batch = []
    for item in queryset.iterator(chunk_size=size):
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def forward(apps, schema_editor):
    alias = schema_editor.connection.alias
    Subtask = apps.get_model("planner", "BacklogSubtask")
    Board = apps.get_model("planner", "KanbanBoard")
    Column = apps.get_model("planner", "KanbanColumn")
    BackfillLog = apps.get_model("planner", "V2KanbanBackfillLog")

    # 1. Доски для команд, у которых есть задачи (ТЗ §3.2: команды без задач — при первом обращении).
    planned_id_by_team = {}
    team_ids = (
        Subtask.objects.using(alias).order_by("team_id").values_list("team_id", flat=True).distinct()
    )
    for team_id in team_ids.iterator(chunk_size=BATCH_SIZE):
        board, planned = create_board_with_system_columns(Board, Column, alias, team_id)
        planned_id_by_team[team_id] = planned.pk

    # 2. Завершённые с флагом: снять флаг, исходное значение — в журнал пакетами.
    done_flagged = (
        Subtask.objects.using(alias).filter(status=DONE, on_kanban=True).only("id", "on_kanban").order_by("id")
    )
    for batch in _batches(done_flagged, ("id",), BATCH_SIZE):
        BackfillLog.objects.using(alias).bulk_create(
            [BackfillLog(subtask_id=row.pk, was_on_kanban=row.on_kanban) for row in batch],
            batch_size=BATCH_SIZE,
        )
        Subtask.objects.using(alias).filter(pk__in=[row.pk for row in batch]).update(on_kanban=False)

    # 3. Незавершённые с флагом: в planned своей команды, непрерывная нумерация
    # по возрастанию PK внутри команды — счётчик живёт между пакетами (Г2-05).
    for team_id, planned_id in planned_id_by_team.items():
        flagged = (
            Subtask.objects.using(alias)
            .filter(team_id=team_id, on_kanban=True)
            .exclude(status=DONE)
            .only("id")
            .order_by("id")
        )
        position = 0
        for batch in _batches(flagged, ("id",), BATCH_SIZE):
            for row in batch:
                row.kanban_column_id = planned_id
                row.kanban_position = position
                position += 1
            Subtask.objects.using(alias).bulk_update(
                batch, ["kanban_column", "kanban_position"], batch_size=BATCH_SIZE
            )


def backward(apps, schema_editor):
    """Точный откат флагов из журнала пакетами; удалённые задачи пропускаются
    (PK без FK, UPDATE с pk__in просто не находит строку). Размещение снимается
    одним запросом; доски и столбцы удаляет обратный ход 0006."""
    alias = schema_editor.connection.alias
    Subtask = apps.get_model("planner", "BacklogSubtask")
    BackfillLog = apps.get_model("planner", "V2KanbanBackfillLog")

    # Один UPDATE на группу однородных флагов внутри пакета; два значения флага
    # дают максимум два UPDATE на пакет.
    log_rows = BackfillLog.objects.using(alias).only("id", "subtask_id", "was_on_kanban").order_by("id")
    for batch in _batches(log_rows, ("subtask_id", "was_on_kanban"), BATCH_SIZE):
        for flag in (True, False):
            pks = [row.subtask_id for row in batch if row.was_on_kanban is flag]
            if pks:
                Subtask.objects.using(alias).filter(pk__in=pks).update(on_kanban=flag)

    Subtask.objects.using(alias).filter(kanban_column__isnull=False).update(
        kanban_column=None, kanban_position=None
    )
    BackfillLog.objects.using(alias).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("planner", "0006_kanban_schema"),
    ]

    operations = [
        migrations.RunPython(forward, backward),
    ]
