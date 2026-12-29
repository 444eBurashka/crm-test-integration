"""Канбан, шаг Г5: связь доски с бэклогом — создание с флагом, включение/исключение,
завершение и удаление (ТЗ Г5; контракт §5, §8, §13.3–13.6).

Проверяются: согласованность POST/PATCH/complete/DELETE с tree, details и GET доски;
состав, плотные позиции и версии (доска, membership_version, карточки); повтор флага
без изменений; завершение (права, повтор и invalid_state, сохранённый replay);
переходные данные; откат после частичной записи; изоляция и отзыв прав; контракт.
"""

import threading
from unittest import skipIf
from unittest.mock import patch

from django.db import connection
from django.db.models import Q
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
from planner.tests_v2_kanban_columns import KanbanColumnsTestBase
from planner.tests_v2_move_race import BLOCKED_WINDOW, JOIN_TIMEOUT, Gate, Job, rendezvous
from planner.tests_v2_read_api import BASE
from planner.v2 import services as v2_services
from planner.v2 import views as v2_views
from planner.v2.access import get_v2_access
from planner.v2.models import V2IdempotencyKey
from planner.v2.services import column_title_key
from users.models import CRMRole, ROLE_ADMIN

KEY = "6f1c1d7e-0a52-4a7e-9d55-0d3c3a7a7d11"
OTHER_KEY = "0b9e5f3a-6a43-4c53-8d0c-2f4f6b1f9c22"
REPLAYED = "Idempotency-Replayed"


class KanbanBacklogBase(KanbanColumnsTestBase):
    """Доска Г2 с системными столбцами и блоком с задачами; помощники размещения и снимков."""

    def setUp(self):
        super().setUp()
        self.block = self.make_task(self.make_stage(), title="Блок")

    def create_task(self, block, body, user=None, key=None):
        self.client.force_authenticate(user if user is not None else self.admin)
        headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        return self.client.post(f"{BASE}/blocks/{block.id}/tasks/", body, format="json", **headers)

    def flag(self, task, body, user=None):
        self.client.force_authenticate(user if user is not None else self.admin)
        return self.client.patch(f"{BASE}/tasks/{task.id}/", body, format="json")

    def complete(self, task, version, user=None, key=None):
        self.client.force_authenticate(user if user is not None else self.admin)
        headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        return self.client.post(f"{BASE}/tasks/{task.id}/complete/", {"version": version}, format="json", **headers)

    def delete(self, task, version=None, user=None):
        self.client.force_authenticate(user if user is not None else self.admin)
        query = f"?version={version}" if version is not None else ""
        return self.client.delete(f"{BASE}/tasks/{task.id}/{query}")

    def tree(self):
        self.client.force_authenticate(self.admin)
        return self.client.get(f"{BASE}/teams/{TEAM_ID}/tree/").data

    def tasks_of(self, column):
        return list(
            BacklogSubtask.objects.filter(kanban_column=column).order_by("kanban_position", "id")
        )

    def board_snapshot(self):
        """(версия доски, {столбец: (version, membership_version)}, {карточка: (позиция, версия)})."""
        board = KanbanBoard.objects.get(pk=self.board.pk)
        columns = {
            column.pk: (column.version, column.membership_version)
            for column in KanbanColumn.objects.filter(board=self.board)
        }
        cards = {}
        for column in columns:
            for card in self.tasks_of(KanbanColumn.objects.get(pk=column)):
                cards[card.pk] = (card.kanban_position, card.version)
        return board.version, columns, cards

    def assert_state(self, before):
        self.assertEqual(self.board_snapshot(), before)


class CreatePlacementTests(KanbanBacklogBase):
    def test_without_flag_is_new_off_board_and_creates_no_board(self):
        KanbanBoard.objects.all().delete()

        response = self.create_task(self.block, {"title": "Задача"})

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(
            (response.data["on_kanban"], response.data["column_id"], response.data["kanban_position"],
             response.data["status"], response.data["version"]),
            (False, None, None, {"type": "new", "column_id": None, "title": "Новая задача"}, 1),
        )
        self.assertEqual(KanbanBoard.objects.count(), 0)
        node = self.tree()["stages"][0]["blocks"][0]["tasks"][0]
        self.assertEqual((node["on_kanban"], node["column_id"]), (False, None))

    def test_with_false_is_off_board(self):
        KanbanBoard.objects.all().delete()  # в setUp база уже создана

        response = self.create_task(self.block, {"title": "Задача", "on_kanban": False})

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual((response.data["on_kanban"], response.data["status"]["type"]), (False, "new"))
        self.assertEqual(KanbanBoard.objects.count(), 0)

    def test_with_true_lands_last_in_planned_with_versions(self):
        first = self.create_task(self.block, {"title": "Первая", "on_kanban": True})
        second = self.create_task(self.block, {"title": "Вторая", "on_kanban": True})

        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.board.refresh_from_db()
        planned = KanbanColumn.objects.get(board=self.board, system_key="planned")
        for index, response in enumerate((first, second)):
            data = response.data
            self.assertEqual((data["version"], data["column_id"], data["kanban_position"]), (1, planned.id, index))
            self.assertEqual(data["status"], {"type": "column", "column_id": planned.id, "title": "Запланировано"})
        self.assertEqual((self.board.version, planned.version, planned.membership_version), (3, 1, 3))
        board = self.get_board()
        target = next(item for item in board["columns"] if item["id"] == planned.id)
        self.assertEqual([card["position"] for card in target["cards"]], [0, 1])
        self.assertEqual([item["kanban_position"] for item in self.tree()["stages"][0]["blocks"][0]["tasks"]], [0, 1])

    def test_with_true_in_completed_block_is_parent_completed_without_board(self):
        done = self.make_subtask(self.block, title="Готовая")  # статус блока вычисляется по задачам
        done.status = BacklogStatus.DONE
        done.save()
        KanbanBoard.objects.all().delete()

        response = self.create_task(self.block, {"title": "Задача", "on_kanban": True})

        self.assertEqual((response.status_code, response.data["code"]), (409, "parent_completed"))
        self.assertEqual(KanbanBoard.objects.count(), 0)  # откат убрал и доску


