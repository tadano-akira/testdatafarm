from django.contrib import admin

from .models import SampleSignup


@admin.register(SampleSignup)
class SampleSignupAdmin(admin.ModelAdmin):
    list_display = ("email", "created_at", "mail_sent_at", "verified_at")
    search_fields = ("email",)
    readonly_fields = ("email", "token_hash", "created_at", "mail_sent_at", "verified_at")
