"""Канбан, шаг Г6: перемещение и перестановка карточек (ТЗ Г6; контракт §8, §13.3–13.6).

Проверяются: перенос между столбцами (начало/середина/конец/пустая цель/без position),
возврат в «Запланировано», перестановка внутри столбца (с позицией и без, no-op, диапазон),
прямое помещение задачи вне доски, переходные и повреждённые данные, изоляция чужих команд,
права и свежесть после ожидания блокировок, конфликты версий с `current`, идемпотентность,
откат после частичной записи, согласованность ответа с БД/GET доски/tree/деталями.
"""

from datetime import date
from unittest import skipIf
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from planner.backlog.statuses import BacklogStatus
from planner.backlog_test_utils import OTHER_TEAM_ID, TEAM_ID, BacklogTestBase
from planner.models import (
    BacklogComment,
    BacklogSubtask,
    BacklogWorkItem,
    KanbanBoard,
    KanbanColumn,
    PlannerWorkspaceState,
)
from planner.tests_v2_contract import TASK_KEYS
from planner.tests_v2_kanban_backlog import KEY, OTHER_KEY, REPLAYED, KanbanBacklogBase
from planner.tests_v2_move_race import BLOCKED_WINDOW, JOIN_TIMEOUT, Gate, Job
from planner.tests_v2_read_api import BASE
from planner.v2 import services as v2_services
from planner.v2 import views as v2_views
from planner.v2.access import get_v2_access
from planner.v2.models import V2IdempotencyKey
from planner.v2.services import column_title_key, ensure_board
from users.models import CRMRole, ROLE_ADMIN

_MISSING = object()


