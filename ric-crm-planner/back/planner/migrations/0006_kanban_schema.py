"""Этап Г2: схема Канбана — доска и столбцы команды, размещение задачи (контракт §13, ТЗ Г2 §2).

Новые таблицы `CRM_PLANNER_V2_KANBAN_*`; существующие имена не меняются. Значения
допустимых системных ключей зафиксированы здесь исторически (Г2-04) и сверяются
с живыми константами тестом схемы. Обратный ход удаляет новую схему (настройки и
размещения при этом теряются — см. ТЗ Г2 §3.5); флаги on_kanban восстанавливает
обратный ход 0007 из журнала `CRM_PLANNER_V2_KANBAN_BACKFILL`.

Внимание: миграции Г2 применялись только в одноразовых тестовых базах и правятся
на месте; в общей среде не применялись.
"""

import django.db.models.deletion
from django.db import migrations, models

#: Ключи обязательных системных столбцов — историческая фиксация (Г2-04).
#: Сверка с живыми константами planner.v2.models.SYSTEM_COLUMN_KEYS — тест схемы.
SYSTEM_COLUMN_KEYS = ("planned", "in_progress", "review")

#: 3 × 255: casefold может расширить строку до трёх символов на один (лигатура
#: «ﬃ» → «ffi») — тихого усечения нормализованного ключа нет (Г2-06).
TITLE_KEY_MAX_LENGTH = 768


class Migration(migrations.Migration):

    dependencies = [
        ("planner", "0005_v2_dates_kanban_idempotency"),
    ]

    operations = [
        migrations.CreateModel(
            name="KanbanBoard",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("team_id", models.BigIntegerField(unique=True)),
                ("version", models.PositiveIntegerField(default=1)),
            ],
            options={
                "db_table": "CRM_PLANNER_V2_KANBAN_BOARD",
            },
        ),
        migrations.CreateModel(
            name="KanbanColumn",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("system_key", models.CharField(blank=True, max_length=20, null=True)),
                ("title", models.CharField(max_length=255)),
                ("title_key", models.CharField(max_length=TITLE_KEY_MAX_LENGTH)),
                ("color", models.CharField(max_length=7)),
                ("position", models.PositiveIntegerField(default=0)),
                ("version", models.PositiveIntegerField(default=1)),
                ("membership_version", models.PositiveIntegerField(default=1)),
                ("board", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="columns",
                    to="planner.kanbanboard",
                    db_index=False,
                )),
            ],
            options={
                "db_table": "CRM_PLANNER_V2_KANBAN_COLUMN",
                "ordering": ("position", "id"),
            },
        ),
        migrations.CreateModel(
            name="V2KanbanBackfillLog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                # Скалярный PK без FK (Г2-01): удаление мигрированной задачи не
                # блокируется, откат восстанавливает флаги оставшихся.
                ("subtask_id", models.BigIntegerField()),
                ("was_on_kanban", models.BooleanField()),
            ],
            options={
                "db_table": "CRM_PLANNER_V2_KANBAN_BACKFILL",
            },
        ),
        migrations.AddIndex(
            model_name="v2kanbanbackfilllog",
            index=models.Index(fields=["subtask_id"], name="v2_kanban_backfill_subtask"),
        ),
        migrations.AddField(
            model_name="backlogsubtask",
            name="kanban_column",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="cards",
                to="planner.kanbancolumn",
            ),
        ),
        migrations.AddField(
            model_name="backlogsubtask",
            name="kanban_position",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddIndex(
            model_name="kanbancolumn",
            index=models.Index(fields=["board", "position", "id"], name="v2_kanban_column_board_pos"),
        ),
        migrations.AddIndex(
            model_name="backlogsubtask",
            index=models.Index(fields=["kanban_column", "kanban_position", "id"], name="v2_subtask_card_pos"),
        ),
        migrations.AddConstraint(
            model_name="kanbancolumn",
            constraint=models.UniqueConstraint(
                fields=("board", "system_key"),
                condition=models.Q(system_key__isnull=False),
                name="v2_kanban_column_system_key",
            ),
        ),
        migrations.AddConstraint(
            model_name="kanbancolumn",
            constraint=models.UniqueConstraint(fields=("board", "title_key"), name="v2_kanban_column_title_key"),
        ),
        migrations.AddConstraint(
            model_name="kanbancolumn",
            constraint=models.CheckConstraint(
                check=models.Q(system_key__isnull=True) | models.Q(system_key__in=sorted(SYSTEM_COLUMN_KEYS)),
                name="v2_kanban_column_system_key_allowed",
            ),
        ),
    ]
