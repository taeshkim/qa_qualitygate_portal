from django.contrib import admin

from .models import ContactAttachment, ContactComment, ContactHistory, ContactItem


class _ReadOnlyInline(admin.TabularInline):
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class ContactCommentInline(_ReadOnlyInline):
    model = ContactComment
    fields = ("created_at", "kind", "author", "body")
    readonly_fields = fields


class ContactHistoryInline(_ReadOnlyInline):
    model = ContactHistory
    fields = ("created_at", "actor", "from_status", "to_status")
    readonly_fields = fields


class ContactAttachmentInline(_ReadOnlyInline):
    model = ContactAttachment
    fields = ("created_at", "original_name", "size", "content_type", "uploaded_by")
    readonly_fields = fields


@admin.register(ContactItem)
class ContactItemAdmin(admin.ModelAdmin):
    """개선·의견 접수 — 조회 위주. 처리는 포털의 /contact/admin/ 화면에서 한다."""

    list_display = ("id", "category", "title", "author", "status", "created_at", "handled_at", "edited_at")
    list_filter = ("status", "category")
    list_select_related = ("author", "handled_by")
    search_fields = ("title", "body", "author__username", "author__email", "author__first_name", "author__last_name")
    date_hierarchy = "created_at"
    readonly_fields = ("author", "handled_by", "handled_at", "created_at", "updated_at", "edited_at")
    inlines = [ContactAttachmentInline, ContactCommentInline, ContactHistoryInline]

    def has_add_permission(self, request):
        return False