class CardMoveBase(KanbanBacklogBase):
    """Помощники Г6: запрос перемещения, снимки карточек/столбцов, дерево и детали."""

    def placed(self, block, column, title, position):
        task = self.make_subtask(block, title=title)
        BacklogSubtask.objects.filter(pk=task.pk).update(
            on_kanban=True, kanban_column=column, kanban_position=position
        )
        task.refresh_from_db()
        return task

    def board_version(self):
        return KanbanBoard.objects.get(pk=self.board.pk).version

    def move_card(
        self, task, column, *, version=None, board_version=None, position=_MISSING,
        user=None, key=None, team_id=TEAM_ID, extra=None, body=None,
    ):
        if body is None:
            body = {
                "column_id": column.pk if hasattr(column, "pk") else column,
                "version": task.version if version is None else version,
                "board_version": self.board_version() if board_version is None else board_version,
            }
            if position is not _MISSING:
                body["position"] = position
            if extra:
                body.update(extra)
        task_id = getattr(task, "pk", task)
        self.client.force_authenticate(user if user is not None else self.admin)
        headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        return self.client.post(
            f"{BASE}/teams/{team_id}/kanban/cards/{task_id}/move/", body, format="json", **headers
        )

    def detail(self, task):
        self.client.force_authenticate(self.admin)
        response = self.client.get(f"{BASE}/tasks/{task.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def tree_task(self, task_id):
        def walk(tasks):
            for item in tasks:
                if item["id"] == task_id:
                    return item
            return None

        for stage in self.tree()["stages"]:
            for block in stage["blocks"]:
                found = walk(block["tasks"])
                if found is not None:
                    return found
        return None

    def tree_block(self):
        return self.tree()["stages"][0]["blocks"][0]

    def column_cards(self, response, column):
        entry = next(item for item in response.data["columns"] if item["id"] == column.pk)
        return [(card["id"], card["position"], card["version"]) for card in entry["cards"]]

    def stored_cards(self, column):
        return [(card.pk, card.kanban_position, card.version) for card in self.tasks_of(column)]

    def memberships(self):
        return {
            column.pk: column.membership_version
            for column in KanbanColumn.objects.filter(board=self.board)
        }

    def assert_task_matches_detail(self, payload, task):
        detail = self.detail(task)
        expected = {key: detail[key] for key in TASK_KEYS}
        self.assertEqual(payload, expected)

    def updated_at(self, task):
        return BacklogSubtask.objects.get(pk=task.pk).updated_at

    # --- состязания «другого запроса» внутри транзакции ------------------------

    def mid_request(self, mutate):
        """Изменение «другого пользователя» сразу после захвата строк."""
        original = v2_services._capture_tasks

        def racer(node):
            rows = original(node)
            mutate()
            return rows

        return patch.object(v2_services, "_capture_tasks", racer)

    def once_racer(self, mutate):
        """Изменение «другого пользователя» до захвата строк (видно в захваченных строках)."""
        original = v2_services._capture_tasks
        state = {"fired": False}

        def wrapper(node):
            if not state["fired"]:
                state["fired"] = True
                mutate()
            return original(node)

        return patch.object(v2_services, "_capture_tasks", wrapper)

    def drop_from_team(self, user):
        workspace = PlannerWorkspaceState.objects.get(pk=self.workspace.pk)
        teams = []
        for team in workspace.teams:
            team = dict(team)
            if team["id"] == TEAM_ID:
                team["memberIds"] = [mid for mid in team["memberIds"] if mid != user.id]
            teams.append(team)
        workspace.teams = teams
        workspace.save(update_fields=["teams"])

    def add_to_team(self, user):
        workspace = PlannerWorkspaceState.objects.get(pk=self.workspace.pk)
        teams = [dict(team) for team in workspace.teams]
        teams[0]["memberIds"] = list(teams[0]["memberIds"]) + [user.id]
        workspace.teams = teams
        workspace.save(update_fields=["teams"])


class MoveBetweenColumnsTests(CardMoveBase):
    def test_move_to_middle_of_target_updates_both_columns_response_and_db(self):
        source, target = self.in_progress, self.user_column("Ревью")
        s0 = self.make_card(source, "Исходная 0", 0)
        moving = self.make_card(source, "Переезд", 1)
        s2 = self.make_card(source, "Исходная 2", 2)
        t0 = self.make_card(target, "Цель 0", 0)
        t1 = self.make_card(target, "Цель 1", 1)
        t2 = self.make_card(target, "Цель 2", 2)

        response = self.move_card(moving, target, version=1, board_version=1, position=1)

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data
        self.assertEqual(list(data), ["task", "board_version", "columns"])
        self.assertEqual(list(data["task"]), TASK_KEYS)
        self.assertEqual(
            (data["task"]["id"], data["task"]["version"], data["task"]["column_id"],
             data["task"]["kanban_position"], data["task"]["on_kanban"]),
            (moving.pk, 2, target.pk, 1, True),
        )
        self.assertEqual(data["task"]["status"], {"type": "column", "column_id": target.pk, "title": "Ревью"})
        self.assertEqual(data["board_version"], 2)
        self.assertEqual([item["id"] for item in data["columns"]], [source.pk, target.pk])
        for entry in data["columns"]:
            self.assertEqual(list(entry), ["id", "cards"])
            for card in entry["cards"]:
                self.assertEqual(list(card), ["id", "position", "version"])
        self.assertEqual(self.column_cards(response, source), [(s0.pk, 0, 1), (s2.pk, 1, 2)])
        self.assertEqual(
            self.column_cards(response, target),
            [(t0.pk, 0, 1), (moving.pk, 1, 2), (t1.pk, 2, 2), (t2.pk, 3, 2)],
        )
        self.assertEqual(self.stored_cards(source), [(s0.pk, 0, 1), (s2.pk, 1, 2)])
        self.assertEqual(
            self.stored_cards(target),
            [(t0.pk, 0, 1), (moving.pk, 1, 2), (t1.pk, 2, 2), (t2.pk, 3, 2)],
        )
        self.assertEqual(self.memberships()[source.pk], 2)
        self.assertEqual(self.memberships()[target.pk], 2)
        fresh = BacklogSubtask.objects.get(pk=moving.pk)
        self.assertEqual(
            (fresh.on_kanban, fresh.kanban_column_id, fresh.kanban_position, fresh.version),
            (True, target.pk, 1, 2),
        )
        board = self.get_board()
        self.assertEqual(board["board_version"], 2)
        by_id = {column["id"]: column for column in board["columns"]}
        self.assertEqual(
            [(card["id"], card["position"], card["version"]) for card in by_id[target.pk]["cards"]],
            [(t0.pk, 0, 1), (moving.pk, 1, 2), (t1.pk, 2, 2), (t2.pk, 3, 2)],
        )
        self.assertEqual(by_id[source.pk]["count"], 2)
        self.assertEqual(by_id[target.pk]["count"], 4)
        node = self.tree_task(moving.pk)
        self.assertEqual(node["status"], {"type": "column", "column_id": target.pk, "title": "Ревью"})
        self.assertEqual((node["column_id"], node["kanban_position"], node["version"]), (target.pk, 1, 2))
        self.assert_task_matches_detail(data["task"], moving)

    def test_move_to_beginning_shifts_all_target_cards(self):
        source, target = self.in_progress, self.user_column("Ревью")
        moving = self.make_card(source, "Переезд", 0)
        t0 = self.make_card(target, "Цель 0", 0)
        t1 = self.make_card(target, "Цель 1", 1)

        response = self.move_card(moving, target, version=1, board_version=1, position=0)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.column_cards(response, source), [])
        self.assertEqual(self.column_cards(response, target), [(moving.pk, 0, 2), (t0.pk, 1, 2), (t1.pk, 2, 2)])
        self.assertEqual(self.memberships()[source.pk], 2)
        self.assertEqual(self.memberships()[target.pk], 2)
        self.assertEqual(response.data["board_version"], 2)

    def test_move_to_end_explicit_position_shifts_nobody(self):
        source, target = self.in_progress, self.user_column("Ревью")
        moving = self.make_card(source, "Переезд", 0)
        t0 = self.make_card(target, "Цель 0", 0)
        t1 = self.make_card(target, "Цель 1", 1)

        response = self.move_card(moving, target, version=1, board_version=1, position=2)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.column_cards(response, target), [(t0.pk, 0, 1), (t1.pk, 1, 1), (moving.pk, 2, 2)])
        self.assertEqual(self.memberships()[source.pk], 2)
        self.assertEqual(self.memberships()[target.pk], 2)

    def test_move_between_columns_without_position_appends_to_end(self):
        source, target = self.in_progress, self.user_column("Ревью")
        s0 = self.make_card(source, "Остаётся", 0)
        moving = self.make_card(source, "Переезд", 1)
        t0 = self.make_card(target, "Цель 0", 0)

        response = self.move_card(moving, target, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([entry["id"] for entry in response.data["columns"]], [source.pk, target.pk])
        self.assertEqual(self.column_cards(response, source), [(s0.pk, 0, 1)])
        self.assertEqual(self.column_cards(response, target), [(t0.pk, 0, 1), (moving.pk, 1, 2)])
        self.assertEqual(
            (response.data["task"]["column_id"], response.data["task"]["kanban_position"]), (target.pk, 1)
        )

    def test_move_to_empty_target_lands_at_zero(self):
        source, target = self.in_progress, self.user_column("Ревью")
        moving = self.make_card(source, "Переезд", 0)

        response = self.move_card(moving, target, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([entry["id"] for entry in response.data["columns"]], [source.pk, target.pk])
        self.assertEqual(self.column_cards(response, source), [])
        self.assertEqual(self.column_cards(response, target), [(moving.pk, 0, 2)])
        self.assertEqual(self.memberships()[source.pk], 2)
        self.assertEqual(self.memberships()[target.pk], 2)
        self.assertEqual(self.stored_cards(target), [(moving.pk, 0, 2)])

    def test_return_to_planned_changes_parent_progress_in_tree_and_detail(self):
        task = self.placed(self.block, self.in_progress, "Задача", 0)
        node = self.tree_task(task.pk)
        self.assertEqual(node["status"]["type"], "column")
        self.assertEqual(node["status"]["column_id"], self.in_progress.pk)
        self.assertEqual(self.tree_block()["status"], "in_progress")
        self.assertEqual(self.tree()["stages"][0]["status"], "in_progress")

        moved = self.move_card(task, self.planned, version=1, board_version=1)

        self.assertEqual(moved.status_code, 200, moved.data)
        self.assertEqual(moved.data["task"]["status"],
                         {"type": "column", "column_id": self.planned.pk, "title": "Запланировано"})
        node = self.tree_task(task.pk)
        self.assertEqual(node["status"], {"type": "column", "column_id": self.planned.pk, "title": "Запланировано"})
        self.assertEqual(node["column_id"], self.planned.pk)
        self.assertEqual(self.tree_block()["status"], "new")
        self.assertEqual(self.tree()["stages"][0]["status"], "new")
        detail = self.detail(task)
        self.assertEqual((detail["status"], detail["column_id"], detail["kanban_position"]),
                         (node["status"], self.planned.pk, 0))

        back = self.move_card(task, self.in_progress, version=2, board_version=2)

        self.assertEqual(back.status_code, 200, back.data)
        self.assertEqual(self.tree_block()["status"], "in_progress")
        self.assertEqual(back.data["board_version"], 3)

    def test_move_preserves_backlog_position_parent_dates_executor_and_work(self):
        task = self.make_subtask(
            self.block, title="Переезд", position=0, start=date(2026, 11, 3), end=date(2026, 11, 10),
            executor=self.member,
        )
        sibling = self.make_subtask(self.block, title="Сосед", position=1)
        BacklogSubtask.objects.filter(pk=task.pk).update(
            on_kanban=True, kanban_column=self.in_progress, kanban_position=0
        )
        task.refresh_from_db()
        BacklogWorkItem.objects.create(subtask=task, title="Готово", is_done=True, position=0)
        BacklogWorkItem.objects.create(subtask=task, title="Не готово", is_done=False, position=1)
        BacklogComment.objects.create(subtask=task, author=self.member, text="Комментарий")

        response = self.move_card(task, self.review, version=1, board_version=1, position=0)

        self.assertEqual(response.status_code, 200, response.data)
        payload = response.data["task"]
        self.assertEqual(
            (payload["block_id"], payload["position"], payload["start_date"], payload["end_date"],
             payload["executor"]["id"], payload["work_items_done"], payload["work_items_total"]),
            (self.block.pk, 0, "2026-11-03", "2026-11-10", self.member.id, 1, 2),
        )
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual(
            (stored.task_id, stored.position, stored.start_date, stored.end_date, stored.executor_id),
            (self.block.pk, 0, date(2026, 11, 3), date(2026, 11, 10), self.member.id),
        )
        marks = list(
            BacklogWorkItem.objects.filter(subtask=task).order_by("position").values_list("title", "is_done")
        )
        self.assertEqual(marks, [("Готово", True), ("Не готово", False)])
        self.assertEqual(BacklogComment.objects.get(subtask=task).text, "Комментарий")
        other = BacklogSubtask.objects.get(pk=sibling.pk)
        self.assertEqual((other.task_id, other.position, other.version), (self.block.pk, 1, 1))
        self.assertEqual((stored.kanban_column_id, stored.kanban_position, stored.version),
                         (self.review.pk, 0, 2))


class SameColumnReorderTests(CardMoveBase):
    def test_reorder_bumps_task_and_shifted_neighbor_once(self):
        column = self.user_column("Ревью")
        a = self.make_card(column, "A", 0)
        b = self.make_card(column, "B", 1)
        c = self.make_card(column, "C", 2)
        c_updated = self.updated_at(c)

        response = self.move_card(b, column, version=1, board_version=1, position=0)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([entry["id"] for entry in response.data["columns"]], [column.pk])
        self.assertEqual(
            self.column_cards(response, column), [(b.pk, 0, 2), (a.pk, 1, 2), (c.pk, 2, 1)]
        )
        self.assertEqual(
            (response.data["task"]["version"], response.data["task"]["kanban_position"],
             response.data["task"]["column_id"]),
            (2, 0, column.pk),
        )
        self.assertEqual(response.data["board_version"], 2)
        self.assertEqual(self.memberships()[column.pk], 1)  # состав столбца не менялся
        self.assertEqual(self.stored_cards(column), [(b.pk, 0, 2), (a.pk, 1, 2), (c.pk, 2, 1)])
        self.assertEqual(self.updated_at(c), c_updated)  # не сдвинутая карточка не переписана
        board = self.get_board()
        by_id = {item["id"]: item for item in board["columns"]}
        self.assertEqual(
            [(card["id"], card["position"], card["version"]) for card in by_id[column.pk]["cards"]],
            [(b.pk, 0, 2), (a.pk, 1, 2), (c.pk, 2, 1)],
        )
        self.assertEqual(board["board_version"], 2)

    def test_without_position_keeps_order_and_versions(self):
        column = self.user_column("Ревью")
        a = self.make_card(column, "A", 0)
        b = self.make_card(column, "B", 1)
        c = self.make_card(column, "C", 2)
        before = self.board_snapshot()
        stamps = {card.pk: self.updated_at(card) for card in (a, b, c)}

        response = self.move_card(b, column, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([entry["id"] for entry in response.data["columns"]], [column.pk])
        self.assertEqual(
            self.column_cards(response, column), [(a.pk, 0, 1), (b.pk, 1, 1), (c.pk, 2, 1)]
        )
        self.assertEqual((response.data["task"]["version"], response.data["task"]["kanban_position"]), (1, 1))
        self.assertEqual(response.data["board_version"], 1)
        self.assert_state(before)
        for card in (a, b, c):
            self.assertEqual(self.updated_at(card), stamps[card.pk])

    def test_same_position_is_noop(self):
        column = self.user_column("Ревью")
        a = self.make_card(column, "A", 0)
        b = self.make_card(column, "B", 1)
        c = self.make_card(column, "C", 2)
        before = self.board_snapshot()
        stamps = {card.pk: self.updated_at(card) for card in (a, b, c)}

        response = self.move_card(b, column, version=1, board_version=1, position=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            self.column_cards(response, column), [(a.pk, 0, 1), (b.pk, 1, 1), (c.pk, 2, 1)]
        )
        self.assertEqual(response.data["board_version"], 1)
        self.assert_state(before)
        for card in (a, b, c):
            self.assertEqual(self.updated_at(card), stamps[card.pk])

    def test_position_to_end_is_allowed_and_compacts_shifted(self):
        column = self.user_column("Ревью")
        a = self.make_card(column, "A", 0)
        b = self.make_card(column, "B", 1)
        c = self.make_card(column, "C", 2)

        response = self.move_card(a, column, version=1, board_version=1, position=2)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            self.column_cards(response, column), [(b.pk, 0, 2), (c.pk, 1, 2), (a.pk, 2, 2)]
        )
        self.assertEqual(self.memberships()[column.pk], 1)
        self.assertEqual(response.data["board_version"], 2)

    def test_out_of_range_position_is_400_after_state_and_changes_nothing(self):
        column = self.user_column("Ревью")
        self.make_card(column, "A", 0)
        b = self.make_card(column, "B", 1)
        self.make_card(column, "C", 2)
        before = self.board_snapshot()
        stamp = self.updated_at(b)

        for position in (3, -1):
            with self.subTest(position=position):
                response = self.move_card(b, column, version=1, board_version=1, position=position)
                self.assertEqual((response.status_code, response.data["code"]), (400, "validation_error"))
                self.assertTrue(response.data["fields"]["position"], response.data)
                self.assert_state(before)
                self.assertEqual(self.updated_at(b), stamp)

    def test_position_format_errors_are_400_on_input(self):
        column = self.user_column("Ревью")
        task = self.make_card(column, "A", 0)
        before = self.board_snapshot()

        for bad in ("1", True, 1.0, None):
            with self.subTest(position=bad):
                response = self.move_card(
                    task, column, version=1, board_version=1, extra={"position": bad}
                )
                self.assertEqual((response.status_code, response.data["code"]), (400, "validation_error"))
                self.assertIn("position", response.data["fields"])
                self.assert_state(before)


class OffBoardDirectPlacementTests(CardMoveBase):
    def test_off_board_without_position_lands_last_and_enables_card(self):
        target = self.user_column("Ревью")
        t0 = self.make_card(target, "Цель 0", 0)
        t1 = self.make_card(target, "Цель 1", 1)
        task = self.make_subtask(self.block, title="Вне доски")

        response = self.move_card(task, target, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([entry["id"] for entry in response.data["columns"]], [target.pk])
        self.assertEqual(
            self.column_cards(response, target),
            [(t0.pk, 0, 1), (t1.pk, 1, 1), (task.pk, 2, 2)],
        )
        payload = response.data["task"]
        self.assertEqual(
            (payload["on_kanban"], payload["column_id"], payload["kanban_position"], payload["version"]),
            (True, target.pk, 2, 2),
        )
        self.assertEqual(payload["status"], {"type": "column", "column_id": target.pk, "title": "Ревью"})
        self.assertEqual(response.data["board_version"], 2)
        self.assertEqual(self.memberships()[target.pk], 2)
        self.assertEqual(self.stored_cards(target), [(t0.pk, 0, 1), (t1.pk, 1, 1), (task.pk, 2, 2)])
        fresh = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((fresh.on_kanban, fresh.kanban_column_id, fresh.kanban_position, fresh.version),
                         (True, target.pk, 2, 2))
        board = self.get_board()
        by_id = {item["id"]: item for item in board["columns"]}
        self.assertEqual(
            [(card["id"], card["position"]) for card in by_id[target.pk]["cards"]],
            [(t0.pk, 0), (t1.pk, 1), (task.pk, 2)],
        )
        self.assertEqual(self.tree_task(task.pk)["status"]["column_id"], target.pk)
        self.assert_task_matches_detail(payload, task)

    def test_off_board_to_empty_column_lands_zero(self):
        target = self.user_column("Ревью")
        task = self.make_subtask(self.block, title="Вне доски")

        response = self.move_card(task, target, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.column_cards(response, target), [(task.pk, 0, 2)])
        self.assertEqual(self.memberships()[target.pk], 2)
        self.assertEqual(response.data["board_version"], 2)

    def test_off_board_with_position_is_invalid_state_before_range(self):
        target = self.user_column("Ревью")
        task = self.make_subtask(self.block, title="Вне доски")
        before = self.board_snapshot()

        for position in (0, 999, -1):
            with self.subTest(position=position):
                response = self.move_card(
                    task, target, version=1, board_version=1, position=position
                )
                self.assertEqual((response.status_code, response.data["code"]), (409, "invalid_state"))
                self.assert_state(before)
                stored = BacklogSubtask.objects.get(pk=task.pk)
                self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.version), (False, None, 1))

    def test_off_board_without_board_is_404_and_creates_no_board(self):
        task = self.make_subtask(self.block, title="Вне доски")
        column_id = self.review.pk
        KanbanBoard.objects.all().delete()

        response = self.move_card(task, column_id, version=1, board_version=1)

        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))
        self.assertEqual(KanbanBoard.objects.count(), 0)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.version), (False, None, 1))


