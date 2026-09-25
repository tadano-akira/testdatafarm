from django.contrib import admin

from .models import GeneratedFile, GenerationJob, GenerationPreset, ServiceSetting


@admin.register(ServiceSetting)
class ServiceSettingAdmin(admin.ModelAdmin):
    list_display = ("accepting_jobs", "suspend_message", "updated_at")

    def has_add_permission(self, request):
        return not ServiceSetting.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


class GeneratedFileInline(admin.TabularInline):
    model = GeneratedFile
    extra = 0
    can_delete = False
    readonly_fields = ("kind", "target_date", "filename", "storage_key", "size", "sha256", "deletion_status", "deleted_at")


@admin.register(GenerationJob)
class GenerationJobAdmin(admin.ModelAdmin):
    list_display = ("id", "owner", "status", "planned_rows", "generated_rows", "created_at", "expires_at", "file_deletion_status")
    list_filter = ("status", "file_deletion_status", "enqueue_failed")
    search_fields = ("id", "owner__email")
    readonly_fields = [f.name for f in GenerationJob._meta.fields]
    inlines = [GeneratedFileInline]

    def has_add_permission(self, request):
        return False


@admin.register(GenerationPreset)
class GenerationPresetAdmin(admin.ModelAdmin):
    list_display = ("name", "owner", "updated_at")
    search_fields = ("name", "owner__email")
