"""Этап Г2: схема Канбана, перенос данных и инициализация доски (ТЗ Г2, контракт §13).

Ограничения схемы и PROTECT проверяются на обычных моделях. Переходы 0005 → 0008
и обратно — через MigrationExecutor: фикстуры создаются историческими моделями
состояния 0005, наличие таблиц проверяется Django introspection, разборка —
штатный flush. Схема возвращается к голове даже при падении теста (tearDown).
Гонка инициализации доски требует отдельных соединений PostgreSQL — тест
помечен skipUnless(connection.vendor == "postgresql") и выполняется другим
агентом на временном кластере.
"""

import importlib
from datetime import date
from threading import Barrier, Thread
from unittest import mock, skipUnless

import django.db.models.deletion
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from rest_framework.exceptions import PermissionDenied

from planner.backlog.models import BacklogStage, BacklogSubtask, BacklogTask
from planner.backlog_test_utils import OTHER_TEAM_ID, TEAM_ID, BacklogTestBase
from planner.models import KanbanBoard, KanbanColumn
from planner.v2.access import SYSTEM_COLUMN_KEYS, get_v2_access
from planner.v2.services import SYSTEM_COLUMNS, column_title_key, ensure_board

HEAD = "0008_kanban_backfill_state"
BASE = "0005_v2_dates_kanban_idempotency"

FIXTURE_ROWS = (
    # (title, status, on_kanban, start, end)
    ("Новая со флагом", "new", True, date(2026, 10, 1), date(2026, 10, 5)),
    ("Новая со флагом, вторая", "new", True, None, None),  # пустые даты
    ("Legacy review со флагом", "review", True, None, None),  # старый статус
    ("Done со флагом", "done", True, None, None),
    ("Done без флага", "done", False, None, None),
    ("Новая без флага", "new", False, None, None),
)


