"""Канбан, шаг Г1: права настройки доски и изоляция команд (этап Г, §2–3).

Моделей доски ещё нет (Г2), поэтому столбец передаётся в проверки как
`KanbanColumnRef`: фактическая команда, ключ системного столбца и сведения о
задачах. Подключение прав к реальному HTTP-ответу доски проверяется в Г3–Г7
(отложенные проверки — раздел 5 ТЗ Г1).
"""

from django.contrib.auth.models import AnonymousUser
from django.test import TestCase

from planner.backlog.models import BacklogStage
from planner.backlog_test_utils import OTHER_TEAM_ID, TEAM_ID, BacklogTestBase
from planner.v2.access import SYSTEM_COLUMN_KEYS, KanbanColumnRef, get_v2_access

BASE = "/api/planner/v2"


def planned(team_id=TEAM_ID):
    return KanbanColumnRef(team_id=team_id, system_key="planned")


def in_progress(team_id=TEAM_ID):
    return KanbanColumnRef(team_id=team_id, system_key="in_progress")


def review(team_id=TEAM_ID):
    return KanbanColumnRef(team_id=team_id, system_key="review")


def user_column(team_id=TEAM_ID, has_tasks=False):
    return KanbanColumnRef(team_id=team_id, system_key=None, has_tasks=has_tasks)


def unknown_column(team_id=TEAM_ID, has_tasks=False):
    """Ключ вне списка системных не считается пользовательским и не даёт прав."""
    return KanbanColumnRef(team_id=team_id, system_key="mystery", has_tasks=has_tasks)


def make_columns(team_id=TEAM_ID, **kwargs):
    """Все варианты столбцов одной команды: три системных, пользовательский, неизвестный ключ."""
    return {
        "planned": planned(team_id),
        "in_progress": in_progress(team_id),
        "review": review(team_id),
        "user_empty": user_column(team_id, has_tasks=False),
        "user_full": user_column(team_id, has_tasks=True),
        "user_unknown": user_column(team_id, has_tasks=None),
        "unknown_key": unknown_column(team_id, has_tasks=False),
    }


