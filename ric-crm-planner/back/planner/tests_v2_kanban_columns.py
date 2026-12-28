"""Канбан, шаг Г4: настройка столбцов — создание, переименование, перекраска, перестановка
(ТЗ Г4; контракт §13.1, §13.3, §13.6).

Проверяются: права и изоляция (401/403/404), валидация названия и цвета, защита
системных столбцов и позиции 0, дубликаты нормализованных названий, версии и
порядок отказов, плотная перенумерация без переноса карточек, идемпотентность
создания, согласованность ответов операций с GET доски.
"""

from unittest.mock import patch

from planner.backlog_test_utils import OTHER_TEAM_ID, TEAM_ID, BacklogTestBase
from planner.models import (
    BacklogSubtask,
    KanbanBoard,
    KanbanColumn,
    PlannerWorkspaceState,
)
from planner.v2 import services as v2_services
from planner.v2.access import get_v2_access
from planner.v2.services import column_title_key, ensure_board

BASE = "/api/planner/v2"
KANBAN = f"{BASE}/teams/{TEAM_ID}/kanban"
KEY = "6f1c1d7e-0a52-4a7e-9d55-0d3c3a7a7d11"
OTHER_KEY = "0b9e5f3a-6a43-4c53-8d0c-2f4f6b1f9c22"
REPLAYED = "Idempotency-Replayed"
COLUMN_KEYS = {"id", "system_key", "title", "color", "position", "version"}


class KanbanColumnsTestBase(BacklogTestBase):
    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        self.board = ensure_board(get_v2_access(self.admin, TEAM_ID))
        self.planned = KanbanColumn.objects.get(board=self.board, system_key="planned")
        self.in_progress = KanbanColumn.objects.get(board=self.board, system_key="in_progress")
        self.review = KanbanColumn.objects.get(board=self.board, system_key="review")

    # --- помощники -----------------------------------------------------------

    def create(self, body, user=None, team_id=TEAM_ID, key=None):
        self.client.force_authenticate(user if user is not None else self.admin)
        headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        return self.client.post(f"{BASE}/teams/{team_id}/kanban/columns/", body, format="json", **headers)

    def patch(self, column, body, user=None, team_id=TEAM_ID):
        self.client.force_authenticate(user if user is not None else self.admin)
        return self.client.patch(f"{BASE}/teams/{team_id}/kanban/columns/{column.id}/", body, format="json")

    def move(self, column, body, user=None, team_id=TEAM_ID):
        self.client.force_authenticate(user if user is not None else self.admin)
        return self.client.post(f"{BASE}/teams/{team_id}/kanban/columns/{column.id}/move/", body, format="json")

    def get_board(self, user=None, team_id=TEAM_ID):
        self.client.force_authenticate(user if user is not None else self.admin)
        response = self.client.get(f"{BASE}/teams/{team_id}/kanban/")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def user_column(self, title, color="#FFAA00", position=None):
        if position is None:
            position = KanbanColumn.objects.filter(board=self.board).count()
        return KanbanColumn.objects.create(
            board=self.board, system_key=None, title=title, title_key=column_title_key(title),
            color=color, position=position,
        )

    def make_card(self, column, title="Карточка", position=0):
        task = self.make_subtask(self.make_task(self.make_stage(), title="Блок"), title=title)
        task.on_kanban, task.kanban_column, task.kanban_position = True, column, position
        task.save()
        return task

    def snapshot(self):
        """(версия доски, {id: (position, version)}) — для проверок «ничего не изменилось»."""
        board = KanbanBoard.objects.get(pk=self.board.pk)
        columns = KanbanColumn.objects.filter(board=self.board)
        return board.version, {item.pk: (item.position, item.version) for item in columns}

    def assert_nothing_changed(self, before):
        self.assertEqual(self.snapshot(), before)