class FlagToggleTests(KanbanBacklogBase):
    def test_enable_off_board_appends_once_and_repeat_does_not_change(self):
        task = self.make_subtask(self.block, title="Задача")
        planned = KanbanColumn.objects.get(board=self.board, system_key="planned")

        first = self.flag(task, {"on_kanban": True, "version": 1})
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual((first.data["version"], first.data["column_id"], first.data["kanban_position"]),
                         (2, planned.id, 0))
        self.assertEqual((self.board_snapshot()[0], KanbanColumn.objects.get(pk=planned.pk).membership_version),
                         (2, 2))

        before = self.board_snapshot()
        second = self.flag(task, {"on_kanban": True, "version": 2})

        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["version"], 2)  # повтор true — не изменение
        self.assert_state(before)

    def test_repeat_true_in_user_column_keeps_place(self):
        column = self.user_column("Ревью")
        task = self.make_card(column, title="Карточка")
        before = self.board_snapshot()

        response = self.flag(task, {"on_kanban": True, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data["version"], response.data["column_id"], response.data["kanban_position"]),
                         (1, column.id, 0))
        self.assert_state(before)

    def test_disable_from_middle_compacts_and_bumps_only_neighbours(self):
        column = self.user_column("Ревью")
        left = self.make_card(column, title="Левая", position=0)
        middle = self.make_card(column, title="Средняя", position=1)
        right = self.make_card(column, title="Правая", position=2)
        right_version = right.version

        response = self.flag(middle, {"on_kanban": False, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data["on_kanban"], response.data["column_id"], response.data["status"]["type"]),
                         (False, None, "new"))
        stored = self.tasks_of(column)
        self.assertEqual([(item.pk, item.kanban_position, item.version) for item in stored],
                         [(left.pk, 0, left.version), (right.pk, 1, right_version + 1)])
        column.refresh_from_db()
        self.assertEqual((column.version, column.membership_version, self.board_snapshot()[0]), (1, 2, 2))

    def test_disable_keeps_works_comments_parent_and_position(self):
        column = self.user_column("Ревью")
        task = self.make_card(column, title="Карточка")
        work = BacklogWorkItem.objects.create(subtask=task, title="Работа")
        comment = BacklogComment.objects.create(subtask=task, author=self.member, text="Комментарий")
        parent_id, position = task.task_id, task.position

        self.flag(task, {"on_kanban": False, "version": 1})

        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.task_id, stored.position), (parent_id, position))
        self.assertEqual((BacklogWorkItem.objects.get(pk=work.pk).subtask_id,
                          BacklogComment.objects.get(pk=comment.pk).subtask_id), (task.pk, task.pk))
        self.assertEqual(stored.status, BacklogStatus.NEW)

    def test_enable_done_is_invalid_state_and_rolls_back_fields(self):
        task = self.make_subtask(self.block, title="Задача")
        task.status = BacklogStatus.DONE
        task.save()
        before = self.board_snapshot()

        response = self.flag(task, {"on_kanban": True, "title": "Х", "version": 1})

        self.assertEqual((response.status_code, response.data["code"]), (409, "invalid_state"))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.title, stored.on_kanban, stored.version), ("Задача", False, 1))
        self.assert_state(before)

    def test_bad_date_rolls_back_flag_and_board(self):
        task = self.make_subtask(self.block, title="Задача")
        KanbanBoard.objects.all().delete()

        response = self.flag(
            task, {"on_kanban": True, "start_date": "2026-11-10", "end_date": "2026-11-01", "version": 1}
        )

        self.assertEqual(response.status_code, 400, response.data)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id), (False, None))
        self.assertEqual(KanbanBoard.objects.count(), 0)  # доска не осталась после отката

    def test_done_with_false_keeps_completed_and_cleans_transition(self):
        column = self.user_column("Ревью")
        task = self.make_card(column, title="Карточка")
        task.status = BacklogStatus.DONE  # переходные данные: done с размещением
        task.save()
        before = self.board_snapshot()

        response = self.flag(task, {"on_kanban": False, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], {"type": "completed", "column_id": None, "title": "Завершена"})
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.status, stored.on_kanban, stored.kanban_column_id, stored.kanban_position),
                         (BacklogStatus.DONE, False, None, None))
        self.assertNotEqual(self.board_snapshot(), before)  # состав физически изменился

    def test_flag_without_column_true_places_in_planned(self):
        task = self.make_subtask(self.block, title="Задача")
        task.on_kanban = True  # переходные данные: флаг без столбца
        task.save()
        planned = KanbanColumn.objects.get(board=self.board, system_key="planned")

        response = self.flag(task, {"on_kanban": True, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data["column_id"], response.data["kanban_position"]), (planned.id, 0))
        planned.refresh_from_db()
        self.assertEqual(planned.membership_version, 2)