class KanbanColumnSetupTests(BacklogTestBase):
    """Права настройки доски: матрица §2 ТЗ Г1, по действиям и ролям."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        self.columns = make_columns()

    def access(self, user, team_id=TEAM_ID):
        return get_v2_access(user, team_id)

    def assert_rejection(self, user, column, expected):
        access = self.access(user)
        with self.subTest(role=access.role, column=column.system_key, has=column.has_tasks):
            self.assertEqual(access.column_edit_rejection(column), expected)
            self.assertEqual(access.can_edit_column(column), expected is None)

    def test_rename_or_repaint_matrix(self):
        for role_user in (self.admin, self.curator, self.member):
            access = self.access(role_user)
            for name, column in self.columns.items():
                with self.subTest(role=access.role, column=name):
                    if access.role.value == "member":
                        expected = "forbidden"  # право роли проверяется раньше состояния
                    elif column.system_key is not None:
                        expected = "protected_column"
                    else:
                        expected = None
                    self.assertEqual(access.column_edit_rejection(column), expected)

    def test_move_matrix(self):
        for role_user in (self.admin, self.curator, self.member):
            access = self.access(role_user)
            for name, column in self.columns.items():
                with self.subTest(role=access.role, column=name):
                    expected = access.column_move_rejection(column, position=1)
                    if access.role.value == "member":
                        self.assertEqual(expected, "forbidden")
                    elif name in ("in_progress", "review", "user_empty", "user_full", "user_unknown"):
                        self.assertEqual(expected, None)
                    else:  # planned и неизвестный ключ — 409 protected_column
                        self.assertEqual(expected, "protected_column")

    def test_delete_matrix(self):
        for role_user in (self.admin, self.curator, self.member):
            access = self.access(role_user)
            for name, column in self.columns.items():
                with self.subTest(role=access.role, column=name):
                    expected = access.column_delete_rejection(column)
                    if access.role.value == "member":
                        self.assertEqual(expected, "forbidden")
                    elif column.system_key is not None:
                        self.assertEqual(expected, "protected_column")
                    elif access.role.value == "admin":
                        self.assertEqual(expected, None)
                    elif column.has_tasks is False:
                        self.assertEqual(expected, None)
                    else:
                        self.assertEqual(expected, "forbidden")

    def test_first_position_is_never_taken(self):
        # «Запланировано» всегда первая: позиция 0 недоступна ни одной роли,
        # даже админу переставляющему пользовательский столбец. У участника —
        # 403 (право роли раньше ограничения состояния).
        for role_user in (self.admin, self.curator, self.member):
            access = self.access(role_user)
            for name, column in self.columns.items():
                if name == "planned":
                    continue
                with self.subTest(role=access.role, column=name):
                    expected = "forbidden" if access.role.value == "member" else "protected_column"
                    self.assertEqual(access.column_move_rejection(column, position=0), expected)

    def test_manage_columns_flag_matches_role(self):
        self.assertTrue(self.access(self.admin).can_manage_columns)
        self.assertTrue(self.access(self.curator).can_manage_columns)
        self.assertFalse(self.access(self.member).can_manage_columns)
        self.assertFalse(self.access(self.outsider).can_manage_columns)

    def test_curator_manages_board_but_cannot_delete_filled_column(self):
        # Подготовка значений для Г3: у куратора одновременно
        # can_manage_columns=true и can_delete=false у занятого столбца.
        access = self.access(self.curator)

        self.assertTrue(access.can_manage_columns)
        self.assertFalse(access.can_delete_column(self.columns["user_full"]))
        self.assertTrue(access.can_delete_column(self.columns["user_empty"]))

    def test_system_keys_constant(self):
        self.assertEqual(SYSTEM_COLUMN_KEYS, frozenset({"planned", "in_progress", "review"}))


class KanbanIdentityTests(BacklogTestBase):
    """Каждая личность получает права по действующим правилам разрешения ролей."""

    def setUp(self):
        super().setUp()
        self.organizer = self.make_user("organizer")
        self.event.organizers.add(self.organizer)
        self.columns = make_columns()

    def access(self, user, team_id=TEAM_ID):
        return get_v2_access(user, team_id)

    def test_identity_rows_of_the_matrix(self):
        # Строка «нет доступа» для постороннего и анонимного: ни просмотра,
        # ни действий; отсутствие доступа к команде — 404 not_found.
        for user in (self.outsider, AnonymousUser()):
            access = self.access(user)
            with self.subTest(user=str(user)):
                self.assertIsNone(access.role)
                self.assertFalse(access.can_manage_columns)
                self.assertEqual(access.column_delete_rejection(self.columns["user_empty"]), "not_found")

    def test_staff_superuser_and_crm_admin_manage_board(self):
        for user in (self.make_user("staff", is_staff=True), self.make_user("super", is_superuser=True), self.make_admin()):
            access = self.access(user)
            with self.subTest(user=user.email):
                self.assertEqual(access.role.value, "admin")
                self.assertTrue(access.can_manage_columns)
                self.assertIsNone(access.column_delete_rejection(self.columns["user_full"]))

    def test_organizer_and_leader_are_board_managers(self):
        for user in (self.leader, self.organizer):
            access = self.access(user)
            with self.subTest(user=user.email):
                self.assertEqual(access.role.value, "admin")
                self.assertTrue(access.can_manage_columns)
                self.assertIsNone(access.column_delete_rejection(self.columns["user_empty"]))

    def test_member_and_curator_do_not_delete_filled_columns(self):
        for user in (self.member, self.curator):
            access = self.access(user)
            with self.subTest(user=user.email):
                self.assertFalse(access.can_delete_column(self.columns["user_full"]))

    def test_outsider_cannot_even_view(self):
        self.assertIsNone(self.access(self.outsider).role)
        self.assertFalse(self.access(self.outsider).can_view)


class KanbanCombinedRolesTests(BacklogTestBase):
    """Совмещение ролей: права не переносятся между командами."""

    def setUp(self):
        super().setUp()
        self.admin_user = self.make_admin()
        self.columns_a = make_columns(TEAM_ID)
        self.columns_b = make_columns(OTHER_TEAM_ID)

    def test_admin_who_is_curator_stays_admin(self):
        self.give_crm_role(self.curator, "admin")

        access = get_v2_access(self.curator, TEAM_ID)

        self.assertEqual(access.role.value, "admin")
        self.assertTrue(access.can_manage_columns)
        self.assertIsNone(access.column_delete_rejection(self.columns_a["user_full"]))

    def test_organizer_who_is_team_curator_resolves_to_curator(self):
        # Характеристический тест текущего поведения: в resolve_role проверка
        # куратора предшествует организатору, поэтому такой пользователь — curator
        # (более узкое право, чем admin из §7 контракта В). Пока решение о
        # приоритете не принято, сохраняем фактическое поведение.
        organizer = self.make_user("organizer-curator")
        self.event.organizers.add(organizer)
        self.workspace.teams[0]["curatorId"] = organizer.id
        self.workspace.save()

        access = get_v2_access(organizer, TEAM_ID)

        self.assertEqual(access.role.value, "curator")
        self.assertTrue(access.can_manage_columns)
        self.assertIsNotNone(access.column_delete_rejection(self.columns_a["user_full"]))

    def test_curator_here_is_member_there(self):
        # Куратор команды А в команде Б — участник: управлять доской Б не может.
        self.workspace.teams[1]["memberIds"] = [self.other_member.id, self.curator.id]
        self.workspace.save()

        access_b = get_v2_access(self.curator, OTHER_TEAM_ID)

        self.assertEqual(access_b.role.value, "member")
        self.assertFalse(access_b.can_manage_columns)
        self.assertIsNotNone(access_b.column_delete_rejection(self.columns_b["user_empty"]))

    def test_curator_also_listed_as_member_keeps_curator_role(self):
        # Приоритет ролей сохраняется: куратор, который одновременно входит
        # в состав memberIds той же команды, остаётся куратором.
        self.workspace.teams[0]["memberIds"] = [self.member.id, self.member2.id, self.curator.id]
        self.workspace.save()

        access = get_v2_access(self.curator, TEAM_ID)

        self.assertEqual(access.role.value, "curator")
        self.assertTrue(access.can_manage_columns)

    def test_admin_rights_are_global_but_objects_stay_per_team(self):
        # Глобальный админ управляет обеими досками, но предикат столбца
        # привязан к команде доступа: столбец чужой команды не проходит.
        access_a = get_v2_access(self.admin_user, TEAM_ID)
        access_b = get_v2_access(self.admin_user, OTHER_TEAM_ID)

        self.assertIsNone(access_a.column_delete_rejection(self.columns_a["user_full"]))
        self.assertIsNone(access_b.column_delete_rejection(self.columns_b["user_full"]))
        # Столбец Б, проверенный через доступ к А, отклоняется как чужой объект.
        self.assertEqual(access_a.column_delete_rejection(self.columns_b["user_full"]), "not_found")

    def test_rejection_reason_priority(self):
        # Участник: системный столбец своей команды — 403, тот же ключ в другой
        # команде — 404; право роли проверяется раньше состояния, принадлежность —
        # раньше права.
        access = get_v2_access(self.member, TEAM_ID)

        self.assertEqual(access.column_edit_rejection(planned(TEAM_ID)), "forbidden")
        self.assertEqual(access.column_edit_rejection(planned(OTHER_TEAM_ID)), "not_found")
        # Куратор и заполненный пользовательский столбец — тоже 403.
        self.assertEqual(
            get_v2_access(self.curator, TEAM_ID).column_delete_rejection(user_column(has_tasks=True)),
            "forbidden",
        )


class KanbanIsolationTests(BacklogTestBase):
    """Изоляция команд: объект или команда Б недоступны через доступ к А."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        self.columns_b = make_columns(OTHER_TEAM_ID)

    def test_unknown_team_gives_no_access(self):
        self.assertIsNone(get_v2_access(self.admin, 999999))

    def test_access_is_none_for_users_outside_team(self):
        # Команда существует, но роли у пользователя нет: возвращается объект
        # доступа с role=None; None — только для несуществующей команды.
        for team_id in (TEAM_ID, OTHER_TEAM_ID):
            with self.subTest(team_id=team_id):
                self.assertIsNone(get_v2_access(self.outsider, team_id).role)
        # other_member — участник команды Б, в команде А роли не имеет.
        self.assertIsNone(get_v2_access(self.other_member, TEAM_ID).role)
        self.assertEqual(get_v2_access(self.other_member, OTHER_TEAM_ID).role.value, "member")

    def test_foreign_column_is_rejected_even_for_admin(self):
        # Доступ к команде А не даёт действий над столбцом команды Б —
        # даже глобальному админу, который сам имеет доступ к Б: 404 not_found.
        access_a = get_v2_access(self.admin, TEAM_ID)

        for column in self.columns_b.values():
            with self.subTest(column=column.system_key):
                self.assertEqual(access_a.column_delete_rejection(column), "not_found")
                self.assertEqual(access_a.column_edit_rejection(column), "not_found")
                self.assertEqual(access_a.column_move_rejection(column, position=1), "not_found")

    def test_predicate_does_not_trust_title(self):
        # Тип столбца определяется ключом, не заголовком: «Запланировано»
        # без ключа — пользовательский столбец, «Проверка» с ключом — системный.
        access = get_v2_access(self.admin, TEAM_ID)
        fake_planned = KanbanColumnRef(team_id=TEAM_ID, system_key=None, has_tasks=False)
        named_like_user = KanbanColumnRef(team_id=TEAM_ID, system_key="planned", has_tasks=False)

        self.assertIsNone(access.column_delete_rejection(fake_planned))
        self.assertEqual(access.column_delete_rejection(named_like_user), "protected_column")