class KanbanSchemaConstraintTests(BacklogTestBase, TestCase):
    """Ограничения БД и PROTECT (ТЗ Г2 §2, матрица приёмки)."""

    def setUp(self):
        super().setUp()
        self.board = KanbanBoard.objects.create(team_id=TEAM_ID)
        self.planned = KanbanColumn.objects.create(
            board=self.board, system_key="planned", title="Запланировано",
            title_key="запланировано", color="#D9D9D9", position=0,
        )
        self.stage = BacklogStage.objects.create(team_id=TEAM_ID, title="Этап")

    def test_one_board_per_team(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                KanbanBoard.objects.create(team_id=TEAM_ID)

    def test_duplicate_system_key_is_rejected(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                KanbanColumn.objects.create(
                    board=self.board, system_key="planned", title="Старт",
                    title_key="старт", color="#FFFFFF", position=3,
                )

    def test_duplicate_title_key_case_insensitive_is_rejected(self):
        # Совпадает с системным «Запланировано» без учёта регистра и пробелов.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                KanbanColumn.objects.create(
                    board=self.board, system_key=None, title=" запланировано ",
                    title_key=column_title_key(" запланировано "), color="#FFFFFF", position=3,
                )

    def test_several_user_columns_are_allowed(self):
        first = KanbanColumn.objects.create(
            board=self.board, system_key=None, title="Багфикс",
            title_key="багфикс", color="#FFAA00", position=3,
        )
        second = KanbanColumn.objects.create(
            board=self.board, system_key=None, title="Релиз",
            title_key="релиз", color="#00AAFF", position=4,
        )

        self.assertEqual([first.title, second.title], ["Багфикс", "Релиз"])

    def test_unknown_system_key_is_rejected(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                KanbanColumn.objects.create(
                    board=self.board, system_key="mystery", title="Х",
                    title_key="х", color="#FFFFFF", position=3,
                )

    def test_ligature_title_of_255_chars_keeps_full_key(self):
        # Г2-06: casefold «ﬃ» расширяется до «ffi» (×3); ключ 255×3=765 символов
        # сохраняется целиком, ёмкость поля 768. Длина проверяется БД на PostgreSQL.
        title = "ﬃ" * 255
        column = KanbanColumn.objects.create(
            board=self.board, system_key=None, title=title,
            title_key=column_title_key(title), color="#FFFFFF", position=3,
        )

        self.assertEqual(len(column.title), 255)
        self.assertEqual(column.title_key, "ffi" * 255)
        self.assertEqual(len(column.title_key), 765)

        # Повтор с тем же нормализованным ключом на той же доске отклоняется.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                KanbanColumn.objects.create(
                    board=self.board, system_key=None, title=title,
                    title_key=column_title_key(title), color="#FFFFFF", position=4,
                )

    def test_occupied_column_is_protected_from_deletion(self):
        block = BacklogTask.objects.create(stage=self.stage, team_id=TEAM_ID, title="Блок")
        card = BacklogSubtask.objects.create(
            task=block, team_id=TEAM_ID, title="Карточка", on_kanban=True,
            kanban_column=self.planned, kanban_position=0,
        )
        work = card.work_items.create(title="Работа")

        with self.assertRaises(django.db.models.deletion.ProtectedError):
            with transaction.atomic():
                self.planned.delete()

        with self.assertRaises(django.db.models.deletion.ProtectedError):
            with transaction.atomic():
                self.board.delete()  # каскад от доски тоже упирается в PROTECT

        card.refresh_from_db()
        work.refresh_from_db()
        self.assertEqual(card.kanban_column_id, self.planned.id)
        self.assertTrue(KanbanColumn.objects.filter(pk=self.planned.id).exists())

    def test_deleting_subtask_keeps_column(self):
        block = BacklogTask.objects.create(stage=self.stage, team_id=TEAM_ID, title="Блок")
        card = BacklogSubtask.objects.create(
            task=block, team_id=TEAM_ID, title="Карточка", kanban_column=self.planned, kanban_position=0
        )

        card.delete()

        self.assertTrue(KanbanColumn.objects.filter(pk=self.planned.id).exists())

    def test_empty_board_deletes_with_columns(self):
        KanbanColumn.objects.create(
            board=self.board, system_key=None, title="Свободный",
            title_key="свободный", color="#FFFFFF", position=3,
        )

        self.board.delete()

        self.assertFalse(KanbanColumn.objects.filter(board_id=self.board.id).exists())

    def test_models_match_migrations_state(self):
        # Пустая база и обновление с 0005 дают один и тот же набор схемы (ТЗ Г2 §5, Г2-04).
        call_command("makemigrations", "planner", check=True, dry_run=True, verbosity=0)

    def test_constants_match_migrations_historical_values(self):
        # Г2-04: живые константы совпадают с историческими фиксациями в 0006 и 0007.
        schema_migration = importlib.import_module("planner.migrations.0006_kanban_schema")
        data_migration = importlib.import_module("planner.migrations.0007_kanban_data")

        historical_keys = tuple(sorted(schema_migration.SYSTEM_COLUMN_KEYS))
        self.assertEqual(historical_keys, tuple(sorted(SYSTEM_COLUMN_KEYS)))
        self.assertEqual(
            historical_keys,
            tuple(sorted(key for key, _, _ in data_migration.SYSTEM_COLUMNS)),
        )

    def test_system_keys_match_service_values(self):
        self.assertEqual(SYSTEM_COLUMN_KEYS, {key for key, _, _ in SYSTEM_COLUMNS})


class KanbanBoardInitTests(BacklogTestBase, TestCase):
    """Инициализация доски по требованию (ТЗ Г2 §4)."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        BacklogStage.objects.create(team_id=TEAM_ID, title="Этап")

    def test_ensure_board_creates_board_with_three_system_columns(self):
        access = get_v2_access(self.admin, TEAM_ID)

        board = ensure_board(access)
        columns = list(board.columns.order_by("position", "id"))

        self.assertEqual([column.system_key for column in columns], ["planned", "in_progress", "review"])
        self.assertEqual([column.title for column in columns], ["Запланировано", "В работе", "На проверке"])
        self.assertEqual([column.color for column in columns], ["#D9D9D9", "#DDEBFF", "#FFEFC7"])
        self.assertEqual([column.version for column in columns], [1, 1, 1])
        self.assertEqual([column.membership_version for column in columns], [1, 1, 1])
        self.assertEqual(board.version, 1)

    def test_second_call_returns_same_board_without_duplicates(self):
        access = get_v2_access(self.admin, TEAM_ID)
        first = ensure_board(access)

        second = ensure_board(access)

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(KanbanBoard.objects.filter(team_id=TEAM_ID).count(), 1)
        self.assertEqual(second.columns.count(), 3)

    def test_outsider_creates_nothing(self):
        access = get_v2_access(self.outsider, TEAM_ID)

        with self.assertRaises(PermissionDenied):
            ensure_board(access)

        self.assertEqual(KanbanBoard.objects.count(), 0)

    def test_no_access_object_creates_nothing(self):
        with self.assertRaises(PermissionDenied):
            ensure_board(None)

        self.assertEqual(KanbanBoard.objects.count(), 0)

    def test_partial_board_is_completed_by_next_call(self):
        # Сбой между созданием доски и столбцов: следующий вызов восстанавливает состав.
        access = get_v2_access(self.admin, TEAM_ID)
        board = KanbanBoard.objects.create(team_id=TEAM_ID)
        KanbanColumn.objects.create(
            board=board, system_key="planned", title="Запланировано",
            title_key=column_title_key("Запланировано"), color="#D9D9D9", position=0,
        )

        restored = ensure_board(access)
        keys = list(restored.columns.order_by("position", "id").values_list("system_key", flat=True))

        self.assertEqual(keys, ["planned", "in_progress", "review"])

    def test_error_on_second_column_rolls_back_board_and_columns(self):
        # Г2-02: доска и столбцы — одна транзакция; сбой на втором столбце
        # откатывает и доску, и первый столбец. Повторный вызов создаёт комплект.
        access = get_v2_access(self.admin, TEAM_ID)
        original_create = KanbanColumn.objects.create
        calls = {"count": 0}

        def failing_create(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise IntegrityError("сбой создания второго системного столбца")
            return original_create(*args, **kwargs)

        with mock.patch.object(KanbanColumn.objects, "create", side_effect=failing_create):
            with self.assertRaises(IntegrityError):
                ensure_board(access)

        self.assertEqual(calls["count"], 2)
        self.assertEqual(KanbanBoard.objects.count(), 0)
        self.assertEqual(KanbanColumn.objects.count(), 0)

        restored = ensure_board(access)
        self.assertEqual(KanbanBoard.objects.count(), 1)
        self.assertEqual(restored.columns.count(), 3)

    def test_service_matches_migration_values(self):
        # Миграция и рабочая инициализация дают одинаковые ключи, порядок и цвета (ТЗ Г2 §4).
        data_migration = importlib.import_module("planner.migrations.0007_kanban_data")

        self.assertEqual(tuple(data_migration.SYSTEM_COLUMNS), SYSTEM_COLUMNS)
        self.assertGreater(data_migration.BATCH_SIZE, 0)


class KanbanBackfillMigrationTests(TransactionTestCase):
    """Переходы 0005 ↔ 0008 через MigrationExecutor (ТЗ Г2 §3, §5; Г2-03).

    Фикстуры создаются историческими моделями состояния 0005; наличие таблиц
    проверяется introspection; разборка — штатный flush. Схема возвращается
    к голове даже при падении теста.
    """

    def _migrate_to(self, target):
        MigrationExecutor(connection).migrate([("planner", target)])

    def _base_apps(self, target=BASE):
        """Исторические модели состояния target (0005 — без kanban-полей задачи)."""
        executor = MigrationExecutor(connection)
        return executor.loader.project_state([("planner", target)]).apps

    def _table_names(self):
        with connection.cursor() as cursor:
            return set(connection.introspection.table_names(cursor))

    def _create_fixture(self):
        """Смешанный набор двух команд: статусы, пустые даты, флаги, работы, комментарии."""
        apps = self._base_apps()
        Stage = apps.get_model("planner", "BacklogStage")
        Task = apps.get_model("planner", "BacklogTask")
        Subtask = apps.get_model("planner", "BacklogSubtask")
        WorkItem = apps.get_model("planner", "BacklogWorkItem")
        Comment = apps.get_model("planner", "BacklogComment")

        blocks = {}
        for team_id, stage_title in ((TEAM_ID, "Этап А"), (OTHER_TEAM_ID, "Этап Б")):
            stage = Stage.objects.create(team_id=team_id, title=stage_title, position=0)
            blocks[team_id] = Task.objects.create(
                stage=stage, team_id=team_id, title=f"Блок {stage_title}", position=0,
                code=f"T-{team_id}",
            )

        cards = []
        for team_id, prefix, title_mark in ((TEAM_ID, "S-A", ""), (OTHER_TEAM_ID, "S-B", "Б: ")):
            for index, (title, status, on_kanban, start, end) in enumerate(FIXTURE_ROWS):
                cards.append(Subtask(
                    task=blocks[team_id], team_id=team_id, title=f"{title_mark}{title}", status=status,
                    on_kanban=on_kanban, start_date=start, end_date=end,
                    position=index, code=f"{prefix}-{index:02d}",
                ))
        Subtask.objects.bulk_create(cards)

        first_card = Subtask.objects.get(team_id=TEAM_ID, title="Новая со флагом")
        done_card = Subtask.objects.get(team_id=TEAM_ID, title="Done со флагом")
        WorkItem.objects.create(subtask=first_card, title="Работа", position=0)
        WorkItem.objects.create(subtask=done_card, title="Работа завершённой", is_done=True, position=0)
        Comment.objects.create(subtask=first_card, text="Комментарий карточки")

    def _flags_by_title(self):
        return dict(BacklogSubtask.objects.values_list("title", "on_kanban"))

    def _expected_flags(self, extra=None):
        expected = {}
        for team_id, title_mark in ((TEAM_ID, ""), (OTHER_TEAM_ID, "Б: ")):
            for title, _, on_kanban, _, _ in FIXTURE_ROWS:
                expected[f"{title_mark}{title}"] = on_kanban
        if extra:
            expected.update(extra)
        return expected

    def test_forward_backward_and_repeat(self):
        # 0005 → 0008 → 0005 → 0008 (ТЗ Г2 §5, приёмка Г2).
        self._migrate_to(BASE)
        self._create_fixture()

        self._migrate_to(HEAD)

        # Доски созданы только для команд с задачами; ровно три системных столбца.
        boards = KanbanBoard.objects.order_by("team_id")
        self.assertEqual([board.team_id for board in boards], [TEAM_ID, OTHER_TEAM_ID])
        for board in boards:
            columns = list(board.columns.order_by("position", "id"))
            self.assertEqual(
                [(column.system_key, column.color, column.version) for column in columns],
                [("planned", "#D9D9D9", 1), ("in_progress", "#DDEBFF", 1), ("review", "#FFEFC7", 1)],
            )

        # Только незавершённые с флагом — в planned своей команды, порядок по PK с нуля.
        team_a_cards = list(
            BacklogSubtask.objects.filter(team_id=TEAM_ID, kanban_column__system_key="planned").order_by("id")
        )
        self.assertEqual(
            [card.title for card in team_a_cards],
            ["Новая со флагом", "Новая со флагом, вторая", "Legacy review со флагом"],
        )
        self.assertEqual([card.kanban_position for card in team_a_cards], [0, 1, 2])
        self.assertEqual(team_a_cards[0].work_items.count(), 1)
        self.assertEqual(team_a_cards[0].comments.count(), 1)
        team_b_cards = list(
            BacklogSubtask.objects.filter(team_id=OTHER_TEAM_ID, kanban_column__system_key="planned").order_by("id")
        )
        self.assertEqual(
            [card.title for card in team_b_cards],
            ["Б: Новая со флагом", "Б: Новая со флагом, вторая", "Б: Legacy review со флагом"],
        )
        self.assertEqual([card.kanban_position for card in team_b_cards], [0, 1, 2])

        # Завершённая с флагом: флаг снят, размещения нет; работы целы.
        done_flagged = BacklogSubtask.objects.get(title="Done со флагом")
        self.assertFalse(done_flagged.on_kanban)
        self.assertIsNone(done_flagged.kanban_column_id)
        self.assertEqual(done_flagged.work_items.count(), 1)
        # Остальные — вне доски со своими флагами.
        self.assertFalse(BacklogSubtask.objects.get(title="Done без флага").on_kanban)
        self.assertFalse(BacklogSubtask.objects.get(title="Новая без флага").on_kanban)

        # Обратный ход: флаги восстановлены ровно, размещения сняты, таблиц нет.
        self._migrate_to(BASE)
        self.assertEqual(self._flags_by_title(), self._expected_flags())
        self.assertNotIn("CRM_PLANNER_V2_KANBAN_BOARD", self._table_names())

        # Повторное применение: те же результаты, без дубликатов.
        self._migrate_to(HEAD)
        self.assertEqual(KanbanBoard.objects.count(), 2)
        self.assertEqual(KanbanColumn.objects.count(), 6)
        self.assertEqual(
            BacklogSubtask.objects.filter(kanban_column__isnull=False).count(),
            6,  # по три карточки в каждой команде
        )
        self.assertEqual(
            self._flags_by_title(),
            self._expected_flags({"Done со флагом": False, "Б: Done со флагом": False}),
        )

    def test_short_rollback_cycle_with_batch_crossing_data(self):
        # Г2-05: 0008 → 0006 → 0008 без конфликта уникальности; данные пересекают
        # границу пакета (BATCH_SIZE = 500, задач с флагом — 505).
        batch_size = importlib.import_module("planner.migrations.0007_kanban_data").BATCH_SIZE
        total = batch_size + 5
        self._migrate_to(BASE)

        apps = self._base_apps()
        Stage = apps.get_model("planner", "BacklogStage")
        Task = apps.get_model("planner", "BacklogTask")
        Subtask = apps.get_model("planner", "BacklogSubtask")
        stage = Stage.objects.create(team_id=TEAM_ID, title="Этап пакетов", position=0)
        block = Task.objects.create(stage=stage, team_id=TEAM_ID, title="Блок пакетов", position=0, code="T-B")
        Subtask.objects.bulk_create(
            [
                Subtask(
                    task=block, team_id=TEAM_ID, title=f"Пакетная {index}", status="new",
                    on_kanban=True, position=index, code=f"S-P-{index:04d}",
                )
                for index in range(total)
            ],
            batch_size=100,
        )

        self._migrate_to(HEAD)

        # Непрерывная нумерация по PK внутри команды на границах пакетов.
        positions = list(
            BacklogSubtask.objects.filter(team_id=TEAM_ID, kanban_column__isnull=False)
            .order_by("id")
            .values_list("kanban_position", flat=True)
        )
        self.assertEqual(len(positions), total)
        self.assertEqual(positions, list(range(total)))

        # Короткий откат: до 0006 (журнал ещё в состоянии).
        self._migrate_to("0006_kanban_schema")

        self.assertEqual(self._flags_by_title(), {f"Пакетная {index}": True for index in range(total)})
        self.assertFalse(BacklogSubtask.objects.filter(kanban_column__isnull=False).exists())
        self.assertEqual(KanbanBoard.objects.count(), 1)
        self.assertEqual(KanbanColumn.objects.count(), 3)
        # Журнал очищен обратным ходом 0007, но таблица жива до 0006 включительно.
        self.assertIn("CRM_PLANNER_V2_KANBAN_BACKFILL", self._table_names())
        log_apps = self._base_apps("0006_kanban_schema")
        self.assertEqual(
            log_apps.get_model("planner", "V2KanbanBackfillLog").objects.using(connection.alias).count(), 0
        )

        # Повторное применение: без дубликатов и конфликтов уникальности.
        self._migrate_to(HEAD)
        self.assertEqual(KanbanBoard.objects.count(), 1)
        self.assertEqual(KanbanColumn.objects.count(), 3)
        self.assertEqual(
            BacklogSubtask.objects.filter(kanban_column__isnull=False).count(), total
        )
        self.assertEqual(
            list(
                BacklogSubtask.objects.filter(kanban_column__isnull=False)
                .order_by("id")
                .values_list("kanban_position", flat=True)
            ),
            list(range(total)),
        )

    def test_deleted_migrated_done_task_does_not_block_rollback(self):
        # Г2-01: журнал по скалярному PK без FK; удаление мигрированной
        # завершённой задачи фиксируется, откат пропускает удалённые PK.
        self._migrate_to(BASE)
        self._create_fixture()
        self._migrate_to(HEAD)

        done_card = BacklogSubtask.objects.get(title="Done со флагом")
        self.assertFalse(done_card.on_kanban)
        with transaction.atomic():
            done_card.delete()  # фиксируется: FK на журнал нет
        self.assertFalse(BacklogSubtask.objects.filter(pk=done_card.pk).exists())

        self._migrate_to(BASE)

        flags = self._flags_by_title()
        self.assertNotIn("Done со флагом", flags)
        expected = {
            title: value
            for title, value in self._expected_flags({"Done со флагом": True}).items()
            if title != "Done со флагом"
        }
        self.assertEqual(flags, expected)

    def tearDown(self):
        # Схема возвращается к голове даже при падении теста.
        self._migrate_to(HEAD)


class KanbanBoardConcurrencyTests(TransactionTestCase):
    """Гонка двух первых обращений — только PostgreSQL (отдельные соединения).

    На SQLite пропускается и выполняется другим агентом на временном кластере.
    Контекст доступа строится в основном потоке (V2Access с ролью администратора
    для тестовой команды) и передаётся обоим рабочим потокам без обращений к БД.
    """

    databases = {"default"}

    @skipUnless(connection.vendor == "postgresql", "Требуются отдельные соединения PostgreSQL")
    def test_two_first_calls_create_one_board(self):
        from planner.v2.access import V2Access, V2Role

        access = V2Access(team_id=TEAM_ID, team={"id": TEAM_ID}, role=V2Role.ADMIN)

        results = {}
        errors = {}
        barrier = Barrier(2, timeout=30)

        def run(tag):
            try:
                barrier.wait(timeout=30)
                board = ensure_board(access)
                results[tag] = board.pk
            except BaseException as error:  # noqa: BLE001 — исключения обоих потоков проверяются
                errors[tag] = error
            finally:
                connection.close()

        threads = [Thread(target=run, args=(tag,)) for tag in ("first", "second")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive())

        self.assertEqual(errors, {})
        self.assertEqual(len(results), 2)
        self.assertEqual(results["first"], results["second"])
        self.assertEqual(KanbanBoard.objects.filter(team_id=TEAM_ID).count(), 1)
        self.assertEqual(KanbanColumn.objects.filter(board__team_id=TEAM_ID).count(), 3)