class TransitionalDataTests(CardMoveBase):
    def make_flagless(self, column, title, position):
        task = self.placed(self.block, column, title, position)
        BacklogSubtask.objects.filter(pk=task.pk).update(on_kanban=False)
        task.refresh_from_db()
        return task

    def test_flagless_own_target_column_without_position_lands_last(self):
        """Г6-ревью №2: переходная запись (флаг выключен, свой столбец) без position
        ставится в конец столбца: позиции соседей уплотняются, версии задачи и
        сдвинутых соседей растут на один, board_version и membership_version — по одному."""
        task = self.placed(self.block, self.planned, "Скрытая", 0)
        BacklogSubtask.objects.filter(pk=task.pk).update(on_kanban=False)
        task.refresh_from_db()
        first = self.make_card(self.planned, "Видимая 1", 1)
        second = self.make_card(self.planned, "Видимая 2", 2)
        task_stamp = self.updated_at(task)
        first_stamp = self.updated_at(first)

        response = self.move_card(task, self.planned, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([entry["id"] for entry in response.data["columns"]], [self.planned.pk])
        self.assertEqual(
            self.column_cards(response, self.planned),
            [(first.pk, 0, 2), (second.pk, 1, 2), (task.pk, 2, 2)],
        )
        self.assertEqual(
            (response.data["task"]["on_kanban"], response.data["task"]["column_id"],
             response.data["task"]["kanban_position"], response.data["task"]["version"]),
            (True, self.planned.pk, 2, 2),
        )
        self.assertEqual(response.data["task"]["status"],
                         {"type": "column", "column_id": self.planned.pk, "title": "Запланировано"})
        self.assertEqual(response.data["board_version"], 2)
        self.assertEqual(self.memberships()[self.planned.pk], 2)
        self.assertEqual(self.stored_cards(self.planned),
                         [(first.pk, 0, 2), (second.pk, 1, 2), (task.pk, 2, 2)])
        self.assertNotEqual(self.updated_at(task), task_stamp)
        self.assertNotEqual(self.updated_at(first), first_stamp)
        # Ответ совпадает с последующим GET доски.
        board = self.get_board()
        self.assertEqual(board["board_version"], 2)
        planned_entry = next(item for item in board["columns"] if item["id"] == self.planned.pk)
        self.assertEqual(
            [(card["id"], card["position"], card["version"]) for card in planned_entry["cards"]],
            [(first.pk, 0, 2), (second.pk, 1, 2), (task.pk, 2, 2)],
        )
        self.assertEqual(self.tree_task(task.pk)["status"]["column_id"], self.planned.pk)

    def test_flagless_own_target_column_with_position_is_invalid_state(self):
        task = self.make_flagless(self.planned, "Переходная", 0)
        before = self.board_snapshot()
        stamp = self.updated_at(task)

        response = self.move_card(task, self.planned, version=1, board_version=1, position=0)

        self.assertEqual((response.status_code, response.data["code"]), (409, "invalid_state"))
        self.assert_state(before)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.version), (False, 1))
        self.assertEqual(self.updated_at(task), stamp)

    def test_transition_flag_without_column_directly_lands_to_end(self):
        task = self.make_subtask(self.block, title="Флаг без столбца")
        BacklogSubtask.objects.filter(pk=task.pk).update(on_kanban=True, kanban_position=None)
        target = self.user_column("Ревью")
        t0 = self.make_card(target, "Цель 0", 0)
        before = self.board_snapshot()

        invalid = self.move_card(task, target, version=1, board_version=1, position=0)
        self.assertEqual((invalid.status_code, invalid.data["code"]), (409, "invalid_state"))
        self.assert_state(before)

        response = self.move_card(task, target, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.column_cards(response, target), [(t0.pk, 0, 1), (task.pk, 1, 2)])
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (True, target.pk, 1, 2))
        self.assertEqual(self.memberships()[target.pk], 2)
        self.assertEqual(response.data["board_version"], 2)

    def test_flagless_own_other_column_moves_compacts_source_and_bumps_both(self):
        source, target = self.review, self.in_progress
        s0 = self.make_card(source, "Исх 0", 0)
        task = self.make_flagless(source, "Уходим", 1)
        s2 = self.make_card(source, "Исх 2", 2)
        t0 = self.make_card(target, "Цель 0", 0)
        before = self.board_snapshot()

        invalid = self.move_card(task, target, version=1, board_version=1, position=0)
        self.assertEqual((invalid.status_code, invalid.data["code"]), (409, "invalid_state"))
        self.assert_state(before)

        response = self.move_card(task, target, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([entry["id"] for entry in response.data["columns"]], [source.pk, target.pk])
        self.assertEqual(self.column_cards(response, source), [(s0.pk, 0, 1), (s2.pk, 1, 2)])
        self.assertEqual(self.column_cards(response, target), [(t0.pk, 0, 1), (task.pk, 1, 2)])
        self.assertEqual(self.memberships()[source.pk], 2)
        self.assertEqual(self.memberships()[target.pk], 2)
        self.assertEqual(response.data["board_version"], 2)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (True, target.pk, 1, 2))

    def make_foreign_reference(self, on_kanban=True):
        other_board = KanbanBoard.objects.create(team_id=OTHER_TEAM_ID, version=5)
        other_column = KanbanColumn.objects.create(
            board=other_board, system_key=None, title="Чужой", title_key=column_title_key("Чужой"),
            color="#112233", position=0, version=2, membership_version=3,
        )
        foreign_block = self.make_task(self.make_stage(team_id=OTHER_TEAM_ID), title="Чужой блок")
        foreign = self.make_subtask(foreign_block, title="Чужая")
        BacklogSubtask.objects.filter(pk=foreign.pk).update(
            on_kanban=True, kanban_column=other_column, kanban_position=0
        )
        task = self.make_subtask(self.block, title="Повреждённая")
        BacklogSubtask.objects.filter(pk=task.pk).update(
            on_kanban=on_kanban, kanban_column=other_column, kanban_position=3
        )
        task.refresh_from_db()
        return other_board, other_column, foreign, task

    def test_foreign_reference_direct_placement_does_not_touch_foreign_team(self):
        other_board, other_column, foreign, task = self.make_foreign_reference()
        target = self.user_column("Ревью")
        t0 = self.make_card(target, "Цель 0", 0)

        response = self.move_card(task, target, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([entry["id"] for entry in response.data["columns"]], [target.pk])
        self.assertEqual(self.column_cards(response, target), [(t0.pk, 0, 1), (task.pk, 1, 2)])
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (True, target.pk, 1, 2))
        self.assertEqual(self.memberships()[target.pk], 2)
        self.assertEqual(response.data["board_version"], 2)
        other_board.refresh_from_db()
        other_column.refresh_from_db()
        foreign.refresh_from_db()
        self.assertEqual(other_board.version, 5)
        self.assertEqual((other_column.version, other_column.membership_version), (2, 3))
        self.assertEqual((foreign.on_kanban, foreign.kanban_column_id, foreign.kanban_position, foreign.version),
                         (True, other_column.pk, 0, 1))
        self.assertEqual(self.tree_task(task.pk)["status"]["column_id"], target.pk)

    def test_foreign_reference_with_position_is_invalid_state(self):
        _, other_column, foreign, task = self.make_foreign_reference(on_kanban=True)
        target = self.user_column("Ревью")
        before = self.board_snapshot()

        response = self.move_card(task, target, version=1, board_version=1, position=0)

        self.assertEqual((response.status_code, response.data["code"]), (409, "invalid_state"))
        self.assert_state(before)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.kanban_column_id, stored.kanban_position, stored.version),
                         (other_column.pk, 3, 1))
        foreign.refresh_from_db()
        self.assertEqual((foreign.kanban_position, foreign.version), (0, 1))

    def test_foreign_card_referencing_own_target_is_ignored(self):
        target = self.user_column("Ревью")
        own = self.make_card(target, "Своя", 0)
        foreign_block = self.make_task(self.make_stage(team_id=OTHER_TEAM_ID), title="Чужой блок")
        foreign = self.make_subtask(foreign_block, title="Чужая")
        BacklogSubtask.objects.filter(pk=foreign.pk).update(
            on_kanban=True, kanban_column=target, kanban_position=0
        )
        task = self.make_subtask(self.block, title="Новая")

        response = self.move_card(task, target, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.column_cards(response, target), [(own.pk, 0, 1), (task.pk, 1, 2)])
        foreign.refresh_from_db()
        self.assertEqual((foreign.kanban_column_id, foreign.kanban_position, foreign.version),
                         (target.pk, 0, 1))
        board = self.get_board()
        target_board = next(item for item in board["columns"] if item["id"] == target.pk)
        self.assertEqual([card["id"] for card in target_board["cards"]], [own.pk, task.pk])

    def test_valid_card_with_null_position_accepts_position(self):
        source, target = self.review, self.in_progress
        s0 = self.make_card(source, "Исх 0", 0)
        task = self.make_subtask(self.block, title="Без позиции")
        BacklogSubtask.objects.filter(pk=task.pk).update(
            on_kanban=True, kanban_column=source, kanban_position=None
        )
        task.refresh_from_db()
        t0 = self.make_card(target, "Цель 0", 0)

        response = self.move_card(task, target, version=1, board_version=1, position=0)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([entry["id"] for entry in response.data["columns"]], [source.pk, target.pk])
        self.assertEqual(self.column_cards(response, source), [(s0.pk, 0, 1)])
        self.assertEqual(self.column_cards(response, target), [(task.pk, 0, 2), (t0.pk, 1, 2)])
        self.assertEqual(self.memberships()[source.pk], 2)
        self.assertEqual(self.memberships()[target.pk], 2)
        self.assertEqual(response.data["board_version"], 2)

    def test_same_column_valid_with_null_position_repairs_positions(self):
        column = self.user_column("Ревью")
        other = self.make_card(column, "Другая", 0)
        task = self.make_subtask(self.block, title="Без позиции")
        BacklogSubtask.objects.filter(pk=task.pk).update(
            on_kanban=True, kanban_column=column, kanban_position=None
        )
        task.refresh_from_db()

        response = self.move_card(task, column, version=1, board_version=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.column_cards(response, column), [(task.pk, 0, 2), (other.pk, 1, 2)])
        self.assertEqual(self.memberships()[column.pk], 1)  # состав не менялся
        self.assertEqual(response.data["board_version"], 2)

    def test_same_column_valid_with_null_position_and_explicit_position(self):
        column = self.user_column("Ревью")
        other = self.make_card(column, "Другая", 0)
        task = self.make_subtask(self.block, title="Без позиции")
        BacklogSubtask.objects.filter(pk=task.pk).update(
            on_kanban=True, kanban_column=column, kanban_position=None
        )
        task.refresh_from_db()

        response = self.move_card(task, column, version=1, board_version=1, position=1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.column_cards(response, column), [(other.pk, 0, 1), (task.pk, 1, 2)])
        self.assertEqual(self.memberships()[column.pk], 1)  # состав не менялся
        self.assertEqual(response.data["board_version"], 2)
        self.assertEqual(response.data["columns"], [{"id": column.pk,
            "cards": [{"id": other.pk, "position": 0, "version": 1},
                      {"id": task.pk, "position": 1, "version": 2}]}])