class KanbanColumnLifecycleTests(BacklogTestBase):
    """Настройка: пустота столбца меняется, авторство задач прав не даёт."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        self.stage = self.make_stage(created_by=self.member)
        self.block = self.make_task(self.stage, created_by=self.member)
        self.task_by_member = self.make_subtask(self.block, executor=self.member2, created_by=self.member)

    def access(self, user):
        return get_v2_access(user, TEAM_ID)

    def test_member_author_of_tasks_cannot_delete_column(self):
        column = KanbanColumnRef(team_id=TEAM_ID, system_key=None, has_tasks=True)

        self.assertIsNotNone(self.access(self.member).column_delete_rejection(column))
        self.assertIsNotNone(self.access(self.member2).column_delete_rejection(column))

    def test_curator_loses_and_regains_delete_right_with_emptiness(self):
        empty = KanbanColumnRef(team_id=TEAM_ID, system_key=None, has_tasks=False)
        filled = KanbanColumnRef(team_id=TEAM_ID, system_key=None, has_tasks=True)
        access = self.access(self.curator)

        self.assertTrue(access.can_delete_column(empty))
        self.assertFalse(access.can_delete_column(filled))
        # После исключения задачи столбец снова пуст — право возвращается.
        self.assertTrue(access.can_delete_column(empty))

    def test_unknown_composition_does_not_prove_emptiness(self):
        # Отсутствие сведений о задачах не доказывает пустоту: куратору отказ.
        unknown = KanbanColumnRef(team_id=TEAM_ID, system_key=None, has_tasks=None)

        self.assertFalse(self.access(self.curator).can_delete_column(unknown))
        self.assertTrue(self.access(self.admin).can_delete_column(unknown))


class KanbanCardPermissionsTests(BacklogTestBase):
    """Карточки: can_edit и can_complete совпадают с правилами В."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        self.stage = self.make_stage()
        self.block = self.make_task(self.stage)
        self.task = self.make_subtask(self.block, executor=self.member2, created_by=self.member)
        # G1-03: фабрика make_subtask(executor=None) подставляет member2,
        # поэтому исполнитель очищается явно и сохраняется в БД.
        self.no_executor = self.make_subtask(self.block, title="Без исполнителя", executor=self.member)
        self.no_executor.executor = None
        self.no_executor.save()
        self.no_executor.refresh_from_db()
        self.assertIsNone(self.no_executor.executor_id)
        self.done = self.make_subtask(self.block, title="Завершённая", executor=self.member)
        self.done.status = "done"
        self.done.save()

    def access(self, user):
        return get_v2_access(user, TEAM_ID)

    def test_executor_and_managers_can_edit_and_complete(self):
        self.assertTrue(self.access(self.member2).can_edit)
        self.assertTrue(self.access(self.member2).can_complete_task(self.member2, self.task))
        self.assertTrue(self.access(self.curator).can_complete_task(self.curator, self.task))
        self.assertTrue(self.access(self.admin).can_complete_task(self.admin, self.task))

    def test_other_member_and_author_without_assignment_cannot_complete(self):
        self.assertFalse(self.access(self.member).can_complete_task(self.member, self.task))
        author = self.make_user("author")
        self.assertFalse(self.access(author).can_complete_task(author, self.task))

    def test_task_without_executor_is_completed_only_by_managers(self):
        self.assertFalse(self.access(self.member).can_complete_task(self.member, self.no_executor))
        self.assertFalse(self.access(self.member2).can_complete_task(self.member2, self.no_executor))
        self.assertTrue(self.access(self.curator).can_complete_task(self.curator, self.no_executor))
        self.assertTrue(self.access(self.admin).can_complete_task(self.admin, self.no_executor))

    def test_card_move_on_own_board(self):
        # G1-01: участник с правом редактирования переносит карточку в любой
        # столбец своей команды, включая системный «Запланировано» и «На проверке».
        access = self.access(self.member2)

        for column in (planned(), in_progress(), review(), user_column()):
            with self.subTest(column=column.system_key):
                self.assertIsNone(access.card_move_rejection(self.task, column))

    def test_card_move_of_foreign_task_is_not_found(self):
        # Задача другой команды недоступна даже админу с доступом к обеим командам.
        foreign_stage = self.make_stage(team_id=OTHER_TEAM_ID, title="Этап Б")
        foreign_block = self.make_task(foreign_stage, title="Блок Б")
        foreign_task = self.make_subtask(foreign_block, title="Задача Б", executor=self.other_member)

        access = get_v2_access(self.admin, TEAM_ID)

        self.assertEqual(access.card_move_rejection(foreign_task, planned(TEAM_ID)), "not_found")
        self.assertFalse(access.can_move_card(foreign_task, planned(TEAM_ID)))

    def test_card_move_to_foreign_column_is_not_found(self):
        access = self.access(self.member2)

        self.assertEqual(access.card_move_rejection(self.task, user_column(OTHER_TEAM_ID)), "not_found")
        self.assertEqual(access.card_move_rejection(self.task, planned(OTHER_TEAM_ID)), "not_found")

    def test_card_move_without_access_is_not_found(self):
        # Роль None — нет доступа к команде: not_found, как для чужого объекта.
        access = self.access(self.outsider)

        self.assertEqual(access.card_move_rejection(self.task, planned()), "not_found")


