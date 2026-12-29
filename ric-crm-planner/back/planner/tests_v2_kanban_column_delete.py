"""Канбан, шаг Г7: предпросмотр и удаление столбца (ТЗ Г7; контракт §13.5).

Проверяются: предпросмотр по всем ролям (полный состав, can_delete), порядок
отказов записи (401 → 404 → 403 → 409 protected_column → состав → версия →
подтверждение), конфликт состава при равном числе задач и при изменении работ,
каскады (работы и комментарии), сохранность соседних столбцов и родительских
блоков, уплотнение позиций (version только у сдвинутых), откат при повреждённой
чужой ссылке, повтор после конфликта, синхронизация старых маршрутов.
"""

from django.urls import reverse

from planner.backlog_test_utils import OTHER_TEAM_ID, TEAM_ID
from planner.models import (
    BacklogComment,
    BacklogStage,
    BacklogSubtask,
    BacklogTask,
    BacklogWorkItem,
    KanbanBoard,
    KanbanColumn,
)
from planner.tests_v2_kanban_columns import BASE, KanbanColumnsTestBase
from planner.v2.access import get_v2_access
from planner.v2.services import column_title_key, ensure_board

PREVIEW_KEYS = {"column_id", "version", "membership_version", "task_count", "work_count", "can_delete"}
DELETE_KEYS = {"deleted_column_id", "deleted_tasks", "deleted_work_items", "board_version"}


def preview_url(column, team_id=TEAM_ID):
    return f"{BASE}/teams/{team_id}/kanban/columns/{column.id}/deletion-preview/"


def delete_url(column, team_id=TEAM_ID):
    return f"{BASE}/teams/{team_id}/kanban/columns/{column.id}/"


def delete_query(column, confirm=True, version=None, membership=None):
    """Query удаления: актуальные версии столбца, если не переданы устаревшие."""
    column.refresh_from_db(fields=["version", "membership_version"])
    return (
        f"?version={column.version if version is None else version}"
        f"&membership_version={column.membership_version if membership is None else membership}"
        + ("&confirm=true" if confirm else "")
    )