class ColumnCreateTests(KanbanColumnsTestBase):
    def test_curator_and_admin_create_last_with_versions(self):
        for user in (self.curator, self.admin):
            with self.subTest(user=user.username):
                response = self.create({"title": "Ревью фронта", "color": "#aabbcc", "board_version": 1}, user)

                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual(set(response.data), {"column", "board_version"})
                column = response.data["column"]
                self.assertEqual(set(column), COLUMN_KEYS)
                self.assertEqual(
                    (column["system_key"], column["title"], column["color"], column["position"], column["version"]),
                    (None, "Ревью фронта", "#AABBCC", 3, 1),
                )
                stored = KanbanColumn.objects.get(pk=column["id"])
                self.assertEqual((stored.version, stored.membership_version), (1, 1))
                self.assertEqual(response.data["board_version"], 2)
                self.assertEqual([item["title"] for item in self.get_board()["columns"]],
                                 ["Запланировано", "В работе", "На проверке", "Ревью фронта"])
                KanbanColumn.objects.filter(pk=column["id"]).delete()
                KanbanBoard.objects.update(version=1)  # вернуть линию для следующего subTest

    def test_member_forbidden_anonymous_unauthenticated(self):
        before = self.snapshot()
        body = {"title": "Ревью", "color": "#AABBCC", "board_version": 1}

        self.client.force_authenticate(None)
        anonymous = self.client.post(f"{KANBAN}/columns/", body, format="json")
        self.assertEqual((anonymous.status_code, anonymous.data["code"]), (401, "unauthenticated"))

        for user in (self.member, self.member2):
            with self.subTest(user=user.username):
                response = self.create(body, user)
                self.assertEqual((response.status_code, response.data["code"]), (403, "forbidden"))
        self.assert_nothing_changed(before)

    def test_invalid_fields_give_400_by_field(self):
        cases = [
            ({"color": "#AABBCC", "board_version": 1}, "title"),
            ({"title": "Ревью", "board_version": 1}, "color"),
            ({"title": "Ревью", "color": "#AABBCC"}, "board_version"),
            ({"title": "Ревью", "color": "#FFF", "board_version": 1}, "color"),
            ({"title": "Ревью", "color": "AABBCC", "board_version": 1}, "color"),
            ({"title": "Ревью", "color": "", "board_version": 1}, "color"),
            ({"title": "Ревью", "color": None, "board_version": 1}, "color"),
            ({"title": "Ревью", "color": "#AABBCC", "board_version": True}, "board_version"),
            ({"title": "Ревью", "color": "#AABBCC", "board_version": "1"}, "board_version"),
        ]
        for body, field in cases:
            with self.subTest(body=body):
                response = self.create(body)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data["code"], "validation_error")
                self.assertIn(field, response.data["fields"])

    def test_unknown_fields_are_rejected(self):
        body = {
            "title": "Ревью", "color": "#AABBCC", "board_version": 1,
            "system_key": "review", "membership_version": 2,
        }

        response = self.create(body)

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("system_key", response.data["fields"])
        self.assertIn("membership_version", response.data["fields"])
        self.assertEqual(KanbanColumn.objects.filter(board=self.board).count(), 3)

    def test_duplicate_title_matches_trim_casefold_and_system_names(self):
        self.user_column("Отчёт о выезде")
        for title in ("запланировано", " Запланировано ", "ОТЧЁТ О ВЫЕЗДЕ"):
            with self.subTest(title=title):
                before = self.snapshot()
                response = self.create({"title": title, "color": "#AABBCC", "board_version": 1})
                self.assertEqual((response.status_code, response.data["code"]), (409, "duplicate_column_title"), response.data)
                self.assert_nothing_changed(before)

    def test_same_title_in_other_team_is_allowed(self):
        ensure_board(get_v2_access(self.admin, OTHER_TEAM_ID))

        first = self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1}, team_id=TEAM_ID)
        second = self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1}, team_id=OTHER_TEAM_ID)

        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertNotEqual(first.data["column"]["id"], second.data["column"]["id"])

    def test_first_write_creates_board_when_missing(self):
        KanbanBoard.objects.all().delete()

        response = self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1})

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["board_version"], 2)
        self.assertEqual(response.data["column"]["position"], 3)

    def test_idempotent_create_replays_same_response(self):
        first = self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1}, key=KEY)
        self.user_column("Другой")  # версия доски ушла вперёд после первого запроса

        second = self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1}, key=KEY)

        self.assertEqual((second.status_code, second[REPLAYED]), (201, "true"))
        self.assertEqual(second.data, first.data)  # сохранённый ответ с устаревшей board_version
        self.assertEqual(KanbanColumn.objects.filter(board=self.board, title_key="ревью").count(), 1)

    def test_same_key_with_other_body_conflicts(self):
        self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1}, key=KEY)

        response = self.create({"title": "Другой", "color": "#AABBCC", "board_version": 1}, key=KEY)

        self.assertEqual((response.status_code, response.data["code"]), (409, "idempotency_conflict"))

    def test_new_key_with_stale_board_version_conflicts(self):
        self.create({"title": "Другая", "color": "#AABBCC", "board_version": 1})  # board_version → 2

        response = self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1}, key=OTHER_KEY)

        self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"))
        self.assertEqual(response.data["current"]["board_version"], 2)

    def test_failed_create_does_not_occupy_the_key(self):
        duplicate = self.create({"title": "запланировано", "color": "#AABBCC", "board_version": 1}, key=KEY)
        valid = self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1}, key=KEY)

        self.assertEqual((duplicate.status_code, valid.status_code), (409, 201))
        self.assertNotIn(REPLAYED, valid)

    def test_member_role_rejection_beats_replay(self):
        self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1}, key=KEY)
        body = {"title": "Ревью", "color": "#AABBCC", "board_version": 1}

        member_retry = self.create(body, user=self.member, key=KEY)
        admin_retry = self.create(body, key=KEY)

        self.assertEqual((member_retry.status_code, member_retry.data["code"]), (403, "forbidden"))
        self.assertEqual((admin_retry.status_code, admin_retry[REPLAYED]), (201, "true"))


