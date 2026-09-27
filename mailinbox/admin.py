from django.contrib import admin, messages
from django.utils.html import format_html

from . import ingest
from .models import AccountEvent, AllowedTargetDomain, InboundMail


@admin.register(InboundMail)
class InboundMailAdmin(admin.ModelAdmin):
    list_display = ("received_at", "envelope_to", "subject", "status", "attempts", "mailpit_link", "r2_deleted")
    list_filter = ("status", "r2_deleted")
    search_fields = ("envelope_to", "subject", "receipt_id", "message_id")
    readonly_fields = [f.name for f in InboundMail._meta.fields]
    actions = ["retry_import"]

    def has_add_permission(self, request):
        return False

    @admin.display(description="Mailpit")
    def mailpit_link(self, obj):
        if not obj.mailpit_id:
            return "—"
        return format_html('<a href="/mailpit/view/{}" target="_blank" rel="noopener">表示</a>', obj.mailpit_id)

    @admin.action(description="選択した取り込み失敗を再試行する")
    def retry_import(self, request, queryset):
        n = ingest.retry_failed(list(queryset.values_list("receipt_id", flat=True)))
        self.message_user(request, f"{n}件を再試行の対象に戻しました。次回の取り込みで処理します。", messages.SUCCESS)


@admin.register(AllowedTargetDomain)
class AllowedTargetDomainAdmin(admin.ModelAdmin):
    list_display = ("domain", "include_subdomains", "note", "created_at")
    search_fields = ("domain",)


@admin.register(AccountEvent)
class AccountEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", "account", "kind", "ok", "http_status", "detail")
    list_filter = ("kind", "ok")
    search_fields = ("account__email",)
    readonly_fields = [f.name for f in AccountEvent._meta.fields]

    def has_add_permission(self, request):
        return False