class ColumnDeletionTests(KanbanColumnsTestBase):
    """Предпросмотр и удаление: права, состав, версии, каскады, уплотнение."""

    def preview(self, column, user=None, team_id=TEAM_ID):
        self.client.force_authenticate(user if user is not None else self.admin)
        response = self.client.get(preview_url(column, team_id))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(set(response.data), PREVIEW_KEYS)
        return response.data

    def remove(self, column, user=None, team_id=TEAM_ID, **kwargs):
        self.client.force_authenticate(user if user is not None else self.admin)
        return self.client.delete(delete_url(column, team_id) + delete_query(column, **kwargs))

    def add_work(self, card, title="Работа"):
        return BacklogWorkItem.objects.create(subtask=card, title=title, position=0, created_by=self.admin)

    # --- предпросмотр ---------------------------------------------------------

    def test_preview_roles_and_counts(self):
        empty = self.user_column("Пустой")
        filled = self.user_column("Заполненный")
        card = self.make_card(filled, position=0)
        self.add_work(card)
        self.add_work(card, "Ещё работа")

        member = self.preview(empty, self.member)
        self.assertEqual((member["can_delete"], member["task_count"]), (False, 0))
        curator_empty = self.preview(empty, self.curator)
        self.assertEqual(
            (curator_empty["can_delete"], curator_empty["task_count"], curator_empty["work_count"]), (True, 0, 0)
        )
        curator_filled = self.preview(filled, self.curator)
        self.assertEqual(
            (curator_filled["can_delete"], curator_filled["task_count"], curator_filled["work_count"]),
            (False, 1, 2),
        )
        admin_filled = self.preview(filled, self.admin)
        self.assertEqual(admin_filled["can_delete"], True)
        self.assertEqual(
            (admin_filled["version"], admin_filled["membership_version"], admin_filled["column_id"]),
            (1, 1, filled.id),
        )

    def test_preview_system_column_and_other_team(self):
        for user in (self.admin, self.curator, self.member):
            data = self.preview(self.in_progress, user)
            self.assertFalse(data["can_delete"], user)
        ensure_board(get_v2_access(self.admin, OTHER_TEAM_ID))
        other = KanbanColumn.objects.get(board__team_id=OTHER_TEAM_ID, system_key="planned")
        self.client.force_authenticate(self.admin)
        response = self.client.get(preview_url(other))
        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"), response.data)
        member_other = self.client.get(f"{BASE}/teams/{TEAM_ID}/kanban/columns/{other.id}/deletion-preview/")
        self.assertEqual((member_other.status_code, member_other.data["code"]), (404, "not_found"))

    def test_preview_anonymous(self):
        self.client.force_authenticate(None)
        response = self.client.get(preview_url(self.in_progress))
        self.assertEqual((response.status_code, response.data["code"]), (401, "unauthenticated"))

    def test_preview_counts_full_composition(self):
        """Предпросмотр — полный состав столбца, без фильтров (ТЗ Г7 §1)."""
        filled = self.user_column("Скрытые")
        hidden = self.make_card(filled, title="Скрытая", position=0)
        self.add_work(hidden)
        data = self.preview(filled, self.admin)
        self.assertEqual((data["task_count"], data["work_count"]), (1, 1))

    # --- права и порядок отказов ---------------------------------------------

    def test_delete_anonymous_member_and_other_team(self):
        empty = self.user_column("Пустой")
        before = self.snapshot()
        self.client.force_authenticate(None)
        anonymous = self.client.delete(delete_url(empty) + delete_query(empty))
        self.assertEqual((anonymous.status_code, anonymous.data["code"]), (401, "unauthenticated"))
        member = self.remove(empty, self.member)
        self.assertEqual((member.status_code, member.data["code"]), (403, "forbidden"))
        ensure_board(get_v2_access(self.admin, OTHER_TEAM_ID))
        other = KanbanColumn.objects.get(board__team_id=OTHER_TEAM_ID, system_key="planned")
        alien = self.remove(other, self.admin)
        self.assertEqual((alien.status_code, alien.data["code"]), (404, "not_found"), alien.data)
        missing = self.client.delete(f"{BASE}/teams/{TEAM_ID}/kanban/columns/999999/?version=1&membership_version=1")
        self.assertEqual((missing.status_code, missing.data["code"]), (404, "not_found"))
        self.assert_nothing_changed(before)

    def test_delete_curator_only_empty_admin_any_user_column(self):
        filled = self.user_column("Заполненный")
        self.make_card(filled, position=0)
        curator = self.remove(filled, self.curator)
        self.assertEqual((curator.status_code, curator.data["code"]), (403, "forbidden"), curator.data)
        admin = self.remove(filled, self.admin)
        self.assertEqual(admin.status_code, 200, admin.data)
        self.assertFalse(KanbanColumn.objects.filter(pk=filled.id).exists())

    def test_system_column_protected_after_rights(self):
        """403 раньше 409: участник получает forbidden, управляющий — protected_column."""
        member = self.remove(self.in_progress, self.member)
        self.assertEqual((member.status_code, member.data["code"]), (403, "forbidden"))
        curator = self.remove(self.in_progress, self.curator)
        self.assertEqual((curator.status_code, curator.data["code"]), (409, "protected_column"), curator.data)
        admin = self.remove(self.in_progress, self.admin)
        self.assertEqual((admin.status_code, admin.data["code"]), (409, "protected_column"))
        self.assertTrue(KanbanColumn.objects.filter(pk=self.in_progress.id).exists())

    def test_contents_changed_before_version_and_confirmation(self):
        """Приоритет: права → состав → версия → подтверждение (ТЗ Г7 §1).

        Состав изменён созданием работы через v2: membership_version стал 2,
        поэтому переданные 1 устарели при любом confirm и версии."""
        filled = self.user_column("Состав")
        card = self.make_card(filled, position=0)
        KanbanColumn.objects.filter(pk=filled.pk).update(version=2)  # версия > 1: устаревшая = 1
        self.client.force_authenticate(self.admin)
        created = self.client.post(f"{BASE}/tasks/{card.id}/work-items/", {"title": "Работа"}, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        filled.refresh_from_db()
        self.assertEqual((filled.version, filled.membership_version), (2, 2))

        stale_membership = self.remove(filled, membership=1, confirm=False)
        self.assertEqual((stale_membership.status_code, stale_membership.data["code"]),
                         (409, "column_contents_changed"), stale_membership.data)
        stale_version = self.remove(filled, membership=filled.membership_version, version=1, confirm=False)
        self.assertEqual((stale_version.status_code, stale_version.data["code"]),
                         (409, "version_conflict"), stale_version.data)
        current = stale_version.data["current"]
        self.assertEqual(current["board_version"], 2)  # создание работы подняло версию доски
        self.assertEqual(current["column"]["id"], filled.id)
        no_confirm = self.remove(filled, confirm=False)
        self.assertEqual((no_confirm.status_code, no_confirm.data["code"]),
                         (409, "confirmation_required"), no_confirm.data)
        self.assertTrue(KanbanColumn.objects.filter(pk=filled.id).exists())

    def test_card_replacement_with_equal_count_changes_membership(self):
        """Замена карточки при равном task_count ловится по membership_version (ТЗ Г7 §2).

        Реальный bump даёт перенос карточки (Г5); здесь состав заменён так, что
        task_count совпадает, а membership_version отражает два изменения."""
        filled = self.user_column("Замена")
        first = self.make_card(filled, title="Первая", position=0)
        first.on_kanban, first.kanban_column, first.kanban_position = False, None, None
        first.save()
        self.make_card(filled, title="Вторая", position=0)
        KanbanColumn.objects.filter(pk=filled.pk).update(membership_version=3)
        preview = self.preview(filled, self.admin)
        self.assertEqual(preview["task_count"], 1)
        self.assertEqual(preview["membership_version"], 3)
        response = self.remove(filled, membership=1)
        self.assertEqual((response.status_code, response.data["code"]),
                         (409, "column_contents_changed"), response.data)
        self.assertEqual(response.data["current"]["task_count"], 1)

    def test_work_count_change_is_detected(self):
        """Изменение числа работ ловится даже при неизменном составе задач."""
        filled = self.user_column("Работы")
        card = self.make_card(filled, position=0)
        preview = self.preview(filled, self.admin)
        self.assertEqual((preview["task_count"], preview["work_count"]), (1, 0))
        self.client.force_authenticate(self.admin)
        created = self.client.post(f"{BASE}/tasks/{card.id}/work-items/", {"title": "Работа"}, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        response = self.remove(filled, membership=preview["membership_version"])
        self.assertEqual((response.status_code, response.data["code"]),
                         (409, "column_contents_changed"), response.data)
        self.assertEqual(response.data["current"]["work_count"], 1)

    def test_invalid_query_versions_give_400(self):
        empty = self.user_column("Пустой")
        self.client.force_authenticate(self.admin)
        for query in ("", "?confirm=true", "?version=x&membership_version=1",
                      "?version=1&membership_version=x"):
            response = self.client.delete(delete_url(empty) + query)
            self.assertEqual((response.status_code, response.data["code"]),
                             (400, "validation_error"), (query, response.data))
            self.assertTrue(KanbanColumn.objects.filter(pk=empty.id).exists())

    # --- успешное удаление ----------------------------------------------------

    def test_delete_empty_column_compacts_positions_and_versions(self):
        first = self.user_column("Первый")
        second = self.user_column("Второй")
        third = self.user_column("Третий")
        before_board = KanbanBoard.objects.get(pk=self.board.pk).version

        response = self.remove(second, self.curator)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(set(response.data), DELETE_KEYS)
        self.assertEqual(
            (response.data["deleted_column_id"], response.data["deleted_tasks"],
             response.data["deleted_work_items"]),
            (second.id, 0, 0),
        )
        self.assertFalse(KanbanColumn.objects.filter(pk=second.id).exists())
        first.refresh_from_db()
        third.refresh_from_db()
        board = KanbanBoard.objects.get(pk=self.board.pk)
        # Сдвинутый столбец получил новую позицию и версию, несдвинутый — нет.
        self.assertEqual((first.position, first.version, first.membership_version), (3, 1, 1))
        self.assertEqual((third.position, third.version, third.membership_version), (4, 2, 1))
        self.assertEqual(board.version, before_board + 1)
        self.assertEqual(response.data["board_version"], board.version)

    def test_delete_filled_column_cascades_and_keeps_blocks(self):
        filled = self.user_column("Каскад")
        card = self.make_card(filled, position=0)
        work = self.add_work(card)
        BacklogComment.objects.create(subtask=card, author=self.admin, text="Комментарий")
        block_id, stage_id = card.task_id, card.task.stage_id

        response = self.remove(filled, self.admin)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            (response.data["deleted_tasks"], response.data["deleted_work_items"]), (1, 1), response.data
        )
        self.assertFalse(BacklogSubtask.objects.filter(pk=card.id).exists())
        self.assertFalse(BacklogWorkItem.objects.filter(pk=work.id).exists())
        self.assertFalse(BacklogComment.objects.filter(subtask_id=card.id).exists())
        # Родительские объекты сохраняются; соседние столбцы не тронуты.
        self.assertTrue(BacklogTask.objects.filter(pk=block_id).exists())
        self.assertTrue(BacklogStage.objects.filter(pk=stage_id).exists())

    def test_foreign_broken_reference_rejects_whole_operation(self):
        """Повреждённая ссылка чужой задачи: 409 invalid_state, откат без раскрытия данных."""
        filled = self.user_column("Повреждённый")
        self.make_card(filled, position=0)
        BacklogSubtask.objects.filter(kanban_column=filled).update(team_id=OTHER_TEAM_ID)
        before = self.snapshot()
        response = self.remove(filled, self.admin)
        self.assertEqual((response.status_code, response.data["code"]), (409, "invalid_state"), response.data)
        self.assertNotIn(str(OTHER_TEAM_ID), str(response.data))
        self.assertTrue(KanbanColumn.objects.filter(pk=filled.id).exists())
        self.assertTrue(BacklogSubtask.objects.filter(kanban_column=filled).exists())
        self.assert_nothing_changed(before)

    def test_retry_after_conflict_succeeds_with_fresh_versions(self):
        filled = self.user_column("Повтор")
        card = self.make_card(filled, position=0)
        self.add_work(card)  # состав изменился после возможного предпросмотра
        stale = self.remove(filled, membership=filled.membership_version + 1)
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertEqual(stale.data["code"], "column_contents_changed")
        card.delete()
        fresh = self.remove(filled)
        self.assertEqual(fresh.status_code, 200, fresh.data)
        self.assertFalse(KanbanColumn.objects.filter(pk=filled.id).exists())

    # --- синхронизация старых маршрутов (ТЗ Г7 §2.4) --------------------------

    def test_v2_work_item_create_and_delete_bump_membership(self):
        filled = self.user_column("Работы v2")
        card = self.make_card(filled, position=0)
        self.client.force_authenticate(self.admin)
        created = self.client.post(f"{BASE}/tasks/{card.id}/work-items/", {"title": "Работа"}, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        card.refresh_from_db()
        filled.refresh_from_db()
        self.assertEqual((card.version, filled.membership_version), (1, 2))
        preview = self.preview(filled, self.admin)
        self.assertEqual(preview["work_count"], 1)
        deleted = self.client.delete(f"{BASE}/work-items/{created.data['id']}/")
        self.assertEqual(deleted.status_code, 204, deleted.data)
        filled.refresh_from_db()
        self.assertEqual(filled.membership_version, 3)

    def test_old_work_item_routes_bump_membership(self):
        filled = self.user_column("Работы старый")
        card = self.make_card(filled, position=0)
        self.client.force_authenticate(self.admin)
        created = self.client.post(
            reverse("backlog-work-create", kwargs={"subtask_id": card.id}), {"title": "Работа"}, format="json"
        )
        self.assertEqual(created.status_code, 201, created.data)
        filled.refresh_from_db()
        self.assertEqual(filled.membership_version, 2)
        deleted = self.client.delete(reverse("backlog-work-detail", kwargs={"work_id": created.data["id"]}))
        self.assertEqual(deleted.status_code in (200, 204), True, getattr(deleted, "data", deleted.content))
        filled.refresh_from_db()
        self.assertEqual(filled.membership_version, 3)

    def test_old_subtask_delete_compacts_column(self):
        filled = self.user_column("Старое удаление")
        first = self.make_card(filled, position=0)
        second = self.make_card(filled, position=1)
        self.client.force_authenticate(self.curator)
        response = self.client.delete(
            reverse("backlog-subtask-detail", kwargs={"subtask_id": first.id}) + "?confirm=true"
        )
        self.assertEqual(response.status_code in (200, 204), True, getattr(response, "data", response.content))
        filled.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((second.kanban_position, second.version), (0, 2))
        self.assertEqual(filled.membership_version, 2)
        preview = self.preview(filled, self.admin)
        self.assertEqual(preview["task_count"], 1)

    # --- Г7-ревью №1: конфликт удаления работы --------------------------------

    def test_work_delete_conflict_reports_requested_work(self):
        """Размещение изменилось между чтением и захватом: 409 с данными только
        запрошенной работы (не задачи), без чужих данных и без 500."""
        filled = self.user_column("Конфликт работ")
        other = self.user_column("Другой столбец")
        card = self.make_card(filled, position=0)
        self.client.force_authenticate(self.admin)
        created = self.client.post(f"{BASE}/tasks/{card.id}/work-items/", {"title": "Работа"}, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        work_id = created.data["id"]

        original = v2_services.kanban_sync.lock_column_for_composition

        def move_then_lock(team_id, column_id):
            # Конкурентный перенос карточки в другой столбец до захвата.
            BacklogSubtask.objects.filter(pk=card.pk).update(kanban_column=other, kanban_position=0)
            return original(team_id, column_id)

        with patch.object(v2_services.kanban_sync, "lock_column_for_composition", move_then_lock):
            response = self.client.delete(f"{BASE}/work-items/{work_id}/")

        self.assertEqual((response.status_code, response.data["code"]), (409, "version_conflict"), response.data)
        current = response.data["current"]
        # current — данные запрошенной работы, а не подставленный id задачи.
        self.assertEqual((current["id"], current["task_id"], current["title"]), (work_id, card.id, "Работа"))
        self.assertTrue(BacklogWorkItem.objects.filter(pk=work_id).exists())

    def test_missing_and_foreign_work_give_not_found(self):
        """Отсутствующая работа и совпадение id с работой другой команды: 404,
        без 500 и без раскрытия чужих данных."""
        self.client.force_authenticate(self.admin)
        missing = self.client.delete(f"{BASE}/work-items/999999/")
        self.assertEqual((missing.status_code, missing.data["code"]), (404, "not_found"), missing.data)

        filled = self.user_column("Работа с чужой ссылкой")
        card = self.make_card(filled, position=0)
        created = self.client.post(f"{BASE}/tasks/{card.id}/work-items/", {"title": "Работа"}, format="json")
        work_id = created.data["id"]
        ensure_board(get_v2_access(self.admin, OTHER_TEAM_ID))
        other_planned = KanbanColumn.objects.get(board__team_id=OTHER_TEAM_ID, system_key="planned")
        foreign = self.make_subtask(self.make_task(self.make_stage(), title="Чужой блок"), title="Чужая карточка")
        BacklogSubtask.objects.filter(pk=foreign.pk).update(
            team_id=OTHER_TEAM_ID, on_kanban=True, kanban_column=other_planned
        )
        # id запрошенной работы оказался работой другой команды (повреждённая ссылка).
        BacklogWorkItem.objects.filter(pk=work_id).update(subtask_id=foreign.pk)
        before = self.snapshot()

        stranger = self.call_user(self.member).delete(f"{BASE}/work-items/{work_id}/")
        self.assertEqual((stranger.status_code, stranger.data["code"]), (404, "not_found"), stranger.data)
        self.assertNotIn(str(OTHER_TEAM_ID), str(stranger.data))
        self.assertTrue(BacklogWorkItem.objects.filter(pk=work_id).exists())
        self.assert_nothing_changed(before)

    def call_user(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    # --- Г7-ревью №2: отзыв доступа в ожидании --------------------------------

    def revoke_at_capture(self, demote):
        """Понижение прав ровно между первым повтором роли и вторым (после захвата)."""
        original = v2_services._capture_tasks

        def capture(node):
            demote()
            return original(node)

        return patch.object(v2_services, "_capture_tasks", capture)

    def set_team_curator(self, user):
        state = PlannerWorkspaceState.objects.order_by("id").first()
        for team in state.teams:
            if team.get("id") == TEAM_ID:
                team["curatorId"] = user.id
        state.save()

    def test_admin_access_revoked_while_waiting_gives_not_found(self):
        """Полный отзыв доступа администратора после захвата: 404, данные и версии сохранены."""
        filled = self.user_column("Отзыв доступа")
        card = self.make_card(filled, position=0)
        before = self.snapshot()
        with self.revoke_at_capture(lambda: CRMRole.objects.filter(user=self.admin).delete()):
            response = self.remove(filled, self.admin)
        self.assertEqual((response.status_code, response.data["code"]), (404, "not_found"), response.data)
        self.assertTrue(KanbanColumn.objects.filter(pk=filled.id).exists())
        self.assertTrue(BacklogSubtask.objects.filter(pk=card.id).exists())
        self.assert_nothing_changed(before)

    def test_admin_demoted_to_curator_while_waiting_gives_forbidden(self):
        """Понижение администратора до куратора после захвата: непустой столбец — 403."""
        filled = self.user_column("Понижение")
        card = self.make_card(filled, position=0)
        before = self.snapshot()

        def demote():
            CRMRole.objects.filter(user=self.admin).delete()  # админ → нет CRM-роли
            self.set_team_curator(self.admin)  # остаётся куратором команды

        with self.revoke_at_capture(demote):
            response = self.remove(filled, self.admin)
        self.assertEqual(response.status_code, 403, getattr(response, "data", response.content))
        self.assertEqual(response.data["code"], "forbidden")
        self.assertTrue(KanbanColumn.objects.filter(pk=filled.id).exists())
        self.assertTrue(BacklogSubtask.objects.filter(pk=card.id).exists())
        self.assert_nothing_changed(before)

    # --- Г7-ревью №3: старый DELETE, фактическое размещение -------------------

    def test_old_work_delete_after_move_bumps_actual_column(self):
        """Карточка перешла из А в Б: состав работ синхронизируется в Б, А не тронут."""
        first = self.user_column("Старая А")
        second = self.user_column("Старая Б")
        card = self.make_card(first, position=0)
        self.client.force_authenticate(self.admin)
        created = self.client.post(
            reverse("backlog-work-create", kwargs={"subtask_id": card.id}), {"title": "Работа"}, format="json"
        )
        self.assertEqual(created.status_code, 201, created.data)
        first.refresh_from_db()
        self.assertEqual(first.membership_version, 2)
        BacklogSubtask.objects.filter(pk=card.pk).update(kanban_column=second, kanban_position=0)

        deleted = self.client.delete(reverse("backlog-work-detail", kwargs={"work_id": created.data["id"]}))

        self.assertEqual(deleted.status_code in (200, 204), True, getattr(deleted, "data", deleted.content))
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.membership_version, 2)  # состав А не тронут
        self.assertEqual(second.membership_version, 2)  # фактический столбец обновлён

    def test_old_work_delete_off_kanban_changes_nothing(self):
        filled = self.user_column("Наблюдатель")
        before = self.snapshot()
        card = self.make_subtask(self.make_task(self.make_stage(), title="Блок"), title="Вне доски")
        self.client.force_authenticate(self.admin)
        created = self.client.post(
            reverse("backlog-work-create", kwargs={"subtask_id": card.id}), {"title": "Работа"}, format="json"
        )
        self.assertEqual(created.status_code, 201, created.data)
        deleted = self.client.delete(reverse("backlog-work-detail", kwargs={"work_id": created.data["id"]}))
        self.assertEqual(deleted.status_code in (200, 204), True, getattr(deleted, "data", deleted.content))
        self.assert_nothing_changed(before)
        filled.refresh_from_db()
        self.assertEqual(filled.membership_version, 1)

    def test_old_subtask_delete_after_move_syncs_both_columns(self):
        """Удаление карточки после её переноса: уплотнение А и версии состава обоих столбцов."""
        first = self.user_column("Оба А")
        second = self.user_column("Оба Б")
        staying = self.make_card(first, title="Остаётся", position=0)
        leaving = self.make_card(first, title="Уходит", position=1)
        BacklogSubtask.objects.filter(pk=leaving.pk).update(kanban_column=second, kanban_position=0)
        board_before = KanbanBoard.objects.get(pk=self.board.pk).version
        self.client.force_authenticate(self.curator)

        response = self.client.delete(
            reverse("backlog-subtask-detail", kwargs={"subtask_id": leaving.id}) + "?confirm=true"
        )

        self.assertEqual(response.status_code in (200, 204), True, getattr(response, "data", response.content))
        first.refresh_from_db()
        second.refresh_from_db()
        staying.refresh_from_db()
        # Оставшаяся карточка была первой — позиция не сдвинулась, версия не росла.
        self.assertEqual((staying.kanban_position, staying.version), (0, 1))
        # Состав А не менялся (карточка уже была в Б до запроса), состав Б обновлён.
        self.assertEqual(first.membership_version, 1)
        self.assertEqual(second.membership_version, 2)
        self.assertEqual(KanbanBoard.objects.get(pk=self.board.pk).version, board_before + 1)
        self.assertFalse(BacklogSubtask.objects.filter(pk=leaving.id).exists())

    def test_old_complete_removes_placement_and_invalidates_confirmation(self):
        filled = self.user_column("Старое завершение")
        done = self.make_card(filled, title="Завершается", position=0)
        staying = self.make_card(filled, title="Остаётся", position=1)
        self.client.force_authenticate(self.curator)
        preview_before = self.preview(filled, self.admin)
        self.assertEqual((preview_before["task_count"], preview_before["membership_version"]), (2, 1))

        completed = self.client.post(reverse("backlog-subtask-complete", kwargs={"subtask_id": done.id}))
        self.assertEqual(completed.status_code, 200, getattr(completed, "data", completed.content))
        done.refresh_from_db()
        staying.refresh_from_db()
        filled.refresh_from_db()
        self.assertEqual((done.on_kanban, done.kanban_column_id, done.kanban_position), (False, None, None))
        self.assertEqual((staying.kanban_position, staying.version), (0, 2))
        self.assertEqual(filled.membership_version, 2)

        # Прежнее подтверждение удаления стало недействительным; удаляет админ
        # (куратору непустой столбец запрещён и до проверки состава).
        stale = self.remove(filled, self.admin, membership=preview_before["membership_version"])
        self.assertEqual((stale.status_code, stale.data["code"]), (409, "column_contents_changed"), stale.data)
        self.assertEqual(stale.data["current"]["task_count"], 1)
        fresh = self.remove(filled, self.admin)
        self.assertEqual(fresh.status_code, 200, fresh.data)
        self.assertEqual(fresh.data["deleted_tasks"], 1)

    def test_old_block_delete_cascade_bumps_each_affected_column(self):
        """Каскад по двум столбцам: каждый затронутый membership_version +1,
        board_version один раз, позиции уплотнены."""
        first = self.user_column("Каскад А")
        second = self.user_column("Каскад Б")
        block = self.make_task(self.make_stage(title="Этап", position=0), title="Блок", position=0)
        self.make_subtask(block, title="В А", position=0)
        self.make_subtask(block, title="В Б", position=0)
        BacklogSubtask.objects.filter(task=block, title="В А").update(
            on_kanban=True, kanban_column=first, kanban_position=1
        )
        BacklogSubtask.objects.filter(task=block, title="В Б").update(
            on_kanban=True, kanban_column=second, kanban_position=0
        )
        staying = self.make_card(first, title="Остаётся", position=2)
        board_before = KanbanBoard.objects.get(pk=self.board.pk).version
        self.client.force_authenticate(self.curator)

        response = self.client.delete(reverse("backlog-task-detail", kwargs={"task_id": block.id}) + "?confirm=true")

        self.assertEqual(response.status_code in (200, 204), True, getattr(response, "data", response.content))
        first.refresh_from_db()
        second.refresh_from_db()
        staying.refresh_from_db()
        # Позиции уплотнены в обоих столбцах; у каждой — своя версия состава;
        # версия доски выросла ровно один раз на всю операцию.
        self.assertEqual((staying.kanban_position, staying.version), (0, 2))
        self.assertEqual(first.membership_version, 2)
        self.assertEqual(second.membership_version, 2)
        self.assertEqual(KanbanBoard.objects.get(pk=self.board.pk).version, board_before + 1)
        self.assertFalse(BacklogSubtask.objects.filter(task=block).exists())

    # --- Г7-ревью №5: согласованный снимок и откат ----------------------------

    def test_preview_counts_track_composition_change(self):
        """Изменение состава между чтениями предпросмотра: каждый ответ
        самосогласован — счётчики задач и работ соответствуют одному состоянию
        состава, и версии читаются вместе с ними, без смешивания старого и нового."""
        filled = self.user_column("Снимок")
        card = self.make_card(filled, position=0)
        first = self.preview(filled, self.admin)
        self.assertEqual((first["task_count"], first["work_count"], first["membership_version"]), (1, 0, 1))

        # Работа появляется между двумя чтениями: состав и membership_version меняются вместе.
        self.client.force_authenticate(self.admin)
        created = self.client.post(f"{BASE}/tasks/{card.id}/work-items/", {"title": "Поздняя"}, format="json")
        self.assertEqual(created.status_code, 201, created.data)

        second = self.preview(filled, self.admin)
        self.assertEqual((second["task_count"], second["work_count"], second["membership_version"]), (1, 1, 2))
        filled.refresh_from_db()
        self.assertEqual((filled.version, filled.membership_version), (second["version"], 2))

    def test_failure_after_first_deletion_rolls_back_everything(self):
        """Сбой после фактического удаления задач: полный откат — задачи, работы,
        комментарии, столбец, позиции и версии соседей."""
        first = self.user_column("Откат 1")
        filled = self.user_column("Откат 2")
        third = self.user_column("Откат 3")
        card = self.make_card(filled, position=0)
        self.add_work(card)
        BacklogComment.objects.create(subtask=card, author=self.admin, text="Комментарий")
        before = self.snapshot()
        card_version = card.version

        # Сбой в самом конце операции, после всех записей: повышением версии доски.
        # Тестовый клиент возвращает 500, не пробрасывая исключение.
        with patch.object(v2_services, "_bump_board", side_effect=RuntimeError("сбой записи")):
            response = self.remove(filled, self.admin)
        self.assertEqual(response.status_code, 500, response.status_code)

        self.assertTrue(KanbanColumn.objects.filter(pk=filled.id).exists())
        self.assertTrue(BacklogSubtask.objects.filter(pk=card.id).exists())
        self.assertTrue(BacklogWorkItem.objects.filter(subtask_id=card.id).exists())
        self.assertTrue(BacklogComment.objects.filter(subtask_id=card.id).exists())
        self.assert_nothing_changed(before)
        card.refresh_from_db()
        self.assertEqual(card.version, card_version)
        first.refresh_from_db()
        third.refresh_from_db()
        self.assertEqual((first.version, third.version), (1, 1))


# --- Гонки удаления на реальных блокировках PostgreSQL (ТЗ Г7 §3) -------------------

from datetime import date  # noqa: E402
from unittest import skipIf  # noqa: E402
from unittest.mock import patch  # noqa: E402

from django.db import connection  # noqa: E402
from django.test import TransactionTestCase  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

from planner.backlog_test_utils import BacklogTestBase  # noqa: E402
from planner.models import PlannerWorkspaceState  # noqa: E402
from planner.tests_v2_move_race import BLOCKED_WINDOW, JOIN_TIMEOUT, Gate, Job  # noqa: E402
from planner.v2 import services as v2_services  # noqa: E402
from users.models import CRMRole  # noqa: E402


class ColumnDeleteRaceBase(TransactionTestCase):
    """Сцена гонок удаления столбца: те же блокировки, что в Г5–Г6 (ТЗ Г7 §3)."""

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
        self.target = self.user_column_object("Целевой")

    def user_column_object(self, title):
        return KanbanColumn.objects.create(
            board=self.board, system_key=None, title=title, title_key=column_title_key(title),
            color="#FFAA00", position=KanbanColumn.objects.filter(board=self.board).count(),
        )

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

    def call_path(self, user, method, path, body=None):
        """Запрос по готовому пути (reverse старых маршрутов уже содержит префикс)."""
        client = APIClient()
        client.force_authenticate(user)
        return getattr(client, method)(path, body, format="json")

    def delete_column(self, column, user=None, **kwargs):
        return self.call(
            user or self.admin, "delete",
            f"/teams/{TEAM_ID}/kanban/columns/{column.id}/" + delete_query(column, **kwargs),
        )

    def move_card(self, task, column, version, board_version, position=0, user=None):
        body = {"column_id": column.pk, "version": version, "board_version": board_version, "position": position}
        return self.call(user or self.admin, "post", f"/teams/{TEAM_ID}/kanban/cards/{task.pk}/move/", body)

    def assertError(self, response, status, code):
        self.assertEqual(response.status_code, status, response.data)
        self.assertEqual(response.data["code"], code)


@skipIf(connection.vendor != "postgresql", "нужны блокировки PostgreSQL; на SQLite FOR UPDATE — no-op")
class ColumnDeleteRaceTests(ColumnDeleteRaceBase):
    def test_move_into_deleting_column_waits_and_gets_not_found(self):
        """Перенос в удаляемый столбец стоит на блокировках и видит удаление."""
        gate = Gate("delete")
        with gate, patch.object(v2_services, "_capture_tasks", gate.wrap(v2_services._capture_tasks)):
            deletion = Job(lambda: self.delete_column(self.target), "delete").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "удаление не дошло до захвата задач")
            moving = Job(
                lambda: self.move_card(self.placed(self.block_a, self.planned, "Бродяжка", 0), self.target, 1, 1),
                "move",
            ).start()
            self.assertFalse(moving.done.wait(BLOCKED_WINDOW), "перенос не должен обгонять удаление")
            gate.open()
            delete_response, move_response = deletion.wait(), moving.wait()

        self.assertEqual(delete_response.status_code, 200, delete_response.data)
        self.assertFalse(KanbanColumn.objects.filter(pk=self.target.pk).exists())
        self.assertError(move_response, 404, "not_found")

    def test_old_block_delete_races_v2_card_move(self):
        """Старое удаление блока одновременно с переносом карточки v2 (Г7-ревью №3).

        Удаление стартует первым и держит доску; перенос ждёт её и завершается
        после каскада — 404, без взаимной блокировки. Обратный порядок покрывает
        синхронизация по фактическому размещению в delete_object."""
        card = self.placed(self.block_a, self.planned, "Гонка блока", 0)
        gate = Gate("delete")
        from planner.backlog import services as backlog_services

        with gate, patch.object(backlog_services, "_locked", gate.wrap(backlog_services._locked)):
            deleting = Job(
                lambda: self.call_path(
                    self.curator, "delete",
                    reverse("backlog-task-detail", kwargs={"task_id": self.block_a.id}) + "?confirm=true",
                ),
                "delete",
            ).start()
            self.assertTrue(
                gate.reached.wait(JOIN_TIMEOUT),
                "удаление не дошло до блокировки блока"
                if not deleting.done.is_set() else f"удаление упало: {deleting.wait()!r}",
            )
            self.assertTrue(
                gate.reached.wait(JOIN_TIMEOUT) and deleting.done.is_set() is False,
                "удаление не держит доску",
            )
            moving = Job(lambda: self.move_card(card, self.in_progress, 1, 1), "move").start()
            self.assertFalse(moving.done.wait(BLOCKED_WINDOW), "перенос не должен обгонять удаление")
            gate.open()
            delete_response, move_response = deleting.wait(), moving.wait()

        self.assertEqual(delete_response.status_code, 204, getattr(delete_response, "data", delete_response.content))
        self.assertFalse(BacklogTask.objects.filter(pk=self.block_a.id).exists())
        self.assertFalse(BacklogSubtask.objects.filter(pk=card.id).exists())
        self.assertError(move_response, 404, "not_found")
        # Столбцы согласованы: без «дыр» и без лишних повышений версий.
        for column in (self.planned, self.in_progress):
            column.refresh_from_db()
            positions = sorted(
                BacklogSubtask.objects.filter(kanban_column=column, team_id=TEAM_ID)
                .values_list("kanban_position", flat=True)
            )
            self.assertEqual(positions, list(range(len(positions))), column.title)

    def test_refill_after_preview_gives_contents_changed(self):
        """Пополнение столбца после предпросмотра куратора: состав устарел."""
        data = self.call(self.curator, "get", f"/teams/{TEAM_ID}/kanban/columns/{self.target.pk}/deletion-preview/")
        self.assertEqual(data.status_code, 200, data.data)
        before = data.data
        self.assertEqual(before["task_count"], 0)
        card = self.placed(self.block_a, self.planned, "Пополнение", 0)
        moved = self.move_card(card, self.target, 1, 1)
        self.assertEqual(moved.status_code, 200, moved.data)

        response = self.delete_column(self.target, membership=before["membership_version"])

        self.assertError(response, 409, "column_contents_changed")
        self.assertEqual(response.data["current"]["task_count"], 1)
        self.assertEqual(response.data["current"]["membership_version"], before["membership_version"] + 1)
        self.assertTrue(KanbanColumn.objects.filter(pk=self.target.pk).exists())

    def test_role_revocation_while_waiting_gives_forbidden(self):
        """Отзыв права куратора, пока тот ждёт блокировки: повторная проверка даёт 403."""
        card = self.placed(self.block_a, self.target, "Карточка", 0)
        gate = Gate("delete")
        with gate, patch.object(v2_services, "_lock_columns", gate.wrap(v2_services._lock_columns)):
            deletion = Job(lambda: self.delete_column(self.target, self.curator), "delete").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "удаление не дошло до блокировки столбцов")
            state = PlannerWorkspaceState.objects.order_by("id").first()
            for team in state.teams:
                if team.get("id") == TEAM_ID:
                    team["curatorId"] = self.member.id
                    team["memberIds"] = sorted({*(team.get("memberIds") or []), self.curator.id})
            state.save()
            gate.open()
            delete_response = deletion.wait()

        self.assertError(delete_response, 403, "forbidden")
        self.assertTrue(KanbanColumn.objects.filter(pk=self.target.pk).exists())
        self.assertTrue(BacklogSubtask.objects.filter(pk=card.pk).exists())

    def test_foreign_reference_appeared_while_waiting_rejects_whole_operation(self):
        """Сбой удаления: чужая ссылка появилась в ожидании — откат всей операции."""
        card = self.placed(self.block_a, self.target, "Карточка", 0)
        gate = Gate("delete")
        with gate, patch.object(v2_services, "_capture_tasks", gate.wrap(v2_services._capture_tasks)):
            deletion = Job(lambda: self.delete_column(self.target), "delete").start()
            self.assertTrue(gate.reached.wait(JOIN_TIMEOUT), "удаление не дошло до захвата задач")
            stranger_block = self.make_task(self.stage, title="Чужой блок", position=2)
            stranger = self.make_subtask(stranger_block, title="Чужая карточка", position=0)
            BacklogSubtask.objects.filter(pk=stranger.pk).update(
                team_id=OTHER_TEAM_ID, on_kanban=True, kanban_column=self.target, kanban_position=9
            )
            gate.open()
            delete_response = deletion.wait()

        self.assertError(delete_response, 409, "invalid_state")
        self.assertTrue(KanbanColumn.objects.filter(pk=self.target.pk).exists())
        self.assertTrue(BacklogSubtask.objects.filter(pk=card.pk).exists())
        self.assertEqual(BacklogSubtask.objects.filter(kanban_column=self.target).count(), 2)
        board = KanbanBoard.objects.get(pk=self.board.pk)
        self.assertEqual(board.version, 1)
