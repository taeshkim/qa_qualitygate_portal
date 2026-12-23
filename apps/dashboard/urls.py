from django.urls import path
from . import views

app_name = "dashboard"

urlpatterns = [
    path("", views.index, name="index"),
    path("dashboard/tab/", views.set_tab, name="set_tab"),
    path("weekly/", views.weekly, name="weekly"),
    path("weekly/items/", views.weekly_items, name="weekly_items"),
]
