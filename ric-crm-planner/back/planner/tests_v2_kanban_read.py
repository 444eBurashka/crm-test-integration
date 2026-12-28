"""Канбан, шаг Г3: чтение доски, статусы и фильтрация (ТЗ Г3; контракт §13.2, §13.4).

Проверяются: инициализация доски от первого GET, изоляция команд, права Г1 в
ответе, состав и порядок карточек, фильтры (executor, column_id, даты), единая
проекция статуса в дереве и деталях, переходные состояния до Г5, статусы и
сроки родителей по полному составу, фиксированное число SQL-запросов.
"""

from datetime import date

from django.db import connection
from django.test.utils import CaptureQueriesContext

from planner.backlog_test_utils import OTHER_TEAM_ID, TEAM_ID, BacklogTestBase
from planner.models import KanbanBoard, KanbanColumn
from planner.v2.access import get_v2_access
from planner.v2.services import column_title_key, ensure_board

BASE = "/api/planner/v2"


class KanbanReadTestBase(BacklogTestBase):
    """Доска команды создана при подготовке; помощники карточек и GET."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        self.kanban_board = ensure_board(get_v2_access(self.admin, TEAM_ID))
        self.planned = KanbanColumn.objects.get(board=self.kanban_board, system_key="planned")
        self.in_progress = KanbanColumn.objects.get(board=self.kanban_board, system_key="in_progress")
        self.review = KanbanColumn.objects.get(board=self.kanban_board, system_key="review")

    # --- помощники -----------------------------------------------------------

    def get(self, user=None, team_id=TEAM_ID, **params):
        self.client.force_authenticate(user if user is not None else self.admin)
        return self.client.get(f"{BASE}/teams/{team_id}/kanban/", params)

    def board(self, user=None, **params):
        response = self.get(user, **params)
        self.assertEqual(response.status_code, 200)
        return response.data

    def user_column(self, title="Ревью фронта", position=3, color="#FFAA00"):
        return KanbanColumn.objects.create(
            board=self.kanban_board, system_key=None, title=title,
            title_key=column_title_key(title), color=color, position=position,
        )

    def make_block(self, title="Блок"):
        stage = self.make_stage(title="Этап")
        return self.make_task(stage, title=title, start=None, end=None)

    def make_card(self, block, title, *, column=None, position=None, on_kanban=None, **extra):
        task = self.make_subtask(block, title=title, **extra)
        if on_kanban is None:
            on_kanban = column is not None  # карточка со столбцом всегда с флагом
        self.place(task, column, position, on_kanban)
        return task

    @staticmethod
    def place(task, column, position, on_kanban=True):
        """Прямая запись размещения — операции записи на доску появятся в Г4–Г7."""
        if on_kanban is not None:
            task.on_kanban = on_kanban
        if column is not None:
            task.kanban_column = column
        if position is not None:
            task.kanban_position = position
        task.save()
        return task

    def column_of(self, data, system_key):
        return next(column for column in data["columns"] if column["system_key"] == system_key)


class BoardShapeTests(KanbanReadTestBase):
    def test_first_get_creates_board_with_three_system_columns(self):
        KanbanBoard.objects.all().delete()  # доска из setUp: проверяем именно первый GET

        data = self.board()

        self.assertEqual(set(data), {"team_id", "board_version", "role", "permissions", "columns"})
        self.assertEqual((data["team_id"], data["board_version"], data["role"]), (TEAM_ID, 1, "admin"))
        self.assertEqual(data["permissions"], {"can_manage_columns": True})
        self.assertEqual([column["system_key"] for column in data["columns"]], ["planned", "in_progress", "review"])
        self.assertEqual([column["title"] for column in data["columns"]], ["Запланировано", "В работе", "На проверке"])
        self.assertEqual([column["color"] for column in data["columns"]], ["#D9D9D9", "#DDEBFF", "#FFEFC7"])
        self.assertEqual([column["position"] for column in data["columns"]], [0, 1, 2])
        for column in data["columns"]:
            self.assertEqual(
                set(column),
                {"id", "system_key", "title", "color", "position", "version", "can_delete", "count", "cards"},
            )
            self.assertEqual(
                (column["version"], column["can_delete"], column["count"], column["cards"]), (1, False, 0, [])
            )

    def test_second_get_keeps_ids_versions_and_order(self):
        first = self.board()

        second = self.board()

        self.assertEqual(second["board_version"], first["board_version"])
        self.assertEqual(
            [(column["id"], column["version"], column["position"]) for column in second["columns"]],
            [(column["id"], column["version"], column["position"]) for column in first["columns"]],
        )
        self.assertEqual(KanbanBoard.objects.filter(team_id=TEAM_ID).count(), 1)
        self.assertEqual(KanbanColumn.objects.filter(board=self.kanban_board).count(), 3)

    def test_curator_get_creates_board_too(self):
        KanbanBoard.objects.all().delete()

        data = self.board(self.curator)

        self.assertEqual([column["system_key"] for column in data["columns"]], ["planned", "in_progress", "review"])

    def test_invalid_filter_returns_400_and_creates_nothing(self):
        KanbanBoard.objects.all().delete()

        response = self.get(executor="abc")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "validation_error")
        self.assertEqual(KanbanBoard.objects.count(), 0)
        self.assertEqual(KanbanColumn.objects.count(), 0)

    def test_other_team_board_is_independent(self):
        foreign_board = ensure_board(get_v2_access(self.other_member, OTHER_TEAM_ID))

        data = self.board()
        foreign = self.board(self.other_member, team_id=OTHER_TEAM_ID)

        self.assertEqual(data["board_version"], self.kanban_board.version)  # чтение не меняет версии
        self.assertEqual(foreign["team_id"], OTHER_TEAM_ID)
        self.assertEqual(
            {column["id"] for column in data["columns"]},
            {self.planned.id, self.in_progress.id, self.review.id},
        )
        self.assertEqual(KanbanColumn.objects.filter(board=foreign_board).count(), 3)


class KanbanAccessTests(KanbanReadTestBase):
    def test_anonymous_gets_401_and_creates_nothing(self):
        self.client.force_authenticate(None)

        response = self.client.get(f"{BASE}/teams/{TEAM_ID}/kanban/")

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.data["code"], "unauthenticated")

    def test_missing_foreign_and_roleless_team_404(self):
        for user, team_id in ((self.member, 999), (self.member, OTHER_TEAM_ID), (self.outsider, TEAM_ID)):
            with self.subTest(user=user.username, team_id=team_id):
                response = self.get(user, team_id=team_id)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.data["code"], "not_found")
        self.assertEqual(KanbanBoard.objects.exclude(team_id=TEAM_ID).count(), 0)

    def test_role_and_permissions_matrix(self):
        self.assertEqual(self.board(self.member)["role"], "member")
        self.assertEqual(self.board(self.member)["permissions"], {"can_manage_columns": False})
        self.assertEqual(self.board(self.curator)["role"], "curator")
        self.assertEqual(self.board(self.curator)["permissions"], {"can_manage_columns": True})

    def test_column_can_delete_matrix(self):
        empty = self.user_column("Пустой", position=3)
        occupied = self.user_column("Занятый", position=4)
        block = self.make_block()
        self.make_card(block, "Карточка", column=occupied, position=0)

        for user, expected in (
            (self.admin, {empty.id: True, occupied.id: True}),
            (self.curator, {empty.id: True, occupied.id: False}),
            (self.member, {empty.id: False, occupied.id: False}),
        ):
            data = self.board(user)
            by_id = {column["id"]: column for column in data["columns"]}
            with self.subTest(user=user.username):
                self.assertFalse(by_id[self.planned.id]["can_delete"])
                self.assertEqual(by_id[empty.id]["can_delete"], expected[empty.id])
                self.assertEqual(by_id[occupied.id]["can_delete"], expected[occupied.id])


class KanbanCardsTests(KanbanReadTestBase):
    def setUp(self):
        super().setUp()
        self.block = self.make_block()
        self.in_planned_high = self.make_card(
            self.block, "Вторая", column=self.planned, position=1, executor=self.member
        )
        self.in_planned_low = self.make_card(
            self.block, "Первая", column=self.planned, position=0, executor=self.member2,
            start=None, end=None,
        )
        self.started = self.make_card(
            self.block, "В работе", column=self.in_progress, position=0, executor=self.member,
            start=date(2026, 11, 3),
        )

    def test_cards_ordered_by_kanban_position_not_by_backlog(self):
        planned = self.column_of(self.board(), "planned")

        self.assertEqual([card["title"] for card in planned["cards"]], ["Первая", "Вторая"])
        self.assertEqual([card["position"] for card in planned["cards"]], [0, 1])

    def test_card_fields(self):
        card = self.column_of(self.board(), "planned")["cards"][0]

        self.assertEqual(
            set(card),
            {"id", "title", "block_id", "block_title", "executor", "start_date", "end_date",
             "position", "version", "can_edit", "can_complete"},
        )
        self.assertEqual(card["id"], self.in_planned_low.id)
        self.assertEqual(card["block_id"], self.block.id)
        self.assertEqual(card["block_title"], self.block.title)
        self.assertEqual(card["executor"], {"id": self.member2.id, "name": "Второв Павел"})
        self.assertIsNone(card["start_date"])
        self.assertIsNone(card["end_date"])
        self.assertEqual(card["version"], self.in_planned_low.version)
        self.assertTrue(card["can_edit"])
        self.assertTrue(card["can_complete"])  # админ завершает любую незавершённую

    def test_can_complete_by_role(self):
        data = self.board(self.member)
        cards = {card["title"]: card for column in data["columns"] for card in column["cards"]}

        self.assertFalse(cards["Первая"]["can_complete"])  # участник не исполнитель
        self.assertTrue(cards["В работе"]["can_complete"])  # участник-исполнитель

        self.assertTrue(self.board(self.curator)["columns"][0]["cards"][0]["can_complete"])
        self.assertTrue(self.board()["columns"][0]["cards"][0]["can_complete"])

    def test_done_task_is_absent_from_board(self):
        self.started.status = "done"
        self.started.save()  # переходное состояние до Г5: флаг и столбец ещё сохранены

        data = self.board()

        self.assertEqual(
            [card["title"] for column in data["columns"] for card in column["cards"]],
            ["Первая", "Вторая"],
        )
        self.assertEqual(self.column_of(data, "in_progress")["count"], 0)

    def test_flag_without_column_and_card_without_flag_are_absent(self):
        self.make_card(self.block, "Флаг без столбца", on_kanban=True)
        self.make_card(self.block, "Без флага", on_kanban=False)

        data = self.board()

        self.assertEqual(
            [card["title"] for column in data["columns"] for card in column["cards"]],
            ["Первая", "Вторая", "В работе"],
        )

    def test_positions_survive_filtering(self):
        data = self.board(executor=str(self.member.id))

        self.assertEqual([card["title"] for card in self.column_of(data, "planned")["cards"]], ["Вторая"])
        self.assertEqual(self.column_of(data, "planned")["cards"][0]["position"], 1)


class KanbanFilterTests(KanbanReadTestBase):
    def setUp(self):
        super().setUp()
        self.block = self.make_block()
        self.ann = self.make_card(
            self.block, "Анна", column=self.planned, position=0,
            executor=self.member, start=date(2026, 11, 3), end=date(2026, 11, 10),
        )
        self.boris = self.make_card(
            self.block, "Борис", column=self.planned, position=1,
            executor=self.member2, start=date(2026, 11, 5), end=date(2026, 11, 20),
        )
        self.vera = self.make_card(self.block, "Вера", column=self.in_progress, position=0, executor=self.member)

    def test_executor_csv_is_or(self):
        data = self.board(executor=f"{self.member.id},{self.member2.id}")

        self.assertEqual(
            [card["title"] for card in self.column_of(data, "planned")["cards"]],
            ["Анна", "Борис"],
        )

    def test_repeated_executor_values_do_not_duplicate(self):
        data = self.board(executor=f"{self.member.id},{self.member.id}")

        self.assertEqual(self.column_of(data, "planned")["count"], 1)

    def test_column_id_filter_keeps_all_columns(self):
        data = self.board(column_id=str(self.in_progress.id))

        self.assertEqual(
            [(column["system_key"], column["count"], column["cards"]) for column in data["columns"]],
            [("planned", 0, []), ("in_progress", 1, self.column_of(data, "in_progress")["cards"]), ("review", 0, [])],
        )
        self.assertEqual(self.column_of(data, "in_progress")["cards"][0]["title"], "Вера")

    def test_unknown_column_id_gives_empty_cards_without_error(self):
        data = self.board(column_id="99999")

        self.assertEqual(
            [(column["count"], column["cards"]) for column in data["columns"]],
            [(0, []), (0, []), (0, [])],
        )

    def test_foreign_column_id_is_not_revealed(self):
        foreign_board = ensure_board(get_v2_access(self.other_member, OTHER_TEAM_ID))
        foreign_id = KanbanColumn.objects.filter(board=foreign_board).first().id

        data = self.board(column_id=str(foreign_id))

        self.assertEqual(
            [(column["count"], column["cards"]) for column in data["columns"]],
            [(0, []), (0, []), (0, [])],
        )

    def test_combination_of_filters_is_and(self):
        data = self.board(executor=str(self.member.id), column_id=str(self.in_progress.id))

        self.assertEqual(self.column_of(data, "in_progress")["count"], 1)
        self.assertEqual(self.column_of(data, "planned")["count"], 0)

    def test_date_bounds_are_inclusive(self):
        for params, expected in (
            ({"date_from": "2026-11-10"}, ["Анна", "Борис"]),  # конец Анны внутри диапазона
            ({"date_to": "2026-11-03"}, ["Анна"]),
            ({"date_from": "2026-11-11"}, ["Борис"]),
            ({"date_from": "2026-11-04", "date_to": "2026-11-04"}, ["Анна"]),  # интервал 03–10 пересекает точку
        ):
            with self.subTest(params=params):
                data = self.board(**params)
                self.assertEqual([card["title"] for card in self.column_of(data, "planned")["cards"]], expected)

    def test_single_date_is_a_point_and_dateless_task_is_excluded(self):
        self.vera.start_date = date(2026, 11, 5)
        self.vera.end_date = None
        self.vera.save()
        self.make_card(
            self.block, "Гриша", column=self.review, position=0, executor=self.member, start=None, end=None
        )

        hit = self.board(date_from="2026-11-05", date_to="2026-11-05")
        miss = self.board(date_from="2026-11-06", date_to="2026-11-06")

        titles = [card["title"] for column in hit["columns"] for card in column["cards"]]
        self.assertIn("Вера", titles)  # точная дата
        self.assertNotIn("Гриша", titles)  # без дат исключается при заданной границе
        # Точка 11-06: интервалы Анны и Бориса её содержат, точка Веры — нет.
        miss_titles = [card["title"] for column in miss["columns"] for card in column["cards"]]
        self.assertEqual(miss_titles, ["Анна", "Борис"])

    def test_invalid_filters_give_400_by_field(self):
        for params, field in (
            ({"executor": "abc"}, "executor"),
            ({"column_id": "1;2"}, "column_id"),
            ({"date_from": "2026-13-01"}, "date_from"),
            ({"date_from": "2026-11-10", "date_to": "2026-11-01"}, "date_to"),
        ):
            with self.subTest(params=params):
                response = self.get(**params)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["code"], "validation_error")
                self.assertIn(field, response.data["fields"])

    def test_hidden_cards_keep_curator_delete_restriction(self):
        occupied = self.user_column("Занятый", position=3)
        block = self.make_block(title="Блок занятого")
        self.make_card(block, "Скрытая", column=occupied, position=0, executor=self.member)

        data = self.board(self.curator, executor=str(self.member2.id))
        target = next(column for column in data["columns"] if column["id"] == occupied.id)

        self.assertEqual((target["count"], target["cards"]), (0, []))
        self.assertFalse(target["can_delete"])
        self.assertFalse(self.column_of(data, "planned")["can_delete"])


class StatusProjectionTests(KanbanReadTestBase):
    """Единая проекция статуса (ТЗ Г3 §5): дерево, детали задачи и доска совпадают."""

    def setUp(self):
        super().setUp()
        self.stage = self.make_stage()
        self.block = self.make_task(self.stage, title="Блок", start=None, end=None)

    def tree(self, user=None, **params):
        self.client.force_authenticate(user or self.admin)
        return self.client.get(f"{BASE}/teams/{TEAM_ID}/tree/", params)

    def status_in_tree(self, title):
        tasks = self.tree().data["stages"][0]["blocks"][0]["tasks"]
        return next(task["status"] for task in tasks if task["title"] == title)

    def detail(self, task):
        self.client.force_authenticate(self.admin)
        return self.client.get(f"{BASE}/tasks/{task.id}/").data

    def test_planned_task_is_column_status_but_not_started_group(self):
        card = self.make_subtask(self.block, title="Карточка")
        self.place(card, self.planned, 0)

        status = self.status_in_tree("Карточка")
        block = self.tree().data["stages"][0]["blocks"][0]

        self.assertEqual(status, {"type": "column", "column_id": self.planned.id, "title": "Запланировано"})
        self.assertEqual(self.detail(card)["status"], status)
        self.assertEqual((block["status"], block["status_title"]), ("new", "Новый"))

    def test_in_progress_column_starts_block(self):
        card = self.make_subtask(self.block, title="Карточка")
        self.place(card, self.in_progress, 0)

        block = self.tree().data["stages"][0]["blocks"][0]

        self.assertEqual(block["tasks"][0]["status"]["title"], "В работе")
        self.assertEqual((block["status"], block["status_title"]), ("in_progress", "В работе"))

    def test_done_task_is_completed_everywhere_and_absent_from_board(self):
        card = self.make_subtask(self.block, title="Карточка")
        self.place(card, self.in_progress, 0)
        card.status = "done"
        card.save()

        status = self.status_in_tree("Карточка")

        self.assertEqual(status, {"type": "completed", "column_id": None, "title": "Завершена"})
        self.assertEqual(self.detail(card)["status"], status)
        self.assertEqual(
            [card["title"] for column in self.board()["columns"] for card in column["cards"]],
            [],
        )

    def test_transition_states_are_not_revealed(self):
        # Флаг без назначения.
        flagless = self.make_subtask(self.block, title="Флаг без столбца", on_kanban=True)
        # Столбец без флага (переходное состояние PATCH on_kanban=false до Г5).
        unflagged = self.make_subtask(self.block, title="Столбец без флага")
        self.place(unflagged, self.planned, 0, on_kanban=False)
        # Ссылка на столбец чужой команды.
        foreign_board = ensure_board(get_v2_access(self.other_member, OTHER_TEAM_ID))
        foreign_column = KanbanColumn.objects.get(board=foreign_board, system_key="planned")
        misplaced = self.make_subtask(self.block, title="Чужой столбец")
        self.place(misplaced, foreign_column, 0)

        for task in (flagless, unflagged, misplaced):
            with self.subTest(task=task.title):
                self.assertEqual(
                    self.status_in_tree(task.title),
                    {"type": "new", "column_id": None, "title": "Новая задача"},
                )
        self.assertEqual(
            [card["title"] for column in self.board()["columns"] for card in column["cards"]],
            [],
        )

    def test_board_order_is_independent_of_backlog_order(self):
        first = self.make_subtask(self.block, title="Бэклог 1", position=0)
        second = self.make_subtask(self.block, title="Бэклог 2", position=1)
        self.place(second, self.planned, 0)
        self.place(first, self.planned, 1)

        tree_titles = [task["title"] for task in self.tree().data["stages"][0]["blocks"][0]["tasks"]]
        board_titles = [card["title"] for card in self.column_of(self.board(), "planned")["cards"]]

        self.assertEqual(tree_titles, ["Бэклог 1", "Бэклог 2"])
        self.assertEqual(board_titles, ["Бэклог 2", "Бэклог 1"])

    def test_parent_status_and_dates_use_full_composition(self):
        self.make_card(
            self.block, "Скрытая", column=self.in_progress, position=0,
            executor=self.member, start=date(2026, 11, 1), end=date(2026, 11, 30),
        )
        self.make_card(self.block, "Видимая", column=self.planned, position=0, executor=self.member2)

        full = self.tree().data["stages"][0]["blocks"][0]
        filtered = self.tree(executor=str(self.member2.id)).data["stages"][0]["blocks"][0]

        self.assertEqual((full["status"], full["status_title"]), ("in_progress", "В работе"))
        self.assertEqual([task["title"] for task in filtered["tasks"]], ["Видимая"])
        self.assertEqual((filtered["status"], filtered["status_title"]), (full["status"], full["status_title"]))
        self.assertEqual((filtered["start_date"], filtered["end_date"]), (full["start_date"], full["end_date"]))


class KanbanQueryCountTests(KanbanReadTestBase):
    def test_query_count_does_not_grow_with_rows(self):
        block = self.make_block()
        self.make_card(block, "Одна", column=self.planned, position=0)
        with CaptureQueriesContext(connection) as small:
            self.board()

        for index in range(25):
            column = (
                self.planned if index % 3 == 0
                else self.in_progress if index % 3 == 1
                else self.user_column(f"Столбец {index}", position=3 + index)
            )
            self.make_card(block, f"Карточка {index}", column=column, position=index % 7)
        with CaptureQueriesContext(connection) as big:
            self.board()

        self.assertEqual(len(big), len(small))  # число строк и столбцов не влияет на число запросов
        self.assertLessEqual(len(big), 12)
