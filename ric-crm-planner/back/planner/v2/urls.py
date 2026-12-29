from django.urls import path

from . import views

urlpatterns = [
    path("teams/<int:team_id>/tree/", views.TeamTreeView.as_view(), name="planner-v2-team-tree"),
    path("teams/<int:team_id>/kanban/", views.TeamKanbanView.as_view(), name="planner-v2-team-kanban"),
    path("teams/<int:team_id>/kanban/columns/", views.ColumnCreateView.as_view(), name="planner-v2-kanban-column-create"),
    path("teams/<int:team_id>/kanban/columns/<int:pk>/", views.ColumnView.as_view(), name="planner-v2-kanban-column"),
    path("teams/<int:team_id>/kanban/columns/<int:pk>/move/", views.ColumnMoveView.as_view(), name="planner-v2-kanban-column-move"),
    path("teams/<int:team_id>/kanban/columns/<int:pk>/deletion-preview/", views.ColumnDeletionPreviewView.as_view(), name="planner-v2-kanban-column-deletion-preview"),
    path("teams/<int:team_id>/kanban/cards/<int:task_id>/move/", views.CardMoveView.as_view(), name="planner-v2-kanban-card-move"),
    path("teams/<int:team_id>/stages/", views.StageCreateView.as_view(), name="planner-v2-stage-create"),
    path("stages/<int:parent_id>/blocks/", views.BlockCreateView.as_view(), name="planner-v2-block-create"),
    path("blocks/<int:parent_id>/tasks/", views.TaskCreateView.as_view(), name="planner-v2-task-create"),
    path("tasks/<int:parent_id>/work-items/", views.WorkItemCreateView.as_view(), name="planner-v2-work-create"),
    path("stages/<int:pk>/", views.StageView.as_view(), name="planner-v2-stage"),
    path("blocks/<int:pk>/", views.BlockView.as_view(), name="planner-v2-block"),
    path("tasks/<int:pk>/", views.TaskView.as_view(), name="planner-v2-task"),
    path("tasks/<int:pk>/complete/", views.TaskCompleteView.as_view(), name="planner-v2-task-complete"),
    path("tasks/<int:pk>/move/", views.TaskMoveView.as_view(), name="planner-v2-task-move"),
    path("blocks/<int:pk>/move/", views.BlockMoveView.as_view(), name="planner-v2-block-move"),
    path("work-items/<int:pk>/", views.WorkItemView.as_view(), name="planner-v2-work-item"),
]
