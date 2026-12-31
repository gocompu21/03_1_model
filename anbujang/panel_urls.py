from django.urls import path

from . import panel

app_name = "anbujang_panel"

urlpatterns = [
    path("", panel.index, name="index"),
    path("limit/", panel.save_limit, name="save_limit"),
    path("notify/", panel.save_notify, name="save_notify"),
    path("owner/", panel.save_owner, name="save_owner"),
    path("photos/", panel.photo_list, name="photo_list"),
    path("photos/<int:pk>/", panel.photo, name="photo"),
    path("photos/<int:pk>/small/", panel.photo_small, name="photo_small"),
    path("rooms/add/", panel.add_room, name="add_room"),
    path("rooms/<int:pk>/", panel.switch_room, name="switch_room"),
    path("rooms/<int:pk>/edit/", panel.edit_room, name="edit_room"),
    path("rooms/<int:pk>/delete/", panel.delete_room, name="delete_room"),
    path("rooms/<int:pk>/restore/", panel.restore_room, name="restore_room"),
]
