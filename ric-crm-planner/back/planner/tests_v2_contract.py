"""Контрактные эталоны v2: примеры из `doc/PLANNER_V2_API.md`, раздел 10, воспроизведены на данных теста.

Сверяются состав и значения полей целиком (а не «есть ключ»): если ответ изменит форму, тест упадёт.
Идентификаторы и имена пользователей в примерах условные, поэтому подставляются из данных теста.
"""

from datetime import date

from planner.backlog.serializers import user_ref
from planner.backlog_test_utils import TEAM_ID
from planner.models import BacklogSubtask, KanbanColumn
from planner.tests_v2_idempotency import IdempotencyTestBase
from planner.tests_v2_read_api import BASE
from planner.v2.access import get_v2_access
from planner.v2.services import column_title_key, ensure_board

TASK_KEYS = [
    "id", "team_id", "block_id", "version", "position", "title", "description", "executor", "start_date",
    "end_date", "on_kanban", "column_id", "kanban_position", "status", "work_items_done", "work_items_total",
    "permissions",
]
BLOCK_KEYS = [
    "id", "team_id", "stage_id", "version", "position", "title", "description", "responsible", "start_date",
    "end_date", "status", "status_title", "permissions", "tasks",
]
STAGE_KEYS = [
    "id", "team_id", "version", "position", "title", "description", "start_date", "end_date", "status",
    "status_title", "permissions", "blocks",
]