class MoveValidationAndRightsTests(CardMoveBase):
    def test_anonymous_401_and_no_team_access_404(self):
        task = self.make_card(self.in_progress, "Карточка", 0)
        body = {"column_id": self.review.pk, "version": 1, "board_version": 1}

        self.client.force_authenticate(None)
        anonymous = self.client.post(
            f"{BASE}/teams/{TEAM_ID}/kanban/cards/{task.pk}/move/", body, format="json"
        )
        self.assertEqual((anonymous.status_code, anonymous.data["code"]), (401, "unauthenticated"))

        for user in (self.outsider, self.other_member):
            with self.subTest(user=user.username):
                response = self.move_card(task, self.review, version=1, board_version=1, user=user)
                self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))

    def test_foreign_or_unknown_task_and_team_path_404(self):
        task = self.make_card(self.in_progress, "Карточка", 0)
        foreign_block = self.make_task(self.make_stage(team_id=OTHER_TEAM_ID), title="Чужой блок")
        foreign = self.make_subtask(foreign_block, title="Чужая")

        own_path_foreign_task = self.move_card(foreign, self.review, version=1, board_version=1)
        other_path_own_task = self.move_card(
            task, self.review, version=1, board_version=1, team_id=OTHER_TEAM_ID
        )
        unknown = self.move_card(999999, self.review, version=1, board_version=1)

        for response in (own_path_foreign_task, other_path_own_task, unknown):
            self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.kanban_column_id, stored.kanban_position, stored.version),
                         (self.in_progress.pk, 0, 1))

    def test_foreign_or_unknown_column_404_beats_stale_version(self):
        task = self.make_card(self.in_progress, "Карточка", 0)
        other_board = ensure_board(get_v2_access(self.admin, OTHER_TEAM_ID))
        other_column = KanbanColumn.objects.get(board=other_board, system_key="planned")
        before = self.board_snapshot()

        foreign_column = self.move_card(task, other_column, version=99, board_version=99)
        unknown = self.move_card(task, 999999, version=99, board_version=99)

        for response in (foreign_column, unknown):
            self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))
        self.assert_state(before)

    def test_member_moves_card_to_any_column_including_system_planned(self):
        for user in (self.member, self.curator):
            with self.subTest(user=user.username):
                task = self.make_card(self.in_progress, "Карточка", 0)
                response = self.move_card(task, self.planned, user=user)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["task"]["column_id"], self.planned.pk)
                self.assertEqual(response.data["task"]["status"]["title"], "Запланировано")

    def test_invalid_body_fields_400_and_no_state_change(self):
        task = self.make_card(self.in_progress, "Карточка", 0)
        before = self.board_snapshot()
        cases = [
            ({"version": 1, "board_version": 1}, "column_id"),
            ({"column_id": self.review.pk, "board_version": 1}, "version"),
            ({"column_id": self.review.pk, "version": 1}, "board_version"),
            ({"column_id": "x", "version": 1, "board_version": 1}, "column_id"),
            ({"column_id": self.review.pk, "version": True, "board_version": 1}, "version"),
            ({"column_id": self.review.pk, "version": 0, "board_version": 1}, "version"),
            ({"column_id": self.review.pk, "version": 1, "board_version": "1"}, "board_version"),
            ({"column_id": self.review.pk, "version": 1, "board_version": 1, "extra": 1}, "extra"),
        ]
        for body, field in cases:
            with self.subTest(field=field, body=body):
                response = self.move_card(task, self.review, body=body)
                self.assertEqual((response.status_code, response.data["code"]), (400, "validation_error"))
                self.assertIn(field, response.data["fields"])
                self.assert_state(before)

    def test_stale_versions_conflict_with_current_shape_and_match_db(self):
        source, target = self.in_progress, self.user_column("Ревью")
        moving = self.make_card(source, "Переезд", 0)
        self.make_card(target, "Цель 0", 0)

        for version, board_version in ((99, 1), (1, 99)):
            with self.subTest(version=version, board_version=board_version):
                before = self.board_snapshot()
                response = self.move_card(
                    moving, target, version=version, board_version=board_version, position=0
                )
                self.assertEqual(
                    (response.status_code, response.data["code"]), (409, "version_conflict")
                )
                self.assertEqual(list(response.data), ["code", "message", "fields", "current"])
                self.assertIsNone(response.data["fields"])
                current = response.data["current"]
                self.assertEqual(list(current), ["task", "board_version"])
                self.assertEqual(list(current["task"]), TASK_KEYS)
                self.assertEqual(current["board_version"], 1)
                self.assertEqual((current["task"]["id"], current["task"]["version"]), (moving.pk, 1))
                self.assertEqual(current["task"]["column_id"], source.pk)
                self.assertEqual(current["task"]["kanban_position"], 0)
                self.assertEqual(current["task"]["status"],
                                 {"type": "column", "column_id": source.pk, "title": "В работе"})
                self.assert_state(before)
                self.assert_task_matches_detail(current["task"], moving)

        moved = self.move_card(moving, target, version=1, board_version=1, position=0)
        self.assertEqual(moved.status_code, 200, moved.data)
        before = self.board_snapshot()

        for version, board_version in ((1, 2), (2, 1)):
            with self.subTest(version=version, board_version=board_version):
                response = self.move_card(moving, source, version=version, board_version=board_version)
                self.assertEqual(
                    (response.status_code, response.data["code"]), (409, "version_conflict")
                )
                current = response.data["current"]
                self.assertEqual(current["board_version"], 2)
                self.assertEqual((current["task"]["version"], current["task"]["column_id"],
                                  current["task"]["kanban_position"]), (2, target.pk, 0))
                self.assertEqual(current["task"]["status"],
                                 {"type": "column", "column_id": target.pk, "title": "Ревью"})
                self.assert_state(before)
                self.assert_task_matches_detail(current["task"], moving)

    def test_done_task_invalid_state_and_priority_of_version_then_state(self):
        done = self.placed(self.block, self.in_progress, "Завершённая", 0)
        BacklogSubtask.objects.filter(pk=done.pk).update(status=BacklogStatus.DONE)
        before = self.board_snapshot()

        stale = self.move_card(done, self.review, version=99, board_version=1, position=999)
        self.assertEqual((stale.status_code, stale.data["code"]), (409, "version_conflict"))
        self.assertEqual(stale.data["current"]["task"]["status"]["type"], "completed")
        self.assertEqual(stale.data["current"]["task"]["version"], 1)

        for position in (_MISSING, 0, 999, -1):
            with self.subTest(position=position):
                kwargs = {} if position is _MISSING else {"position": position}
                response = self.move_card(done, self.review, version=1, board_version=1, **kwargs)
                self.assertEqual((response.status_code, response.data["code"]), (409, "invalid_state"))
                self.assert_state(before)
                stored = BacklogSubtask.objects.get(pk=done.pk)
                self.assertEqual((stored.status, stored.kanban_column_id, stored.version),
                                 (BacklogStatus.DONE, self.in_progress.pk, 1))

        plain_done = self.make_subtask(self.block, title="Завершённая вне доски")
        BacklogSubtask.objects.filter(pk=plain_done.pk).update(status=BacklogStatus.DONE)
        response = self.move_card(plain_done, self.review, version=1, board_version=1)
        self.assertEqual((response.status_code, response.data["code"]), (409, "invalid_state"))

    def test_rollback_on_unexpected_error_restores_state_and_key(self):
        source, target = self.in_progress, self.user_column("Ревью")
        s0 = self.make_card(source, "Исх 0", 0)
        moving = self.make_card(source, "Переезд", 1)
        t0 = self.make_card(target, "Цель 0", 0)
        before = self.board_snapshot()
        stamps = {card.pk: self.updated_at(card) for card in (s0, moving, t0)}

        with patch("planner.v2.services._bump_board", side_effect=RuntimeError("сбой после записи")):
            response = self.move_card(
                moving, target, version=1, board_version=1, position=0, key=KEY
            )

        self.assertEqual((response.status_code, response.data["code"]), (500, "server_error"))
        self.assert_state(before)
        for card in (s0, moving, t0):
            self.assertEqual(self.updated_at(card), stamps[card.pk])
        self.assertEqual(V2IdempotencyKey.objects.filter(key=KEY).count(), 0)

        retry = self.move_card(moving, target, version=1, board_version=1, position=0, key=KEY)
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(self.stored_cards(target), [(moving.pk, 0, 2), (t0.pk, 1, 2)])
        self.assertEqual(V2IdempotencyKey.objects.filter(key=KEY).count(), 1)