class CompleteTests(KanbanBacklogBase):
    def test_complete_off_board_does_not_create_board(self):
        task = self.make_subtask(self.block, title="Задача")
        KanbanBoard.objects.all().delete()

        response = self.complete(task, 1)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], {"type": "completed", "column_id": None, "title": "Завершена"})
        self.assertEqual(response.data["version"], 2)
        self.assertEqual(KanbanBoard.objects.count(), 0)

    def test_complete_removes_card_and_compacts_each_column_type(self):
        user_column = self.user_column("Ревью")
        for column in (self.planned, self.in_progress, self.review, user_column):
            with self.subTest(column=column.system_key or column.title):
                first = self.make_card(column, title="Первая", position=0)
                second = self.make_card(column, title="Вторая", position=1)
                fresh = KanbanColumn.objects.get(pk=column.pk)
                membership, board_version = fresh.membership_version, self.board_snapshot()[0]

                response = self.complete(first, 1)

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual((response.data["on_kanban"], response.data["column_id"]), (False, None))
                stored = self.tasks_of(column)
                self.assertEqual([(item.pk, item.kanban_position, item.version) for item in stored],
                                 [(second.pk, 0, second.version + 1)])
                fresh = KanbanColumn.objects.get(pk=column.pk)
                self.assertEqual((fresh.membership_version, self.board_snapshot()[0]),
                                 (membership + 1, board_version + 1))
                BacklogSubtask.objects.filter(pk__in=[first.pk, second.pk]).delete()
                KanbanColumn.objects.filter(pk=column.pk).update(version=1, membership_version=1)
                KanbanBoard.objects.filter(pk=self.board.pk).update(version=1)

    def test_unfinished_works_keep_marks(self):
        task = self.make_card(self.in_progress, title="Карточка")
        BacklogWorkItem.objects.create(subtask=task, title="Готово", is_done=True)
        BacklogWorkItem.objects.create(subtask=task, title="Не готово", is_done=False)

        self.complete(task, 1)

        marks = list(
            BacklogWorkItem.objects.filter(subtask=task).order_by("position").values_list("title", "is_done")
        )
        self.assertEqual(marks, [("Готово", True), ("Не готово", False)])

    def test_complete_by_executor_curator_admin_member_403(self):
        column = self.user_column("Ревью")
        cases = ((self.member2, 200), (self.curator, 200), (self.admin, 200), (self.member, 403))
        for user, expected in cases:
            with self.subTest(user=user.username):
                task = self.make_card(column, title="Карточка")
                response = self.complete(task, 1, user=user)
                self.assertEqual(response.status_code, expected, response.data)
                if expected == 403:
                    stored = BacklogSubtask.objects.get(pk=task.pk)
                    self.assertEqual((stored.status, stored.on_kanban), (BacklogStatus.NEW, True))
                task.delete()

    def test_replay_returns_saved_200_without_state_change(self):
        task = self.make_card(self.in_progress, title="Карточка")

        first = self.complete(task, 1, key=KEY)
        second = self.complete(task, 1, key=KEY)

        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual((second[REPLAYED], second.data), ("true", first.data))
        self.assertEqual(BacklogSubtask.objects.get(pk=task.pk).version, 2)  # состояние не менялось повторно

    def test_new_action_after_complete_gives_invalid_state_and_stale_version_conflict(self):
        task = self.make_card(self.in_progress, title="Карточка")
        self.complete(task, 1)

        current = self.complete(task, 2)
        stale = self.complete(task, 1)

        self.assertEqual((current.status_code, current.data["code"]), (409, "invalid_state"))
        self.assertEqual((stale.status_code, stale.data["code"]), (409, "version_conflict"))

    def test_key_conflict_does_not_change_data(self):
        task = self.make_card(self.in_progress, title="Карточка")
        self.complete(task, 1, key=KEY)
        before = self.board_snapshot()

        response = self.complete(task, 1, key=OTHER_KEY)

        # Другой ключ — новое действие: состояние done и устаревшая версия дают version_conflict.
        self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"))
        self.assert_state(before)


class DeleteTests(KanbanBacklogBase):
    def test_delete_placed_task_compacts_column(self):
        column = self.user_column("Ревью")
        left = self.make_card(column, title="Левая", position=0)
        middle = self.make_card(column, title="Средняя", position=1)
        right = self.make_card(column, title="Правая", position=2)
        right_version = right.version

        response = self.delete(middle, 1)

        self.assertEqual(response.status_code, 204, response.data)
        stored = self.tasks_of(column)
        self.assertEqual([(item.pk, item.kanban_position, item.version) for item in stored],
                         [(left.pk, 0, left.version), (right.pk, 1, right_version + 1)])
        column.refresh_from_db()
        self.assertEqual((column.membership_version, self.board_snapshot()[0]), (2, 2))

    def test_delete_off_board_task_does_not_create_board(self):
        task = self.make_subtask(self.block, title="Задача")
        KanbanBoard.objects.all().delete()

        response = self.delete(task, 1)

        self.assertEqual(response.status_code, 204, response.data)
        self.assertEqual(KanbanBoard.objects.count(), 0)

    def test_forbidden_delete_changes_nothing(self):
        column = self.user_column("Ревью")
        task = self.make_card(column, title="Карточка")
        before = self.board_snapshot()

        response = self.delete(task, 1, user=self.member)

        self.assertEqual((response.status_code, response.data["code"]), (403, "forbidden"))
        self.assert_state(before)
        self.assertEqual(BacklogSubtask.objects.filter(pk=task.pk).count(), 1)

    def test_foreign_task_is_404(self):
        foreign_block = self.make_task(self.make_stage(team_id=OTHER_TEAM_ID), title="Чужой блок")
        foreign = self.make_subtask(foreign_block, title="Чужая")

        for response in (self.flag(foreign, {"on_kanban": False, "version": 1}, user=self.leader),
                         self.complete(foreign, 1, user=self.leader),
                         self.delete(foreign, 1, user=self.leader)):
            self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))


class FailureRollbackTests(KanbanBacklogBase):
    def test_exception_after_partial_write_rolls_back_everything(self):
        column = self.user_column("Ревью")
        left = self.make_card(column, title="Левая", position=0)
        middle = self.make_card(column, title="Средняя", position=1)
        right = self.make_card(column, title="Правая", position=2)
        before = self.board_snapshot()

        with patch("planner.v2.services._bump", side_effect=RuntimeError("сбой после записи")):
            response = self.flag(middle, {"on_kanban": False, "version": 1})

        self.assertEqual((response.status_code, response.data["code"]), (500, "server_error"))
        self.assert_state(before)  # задача, состав, порядок и версии откатились
        stored = BacklogSubtask.objects.get(pk=middle.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position),
                         (True, column.pk, 1))
        self.assertEqual(BacklogSubtask.objects.get(pk=right.pk).kanban_position, 2)
        self.assertEqual(BacklogSubtask.objects.get(pk=right.pk).version, right.version)
        self.assertEqual(BacklogSubtask.objects.filter(pk=left.pk).count(), 1)


class AccessRevocationTests(KanbanBacklogBase):
    def late_revocation(self):
        """Полный отзыв доступа к команде после блокировок (подмена `get_v2_access` в services)."""
        return patch.object(v2_services, "get_v2_access", lambda user, team_id: None)

    def test_full_revocation_gives_404_and_changes_nothing(self):
        column = self.user_column("Ревью")
        task = self.make_card(column, title="Карточка")
        before = self.board_snapshot()

        with self.late_revocation():
            patched = self.flag(task, {"on_kanban": False, "version": 1})
            completed = self.complete(task, 1)
            deleted = self.delete(task, 1)

        for response in (patched, completed, deleted):
            self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"), response.data)
        self.assert_state(before)
        self.assertEqual(BacklogSubtask.objects.filter(pk=task.pk).count(), 1)

    def test_member_without_right_to_complete_gets_403(self):
        task = self.make_card(self.in_progress, title="Карточка")
        before = self.board_snapshot()

        response = self.complete(task, 1, user=self.member)

        self.assertEqual((response.status_code, response.data["code"]), (403, "forbidden"))
        self.assert_state(before)


