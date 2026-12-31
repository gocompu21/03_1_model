from django.urls import path

from . import views

app_name = "anbujang"

urlpatterns = [
    path("messages/", views.messages, name="messages"),
]
