from django.urls import path

from . import views

app_name = "anbujang"

urlpatterns = [
    path("messages/", views.messages, name="messages"),
    path("rooms/", views.rooms, name="rooms"),
    path("rooms/seen/", views.rooms_seen, name="rooms_seen"),
]