class StaleSnapshotTests(CardMoveBase):
    """Г6 §2: изменение размещения между чтением и блокировками — безопасный 409 без записи."""

    def test_changed_placement_fields_give_conflict_with_current(self):
        source, target = self.in_progress, self.user_column("Ревью")
        task = self.make_card(source, "Карточка", 0)
        other_block = self.make_task(self.make_stage(), title="Другой блок")

        mutations = [
            ("kanban_position", lambda: BacklogSubtask.objects.filter(pk=task.pk).update(kanban_position=7)),
            ("kanban_column_id", lambda: BacklogSubtask.objects.filter(pk=task.pk).update(kanban_column=target)),
            ("on_kanban", lambda: BacklogSubtask.objects.filter(pk=task.pk).update(on_kanban=False)),
            ("task_id", lambda: BacklogSubtask.objects.filter(pk=task.pk).update(task=other_block)),
        ]
        for name, mutate in mutations:
            with self.subTest(field=name):
                before = self.board_snapshot()
                stamp = self.updated_at(task)
                with self.once_racer(mutate):
                    response = self.move_card(task, target, version=1, board_version=1)

                self.assertEqual(
                    (response.status_code, response.data["code"]), (409, "version_conflict")
                )
                self.assertEqual(list(response.data["current"]), ["task", "board_version"])
                current = response.data["current"]
                self.assertEqual((current["task"]["id"], current["task"]["version"]), (task.pk, 1))
                self.assertEqual(current["board_version"], 1)
                self.assert_state(before)
                self.assertEqual(self.updated_at(task), stamp)

    def test_backlog_move_wins_card_move_conflict_without_board_changes(self):
        """Г6-ревью №1, детерминированная эмуляция на SQLite: смена родительского блока
        между чтением и захватом строк (перенос в бэклоге «успел первым») даёт 409
        без частичных изменений доски. На PostgreSQL соперник фиксируется, и `current`
        показывает новый блок — это проверяют гонки MoveAgainstBacklogRaceTests;
        здесь мутация соперника выполняется в транзакции запроса и откатывается с 409,
        поэтому `current` отражает прежние блок, размещение и версию."""
        task = self.make_card(self.in_progress, "Карточка", 0)
        original_block_id = task.task_id
        other_block = self.make_task(self.make_stage(), title="Другой блок")
        before = self.board_snapshot()

        with self.once_racer(
            lambda: BacklogSubtask.objects.filter(pk=task.pk).update(task=other_block)
        ):
            response = self.move_card(task, self.review, version=1, board_version=1, position=0)

        self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"))
        current = response.data["current"]
        self.assertEqual(list(current), ["task", "board_version"])
        self.assertEqual(
            (current["task"]["block_id"], current["task"]["column_id"],
             current["task"]["kanban_position"], current["task"]["version"]),
            (original_block_id, self.in_progress.pk, 0, 1),
        )
        self.assertEqual(current["board_version"], 1)
        self.assert_state(before)  # ни одной частичной записи в доску
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.task_id, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (original_block_id, self.in_progress.pk, 0, 1))

    def test_deleted_between_read_and_lock_is_404_and_rolls_back(self):
        task = self.make_card(self.in_progress, "Карточка", 0)
        before = self.board_snapshot()

        with self.once_racer(lambda: BacklogSubtask.objects.filter(pk=task.pk).delete()):
            response = self.move_card(task, self.review, version=1, board_version=1)

        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))
        # Удаление «соперника» откатилось вместе с 404.
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.kanban_column_id, stored.kanban_position, stored.version),
                         (self.in_progress.pk, 0, 1))
        self.assert_state(before)

    def test_moved_to_foreign_team_between_read_and_lock_is_404(self):
        task = self.make_card(self.in_progress, "Карточка", 0)
        original_block_id = task.task_id
        foreign_block = self.make_task(self.make_stage(team_id=OTHER_TEAM_ID), title="Чужой блок")
        before = self.board_snapshot()

        def mutate():
            BacklogSubtask.objects.filter(pk=task.pk).update(
                task=foreign_block, team_id=OTHER_TEAM_ID
            )

        with self.once_racer(mutate):
            response = self.move_card(task, self.review, version=1, board_version=1)

        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.team_id, stored.task_id, stored.version),
                         (TEAM_ID, original_block_id, 1))
        self.assert_state(before)