class ParentStatusTests(KanbanBacklogBase):
    def test_last_completion_shows_completed_block_in_tree(self):
        first = self.make_subtask(self.block, title="Первая")
        second = self.make_subtask(self.block, title="Вторая", position=1)

        self.complete(first, 1)
        self.assertEqual(self.tree()["stages"][0]["blocks"][0]["status"], "in_progress")

        second_response = self.complete(second, 1)

        self.assertEqual(second_response.status_code, 200, second_response.data)
        tasks = self.tree()["stages"][0]["blocks"][0]
        self.assertEqual([item["status"]["type"] for item in tasks["tasks"]], ["completed", "completed"])
        self.assertEqual(tasks["status"], "completed")


class ContractCompatTests(KanbanBacklogBase):
    def test_swagger_documents_on_kanban_for_create_and_patch(self):
        self.client.force_authenticate(self.admin)
        swagger = self.client.get("/swagger.json")
        definitions = swagger.json()["definitions"]

        self.assertEqual(swagger.status_code, 200)
        self.assertIn("on_kanban", definitions["V2TaskInput"]["properties"])
        self.assertIn("on_kanban", definitions["V2TaskUpdateInput"]["properties"])

    def test_response_shapes_are_unchanged(self):
        from planner.tests_v2_contract import TASK_KEYS

        created = self.create_task(self.block, {"title": "Задача", "on_kanban": True})
        self.assertEqual(list(created.data), TASK_KEYS)

        task = BacklogSubtask.objects.get(pk=created.data["id"])
        patched = self.flag(task, {"title": "Другое", "version": 1})
        self.assertEqual(list(patched.data), TASK_KEYS)


class LockedTaskRowTests(KanbanBacklogBase):
    """Г5-01: захватывается только строка задач; nullable-связь читается без блокировки."""

    def test_capture_targets_only_task_rows(self):
        placed = self.make_card(self.in_progress, title="На доске")
        off_board = self.make_subtask(self.block, title="Вне доски")

        # Функционально: захват и чтение работают для задач с размещением и без него.
        captured = v2_services._capture_tasks(Q(pk__in=[placed.pk, off_board.pk]))
        self.assertEqual([row.pk for row in captured], sorted((placed.pk, off_board.pk)))

        # Ветка PostgreSQL детерминированно проверяется на построении запроса:
        # of=("self",) — блокируются только строки задач, JOIN nullable-связи не блокируется;
        # набор упорядочен по PK до захвата, позиционный порядок — после, в памяти.
        with patch.object(v2_services, "BacklogSubtask") as fake_model:
            chain = fake_model.objects.filter.return_value.order_by.return_value
            chain.select_for_update.return_value.select_related.return_value = ["locked"]
            with patch.object(v2_services, "connection") as fake_connection:
                fake_connection.vendor = "postgresql"
                self.assertEqual(v2_services._capture_tasks("node"), ["locked"])
                fake_model.objects.filter.assert_called_once_with("node")
                fake_model.objects.filter.return_value.order_by.assert_called_once_with("pk")
                chain.select_for_update.assert_called_once_with(of=("self",))

        with patch.object(v2_services, "BacklogSubtask") as fake_model:
            chain = fake_model.objects.filter.return_value.order_by.return_value
            chain.select_for_update.return_value.select_related.return_value = ["locked"]
            with patch.object(v2_services, "connection") as fake_connection:
                fake_connection.vendor = "sqlite"
                self.assertEqual(v2_services._capture_tasks("node"), ["locked"])
                chain.select_for_update.assert_called_once_with()


