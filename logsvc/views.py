"""画面(仕様書第3節・第12.1節)。すべての参照・操作で所有者を検証する。"""

from __future__ import annotations

import uuid

from allauth.account.decorators import verified_email_required
from django.conf import settings
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from generator import TIMEZONE_LABEL
from generator.config import ConfigError, GenerationConfig, default_config_dict, upgrade_config_dict

from . import services, storage
from .forms import ConditionForms
from .models import FileKind, GeneratedFile, GenerationJob, GenerationPreset, JobStatus, ServiceSetting


def home(request):
    if request.user.is_authenticated:
        return redirect("logsvc:mypage")
    return redirect("account_login")


def _parse_uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _render_form(request, forms: ConditionForms, *, preview=None, preset=None, edit_preset=None, status=200):
    service = ServiceSetting.load()
    return render(
        request,
        "logsvc/job_form.html",
        {
            "forms": forms,
            "preview": preview,
            "preset": preset,
            "edit_preset": edit_preset,
            "submit_token": uuid.uuid4(),
            "timezone_label": TIMEZONE_LABEL,
            "service": service,
            "include_url": settings.LOGSVC_CSV_INCLUDE_URL,
        },
        status=status,
    )


def _preset_from_post(request) -> GenerationPreset | None:
    preset_id = _parse_uuid(request.POST.get("preset_id"))
    if preset_id is None:
        return None
    return GenerationPreset.objects.filter(pk=preset_id, owner=request.user).first()


# ---------------------------------------------------------------------------
# マイページ・ジョブ
# ---------------------------------------------------------------------------


@verified_email_required
@require_GET
def mypage(request):
    jobs = request.user.jobs.prefetch_related("files").all()[:100]
    return render(
        request,
        "logsvc/mypage.html",
        {"jobs": jobs, "now": timezone.now(), "service": ServiceSetting.load(), "timezone_label": TIMEZONE_LABEL},
    )


@verified_email_required
@require_GET
def job_new(request):
    config = default_config_dict(timezone.localdate())
    preset = None
    if preset_id := _parse_uuid(request.GET.get("preset")):
        preset = get_object_or_404(GenerationPreset, pk=preset_id, owner=request.user)
        config = upgrade_config_dict(preset.config)
    elif job_id := _parse_uuid(request.GET.get("from_job")):
        job = get_object_or_404(GenerationJob, pk=job_id, owner=request.user)
        config = upgrade_config_dict(job.config_snapshot)
    return _render_form(request, ConditionForms(config=config), preset=preset)


@verified_email_required
@require_POST
def job_preview(request):
    forms = ConditionForms(request.POST)
    preset = _preset_from_post(request)
    if not forms.is_valid():
        return _render_form(request, forms, preset=preset, status=400)
    return _render_form(request, forms, preview=services.build_preview(forms.config), preset=preset)


@verified_email_required
@require_POST
def job_create(request):
    forms = ConditionForms(request.POST)
    preset = _preset_from_post(request)
    if not forms.is_valid():
        return _render_form(request, forms, preset=preset, status=400)
    token = _parse_uuid(request.POST.get("submit_token")) or uuid.uuid4()
    try:
        job = services.create_job(request.user, forms.config, submit_token=token, preset=preset)
    except services.SubmissionRejected as exc:
        messages.error(request, str(exc))
        return _render_form(request, forms, preview=services.build_preview(forms.config), preset=preset, status=409)
    messages.success(request, "生成ジョブを登録しました。")
    return redirect("logsvc:job_detail", job_id=job.id)


def _owned_job(request, job_id) -> GenerationJob:
    return get_object_or_404(GenerationJob, pk=job_id, owner=request.user)


@verified_email_required
@require_GET
def job_detail(request, job_id):
    job = _owned_job(request, job_id)
    files = list(job.files.all())
    return render(
        request,
        "logsvc/job_detail.html",
        {
            "job": job,
            "config": job.config_snapshot,
            "csv_files": [f for f in files if f.kind == FileKind.CSV],
            "other_files": [f for f in files if f.kind != FileKind.CSV],
            "downloadable": job.is_downloadable(),
            "timezone_label": TIMEZONE_LABEL,
            "observed": {k: v * 100 for k, v in job.stats.get("observed_rates", {}).items()},
            "expected": {k: v * 100 for k, v in job.stats.get("expected_rates", {}).items()},
            "token_same": uuid.uuid4(),
            "token_new": uuid.uuid4(),
        },
    )


@verified_email_required
@require_GET
def job_status(request, job_id):
    job = _owned_job(request, job_id)
    return JsonResponse(
        {
            "status": job.status,
            "status_label": job.get_status_display(),
            "progress": job.progress_percent,
            "generated_rows": job.generated_rows,
            "planned_rows": job.planned_rows,
            "active": job.is_active,
            "downloadable": job.is_downloadable(),
            "error": job.error_summary if job.status == JobStatus.FAILED else "",
        }
    )