class FreshRightsOrderingTests(CardMoveBase):
    """Г6 §2: после ожидания блокировок доступ и право проверяются раньше снимка и версий."""

    def test_revoked_access_beats_stale_version_and_placement_change(self):
        task = self.make_card(self.in_progress, "Карточка", 0)

        def mutate():
            self.drop_from_team(self.member)
            BacklogSubtask.objects.filter(pk=task.pk).update(
                on_kanban=False, kanban_column=None, kanban_position=None
            )

        before = self.board_snapshot()
        with self.mid_request(mutate):
            response = self.move_card(
                task, self.review, version=99, board_version=99, position=0, user=self.member
            )

        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))
        # Мутации «соперника» откатываются вместе с 404.
        self.assert_state(before)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (True, self.in_progress.pk, 0, 1))

    def test_revoked_access_for_unplaced_task_beats_stale_version(self):
        task = self.make_subtask(self.block, title="Вне доски")

        with self.mid_request(lambda: self.drop_from_team(self.member)):
            response = self.move_card(task, self.review, version=99, board_version=99, user=self.member)

        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.version), (False, None, 1))

    def test_role_downgrade_during_move_reports_fresh_permissions(self):
        source, target = self.in_progress, self.user_column("Ревью")
        task = self.make_card(source, "Карточка", 0)
        self.add_to_team(self.admin)  # после снятия CRM-роли админ остаётся участником команды

        with self.mid_request(lambda: CRMRole.objects.filter(user=self.admin, role_type=ROLE_ADMIN).delete()):
            response = self.move_card(task, target, version=1, board_version=1, user=self.admin, position=0)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["task"]["permissions"],
                         {"can_edit": True, "can_delete": False, "can_complete": False})
        self.assertEqual((response.data["task"]["column_id"], response.data["task"]["version"],
                          response.data["task"]["kanban_position"]), (target.pk, 2, 0))
        self.assertEqual(response.data["board_version"], 2)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.kanban_column_id, stored.kanban_position, stored.version),
                         (target.pk, 0, 2))


