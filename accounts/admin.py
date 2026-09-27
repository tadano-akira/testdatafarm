from django.contrib import admin

from .models import AuthLog, UserAuth


@admin.register(UserAuth)
class UserAuthAdmin(admin.ModelAdmin):
    list_display = ("user", "email_verified_at", "google_linked", "created_at")
    search_fields = ("user__username", "user__email")
    readonly_fields = ("user", "google_sub", "created_at")

    @admin.display(boolean=True, description="Google連携")
    def google_linked(self, obj):
        return bool(obj.google_sub)


@admin.register(AuthLog)
class AuthLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "event", "method", "email", "request_ip", "detail")
    list_filter = ("event", "method")
    search_fields = ("email", "request_ip")
    readonly_fields = [f.name for f in AuthLog._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