@verified_email_required
@require_POST
def job_regenerate(request, job_id):
    job = _owned_job(request, job_id)
    try:
        config = GenerationConfig.from_dict(upgrade_config_dict(job.config_snapshot))
    except ConfigError as exc:
        messages.error(request, f"このジョブの条件は現在の検証規則で再生成できません: {exc}")
        return redirect("logsvc:job_detail", job_id=job.id)
    seed = job.seed if request.POST.get("mode") == "same_seed" else services.new_seed()
    token = _parse_uuid(request.POST.get("submit_token")) or uuid.uuid4()
    try:
        new_job = services.create_job(request.user, config, submit_token=token, preset=job.preset, seed=seed)
    except services.SubmissionRejected as exc:
        messages.error(request, str(exc))
        return redirect("logsvc:job_detail", job_id=job.id)
    messages.success(request, "同じ条件で新しいジョブを登録しました。")
    return redirect("logsvc:job_detail", job_id=new_job.id)


# ---------------------------------------------------------------------------
# ダウンロード(第13節)
# ---------------------------------------------------------------------------


@verified_email_required
@require_GET
def file_download(request, file_id):
    f = get_object_or_404(GeneratedFile.objects.select_related("job"), pk=file_id, job__owner=request.user)
    job = f.job
    if job.status == JobStatus.EXPIRED or (job.expires_at and timezone.now() >= job.expires_at):
        return render(request, "logsvc/expired.html", {"job": job}, status=410)
    if job.status != JobStatus.COMPLETED:
        raise Http404
    content_type = {"csv": "text/csv; charset=utf-8", "zip": "application/zip", "manifest": "application/json"}[f.kind]
    prefix = settings.LOGSVC_X_ACCEL_REDIRECT_PREFIX
    if prefix:
        # 認可はDjangoで行い、大容量の転送はリバースプロキシの内部転送に任せる
        response = HttpResponse(content_type=content_type)
        response["X-Accel-Redirect"] = prefix.rstrip("/") + "/" + f.storage_key
        response["X-Accel-Buffering"] = "no"
        response["Content-Disposition"] = f'attachment; filename="{f.filename}"'
        return response
    path = storage.path_for_key(f.storage_key)
    if not path.exists():
        raise Http404
    return FileResponse(open(path, "rb"), as_attachment=True, filename=f.filename, content_type=content_type)


# ---------------------------------------------------------------------------
# 保存条件
# ---------------------------------------------------------------------------


def _save_preset(request, forms: ConditionForms, preset: GenerationPreset | None):
    name = (forms.basic.cleaned_data.get("preset_name") or "").strip()
    if not name:
        forms.basic.add_error("preset_name", "保存条件名を入力してください。")
        return None
    config = forms.config.to_dict()
    try:
        with transaction.atomic():
            if preset is None:
                if request.user.presets.count() >= settings.LOGSVC_MAX_PRESETS_PER_USER:
                    forms.basic.add_error("preset_name", f"保存条件は{settings.LOGSVC_MAX_PRESETS_PER_USER}件までです。")
                    return None
                preset = GenerationPreset(owner=request.user)
            preset.name = name
            preset.schema_version = config["schema_version"]
            preset.config = config
            preset.save()
    except IntegrityError:
        forms.basic.add_error("preset_name", "同じ名前の保存条件があります。別の名前にしてください。")
        return None
    return preset


@verified_email_required
def preset_list(request):
    if request.method == "POST":
        forms = ConditionForms(request.POST)
        if forms.is_valid() and (preset := _save_preset(request, forms, None)):
            messages.success(request, f"条件「{preset.name}」を保存しました。")
            return redirect("logsvc:preset_list")
        return _render_form(request, forms, preset=_preset_from_post(request), status=400)
    return render(request, "logsvc/preset_list.html", {"presets": request.user.presets.all()})


@verified_email_required
def preset_edit(request, preset_id):
    preset = get_object_or_404(GenerationPreset, pk=preset_id, owner=request.user)
    if request.method == "POST":
        forms = ConditionForms(request.POST)
        if forms.is_valid() and _save_preset(request, forms, preset):
            messages.success(request, f"条件「{preset.name}」を更新しました。")
            return redirect("logsvc:preset_list")
        return _render_form(request, forms, preset=preset, edit_preset=preset, status=400)
    forms = ConditionForms(config=upgrade_config_dict(preset.config), preset_name=preset.name)
    return _render_form(request, forms, preset=preset, edit_preset=preset)


@verified_email_required
@require_POST
def preset_delete(request, preset_id):
    preset = get_object_or_404(GenerationPreset, pk=preset_id, owner=request.user)
    name = preset.name
    preset.delete()  # ジョブの条件スナップショットは残る
    messages.success(request, f"条件「{name}」を削除しました。")
    return redirect("logsvc:preset_list")


@verified_email_required
@require_POST
def preset_duplicate(request, preset_id):
    preset = get_object_or_404(GenerationPreset, pk=preset_id, owner=request.user)
    if request.user.presets.count() >= settings.LOGSVC_MAX_PRESETS_PER_USER:
        messages.error(request, f"保存条件は{settings.LOGSVC_MAX_PRESETS_PER_USER}件までです。")
        return redirect("logsvc:preset_list")
    existing = set(request.user.presets.values_list("name", flat=True))
    base = f"{preset.name[:90]} のコピー"
    name, i = base, 2
    while name in existing:
        name, i = f"{base}{i}", i + 1
    copy = GenerationPreset.objects.create(owner=request.user, name=name, schema_version=preset.schema_version, config=preset.config)
    messages.success(request, f"条件「{copy.name}」を作成しました。")
    return redirect(reverse("logsvc:preset_edit", args=[copy.id]))