class ReplayRecheckTests(CardMoveBase):
    """Г6 §2, контракт §8: точный повтор, свежая проверка прав и новый ключ со старой версией."""

    def setUp(self):
        super().setUp()
        self.source, self.target = self.in_progress, self.user_column("Ревью")
        self.card = self.make_card(self.source, "Карточка", 0)
        self.make_card(self.target, "Цель", 0)

    def first_move(self, user=None, key=KEY):
        response = self.move_card(
            self.card, self.target, version=1, board_version=1, position=0, user=user, key=key
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def test_exact_replay_returns_saved_response_and_changes_nothing(self):
        first = self.first_move()
        before = self.board_snapshot()
        stamp = self.updated_at(self.card)
        record_before = V2IdempotencyKey.objects.get(user=self.admin, key=KEY)

        second = self.move_card(
            self.card, self.target, version=1, board_version=1, position=0, key=KEY
        )

        self.assertEqual((second.status_code, second[REPLAYED], second.data),
                         (200, "true", first.data))
        self.assert_state(before)
        self.assertEqual(self.updated_at(self.card), stamp)
        record = V2IdempotencyKey.objects.get(user=self.admin, key=KEY)
        self.assertEqual(record.response_status, record_before.response_status)
        self.assertEqual(record.response_body, record_before.response_body)

    def test_replay_after_full_revocation_is_404_without_saved_body(self):
        self.first_move()
        real = v2_views.get_v2_access
        calls = {"n": 0}

        def flaky(user, team_id):
            # Предпроверка представления получает доступ (вызов 1), recheck — нет (вызов 2).
            calls["n"] += 1
            return real(user, team_id) if calls["n"] == 1 else None

        with patch("planner.v2.views.get_v2_access", flaky):
            second = self.move_card(
                self.card, self.target, version=1, board_version=1, position=0, key=KEY
            )

        self.assertEqual((second.status_code, second.data["code"]), (404, "not_found"))
        self.assertNotIn(REPLAYED, second)
        self.assertEqual(calls["n"], 2)
        record = V2IdempotencyKey.objects.get(user=self.admin, key=KEY)
        self.assertEqual(record.response_status, 200)
        self.assertEqual(record.response_body["task"]["id"], self.card.pk)

    def test_replay_after_task_moved_to_other_team_is_404(self):
        self.first_move()
        BacklogSubtask.objects.filter(pk=self.card.pk).update(team_id=OTHER_TEAM_ID)

        second = self.move_card(
            self.card, self.target, version=1, board_version=1, position=0, key=KEY
        )

        self.assertEqual((second.status_code, second.data["code"]), (404, "not_found"))
        self.assertNotIn(REPLAYED, second)
        record = V2IdempotencyKey.objects.get(user=self.admin, key=KEY)
        self.assertEqual(record.response_status, 200)

    def test_replay_after_task_deleted_is_404(self):
        self.first_move()
        BacklogSubtask.objects.filter(pk=self.card.pk).delete()

        second = self.move_card(
            self.card, self.target, version=1, board_version=1, position=0, key=KEY
        )

        self.assertEqual((second.status_code, second.data["code"]), (404, "not_found"))
        self.assertNotIn(REPLAYED, second)
        record = V2IdempotencyKey.objects.get(user=self.admin, key=KEY)
        self.assertEqual(record.response_status, 200)

    def test_replay_after_permission_loss_is_403_without_saved_body(self):
        """Ветка recheck «потеря права при сохранённом доступе»: у move can_edit совпадает
        с наличием роли, поэтому естественный отзыв права неотличим от отзыва доступа (404);
        ветка 403 проверяется подменой свежего контекста прав."""
        self.first_move()

        class Access:
            team_id = TEAM_ID

            def __init__(self, can_edit):
                self.can_edit = can_edit

        calls = {"n": 0}

        def flaky(user, team_id):
            calls["n"] += 1
            return Access(can_edit=(calls["n"] == 1))

        with patch("planner.v2.views.require_access", flaky):
            second = self.move_card(
                self.card, self.target, version=1, board_version=1, position=0, key=KEY
            )

        self.assertEqual((second.status_code, second.data["code"]), (403, "forbidden"))
        self.assertNotIn(REPLAYED, second)
        self.assertEqual(calls["n"], 2)
        record = V2IdempotencyKey.objects.get(user=self.admin, key=KEY)
        self.assertEqual(record.response_status, 200)

    def test_new_key_with_old_versions_gives_conflict_and_is_not_occupied(self):
        self.first_move()
        before = self.board_snapshot()

        second = self.move_card(
            self.card, self.source, version=1, board_version=1, key=OTHER_KEY
        )

        self.assertEqual((second.status_code, second.data["code"]), (409, "version_conflict"))
        current = second.data["current"]
        self.assertEqual((current["task"]["id"], current["task"]["version"], current["task"]["column_id"],
                          current["task"]["kanban_position"]), (self.card.pk, 2, self.target.pk, 0))
        self.assertEqual(current["board_version"], 2)
        self.assert_state(before)
        self.assertFalse(V2IdempotencyKey.objects.filter(key=OTHER_KEY).exists())

    def test_same_key_with_other_body_is_idempotency_conflict(self):
        self.first_move()
        before = self.board_snapshot()

        second = self.move_card(
            self.card, self.target, version=1, board_version=1, position=1, key=KEY
        )

        self.assertEqual((second.status_code, second.data["code"]), (409, "idempotency_conflict"))
        self.assert_state(before)
        record = V2IdempotencyKey.objects.get(user=self.admin, key=KEY)
        self.assertEqual(record.response_status, 200)


class CardMoveRaceBase(TransactionTestCase):
    """Сцена гонок Г6 на реальных блокировках PostgreSQL (ТЗ §2–3)."""

    serialized_rollback = True

    make_user = BacklogTestBase.make_user
    make_event = BacklogTestBase.make_event
    make_stage = BacklogTestBase.make_stage
    make_task = BacklogTestBase.make_task
    make_subtask = BacklogTestBase.make_subtask
    make_admin = BacklogTestBase.make_admin
    give_crm_role = BacklogTestBase.give_crm_role

    def setUp(self):
        BacklogTestBase.setUp(self)
        self.admin = self.make_admin()
        self.board = ensure_board(get_v2_access(self.admin, TEAM_ID))
        self.planned = KanbanColumn.objects.get(board=self.board, system_key="planned")
        self.in_progress = KanbanColumn.objects.get(board=self.board, system_key="in_progress")
        self.review = KanbanColumn.objects.get(board=self.board, system_key="review")
        self.stage = self.make_stage(title="Этап", position=0)
        self.block_a = self.make_task(self.stage, title="Блок А", position=0)
        self.block_b = self.make_task(self.stage, title="Блок Б", position=1)
        self.card_a = self.placed(self.block_a, self.in_progress, "Карточка А", 0)
        self.card_b = self.placed(self.block_b, self.review, "Карточка Б", 0)

    def placed(self, block, column, title, position):
        task = self.make_subtask(block, title=title, position=position)
        BacklogSubtask.objects.filter(pk=task.pk).update(
            on_kanban=True, kanban_column=column, kanban_position=position
        )
        task.refresh_from_db()
        return task

    def call(self, user, method, path, body=None):
        client = APIClient()  # свой клиент на каждый запрос: общий клиент не потокобезопасен
        client.force_authenticate(user)
        return getattr(client, method)(f"{BASE}{path}", body, format="json")

    def move_card(self, task, column, version, board_version, position=_MISSING, user=None):
        body = {"column_id": column.pk, "version": version, "board_version": board_version}
        if position is not _MISSING:
            body["position"] = position
        return self.call(
            user or self.admin, "post", f"/teams/{TEAM_ID}/kanban/cards/{task.pk}/move/", body
        )

    def complete(self, task, version, user=None):
        return self.call(user or self.admin, "post", f"/tasks/{task.pk}/complete/", {"version": version})

    def exclude(self, task, version, user=None):
        return self.call(
            user or self.admin, "patch", f"/tasks/{task.pk}/", {"on_kanban": False, "version": version}
        )

    def backlog_move(self, task, parent, version, user=None):
        return self.call(
            user or self.admin, "post", f"/tasks/{task.pk}/move/",
            {"parent_id": parent.pk, "position": 0, "version": version},
        )


@skipIf(connection.vendor != "postgresql", "нужны блокировки PostgreSQL; на SQLite FOR UPDATE — no-op")
class ConcurrentCardMoveRaceTests(CardMoveRaceBase):
    """Две записи с одной версией и встречные переносы карточек."""

    def test_same_card_same_version_second_gets_conflict_with_current(self):
        gate = Gate("move")
        with gate, patch.object(v2_services, "_capture_tasks", gate.wrap(v2_services._capture_tasks)):
            first = Job(lambda: self.move_card(self.card_a, self.review, 1, 1, 0), "move").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "перенос не дошёл до захвата задач")
            second = Job(lambda: self.move_card(self.card_a, self.planned, 1, 1, 0), "second").start()
            self.assertFalse(second.done.wait(BLOCKED_WINDOW), "второй перенос не должен обгонять первый")
            gate.open()
            first_response, second_response = first.wait(), second.wait()

        self.assertEqual(first_response.status_code, 200, first_response.data)
        self.assertEqual((second_response.status_code, second_response.data["code"]),
                         (409, "version_conflict"))
        current = second_response.data["current"]
        self.assertEqual(list(current), ["task", "board_version"])
        self.assertEqual((current["task"]["id"], current["task"]["version"], current["task"]["column_id"],
                          current["task"]["kanban_position"]), (self.card_a.pk, 2, self.review.pk, 0))
        self.assertEqual(current["board_version"], 2)
        moved = BacklogSubtask.objects.get(pk=self.card_a.pk)
        self.assertEqual((moved.kanban_column_id, moved.kanban_position, moved.version),
                         (self.review.pk, 0, 2))
        neighbor = BacklogSubtask.objects.get(pk=self.card_b.pk)
        self.assertEqual((neighbor.kanban_column_id, neighbor.kanban_position, neighbor.version),
                         (self.review.pk, 1, 2))
        self.in_progress.refresh_from_db()
        self.review.refresh_from_db()
        self.planned.refresh_from_db()
        self.board.refresh_from_db()
        self.assertEqual((self.in_progress.membership_version, self.review.membership_version,
                          self.planned.membership_version), (2, 2, 1))
        self.assertEqual(self.board.version, 2)
        self.assertEqual(first_response.data["board_version"], 2)

    def test_counter_moves_with_same_board_version_second_gets_conflict(self):
        gate = Gate("first")
        with gate, patch.object(v2_services, "_capture_tasks", gate.wrap(v2_services._capture_tasks)):
            first = Job(lambda: self.move_card(self.card_a, self.review, 1, 1), "first").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "первый перенос не дошёл до захвата задач")
            second = Job(
                lambda: self.move_card(self.card_b, self.in_progress, 1, 1), "second"
            ).start()
            self.assertFalse(second.done.wait(BLOCKED_WINDOW), "встречный перенос не должен обгонять первый")
            gate.open()
            first_response, second_response = first.wait(), second.wait()

        self.assertEqual(first_response.status_code, 200, first_response.data)
        self.assertEqual((second_response.status_code, second_response.data["code"]),
                         (409, "version_conflict"))
        # Встречный перенос не изменил card_b, но board_version уже новая.
        current = second_response.data["current"]
        self.assertEqual((current["task"]["id"], current["task"]["version"], current["task"]["column_id"],
                          current["task"]["kanban_position"]), (self.card_b.pk, 1, self.review.pk, 0))
        self.assertEqual(current["board_version"], 2)
        first_card = BacklogSubtask.objects.get(pk=self.card_a.pk)
        self.assertEqual((first_card.kanban_column_id, first_card.kanban_position, first_card.version),
                         (self.review.pk, 1, 2))
        second_card = BacklogSubtask.objects.get(pk=self.card_b.pk)
        self.assertEqual((second_card.kanban_column_id, second_card.kanban_position, second_card.version),
                         (self.review.pk, 0, 1))
        self.in_progress.refresh_from_db()
        self.review.refresh_from_db()
        self.board.refresh_from_db()
        self.assertEqual((self.in_progress.membership_version, self.review.membership_version), (2, 2))
        self.assertEqual(self.board.version, 2)


