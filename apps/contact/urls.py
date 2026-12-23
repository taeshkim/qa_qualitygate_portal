from django.urls import path

from . import views

app_name = "contact"

urlpatterns = [
    path("", views.index, name="index"),
    path("new/", views.create, name="create"),
    path("board/", views.board, name="board"),
    # 관리자 (고정 경로가 <int:pk> 보다 먼저 와도 충돌 없음 — pk 는 정수만)
    path("admin/", views.admin_list, name="admin_list"),
    path("admin/<int:pk>/", views.admin_detail, name="admin_detail"),
    path("admin/<int:pk>/process/", views.admin_process, name="admin_process"),
    path("admin/<int:pk>/comment/", views.admin_comment, name="admin_comment"),
    path("admin/<int:pk>/delete/", views.admin_delete, name="admin_delete"),
    # 작성자
    path("<int:pk>/", views.detail, name="detail"),
    path("<int:pk>/edit/", views.edit, name="edit"),
    path("<int:pk>/delete/", views.delete, name="delete"),
    path("<int:pk>/comment/", views.comment, name="comment"),
    path("<int:pk>/attachments/<int:aid>/", views.attachment, name="attachment"),
]
