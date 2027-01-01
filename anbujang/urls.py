from django.urls import path

from . import views

app_name = "anbujang"

urlpatterns = [
    path("messages/", views.messages, name="messages"),
    path("log/", views.log, name="log"),
    path("photos/", views.save_photo, name="save_photo"),
    path("sent/", views.sent, name="sent"),
    path("digest/", views.digest, name="digest"),
    path("rooms/", views.rooms, name="rooms"),
    path("rooms/seen/", views.rooms_seen, name="rooms_seen"),
]
