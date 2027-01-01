from django.urls import path

from . import panel

app_name = "anbujang_panel"

urlpatterns = [
    path("", panel.index, name="index"),
    path("room/<int:pk>/", panel.index, name="room"),
    path("room/<int:pk>/days/", panel.days, name="days"),
    path("video/<str:number>/", panel.video, name="video"),
    path("log/", panel.log, name="log"),
    path("log/<int:pk>/", panel.log, name="message"),
    path("settings/", panel.settings_page, name="settings"),
    path("settings/<slug:part>/", panel.settings_page, name="settings"),
    path("help/", panel.help_page, name="help"),
    path("help/<slug:part>/", panel.help_page, name="help"),
    path("quota/", panel.quota, name="quota"),
    path("limit/", panel.save_limit, name="save_limit"),
    path("notify/", panel.save_notify, name="save_notify"),
    path("digest/", panel.save_digest, name="save_digest"),
    path("digest/make/", panel.make_digest, name="make_digest"),
    path("owner/", panel.save_owner, name="save_owner"),
    path("photos/", panel.photo_list, name="photo_list"),
    path("photos/<int:pk>/", panel.photo, name="photo"),
    path("memories/<int:pk>/delete/", panel.delete_memory, name="delete_memory"),
    path("rooms/<int:pk>/summary/delete/", panel.delete_summary, name="delete_summary"),
    path("photos/<int:pk>/small/", panel.photo_small, name="photo_small"),
    path("rooms/add/", panel.add_room, name="add_room"),
    path("rooms/join/", panel.join_room, name="join_room"),
    path("rooms/<int:pk>/", panel.switch_room, name="switch_room"),
    path("rooms/<int:pk>/edit/", panel.edit_room, name="edit_room"),
    path("rooms/<int:pk>/delete/", panel.delete_room, name="delete_room"),
    path("rooms/<int:pk>/restore/", panel.restore_room, name="restore_room"),
]