class NoChangeOperationsTests(KanbanBacklogBase):
    """Г5-02: операции без фактического изменения не пишут в задачу и не трогают доску."""

    def test_false_without_board_writes_nothing(self):
        task = self.make_subtask(self.block, title="Задача")
        KanbanBoard.objects.all().delete()
        stored = BacklogSubtask.objects.get(pk=task.pk)
        version, updated = stored.version, stored.updated_at

        response = self.flag(task, {"on_kanban": False, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        fresh = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((fresh.version, fresh.updated_at, fresh.on_kanban), (version, updated, False))
        self.assertEqual(KanbanBoard.objects.count(), 0)

    def test_transition_flag_clear_bumps_task_once_without_composition(self):
        task = self.make_subtask(self.block, title="Задача")
        BacklogSubtask.objects.filter(pk=task.pk).update(on_kanban=True)  # переходные данные
        before = self.board_snapshot()

        response = self.flag(task, {"on_kanban": False, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        fresh = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((fresh.version, fresh.on_kanban, fresh.kanban_column_id, fresh.kanban_position),
                         (2, False, None, None))
        self.assert_state(before)  # состав и версии столбцов и доски не менялись

    def test_mixed_repeat_with_same_values_keeps_version_and_updated_at(self):
        column = self.user_column("Ревью")
        task = self.make_card(column, title="Карточка")
        stored = BacklogSubtask.objects.get(pk=task.pk)
        version, updated = stored.version, stored.updated_at
        before = self.board_snapshot()

        for body in ({"on_kanban": True, "version": 1},
                     {"on_kanban": True, "title": "Карточка", "description": "", "version": 1}):
            response = self.flag(task, body)
            self.assertEqual(response.status_code, 200, response.data)

        fresh = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((fresh.version, fresh.updated_at), (version, updated))
        self.assert_state(before)


class ForeignDataIsolationTests(KanbanBacklogBase):
    """Г5-03: уплотнение и поиск конца учитывают только задачи команды; NULL не участвует."""

    def test_null_position_of_foreign_card_ignored_when_appending(self):
        foreign_block = self.make_task(self.make_stage(team_id=OTHER_TEAM_ID), title="Чужой блок")
        foreign = self.make_subtask(foreign_block, title="Чужая")
        planned = KanbanColumn.objects.get(board=self.board, system_key="planned")
        # Повреждённая строка: чужая задача ссылается на столбец этой команды без позиции.
        BacklogSubtask.objects.filter(pk=foreign.pk).update(
            on_kanban=True, kanban_column=planned, kanban_position=None
        )

        response = self.create_task(self.block, {"title": "Своя", "on_kanban": True})

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["kanban_position"], 0)
        fresh = BacklogSubtask.objects.get(pk=foreign.pk)
        self.assertEqual((fresh.kanban_position, fresh.version), (None, 1))  # чужая карточка без изменений

    def test_compact_skips_foreign_card(self):
        column = self.user_column("Ревью")
        left = self.make_card(column, title="Левая", position=0)
        middle = self.make_card(column, title="Средняя", position=1)
        right = self.make_card(column, title="Правая", position=2)
        foreign_block = self.make_task(self.make_stage(team_id=OTHER_TEAM_ID), title="Чужой блок")
        foreign = self.make_subtask(foreign_block, title="Чужая")
        BacklogSubtask.objects.filter(pk=foreign.pk).update(kanban_column=column, kanban_position=7)

        self.flag(middle, {"on_kanban": False, "version": 1})

        positions = {card.pk: card.kanban_position for card in self.tasks_of(column)}
        versions = {card.pk: card.version for card in self.tasks_of(column)}
        self.assertEqual((positions[left.pk], positions[right.pk]), (0, 1))
        self.assertEqual(versions[right.pk], right.version + 1)
        self.assertEqual((positions[foreign.pk], versions[foreign.pk]), (7, 1))  # чужая не тронута
        column.refresh_from_db()
        self.assertEqual((column.membership_version, self.board_snapshot()[0]), (2, 2))

    def test_clearing_foreign_reference_touches_neither_team(self):
        other_board = KanbanBoard.objects.create(team_id=OTHER_TEAM_ID, version=1)
        other_column = KanbanColumn.objects.create(
            board=other_board, system_key=None, title="Чужой", title_key=column_title_key("Чужой"),
            color="#112233", position=0,
        )
        task = self.make_subtask(self.block, title="Своя")
        BacklogSubtask.objects.filter(pk=task.pk).update(
            on_kanban=True, kanban_column=other_column, kanban_position=3
        )
        before_other = (other_board.version, other_column.version, other_column.membership_version)
        before_own = self.board_snapshot()

        response = self.flag(task, {"on_kanban": False, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position),
                         (False, None, None))
        self.assertEqual(stored.version, 2)  # версия задачи выросла ровно один раз
        other_column.refresh_from_db()
        other_board.refresh_from_db()
        self.assertEqual((other_board.version, other_column.version, other_column.membership_version),
                         before_other)
        self.assert_state(before_own)


class StaleSnapshotTests(KanbanBacklogBase):
    """Г5-04: расхождение снимка с состоянием после блокировок — безопасный 409 без частичных записей."""

    def once_racer(self, mutate):
        """Подмена захвата: чужие изменения видны после снимка `pre`, но до проверок после блокировок."""
        original = v2_services._capture_tasks
        state = {"fired": False}

        def wrapper(node):
            if not state["fired"]:
                state["fired"] = True
                mutate()
            return original(node)

        return patch.object(v2_services, "_capture_tasks", wrapper)

    def test_parent_moved_between_read_and_lock_is_conflict(self):
        task = self.make_subtask(self.block, title="Задача")
        other_block = self.make_task(self.make_stage(), title="Другой блок")

        def mutate():
            BacklogSubtask.objects.filter(pk=task.pk).update(task=other_block)

        with self.once_racer(mutate):
            response = self.flag(task, {"title": "Новое", "version": 1})

        self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"))
        # Конфликт содержит актуальную задачу по обычному контракту v2 (Г5-07).
        self.assertEqual((response.data["current"]["id"], response.data["current"]["version"]), (task.pk, 1))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.title, stored.version), ("Задача", 1))

    def test_new_placement_between_read_and_lock_is_conflict_on_patch(self):
        task = self.make_subtask(self.block, title="Задача")
        planned = KanbanColumn.objects.get(board=self.board, system_key="planned")

        def mutate():
            BacklogSubtask.objects.filter(pk=task.pk).update(
                on_kanban=True, kanban_column=planned, kanban_position=0
            )

        with self.once_racer(mutate):
            response = self.flag(task, {"on_kanban": False, "version": 1})

        self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        # Частичных записей нет: подмена гонки выполняется в транзакции запроса и
        # откатывается вместе с 409 — задача возвращается в исходное состояние.
        self.assertEqual((stored.status, stored.version, stored.on_kanban, stored.kanban_position),
                         (BacklogStatus.NEW, 1, False, None))

    def test_new_placement_between_read_and_lock_is_conflict_on_complete(self):
        task = self.make_subtask(self.block, title="Задача")
        planned = KanbanColumn.objects.get(board=self.board, system_key="planned")

        def mutate():
            BacklogSubtask.objects.filter(pk=task.pk).update(
                on_kanban=True, kanban_column=planned, kanban_position=0
            )

        with self.once_racer(mutate):
            response = self.complete(task, 1)

        self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.status, stored.version), (BacklogStatus.NEW, 1))

    def test_new_placement_between_read_and_lock_is_conflict_on_delete(self):
        task = self.make_subtask(self.block, title="Задача")
        planned = KanbanColumn.objects.get(board=self.board, system_key="planned")

        def mutate():
            BacklogSubtask.objects.filter(pk=task.pk).update(
                on_kanban=True, kanban_column=planned, kanban_position=0
            )

        with self.once_racer(mutate):
            response = self.delete(task, 1)

        self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"))
        self.assertEqual(BacklogSubtask.objects.filter(pk=task.pk).count(), 1)