class ColumnUpdateTests(KanbanColumnsTestBase):
    def test_rename_and_recolor_bump_once(self):
        column = self.user_column("Ревью", color="#ffaa00")

        response = self.patch(column, {"title": " Ревью от QA ", "color": "#bbccdd", "version": 1, "board_version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(set(response.data), {"column", "board_version"})
        self.assertEqual(response.data["column"], {
            "id": column.id, "system_key": None, "title": "Ревью от QA", "color": "#BBCCDD",
            "position": column.position, "version": 2,
        })
        self.assertEqual(response.data["board_version"], 2)
        stored = KanbanColumn.objects.get(pk=column.pk)
        self.assertEqual((stored.title_key, stored.version, stored.membership_version), ("ревью от qa", 2, 1))

    def test_normalized_repeat_keeps_versions(self):
        column = self.user_column("Ревью", color="#AABBCC")
        before = self.snapshot()

        response = self.patch(column, {"title": "Ревью", "color": "#aabbcc", "version": 1, "board_version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data["column"]["version"], response.data["board_version"]), (1, 1))
        self.assert_nothing_changed(before)

    def test_case_only_rename_is_allowed_and_bumps(self):
        column = self.user_column("Ревью")

        response = self.patch(column, {"title": "ревью", "version": 1, "board_version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data["column"]["title"], response.data["column"]["version"]), ("ревью", 2))
        self.assertEqual(KanbanColumn.objects.get(pk=column.pk).title_key, "ревью")

    def test_rename_is_visible_in_task_status_and_board(self):
        column = self.user_column("Ревью")
        card = self.make_card(column)

        self.patch(column, {"title": "Ревью от QA", "version": 1, "board_version": 1})

        self.client.force_authenticate(self.admin)
        tree = self.client.get(f"{BASE}/teams/{TEAM_ID}/tree/").data
        task = tree["stages"][0]["blocks"][0]["tasks"][0]
        self.assertEqual(task["status"], {"type": "column", "column_id": column.id, "title": "Ревью от QA"})
        target = next(item for item in self.get_board()["columns"] if item["id"] == column.id)
        self.assertEqual((target["title"], target["cards"][0]["id"]), ("Ревью от QA", card.pk))

    def test_system_columns_are_protected(self):
        for column in (self.planned, self.in_progress, self.review):
            with self.subTest(system_key=column.system_key):
                before = self.snapshot()
                response = self.patch(column, {"title": "Х", "color": "#BBCCDD", "version": 1, "board_version": 1})
                self.assertEqual((response.status_code, response.data["code"]), (409, "protected_column"), response.data)
                self.assert_nothing_changed(before)

    def test_protected_column_beats_stale_versions(self):
        before = self.snapshot()

        response = self.patch(self.planned, {"title": "Х", "version": 99, "board_version": 99})

        self.assertEqual((response.status_code, response.data["code"]), (409, "protected_column"))
        self.assert_nothing_changed(before)

    def test_stale_versions_conflict_with_current(self):
        column = self.user_column("Ревью")
        for body in (
            {"title": "Х", "version": 99, "board_version": 1},
            {"title": "Х", "version": 1, "board_version": 99},
            {"color": "#BBCCDD", "version": 99, "board_version": 99},
        ):
            with self.subTest(body=body):
                before = self.snapshot()
                response = self.patch(column, body)
                self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"), response.data)
                current = response.data["current"]
                self.assertEqual(current["board_version"], 1)
                self.assertEqual(current["column"]["title"], "Ревью")
                self.assert_nothing_changed(before)

    def test_duplicate_title_on_patch(self):
        first, second = self.user_column("Ревью"), self.user_column("Демо")
        for target, title in ((first, "Демо"), (second, "Запланировано")):
            with self.subTest(title=title):
                before = self.snapshot()
                response = self.patch(target, {"title": title, "version": 1, "board_version": 1})
                self.assertEqual((response.status_code, response.data["code"]), (409, "duplicate_column_title"))
                self.assert_nothing_changed(before)

    def test_invalid_bodies_give_400(self):
        column = self.user_column("Ревью")
        cases = [
            {},  # ни одного изменяемого поля
            {"version": 1, "board_version": 1},  # только версии
            {"title": "Х", "color": "#BBCCDD"},  # без версий
            {"title": "Х", "color": "#BBCCDD", "version": 1, "position": 2},  # попытка позиции
            {"title": "Х", "version": 1, "board_version": True},
            {"color": "#BBCC", "version": 1, "board_version": 1},
            {"title": "", "version": 1, "board_version": 1},
        ]
        for body in cases:
            with self.subTest(body=body):
                before = self.snapshot()
                response = self.patch(column, body)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data["code"], "validation_error")
                self.assert_nothing_changed(before)

    def test_member_forbidden_unknown_and_foreign_404(self):
        foreign_board = ensure_board(get_v2_access(self.admin, OTHER_TEAM_ID))
        foreign = KanbanColumn.objects.filter(board=foreign_board).first()
        body = {"title": "Х", "version": 1, "board_version": 1}

        for user, target, team, expected in (
            (self.member, self.review, TEAM_ID, "forbidden"),
            (self.admin, KanbanColumn(pk=999999), TEAM_ID, "not_found"),
            (self.admin, foreign, TEAM_ID, "not_found"),  # столбец чужой доски в своей команде
            (self.admin, self.review, OTHER_TEAM_ID, "not_found"),  # свой столбец в чужой команде
        ):
            with self.subTest(user=user.username, target=target.pk, team=team):
                before = self.snapshot()
                response = self.patch(target, body, user=user, team_id=team)
                self.assertEqual((response.status_code, response.data["code"]), (403 if expected == "forbidden" else 404, expected),
                                 response.data)
                self.assert_nothing_changed(before)

        self.client.force_authenticate(None)
        self.assertEqual(self.client.patch(f"{BASE}/teams/{TEAM_ID}/kanban/columns/{self.review.id}/",
                                           body, format="json").status_code, 401)
        self.assertEqual(KanbanColumn.objects.filter(board=self.board, title="Х").count(), 0)


class ColumnMoveTests(KanbanColumnsTestBase):
    def test_move_swaps_and_renumbers_with_versions(self):
        before = self.snapshot()

        response = self.move(self.in_progress, {"position": 2, "version": 1, "board_version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(set(response.data), {"columns", "board_version"})
        self.assertEqual(response.data["columns"], [
            {"id": self.planned.id, "position": 0, "version": 1},
            {"id": self.review.id, "position": 1, "version": 2},
            {"id": self.in_progress.id, "position": 2, "version": 2},
        ])
        self.assertEqual(response.data["board_version"], 2)
        self.assertEqual(
            [item["id"] for item in self.get_board()["columns"]],
            [self.planned.id, self.review.id, self.in_progress.id],
        )
        self.assertNotEqual(self.snapshot(), before)

    def test_current_position_is_a_noop(self):
        before = self.snapshot()

        response = self.move(self.in_progress, {"position": 1, "version": 1, "board_version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["board_version"], 1)
        self.assertEqual([item["version"] for item in response.data["columns"]], [1, 1, 1])
        self.assert_nothing_changed(before)

    def test_position_zero_is_protected(self):
        for column, position in ((self.review, 0), (self.in_progress, 0), (self.planned, 0), (self.planned, 1)):
            with self.subTest(column=column.system_key, position=position):
                before = self.snapshot()
                response = self.move(column, {"position": position, "version": 1, "board_version": 1})
                self.assertEqual((response.status_code, response.data["code"]), (409, "protected_column"), response.data)
                self.assert_nothing_changed(before)

    def test_move_matrix_with_user_columns(self):
        first = self.user_column("Ревью")       # position 3
        second = self.user_column("Демо")       # position 4
        before = self.snapshot()

        response = self.move(first, {"position": 1, "version": 1, "board_version": 1})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["columns"], [
            {"id": self.planned.id, "position": 0, "version": 1},
            {"id": first.id, "position": 1, "version": 2},
            {"id": self.in_progress.id, "position": 2, "version": 2},
            {"id": self.review.id, "position": 3, "version": 2},
            {"id": second.id, "position": 4, "version": 1},
        ])
        self.assertEqual(response.data["board_version"], 2)
        self.assertEqual([item["id"] for item in self.get_board()["columns"]],
                         [self.planned.id, first.id, self.in_progress.id, self.review.id, second.id])
        self.assertNotEqual(self.snapshot(), before)

    def test_out_of_range_positions_give_400(self):
        for position in (-1, 5):
            with self.subTest(position=position):
                before = self.snapshot()
                response = self.move(self.review, {"position": position, "version": 1, "board_version": 1})
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("position", response.data["fields"])
                self.assert_nothing_changed(before)

    def test_stale_versions_conflict_nothing_changes(self):
        for body in (
            {"position": 2, "version": 99, "board_version": 1},
            {"position": 2, "version": 1, "board_version": 99},
        ):
            with self.subTest(body=body):
                before = self.snapshot()
                response = self.move(self.review, body)
                self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"), response.data)
                self.assertEqual(response.data["current"]["board_version"], 1)
                self.assertEqual(response.data["current"]["column"]["id"], self.review.id)
                self.assert_nothing_changed(before)

    def test_consecutive_moves_with_same_board_version(self):
        first = self.move(self.in_progress, {"position": 2, "version": 1, "board_version": 1})
        self.assertEqual(first.status_code, 200, first.data)

        second = self.move(self.review, {"position": 2, "version": 2, "board_version": 1})

        self.assertEqual((second.status_code, second.data["code"]), (409, "version_conflict"))
        self.assertEqual(second.data["current"]["board_version"], 2)

    def test_cards_keep_placement(self):
        card = self.make_card(self.in_progress)
        before = self.snapshot()

        self.move(self.in_progress, {"position": 2, "version": 1, "board_version": 1})

        stored = BacklogSubtask.objects.get(pk=card.pk)
        self.assertEqual((stored.kanban_column_id, stored.kanban_position), (self.in_progress.id, 0))
        board = self.get_board()
        target = next(item for item in board["columns"] if item["id"] == self.in_progress.id)
        self.assertEqual([item["id"] for item in target["cards"]], [card.pk])
        self.assertEqual([item["position"] for item in target["cards"]], [0])
        self.assertEqual(board["board_version"], 2)
        self.assertNotEqual(self.snapshot(), before)

    def test_member_forbidden_unknown_and_foreign_404(self):
        foreign_board = ensure_board(get_v2_access(self.admin, OTHER_TEAM_ID))
        foreign = KanbanColumn.objects.filter(board=foreign_board).first()
        body = {"position": 2, "version": 1, "board_version": 1}

        for user, target, team, expected in (
            (self.member, self.review, TEAM_ID, 403),
            (self.admin, KanbanColumn(pk=999999), TEAM_ID, 404),
            (self.admin, foreign, TEAM_ID, 404),
            (self.admin, self.review, OTHER_TEAM_ID, 404),
        ):
            with self.subTest(user=user.username, target=target.pk, team=team):
                response = self.move(target, body, user=user, team_id=team)
                self.assertEqual((response.status_code, response.data["code"]),
                                 (expected, "forbidden" if expected == 403 else "not_found"), response.data)

        self.client.force_authenticate(None)
        self.assertEqual(
            self.client.post(f"{BASE}/teams/{TEAM_ID}/kanban/columns/{self.review.id}/move/",
                             body, format="json").status_code, 401,
        )
        self.assert_nothing_changed(self.snapshot())

    def test_two_sequential_moves_follow_current_order(self):
        created = self.create({"title": "Ревью", "color": "#FFAA00", "board_version": 1})
        user_column = KanbanColumn.objects.get(pk=created.data["column"]["id"])

        first = self.move(self.in_progress, {"position": 2, "version": 1, "board_version": created.data["board_version"]})
        self.assertEqual(first.status_code, 200, first.data)  # planned, review, in_progress, Ревью

        second = self.move(user_column, {"position": 1, "version": 1, "board_version": first.data["board_version"]})

        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["columns"], [
            {"id": self.planned.id, "position": 0, "version": 1},
            {"id": user_column.id, "position": 1, "version": 2},
            {"id": self.review.id, "position": 2, "version": 3},
            {"id": self.in_progress.id, "position": 3, "version": 3},
        ])
        self.assertEqual(second.data["board_version"], 4)
        board = self.get_board()
        self.assertEqual([item["id"] for item in board["columns"]],
                         [self.planned.id, user_column.id, self.review.id, self.in_progress.id])
        self.assertEqual([item["position"] for item in board["columns"]], [0, 1, 2, 3])


class ColumnRoleRevocationTests(KanbanColumnsTestBase):
    """Г4-02: отзыв права между проверкой в представлении и повторным разрешением в сервисе.

    Предварительная проверка (до идемпотентного повтора) проходит куратором; перед
    первой мутацией сервис разрешает роль заново — детерминированно понижаем
    куратора до участника ровно в этот момент (подмена `get_v2_access` в services).
    """

    def late_demotion(self):
        original = v2_services.get_v2_access

        def resolve(user, team_id):
            self.demote_curator()  # отзывать право можно только до первой мутации
            return original(user, team_id)

        return patch.object(v2_services, "get_v2_access", resolve)

    def demote_curator(self):
        state = PlannerWorkspaceState.objects.order_by("id").first()
        for team in state.teams:
            if team.get("id") == TEAM_ID:
                team["curatorId"] = self.member.id
                team["memberIds"] = sorted({*(team.get("memberIds") or []), self.curator.id})
        state.save()

    def test_create_forbidden_after_role_revocation(self):
        before = self.snapshot()

        with self.late_demotion():
            response = self.create({"title": "Ревью", "color": "#AABBCC", "board_version": 1}, user=self.curator)

        self.assertEqual((response.status_code, response.data["code"]), (403, "forbidden"), response.data)
        self.assert_nothing_changed(before)

    def test_patch_forbidden_after_role_revocation(self):
        column = self.user_column("Ревью")
        before = self.snapshot()

        with self.late_demotion():
            response = self.patch(column, {"title": "Х", "version": 1, "board_version": 1}, user=self.curator)

        self.assertEqual((response.status_code, response.data["code"]), (403, "forbidden"), response.data)
        self.assert_nothing_changed(before)

    def test_move_forbidden_after_role_revocation(self):
        column = self.user_column("Ревью")
        before = self.snapshot()

        with self.late_demotion():
            response = self.move(column, {"position": 1, "version": 1, "board_version": 1}, user=self.curator)

        self.assertEqual((response.status_code, response.data["code"]), (403, "forbidden"), response.data)
        self.assert_nothing_changed(before)
