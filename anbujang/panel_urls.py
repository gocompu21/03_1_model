from django.urls import path

from . import panel

app_name = "anbujang_panel"

urlpatterns = [
    path("", panel.index, name="index"),
    path("limit/", panel.save_limit, name="save_limit"),
    path("rooms/<int:pk>/", panel.switch_room, name="switch_room"),
]