@skipIf(connection.vendor != "postgresql", "нужны блокировки PostgreSQL; на SQLite FOR UPDATE — no-op")
class MoveAgainstBacklogRaceTests(CardMoveRaceBase):
    """Перенос карточки против завершения, исключения и перемещения в бэклоге."""

    def test_move_holds_locks_complete_waits_and_gets_conflict(self):
        gate = Gate("move")
        with gate, patch.object(v2_services, "_capture_tasks", gate.wrap(v2_services._capture_tasks)):
            moved = Job(lambda: self.move_card(self.card_a, self.review, 1, 1, 0), "move").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "перенос не дошёл до захвата задач")
            completed = Job(lambda: self.complete(self.card_a, 1), "complete").start()
            self.assertFalse(completed.done.wait(BLOCKED_WINDOW), "завершение не должно обгонять перенос")
            gate.open()
            move_response, complete_response = moved.wait(), completed.wait()

        self.assertEqual(move_response.status_code, 200, move_response.data)
        self.assertEqual((complete_response.status_code, complete_response.data["code"]),
                         (409, "version_conflict"))
        self.assertEqual(complete_response.data["current"]["version"], 2)
        stored = BacklogSubtask.objects.get(pk=self.card_a.pk)
        self.assertEqual((stored.status, stored.on_kanban, stored.kanban_column_id,
                          stored.kanban_position, stored.version),
                         (BacklogStatus.NEW, True, self.review.pk, 0, 2))

    def test_complete_holds_locks_move_waits_and_gets_conflict(self):
        gate = Gate("complete")
        with gate, patch.object(v2_services, "_capture_tasks", gate.wrap(v2_services._capture_tasks)):
            completed = Job(lambda: self.complete(self.card_a, 1), "complete").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "завершение не дошло до захвата задач")
            moved = Job(lambda: self.move_card(self.card_a, self.review, 1, 1, 0), "move").start()
            self.assertFalse(moved.done.wait(BLOCKED_WINDOW), "перенос не должен обгонять завершение")
            gate.open()
            complete_response, move_response = completed.wait(), moved.wait()

        self.assertEqual(complete_response.status_code, 200, complete_response.data)
        self.assertEqual((move_response.status_code, move_response.data["code"]),
                         (409, "version_conflict"))
        current = move_response.data["current"]
        self.assertEqual(current["board_version"], 2)
        self.assertEqual((current["task"]["id"], current["task"]["version"], current["task"]["status"]["type"]),
                         (self.card_a.pk, 2, "completed"))
        stored = BacklogSubtask.objects.get(pk=self.card_a.pk)
        self.assertEqual((stored.status, stored.on_kanban, stored.kanban_column_id,
                          stored.kanban_position, stored.version),
                         (BacklogStatus.DONE, False, None, None, 2))

    def test_move_holds_locks_exclude_waits_and_gets_conflict(self):
        gate = Gate("move")
        with gate, patch.object(v2_services, "_capture_tasks", gate.wrap(v2_services._capture_tasks)):
            moved = Job(lambda: self.move_card(self.card_a, self.review, 1, 1, 0), "move").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "перенос не дошёл до захвата задач")
            excluded = Job(lambda: self.exclude(self.card_a, 1), "exclude").start()
            self.assertFalse(excluded.done.wait(BLOCKED_WINDOW), "исключение не должно обгонять перенос")
            gate.open()
            move_response, exclude_response = moved.wait(), excluded.wait()

        self.assertEqual(move_response.status_code, 200, move_response.data)
        self.assertEqual((exclude_response.status_code, exclude_response.data["code"]),
                         (409, "version_conflict"))
        self.assertEqual(exclude_response.data["current"]["version"], 2)
        stored = BacklogSubtask.objects.get(pk=self.card_a.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (True, self.review.pk, 0, 2))

    def test_exclude_holds_locks_move_waits_and_gets_conflict(self):
        gate = Gate("exclude")
        with gate, patch.object(v2_services, "_capture_tasks", gate.wrap(v2_services._capture_tasks)):
            excluded = Job(lambda: self.exclude(self.card_a, 1), "exclude").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "исключение не дошло до захвата задач")
            moved = Job(lambda: self.move_card(self.card_a, self.review, 1, 1, 0), "move").start()
            self.assertFalse(moved.done.wait(BLOCKED_WINDOW), "перенос не должен обгонять исключение")
            gate.open()
            exclude_response, move_response = excluded.wait(), moved.wait()

        self.assertEqual(exclude_response.status_code, 200, exclude_response.data)
        self.assertEqual((move_response.status_code, move_response.data["code"]),
                         (409, "version_conflict"))
        current = move_response.data["current"]
        self.assertEqual(current["board_version"], 2)
        self.assertEqual((current["task"]["version"], current["task"]["on_kanban"],
                          current["task"]["column_id"]), (2, False, None))
        stored = BacklogSubtask.objects.get(pk=self.card_a.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (False, None, None, 2))

    def test_backlog_move_holds_locks_card_move_waits_and_gets_conflict(self):
        gate = Gate("backlog")
        with gate, patch.object(v2_services, "_check_version", gate.wrap(v2_services._check_version)):
            backlog = Job(lambda: self.backlog_move(self.card_a, self.block_b, 1), "backlog").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "перенос в бэклоге не дошёл до проверки версии")
            card_move = Job(
                lambda: self.move_card(self.card_a, self.review, 1, 1, 0), "card_move"
            ).start()
            self.assertFalse(card_move.done.wait(BLOCKED_WINDOW), "перенос карточки не должен обгонять бэклог")
            gate.open()
            backlog_response, move_response = backlog.wait(), card_move.wait()

        self.assertEqual(backlog_response.status_code, 200, backlog_response.data)
        self.assertEqual((move_response.status_code, move_response.data["code"]),
                         (409, "version_conflict"))
        current = move_response.data["current"]
        self.assertEqual(current["board_version"], 1)
        self.assertEqual((current["task"]["id"], current["task"]["version"], current["task"]["block_id"],
                          current["task"]["column_id"], current["task"]["kanban_position"]),
                         (self.card_a.pk, 2, self.block_b.pk, self.in_progress.pk, 0))
        stored = BacklogSubtask.objects.get(pk=self.card_a.pk)
        self.assertEqual((stored.task_id, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (self.block_b.pk, self.in_progress.pk, 0, 2))
        self.board.refresh_from_db()
        self.assertEqual(self.board.version, 1)

    def test_card_move_holds_locks_backlog_move_waits_and_gets_conflict(self):
        gate = Gate("card_move")
        with gate, patch.object(v2_services, "_capture_tasks", gate.wrap(v2_services._capture_tasks)):
            card_move = Job(
                lambda: self.move_card(self.card_a, self.review, 1, 1, 0), "card_move"
            ).start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "перенос карточки не дошёл до захвата задач")
            backlog = Job(lambda: self.backlog_move(self.card_a, self.block_b, 1), "backlog").start()
            self.assertFalse(backlog.done.wait(BLOCKED_WINDOW), "перенос в бэклоге не должен обгонять карточку")
            gate.open()
            move_response, backlog_response = card_move.wait(), backlog.wait()

        self.assertEqual(move_response.status_code, 200, move_response.data)
        self.assertEqual((backlog_response.status_code, backlog_response.data["code"]),
                         (409, "version_conflict"))
        self.assertEqual((backlog_response.data["current"]["id"],
                          backlog_response.data["current"]["version"],
                          backlog_response.data["current"]["column_id"]),
                         (self.card_a.pk, 2, self.review.pk))
        stored = BacklogSubtask.objects.get(pk=self.card_a.pk)
        self.assertEqual((stored.task_id, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (self.block_a.pk, self.review.pk, 0, 2))