class ReplayRecheckTests(KanbanBacklogBase):
    """Г5-05: перед выдачей сохранённого ответа перечитываются задача и права."""

    def test_replay_after_full_revocation_is_404_without_saved_body(self):
        task = self.make_card(self.in_progress, title="Карточка")
        first = self.complete(task, 1, key=KEY)
        self.assertEqual(first.status_code, 200, first.data)
        real = v2_views.get_v2_access
        calls = {"n": 0}

        def flaky(user, team_id):
            # resolve получает доступ (вызов 1), recheck после ожидания ключа — нет (вызов 2).
            calls["n"] += 1
            return real(user, team_id) if calls["n"] == 1 else None

        with patch("planner.v2.views.get_v2_access", flaky):
            second = self.complete(task, 1, key=KEY)

        self.assertEqual((second.status_code, second.data["code"]), (404, "not_found"))
        self.assertNotIn(REPLAYED, second)
        self.assertEqual(calls["n"], 2)  # отказ произошёл именно в перечтении после ожидания ключа
        record = V2IdempotencyKey.objects.get(user=self.admin, key=KEY)
        self.assertEqual(record.response_status, 200)  # запись идемпотентности не изменилась
        self.assertEqual(record.response_body["id"], task.pk)

    def test_replay_after_executor_change_is_403_without_saved_body(self):
        task = self.make_card(self.in_progress, title="Карточка")
        first = self.complete(task, 1, user=self.member2, key=KEY)
        self.assertEqual(first.status_code, 200, first.data)
        BacklogSubtask.objects.filter(pk=task.pk).update(executor=self.member)  # исполнитель сменился

        second = self.complete(task, 1, user=self.member2, key=KEY)

        self.assertEqual((second.status_code, second.data["code"]), (403, "forbidden"))
        self.assertNotIn(REPLAYED, second)
        record = V2IdempotencyKey.objects.get(user=self.member2, key=KEY)
        self.assertEqual(record.response_status, 200)
        self.assertEqual(record.response_body["id"], task.pk)

    def test_exact_replay_still_returns_saved_200(self):
        task = self.make_card(self.in_progress, title="Карточка")
        first = self.complete(task, 1, key=KEY)

        second = self.complete(task, 1, key=KEY)

        self.assertEqual((second.status_code, second[REPLAYED], second.data), (200, "true", first.data))


class FreshRightsOrderingTests(KanbanBacklogBase):
    """Г5-07: после блокировок — доступ и право, затем снимок и версия; ответ по свежим правам."""

    def drop_from_team(self, user):
        """«Параллельный» отзыв доступа: пользователь исчезает из memberIds команды."""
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
        """Добавление пользователя в memberIds: после снятия CRM-роли он остаётся участником."""
        workspace = PlannerWorkspaceState.objects.get(pk=self.workspace.pk)
        teams = [dict(team) for team in workspace.teams]
        teams[0]["memberIds"] = list(teams[0]["memberIds"]) + [user.id]
        workspace.teams = teams
        workspace.save(update_fields=["teams"])

    def mid_request(self, mutate):
        """Состязание: изменения «другого пользователя» между снимком `pre` и проверками после блокировок."""
        original = v2_services._capture_tasks

        def racer(node):
            rows = original(node)
            mutate()
            return rows

        return patch.object(v2_services, "_capture_tasks", racer)

    def test_revoked_access_and_new_placement_give_404_before_conflict(self):
        task = self.make_card(self.in_progress, title="Карточка")
        planned = KanbanColumn.objects.get(board=self.board, system_key="planned")

        def mutate():
            self.drop_from_team(self.member)
            BacklogSubtask.objects.filter(pk=task.pk).update(
                on_kanban=True, kanban_column=planned, kanban_position=0
            )

        with self.mid_request(mutate):
            response = self.flag(task, {"on_kanban": False, "version": 99}, user=self.member)

        # Доступ проверяется первым: 404, а не 409 за снимок или устаревшую версию.
        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position, stored.version),
                         (True, self.in_progress.id, 0, 1))  # частичных записей нет

    def test_revoked_access_on_complete_beats_stale_version(self):
        task = self.make_card(self.in_progress, title="Карточка")

        with self.mid_request(lambda: self.drop_from_team(self.member2)):
            response = self.complete(task, 99, user=self.member2)  # member2 — исполнитель

        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.status, stored.version), (BacklogStatus.NEW, 1))

    def test_role_downgrade_during_allowed_patch_reports_fresh_permissions(self):
        task = self.make_subtask(self.block, title="Задача")
        self.add_to_team(self.admin)  # после снятия CRM-роли админ остаётся участником команды

        with self.mid_request(lambda: CRMRole.objects.filter(user=self.admin, role_type=ROLE_ADMIN).delete()):
            response = self.flag(task, {"title": "Новое", "version": 1}, user=self.admin)

        self.assertEqual(response.status_code, 200, response.data)
        # Ответ собран по обновлённому контексту прав: роль «участник» — can_delete исчезает.
        self.assertEqual(response.data["permissions"],
                         {"can_edit": True, "can_delete": False, "can_complete": False})
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.title, stored.version), ("Новое", 2))


