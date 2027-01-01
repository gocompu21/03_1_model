from django.contrib import admin

from .models import Digest, Message, Outbound, Room


class ReadOnlyAdmin(admin.ModelAdmin):
    """보기만 한다. 고치거나 지우지 못한다."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Room)
class RoomAdmin(ReadOnlyAdmin):
    list_display = ("name", "is_group", "reply_allowed", "log_only", "is_new", "last_seen_at", "deleted_at")


@admin.register(Message)
class MessageAdmin(ReadOnlyAdmin):
    list_display = (
        "received_at", "room", "sender", "text_short", "reply_short",
        "status", "elapsed_ms", "error_code",
    )
    list_filter = ("status", "room")
    list_select_related = ("room",)
    search_fields = ("text", "reply")
    date_hierarchy = "received_at"

    @admin.display(description="받은 글")
    def text_short(self, obj):
        return obj.text[:60]

    @admin.display(description="답")
    def reply_short(self, obj):
        return obj.reply[:60]


@admin.register(Outbound)
class OutboundAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "target_name", "text", "status", "reason", "confirmed_at", "reported_at")
    list_filter = ("status",)


@admin.register(Digest)
class DigestAdmin(ReadOnlyAdmin):
    list_display = ("day", "status", "reason", "room_count", "total", "left_out", "handed_at", "reported_at")
