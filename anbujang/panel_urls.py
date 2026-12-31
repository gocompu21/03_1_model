from django.urls import path

from . import panel

app_name = "anbujang_panel"

urlpatterns = [
    path("", panel.index, name="index"),
    path("limit/", panel.save_limit, name="save_limit"),
    path("notify/", panel.save_notify, name="save_notify"),
    path("owner/", panel.save_owner, name="save_owner"),
    path("photos/<int:pk>/", panel.photo, name="photo"),
    path("memories/<int:pk>/delete/", panel.delete_memory, name="delete_memory"),
    path("rooms/<int:pk>/summary/delete/", panel.delete_summary, name="delete_summary"),
    path("rooms/add/", panel.add_room, name="add_room"),
    path("rooms/<int:pk>/", panel.switch_room, name="switch_room"),
    path("rooms/<int:pk>/edit/", panel.edit_room, name="edit_room"),
    path("rooms/<int:pk>/delete/", panel.delete_room, name="delete_room"),
    path("rooms/<int:pk>/restore/", panel.restore_room, name="restore_room"),
]