class TransitionPlacementTests(KanbanBacklogBase):
    """Г5-06: явное включение с переходными данными и очистка одиночной позиции."""

    def test_enable_from_transition_planned_keeps_column_and_bumps_once(self):
        task = self.make_subtask(self.block, title="Задача")
        BacklogSubtask.objects.filter(pk=task.pk).update(
            on_kanban=False, kanban_column=self.planned, kanban_position=0
        )
        before = self.board_snapshot()

        response = self.flag(task, {"on_kanban": True, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position),
                         (True, self.planned.id, 0))  # столбец и позиция сохраняются
        self.assertEqual(stored.version, 2)  # изменение одно — версия выросла ровно один раз
        fresh = self.board_snapshot()
        self.assertEqual((fresh[0], fresh[1]), (before[0], before[1]))  # доска и столбцы не менялись

    def test_enable_from_other_column_compacts_previous_and_lands_last(self):
        first = self.make_card(self.review, title="Первая", position=0)
        task = self.make_card(self.review, title="Уходим", position=1)
        third = self.make_card(self.review, title="Третья", position=2)
        BacklogSubtask.objects.filter(pk=task.pk).update(on_kanban=False)  # переходные данные: столбец без флага
        lander = self.make_card(self.planned, title="В «Запланировано»", position=0)

        response = self.flag(task, {"on_kanban": True, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position),
                         (True, self.planned.id, 1))  # конец полного списка «Запланировано»
        self.assertEqual(stored.version, 2)  # версия задачи выросла ровно один раз
        self.assertEqual((BacklogSubtask.objects.get(pk=first.pk).kanban_position,
                          BacklogSubtask.objects.get(pk=first.pk).version), (0, 1))
        shifted = BacklogSubtask.objects.get(pk=third.pk)
        self.assertEqual((shifted.kanban_position, shifted.version), (1, 2))  # прежний столбец уплотнён
        self.assertEqual((lander.kanban_position, lander.version), (0, 1))
        self.review.refresh_from_db()
        self.planned.refresh_from_db()
        self.board.refresh_from_db()
        self.assertEqual((self.review.membership_version, self.planned.membership_version), (2, 2))
        self.assertEqual(self.board.version, 2)  # доска — один раз за PATCH, столбцы — по одному

    def test_disable_clears_lone_position_without_column(self):
        task = self.make_subtask(self.block, title="Задача")
        BacklogSubtask.objects.filter(pk=task.pk).update(on_kanban=True, kanban_position=4)  # переходные данные
        before = self.board_snapshot()

        response = self.flag(task, {"on_kanban": False, "version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.on_kanban, stored.kanban_column_id, stored.kanban_position),
                         (False, None, None))
        self.assertEqual(stored.version, 2)
        self.assert_state(before)  # ни состава, ни версий доски и столбцов

    def test_complete_clears_lone_position_without_column(self):
        task = self.make_subtask(self.block, title="Задача")
        BacklogSubtask.objects.filter(pk=task.pk).update(on_kanban=True, kanban_position=4)
        before = self.board_snapshot()

        response = self.complete(task, 1)

        self.assertEqual(response.status_code, 200, response.data)
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.status, stored.on_kanban, stored.kanban_column_id, stored.kanban_position),
                         (BacklogStatus.DONE, False, None, None))
        self.assertEqual(stored.version, 2)
        self.assert_state(before)