class ContractExamplesTests(IdempotencyTestBase):
    def setUp(self):
        super().setUp()
        # Дерево из примера: этап и блок «в работе», в блоке завершённая задача (3 из 3) и ещё одна новая.
        self.task.title, self.task.description = "Форма регистрации", ""
        self.task.start_date, self.task.end_date = date(2026, 10, 26), date(2026, 10, 30)
        self.task.on_kanban, self.task.status = True, "done"
        self.task.save()
        for position in range(3):
            self.make_work(self.task, title=f"Работа {position}", is_done=True, position=position)
        self.second = self.make_subtask(
            self.block, title="Вторая", start=date(2026, 10, 30), end=date(2026, 11, 1), position=1
        )

    def test_get_tree_example(self):
        response = self.get(f"/teams/{TEAM_ID}/tree/", user=self.curator)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data), ["role", "permissions", "stages"])
        self.assertEqual((response.data["role"], response.data["permissions"]), ("curator", {"can_create_stage": True}))

        stage = response.data["stages"][0]
        self.assertEqual(list(stage), STAGE_KEYS)
        self.assertEqual(
            {key: stage[key] for key in STAGE_KEYS if key != "blocks"},
            {
                "id": self.stage.id, "team_id": TEAM_ID, "version": 1, "position": 0, "title": "Этап 1",
                "description": "", "start_date": "2026-10-26", "end_date": "2026-11-01",
                "status": "in_progress", "status_title": "В работе",
                "permissions": {"can_edit": True, "can_delete": False},
            },
        )

        block = stage["blocks"][0]
        self.assertEqual(list(block), BLOCK_KEYS)
        self.assertEqual(block["responsible"], user_ref(self.curator))
        self.assertEqual(
            (block["start_date"], block["end_date"], block["status"], block["status_title"]),
            ("2026-10-26", "2026-11-01", "in_progress", "В работе"),
        )
        self.assertEqual(block["permissions"], {"can_edit": True, "can_delete": False})

        task = block["tasks"][0]
        self.assertEqual(list(task), TASK_KEYS)
        self.assertEqual(
            task,
            {
                "id": self.task.id, "team_id": TEAM_ID, "block_id": self.block.id, "version": 1, "position": 0,
                "title": "Форма регистрации", "description": "", "executor": user_ref(self.member2),
                "start_date": "2026-10-26", "end_date": "2026-10-30", "on_kanban": True,
                "column_id": None, "kanban_position": None,
                "status": {"type": "completed", "column_id": None, "title": "Завершена"},
                "work_items_done": 3, "work_items_total": 3,
                "permissions": {"can_edit": True, "can_delete": False, "can_complete": False},
            },
        )

    def test_post_task_example(self):
        body = {
            "title": "Восстановление пароля", "executor_id": self.member2.id,
            "start_date": "2026-10-29", "end_date": "2026-11-01",
        }

        response = self.post(
            f"/blocks/{self.block.id}/tasks/", body, key="6f1c1d7e-0a52-4a7e-9d55-0d3c3a7a7d11"
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(list(response.data), TASK_KEYS)
        self.assertEqual(response.data["status"], {"type": "new", "column_id": None, "title": "Новая задача"})
        self.assertEqual((response.data["on_kanban"], response.data["version"]), (False, 1))
        self.assertEqual(response.data["executor"], user_ref(self.member2))
        self.assertEqual((response.data["start_date"], response.data["end_date"]), ("2026-10-29", "2026-11-01"))

    def test_patch_task_example(self):
        body = {"title": "Форма регистрации (v2)", "on_kanban": True, "version": 1}

        response = self.patch(f"/tasks/{self.second.id}/", body)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(response.data), TASK_KEYS)
        self.assertEqual((response.data["title"], response.data["on_kanban"]), ("Форма регистрации (v2)", True))
        self.assertEqual(response.data["version"], 2)
        # Г5: включение ставит задачу в конец «Запланировано», статус вычисляется из столбца.
        planned = KanbanColumn.objects.get(board__team_id=TEAM_ID, system_key="planned")
        self.assertEqual(
            response.data["status"], {"type": "column", "column_id": planned.id, "title": "Запланировано"}
        )
        self.assertEqual((response.data["column_id"], response.data["kanban_position"]), (planned.id, 0))

    def test_move_example(self):
        target = self.make_task(self.stage, title="Блок 2", position=1)
        neighbour = self.make_subtask(target, title="Соседняя", position=0)
        BacklogSubtask.objects.filter(pk=self.second.pk).update(version=3)

        response = self.post(
            f"/tasks/{self.second.id}/move/", {"parent_id": target.id, "position": 0, "version": 3}
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(response.data), ["item", "siblings"])
        self.assertEqual(list(response.data["item"]), TASK_KEYS)
        item = response.data["item"]
        self.assertEqual((item["id"], item["block_id"], item["position"], item["version"]), (self.second.id, target.id, 0, 4))
        self.assertEqual(
            response.data["siblings"],
            [
                {"id": self.second.id, "position": 0, "version": 4},
                {"id": neighbour.id, "position": 1, "version": 2},
            ],
        )

    def test_version_conflict_example(self):
        BacklogSubtask.objects.filter(pk=self.second.pk).update(version=3)

        response = self.patch(f"/tasks/{self.second.id}/", {"title": "Х", "version": 1})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(list(response.data), ["code", "message", "fields", "current"])
        self.assertEqual(response.data["code"], "version_conflict")
        self.assertEqual(response.data["message"], "Объект уже изменён другим пользователем")
        self.assertIsNone(response.data["fields"])
        self.assertEqual(list(response.data["current"]), TASK_KEYS)
        self.assertEqual((response.data["current"]["id"], response.data["current"]["version"]), (self.second.id, 3))

    def test_not_empty_example(self):
        response = self.delete(f"/blocks/{self.block.id}/?version=1", user=self.leader)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.data,
            {"code": "not_empty", "message": "Сначала удалите все задачи блока", "fields": None},
        )

    def test_validation_error_format(self):
        response = self.post(f"/blocks/{self.block.id}/tasks/", {})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {
                "code": "validation_error",
                "message": "Проверьте заполнение полей",
                "fields": {"title": ["Обязательное поле"]},
            },
        )

    def test_other_error_bodies(self):
        cases = [
            (self.get("/tasks/999999/"), 404, "not_found", "Не найдено"),
            (self.post(f"/blocks/{self.block.id}/tasks/", {"title": "Х"}, user=self.outsider), 404, "not_found", "Не найдено"),
            (self.delete(f"/tasks/{self.second.id}/?version=1", user=self.curator), 403, "forbidden",
             "Недостаточно прав для этого действия"),
        ]
        for response, status, code, message in cases:
            with self.subTest(code=code, status=status):
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.data, {"code": code, "message": message, "fields": None})

    def test_json_content_type_and_prefix(self):
        response = self.get(f"/teams/{TEAM_ID}/tree/")

        self.assertTrue(response["Content-Type"].startswith("application/json"))
        self.assertTrue(BASE.endswith("/api/planner/v2"))