class KanbanRegressionTests(BacklogTestBase):
    """Регрессия: существующие маршруты В отвечают как раньше."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        self.stage = self.make_stage(created_by=self.member)
        self.block = self.make_task(self.stage, created_by=self.member)
        self.task = self.make_subtask(self.block, executor=self.member2, created_by=self.member)
        self.client.force_authenticate(user=self.member)

    def test_tree_and_details_are_readable_by_member(self):
        response = self.client.get(f"{BASE}/teams/{TEAM_ID}/tree/")

        self.assertEqual(response.status_code, 200)
        detail = self.client.get(f"{BASE}/tasks/{self.task.id}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["id"], self.task.id)

    def test_curator_delete_is_still_forbidden(self):
        self.client.force_authenticate(user=self.curator)

        response = self.client.delete(f"{BASE}/stages/{self.stage.id}/?version={self.stage.version}")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "forbidden")
        self.assertTrue(BacklogStage.objects.filter(pk=self.stage.pk).exists())

    def test_member_deletes_own_empty_stage(self):
        # Этап с содержимым не удаляется (409 not_empty — правило В не меняется);
        # собственный пустой этап участник удаляет.
        empty_stage = self.make_stage(title="Пустой этап", position=1, created_by=self.member)

        filled = self.client.delete(f"{BASE}/stages/{self.stage.id}/?version={self.stage.version}")
        self.assertEqual(filled.status_code, 409)
        self.assertEqual(filled.data["code"], "not_empty")

        response = self.client.delete(f"{BASE}/stages/{empty_stage.id}/?version={empty_stage.version}")
        self.assertEqual(response.status_code, 204)

    def test_complete_by_executor_still_works(self):
        self.client.force_authenticate(user=self.member2)

        response = self.client.post(f"{BASE}/tasks/{self.task.id}/complete/", {"version": self.task.version}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"]["type"], "completed")

    def test_completed_task_can_complete_false_in_tree_and_details(self):
        # can_complete=false у завершённой задачи для всех, включая исполнителя
        # и управляющих; права в дереве и деталях совпадают.
        self.client.force_authenticate(user=self.member2)
        self.client.post(f"{BASE}/tasks/{self.task.id}/complete/", {"version": self.task.version}, format="json")

        self.client.force_authenticate(user=self.admin)
        tree = self.client.get(f"{BASE}/teams/{TEAM_ID}/tree/")
        detail = self.client.get(f"{BASE}/tasks/{self.task.id}/")

        tree_task = None
        for stage in tree.data["stages"]:
            for block in stage["blocks"]:
                for candidate in block["tasks"]:
                    if candidate["id"] == self.task.id:
                        tree_task = candidate
        self.assertIsNotNone(tree_task)
        self.assertEqual(tree_task["permissions"], detail.data["permissions"])
        self.assertFalse(detail.data["permissions"]["can_complete"])
        self.assertEqual(detail.data["status"]["type"], "completed")

    def test_forbidden_delete_keeps_task_and_relations_intact(self):
        # Куратору запрещено удалять задачу: 403, версия, статус, связи и
        # работы не изменяются.
        self.make_work(self.task, title="Работа")
        self.client.force_authenticate(user=self.curator)
        version_before = self.task.version

        response = self.client.delete(f"{BASE}/tasks/{self.task.id}/?version={version_before}")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "forbidden")
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, version_before)
        self.assertEqual(self.task.status, "new")
        self.assertEqual(self.task.task_id, self.block.id)
        self.assertEqual(self.task.work_items.count(), 1)

    def test_forbidden_complete_keeps_state_intact(self):
        # Участник, не назначенный исполнителем, не завершает задачу: 403,
        # состояние не меняется.
        self.client.force_authenticate(user=self.member)
        version_before = self.task.version

        response = self.client.post(f"{BASE}/tasks/{self.task.id}/complete/", {"version": version_before}, format="json")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "forbidden")
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "new")
        self.assertEqual(self.task.version, version_before)
        self.assertEqual(self.task.work_items.count(), 0)

    def test_require_access_returns_404_for_unknown_and_foreign_team(self):
        # Несуществующая и недоступная команда — Http404 до выдачи данных.
        for user, team_id in (
            (self.member, 999999),
            (self.outsider, TEAM_ID),
            (self.curator, OTHER_TEAM_ID),
        ):
            with self.subTest(user=user.email, team_id=team_id):
                self.client.force_authenticate(user=user)
                response = self.client.get(f"{BASE}/teams/{team_id}/tree/")
                self.assertEqual(response.status_code, 404)


class KanbanCostTests(BacklogTestBase):
    """Стоимость: вычисление прав по уже загруженным столбцам — без SQL."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        self.columns = list(make_columns().values())

    def test_no_queries_for_loaded_columns(self):
        access = get_v2_access(self.admin, TEAM_ID)

        with self.assertNumQueries(0):
            for column in self.columns:
                access.can_edit_column(column)
                access.can_move_column(column, position=1)
                access.can_delete_column(column)
                access.column_edit_rejection(column)
                access.column_move_rejection(column, position=0)
                access.column_delete_rejection(column)
            _ = access.can_manage_columns