class MoveConflictTests(KanbanBacklogBase):
    """Г5-04: задача вышла из ранее выбранного набора строк — 409 с актуальной задачей,
    404 для удалённой или недоступной; порядок блокировок сохранён."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.admin)

    def row_exiter(self, mutate):
        """Состязание: между блокировкой блоков и захватом строк задачу переносит «другой запрос»."""
        original = v2_services._lock_blocks

        def racer(block_ids):
            blocks = original(block_ids)
            mutate()
            return blocks

        return patch.object(v2_services, "_lock_blocks", racer)

    def test_task_moved_out_of_row_set_gives_conflict_with_current(self):
        task = self.make_subtask(self.block, title="Задача")
        other_block = self.make_task(self.make_stage(), title="Другой блок")
        before = self.board_snapshot()

        with self.row_exiter(lambda: BacklogSubtask.objects.filter(pk=task.pk).update(task=other_block)):
            response = self.client.post(
                f"{BASE}/tasks/{task.id}/move/",
                {"parent_id": self.block.id, "position": 0, "version": 1}, format="json",
            )

        # Задача существует и доступна: 409 с актуальной задачей по обычному контракту v2
        # (прежде этот путь ошибочно давал 404). Мутация «соперника» откатывается вместе с 409.
        self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"))
        self.assertEqual((response.data["current"]["id"], response.data["current"]["version"]),
                         (task.id, 1))
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.task_id, stored.version), (self.block.id, 1))  # частичных записей нет
        self.assert_state(before)  # перенос в бэклоге доску не меняет

    def test_task_deleted_out_of_row_set_gives_404(self):
        task = self.make_subtask(self.block, title="Задача")

        with self.row_exiter(lambda: BacklogSubtask.objects.filter(pk=task.pk).delete()):
            response = self.client.post(
                f"{BASE}/tasks/{task.id}/move/",
                {"parent_id": self.block.id, "position": 0, "version": 1}, format="json",
            )

        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"))

    def test_task_of_other_team_out_of_row_set_gives_404(self):
        task = self.make_subtask(self.block, title="Задача")
        foreign_block = self.make_task(self.make_stage(team_id=OTHER_TEAM_ID), title="Чужой блок")

        def mutate():
            # «Другой запрос» перенёс задачу в чужую команду: из набора строк она вышла.
            BacklogSubtask.objects.filter(pk=task.pk).update(
                task=foreign_block, team_id=OTHER_TEAM_ID
            )

        with self.row_exiter(mutate):
            response = self.client.post(
                f"{BASE}/tasks/{task.id}/move/",
                {"parent_id": self.block.id, "position": 0, "version": 1}, format="json",
            )

        self.assertEqual(response.status_code, 404, response.data)
        self.assertEqual(response.data["code"], "not_found")
        stored = BacklogSubtask.objects.get(pk=task.pk)
        self.assertEqual((stored.team_id, stored.version), (TEAM_ID, 1))  # запрос ничего не писал


class KanbanRaceBase(TransactionTestCase):
    """Сцена гонок Г5 на реальных блокировках PostgreSQL; Job/Gate — из tests_v2_move_race."""

    serialized_rollback = True  # по той же причине, что в tests_v2_move_race: django_content_type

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
        self.board = v2_services.ensure_board(get_v2_access(self.admin, TEAM_ID))
        self.planned = KanbanColumn.objects.get(board=self.board, system_key="planned")
        self.stage = self.make_stage(title="Этап", position=0)
        self.block_a = self.make_task(self.stage, title="Блок А", position=0)
        self.block_b = self.make_task(self.stage, title="Блок Б", position=1)
        self.card_low = self.make_card("Низкая", position=0)  # меньший pk
        self.card_high = self.make_card("Высокая", position=1)
        self.mover = self.make_subtask(self.block_a, title="Переезд", position=2)

    def make_card(self, title, position):
        task = self.make_subtask(self.block_a, title=title, position=position)
        task.on_kanban, task.kanban_column, task.kanban_position = True, self.planned, position
        task.save()
        return task

    def call(self, user, method, path, body=None):
        client = APIClient()  # свой клиент на каждый запрос: общий клиент не потокобезопасен
        client.force_authenticate(user)
        return getattr(client, method)(f"{BASE}{path}", body, format="json")

    def exclude(self, task, version, user=None):
        return self.call(user or self.admin, "patch", f"/tasks/{task.id}/",
                         {"on_kanban": False, "version": version})

    def move(self, task, parent, version, user=None):
        return self.call(user or self.member, "post", f"/tasks/{task.id}/move/",
                         {"parent_id": parent.id, "position": 0, "version": version})

    def assert_final_state(self):
        """Порядок и версии соответствуют зафиксированным изменениям обоих запросов."""
        excluded = BacklogSubtask.objects.get(pk=self.card_low.pk)
        self.assertEqual((excluded.on_kanban, excluded.kanban_column_id, excluded.kanban_position),
                         (False, None, None))
        self.assertEqual(excluded.version, 2)  # исключение: задача изменена один раз
        kept = BacklogSubtask.objects.get(pk=self.card_high.pk)
        self.assertEqual((kept.kanban_position, kept.version), (0, 2))  # уплотнение после ухода соседки
        moved = BacklogSubtask.objects.get(pk=self.mover.pk)
        self.assertEqual((moved.task_id, moved.position, moved.version), (self.block_b.id, 0, 2))
        self.planned.refresh_from_db()
        self.board.refresh_from_db()
        self.assertEqual(self.planned.membership_version, 2)
        self.assertEqual(self.board.version, 2)


@skipIf(connection.vendor != "postgresql", "нужны блокировки PostgreSQL; на SQLite FOR UPDATE — no-op")
class ExcludeVersusMoveRaceTests(KanbanRaceBase):
    """Г5-04/Г5-06: исключение карточки и перенос задачи в другом блоке одновременно.

    Оба пути захватывают затронутые строки задач одним запросом по возрастанию PK после
    блокировок верхнего уровня (доска → столбцы → блок, блоки), поэтому встречные окна
    ожидания цикл не образуют: оба запроса завершаются без 500.
    """

    def test_exclude_holds_parent_move_waits_and_both_succeed(self):
        exclude_gate, move_gate = Gate("exclude"), Gate("move")
        with exclude_gate, move_gate, \
             patch.object(v2_services, "_capture_tasks", exclude_gate.wrap(v2_services._capture_tasks)), \
             patch.object(v2_services, "_lock_blocks", move_gate.wrap(v2_services._lock_blocks)):
            excluded = Job(lambda: self.exclude(self.card_low, 1), "exclude").start()
            self.assertTrue(exclude_gate.reached.wait(JOIN_TIMEOUT), "исключение не дошло до захвата")
            moved = Job(lambda: self.move(self.mover, self.block_b, 1), "move").start()
            self.assertTrue(move_gate.reached.wait(JOIN_TIMEOUT), "перенос не дошёл до блокировки блоков")
            move_gate.open()  # перенос встаёт в очередь на родительский блок, удерживаемый исключением
            self.assertFalse(moved.done.wait(BLOCKED_WINDOW), "перенос не должен обгонять исключение")
            exclude_gate.open()
            exclude_response, move_response = excluded.wait(), moved.wait()

        self.assertEqual(exclude_response.status_code, 200, exclude_response.data)
        self.assertEqual(move_response.status_code, 200, move_response.data)
        self.assertEqual(move_response.data["item"]["block_id"], self.block_b.id)
        self.assert_final_state()

    def test_move_holds_rows_exclude_waits_and_both_succeed(self):
        move_gate = Gate("move")
        with move_gate, patch.object(v2_services, "_check_version", move_gate.wrap(v2_services._check_version)):
            moved = Job(lambda: self.move(self.mover, self.block_b, 1), "move").start()
            self.assertTrue(move_gate.reached.wait(JOIN_TIMEOUT), "перенос не дошёл до проверки версии")
            excluded = Job(lambda: self.exclude(self.card_low, 1), "exclude").start()
            self.assertFalse(excluded.done.wait(BLOCKED_WINDOW), "исключение не должно обгонять перенос")
            move_gate.open()
            move_response, exclude_response = moved.wait(), excluded.wait()

        self.assertEqual(move_response.status_code, 200, move_response.data)
        self.assertEqual(move_response.data["item"]["block_id"], self.block_b.id)
        self.assertEqual(exclude_response.status_code, 200, exclude_response.data)
        self.assert_final_state()


@skipIf(connection.vendor != "postgresql", "нужны блокировки PostgreSQL; на SQLite FOR UPDATE — no-op")
class SameTaskMoveRaceTests(KanbanRaceBase):
    """Г5-04: два одновременных переноса одной задачи в разные родительские блоки.

    Задача захватывается одним запросом по PK вместе с остальными строками блоков; кто пришёл
    вторым, не находит её в ранее выбранном наборе строк: задача существует и доступна —
    409 `version_conflict` с актуальной задачей, без 500 и частичных записей.
    """

    def test_second_move_gets_conflict_with_actual_task(self):
        block_c = self.make_task(self.stage, title="Блок В", position=2)
        before_columns = self.planned.membership_version
        before_board = self.board.version

        with patch.object(v2_services, "_lock_blocks", rendezvous(2, v2_services._lock_blocks)):
            first = Job(lambda: self.move(self.mover, self.block_b, 1), "first").start()
            second = Job(lambda: self.move(self.mover, block_c, 1, user=self.member2), "second").start()
            responses = [first.wait(), second.wait()]

        winners = [response for response in responses if response.status_code == 200]
        losers = [response for response in responses if response.status_code == 409]
        self.assertEqual((len(winners), len(losers)), (1, 1), [response.data for response in responses])
        loser = losers[0]
        self.assertEqual(loser.data["code"], "version_conflict")
        # current — актуальная задача по обычному контракту v2.
        current = loser.data["current"]
        self.assertEqual((current["id"], current["version"]), (self.mover.id, 2))
        self.assertIn(current["block_id"], (self.block_b.id, block_c.id))
        moved = BacklogSubtask.objects.get(pk=self.mover.pk)
        self.assertEqual((moved.task_id, moved.position, moved.version),
                         (current["block_id"], 0, 2))
        # Остальные задачи не задеты; перенос в бэклоге доску не меняет.
        for card in (self.card_low, self.card_high):
            fresh = BacklogSubtask.objects.get(pk=card.pk)
            self.assertEqual((fresh.task_id, fresh.position, fresh.version),
                             (self.block_a.id, card.position, 1))
        self.planned.refresh_from_db()
        self.board.refresh_from_db()
        self.assertEqual((self.planned.membership_version, self.board.version),
                         (before_columns, before_board))