def assert_conforms(testcase, spec, value, path):
    """Рекурсивно сверяет схему Swagger с фактическим значением ответа: состав свойств,
    типы значений и `x-nullable` у фактических null (пункт 3 правки Г3)."""
    if value is None:
        testcase.assertTrue(spec.get("x-nullable"), f"{path}: null без x-nullable")
    elif isinstance(value, dict):
        testcase.assertEqual(spec["type"], "object", path)
        testcase.assertEqual(set(spec["properties"]), set(value), path)
        for key, item in value.items():
            assert_conforms(testcase, spec["properties"][key], item, f"{path}.{key}")
    elif isinstance(value, list):
        testcase.assertEqual(spec["type"], "array", path)
        for index, item in enumerate(value):
            assert_conforms(testcase, spec["items"], item, f"{path}[{index}]")
    else:
        expected = {bool: "boolean", int: "integer", str: "string"}[type(value)]
        testcase.assertEqual(spec["type"], expected, path)


class TaskPlacementFieldsTests(IdempotencyTestBase):
    """Поля `column_id` и `kanban_position` задачи (контракт §4, §13.4): значения из той же
    проекции статуса, что и `status`; вне валидного размещения — null (ТЗ Г3 §5)."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        board = ensure_board(get_v2_access(self.admin, TEAM_ID))
        self.planned = KanbanColumn.objects.get(board=board, system_key="planned")
        self.in_progress = KanbanColumn.objects.get(board=board, system_key="in_progress")

    def place(self, task, column, position):
        task.on_kanban, task.kanban_column, task.kanban_position = True, column, position
        task.save()
        return task

    def detail(self, task):
        return self.get(f"/tasks/{task.id}/").data

    def tree_tasks(self):
        return {task["title"]: task for task in self.tree().data["stages"][0]["blocks"][0]["tasks"]}

    def test_tree_and_detail_show_valid_column_and_position(self):
        card = self.make_subtask(self.block, title="Карточка")
        self.place(card, self.in_progress, 2)

        tree_task = self.tree_tasks()["Карточка"]
        detail_task = self.detail(card)

        self.assertEqual(tree_task["status"]["type"], "column")
        self.assertEqual((tree_task["column_id"], tree_task["kanban_position"]), (self.in_progress.id, 2))
        self.assertEqual(detail_task["status"], tree_task["status"])
        self.assertEqual((detail_task["column_id"], detail_task["kanban_position"]), (self.in_progress.id, 2))

    def test_off_board_and_done_tasks_are_null_in_tree_and_detail(self):
        plain = self.make_subtask(self.block, title="Обычная")
        done = self.make_subtask(self.block, title="Завершённая")
        done.status = "done"
        done.save()
        self.place(done, self.planned, 0)  # переходное состояние до Г5: флаг и столбец сохранены

        tree_tasks = self.tree_tasks()

        for title in ("Обычная", "Завершённая"):
            with self.subTest(task=title):
                task = tree_tasks[title]
                self.assertIsNone(task["column_id"])
                self.assertIsNone(task["kanban_position"])
        detail_done = self.detail(done)
        self.assertEqual(
            (detail_done["status"]["type"], detail_done["column_id"], detail_done["kanban_position"]),
            ("completed", None, None),
        )

    def test_flag_without_column_keeps_physical_flag_but_null_placement(self):
        flagless = self.make_subtask(self.block, title="Флаг без столбца")
        BacklogSubtask.objects.filter(pk=flagless.pk).update(on_kanban=True)

        detail_task = self.detail(flagless)

        self.assertEqual(
            (detail_task["on_kanban"], detail_task["column_id"], detail_task["kanban_position"]),
            (True, None, None),
        )


class SwaggerTests(IdempotencyTestBase):
    """Swagger строится (имена схем v2 не конфликтуют со старым API) и описывает контракт."""

    def operations(self):
        response = self.client.get("/swagger.json")
        self.assertEqual(response.status_code, 200)
        paths = response.json()["paths"]
        return {(method, path.split("/planner/v2")[1]): op for path, ops in paths.items() if "/planner/v2/" in path
                for method, op in ops.items() if method != "parameters"}

    def test_every_contract_route_is_documented(self):
        expected = {
            ("get", "/teams/{team_id}/tree/"), ("post", "/teams/{team_id}/stages/"),
            ("post", "/stages/{parent_id}/blocks/"), ("post", "/blocks/{parent_id}/tasks/"),
            ("post", "/tasks/{parent_id}/work-items/"), ("post", "/tasks/{id}/complete/"),
            ("post", "/tasks/{id}/move/"), ("post", "/blocks/{id}/move/"),
            ("patch", "/work-items/{id}/"), ("delete", "/work-items/{id}/"),
            *((method, f"/{kind}/{{id}}/") for kind in ("stages", "blocks", "tasks") for method in ("patch", "delete")),
            ("get", "/blocks/{id}/"), ("get", "/tasks/{id}/"),
            ("get", "/teams/{team_id}/kanban/"),  # этап Г3: чтение доски Канбана
            # этап Г4: настройка столбцов
            ("post", "/teams/{team_id}/kanban/columns/"), ("patch", "/teams/{team_id}/kanban/columns/{id}/"),
            ("post", "/teams/{team_id}/kanban/columns/{id}/move/"),
            # этап Г6: перемещение карточки
            ("post", "/teams/{team_id}/kanban/cards/{task_id}/move/"),
            # этап Г7: предпросмотр и удаление столбца (§13.5)
            ("get", "/teams/{team_id}/kanban/columns/{id}/deletion-preview/"),
            ("delete", "/teams/{team_id}/kanban/columns/{id}/"),
        }

        self.assertEqual(set(self.operations()), expected)

    def test_kanban_200_schema_matches_actual_payload(self):
        self.admin = self.make_admin()
        board = ensure_board(get_v2_access(self.admin, TEAM_ID))
        planned = KanbanColumn.objects.get(board=board, system_key="planned")
        KanbanColumn.objects.create(
            board=board, system_key=None, title="Ревью", title_key=column_title_key("Ревью"),
            color="#FFAA00", position=3,
        )

        def place(task, column, position):
            task.on_kanban, task.kanban_column, task.kanban_position = True, column, position
            task.save()

        with_executor = self.make_subtask(self.block, title="С исполнителем", executor=self.member)
        place(with_executor, planned, 0)
        without_executor = self.make_subtask(self.block, title="Без исполнителя", start=None, end=None)
        place(without_executor, planned, 1)

        swagger = self.client.get("/swagger.json")
        spec = swagger.json()["paths"]["/planner/v2/teams/{team_id}/kanban/"]["get"]["responses"]["200"]["schema"]
        response = self.get(f"/teams/{TEAM_ID}/kanban/")

        self.assertEqual(swagger.status_code, 200)
        self.assertEqual(response.status_code, 200, response.data)
        assert_conforms(self, spec, response.data, "root")

    def test_status_codes_and_parameters_match_contract(self):
        ops = self.operations()

        self.assertIn("200", ops[("post", "/tasks/{id}/move/")]["responses"])
        self.assertIn("200", ops[("post", "/tasks/{id}/complete/")]["responses"])
        self.assertIn("204", ops[("delete", "/tasks/{id}/")]["responses"])
        self.assertIn("version", [p["name"] for p in ops[("delete", "/stages/{id}/")]["parameters"]])
        for key in (("post", "/teams/{team_id}/stages/"), ("post", "/stages/{parent_id}/blocks/"),
                    ("post", "/blocks/{parent_id}/tasks/"), ("post", "/tasks/{parent_id}/work-items/"),
                    ("post", "/tasks/{id}/complete/")):
            self.assertIn("Idempotency-Key", [p["name"] for p in ops[key]["parameters"]])
        self.assertNotIn("Idempotency-Key", [p["name"] for p in ops[("post", "/tasks/{id}/move/")]["parameters"]])
        filters = [p["name"] for p in ops[("get", "/teams/{team_id}/tree/")]["parameters"]]
        self.assertEqual(filters, ["status", "executor", "date_from", "date_to", "on_kanban", "column_id"])
        kanban_filters = [p["name"] for p in ops[("get", "/teams/{team_id}/kanban/")]["parameters"]]
        self.assertEqual(kanban_filters, ["executor", "column_id", "date_from", "date_to"])
        self.assertIn("201", ops[("post", "/teams/{team_id}/kanban/columns/")]["responses"])
        self.assertIn("Idempotency-Key", [p["name"] for p in ops[("post", "/teams/{team_id}/kanban/columns/")]["parameters"]])
        for key in (("patch", "/teams/{team_id}/kanban/columns/{id}/"), ("post", "/teams/{team_id}/kanban/columns/{id}/move/")):
            self.assertNotIn("Idempotency-Key", [p["name"] for p in ops[key]["parameters"]])
        card_move = ("post", "/teams/{team_id}/kanban/cards/{task_id}/move/")
        self.assertIn("200", ops[card_move]["responses"])
        self.assertIn("409", ops[card_move]["responses"])
        self.assertIn("Idempotency-Key", [p["name"] for p in ops[card_move]["parameters"]])


class KanbanColumnWriteContractTests(IdempotencyTestBase):
    """Формы ответов записи Г4 (ТЗ §1) и соответствие схем Swagger фактическим ответам."""

    COLUMN_KEYS = ["id", "system_key", "title", "color", "position", "version"]
    MOVE_ITEM_KEYS = ["id", "position", "version"]

    def setUp(self):
        super().setUp()
        self.board = ensure_board(get_v2_access(self.curator, TEAM_ID))

    def test_create_response_shape_and_values(self):
        self.client.force_authenticate(self.curator)
        response = self.client.post(
            f"{BASE}/teams/{TEAM_ID}/kanban/columns/",
            {"title": "Ревью", "color": "#aabbcc", "board_version": 1},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(list(response.data), ["column", "board_version"])
        self.assertEqual(list(response.data["column"]), self.COLUMN_KEYS)
        self.assertEqual(response.data["column"], {
            "id": response.data["column"]["id"], "system_key": None, "title": "Ревью",
            "color": "#AABBCC", "position": 3, "version": 1,
        })
        self.assertEqual(response.data["board_version"], 2)

    def test_patch_response_shape_and_normalized_repeat(self):
        column = KanbanColumn.objects.create(
            board=self.board, system_key=None, title="Ревью", title_key=column_title_key("Ревью"),
            color="#FFAA00", position=3,
        )

        self.client.force_authenticate(self.curator)
        response = self.client.patch(
            f"{BASE}/teams/{TEAM_ID}/kanban/columns/{column.id}/",
            {"title": " Ревью от QA ", "version": 1, "board_version": 1}, format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(response.data), ["column", "board_version"])
        self.assertEqual(list(response.data["column"]), self.COLUMN_KEYS)
        self.assertEqual(response.data["column"]["title"], "Ревью от QA")
        self.assertEqual((response.data["column"]["version"], response.data["board_version"]), (2, 2))

    def test_move_response_matches_get_board(self):
        column = KanbanColumn.objects.create(
            board=self.board, system_key=None, title="Ревью", title_key=column_title_key("Ревью"),
            color="#FFAA00", position=3,
        )

        self.client.force_authenticate(self.curator)
        response = self.client.post(
            f"{BASE}/teams/{TEAM_ID}/kanban/columns/{column.id}/move/",
            {"position": 1, "version": 1, "board_version": 1}, format="json",
        )
        board = self.get(f"/teams/{TEAM_ID}/kanban/").data

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(response.data), ["columns", "board_version"])
        self.assertEqual([list(item) for item in response.data["columns"]], [self.MOVE_ITEM_KEYS] * 4)
        # Итог перестановки совпадает с GET доски (ТЗ §4).
        self.assertEqual(
            [(item["id"], item["position"]) for item in response.data["columns"]],
            [(item["id"], item["position"]) for item in board["columns"]],
        )
        self.assertEqual(response.data["board_version"], board["board_version"])

    def test_swagger_column_schemas_match_actual_payloads(self):
        column = KanbanColumn.objects.create(
            board=self.board, system_key=None, title="Ревью", title_key=column_title_key("Ревью"),
            color="#FFAA00", position=3,
        )
        swagger = self.client.get("/swagger.json")
        paths = swagger.json()["paths"]
        create_op = paths["/planner/v2/teams/{team_id}/kanban/columns/"]["post"]
        patch_op = paths["/planner/v2/teams/{team_id}/kanban/columns/{id}/"]["patch"]
        move_op = paths["/planner/v2/teams/{team_id}/kanban/columns/{id}/move/"]["post"]

        self.client.force_authenticate(self.curator)
        created = self.client.post(
            f"{BASE}/teams/{TEAM_ID}/kanban/columns/",
            {"title": "Демо", "color": "#BBCCDD", "board_version": 1}, format="json",
        )
        patched = self.client.patch(
            f"{BASE}/teams/{TEAM_ID}/kanban/columns/{column.id}/",
            {"color": "#ddccbb", "version": 1, "board_version": created.data["board_version"]}, format="json",
        )
        moved = self.client.post(
            f"{BASE}/teams/{TEAM_ID}/kanban/columns/{column.id}/move/",
            {"position": 1, "version": 2, "board_version": patched.data["board_version"]}, format="json",
        )

        self.assertEqual(swagger.status_code, 200)
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(patched.status_code, 200, patched.data)
        self.assertEqual(moved.status_code, 200, moved.data)
        assert_conforms(self, create_op["responses"]["201"]["schema"], created.data, "create")
        assert_conforms(self, patch_op["responses"]["200"]["schema"], patched.data, "patch")
        assert_conforms(self, move_op["responses"]["200"]["schema"], moved.data, "move")


class KanbanCardMoveContractTests(IdempotencyTestBase):
    """Форма ответа Г6 и `current` конфликта по схемам Swagger (контракт §13.3, §13.6)."""

    def setUp(self):
        super().setUp()
        self.admin = self.make_admin()
        self.board = ensure_board(get_v2_access(self.admin, TEAM_ID))
        self.planned = KanbanColumn.objects.get(board=self.board, system_key="planned")
        self.in_progress = KanbanColumn.objects.get(board=self.board, system_key="in_progress")
        self.neighbor = self.make_subtask(self.block, title="Сосед")
        BacklogSubtask.objects.filter(pk=self.neighbor.pk).update(
            on_kanban=True, kanban_column=self.planned, kanban_position=0
        )
        self.card = self.make_subtask(self.block, title="Карточка")
        BacklogSubtask.objects.filter(pk=self.card.pk).update(
            on_kanban=True, kanban_column=self.in_progress, kanban_position=0
        )
        self.card.refresh_from_db()

    def send_move(self, body):
        self.client.force_authenticate(self.admin)
        return self.client.post(
            f"{BASE}/teams/{TEAM_ID}/kanban/cards/{self.card.id}/move/", body, format="json"
        )

    def test_swagger_card_move_schema_matches_actual_response_and_conflict(self):
        swagger = self.client.get("/swagger.json")
        op = swagger.json()["paths"][
            "/planner/v2/teams/{team_id}/kanban/cards/{task_id}/move/"
        ]["post"]
        response_schema = op["responses"]["200"]["schema"]
        task_schema = response_schema["properties"]["task"]

        # Переход между столбцами: в ответе исходный, затем целевой.
        moved = self.send_move({"column_id": self.planned.id, "version": 1, "board_version": 1, "position": 0})
        self.assertEqual(swagger.status_code, 200)
        self.assertEqual(moved.status_code, 200, moved.data)
        self.assertEqual([item["id"] for item in moved.data["columns"]],
                         [self.in_progress.id, self.planned.id])
        assert_conforms(self, response_schema, moved.data, "move")

        # Перестановка внутри столбца: один столбец, тот же контракт.
        reordered = self.send_move({"column_id": self.planned.id, "version": 2, "board_version": 2, "position": 1})
        self.assertEqual(reordered.status_code, 200, reordered.data)
        self.assertEqual([item["id"] for item in reordered.data["columns"]], [self.planned.id])
        assert_conforms(self, response_schema, reordered.data, "reorder")

        # Конфликт: `current` содержит задачу по контракту и версию доски.
        stale = self.send_move({"column_id": self.in_progress.id, "version": 2, "board_version": 3})
        self.assertEqual((stale.status_code, stale.data["code"]), (409, "version_conflict"))
        self.assertEqual(list(stale.data), ["code", "message", "fields", "current"])
        self.assertEqual(list(stale.data["current"]), ["task", "board_version"])
        assert_conforms(self, task_schema, stale.data["current"]["task"], "conflict.task")
        self.assertEqual(stale.data["current"]["board_version"], 3)
