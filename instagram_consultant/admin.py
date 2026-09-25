from django.contrib import admin
from .models import InstagramLead, InstagramMessage


class InstagramMessageInline(admin.TabularInline):
    model = InstagramMessage
    extra = 0
    readonly_fields = ["role", "text", "created_at"]
    can_delete = False
    ordering = ["created_at"]


@admin.register(InstagramLead)
class InstagramLeadAdmin(admin.ModelAdmin):
    list_display = ["username", "name", "handoff_active", "updated_at", "created_at"]
    list_filter = ["handoff_active"]
    list_editable = ["handoff_active"]
    inlines = [InstagramMessageInline]
    readonly_fields = ["contact_id", "created_at"]
