"""Этап Г2: вывод журнала переноса из состояния моделей.

`CRM_PLANNER_V2_KANBAN_BACKFILL` нужна только миграции 0007 (точный обратный
ход). Состояние моделей её забывает, физическая таблица остаётся в базе до
очистки в следующем релизе (правило «удаление старого — не в том же релизе»).
Важен порядок: обратный ход 0008 восстанавливает только состояние и не трогает
таблицу, поэтому обратный ход 0007 всё ещё читает сохранённые флаги.
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("planner", "0007_kanban_data"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="V2KanbanBackfillLog"),
            ],
            database_operations=[],
        ),
    ]
