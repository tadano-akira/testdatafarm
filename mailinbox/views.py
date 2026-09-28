"""メールテストの画面(管理者専用)。"""

from __future__ import annotations

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from testdata import users

from . import connectors, mailpit, net, runs
from .connectors.mapping_suggest import suggest_mapping
from .models import AccountStatus, AllowedTargetDomain, InboundMail, InboundMailStatus, RunMode, RunStatus, TestRun


def staff_check(request):
    """nginx の auth_request から呼ばれる。Mailpit の画面を管理者だけに見せるための判定。

    204: 管理者 / 401: 未ログイン(nginx がログイン画面へ転送) / 403: 管理者以外
    """
    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    if not (request.user.is_active and request.user.is_staff):
        return HttpResponse(status=403)
    return HttpResponse(status=204)


class RunForm(forms.Form):
    count = forms.IntegerField(label="件数", min_value=1, max_value=runs.MAX_ACCOUNTS, initial=10)
    mail_timeout_minutes = forms.IntegerField(
        label="メール待ちの期限(分)", min_value=1, max_value=7 * 24 * 60, initial=60,
        help_text="開始からこの時間内にメールが届かないアドレスを「要確認」にします。",
    )
    memo = forms.CharField(label="メモ", max_length=200, required=False, widget=forms.TextInput(attrs={"class": "wide"}))
    mode = forms.ChoiceField(label="動作モード", choices=RunMode.choices, initial=RunMode.RECEIVE_ONLY, widget=forms.RadioSelect)
    connector = forms.ChoiceField(label="コネクター", choices=connectors.choices(), required=False)
    register_rate = forms.FloatField(label="登録速度(件/秒)", min_value=0.01, max_value=20, initial=1.0, required=False)
    register_concurrency = forms.IntegerField(label="登録の同時実行数", min_value=1, max_value=10, initial=2, required=False)
    verify_concurrency = forms.IntegerField(label="認証の同時実行数", min_value=1, max_value=10, initial=2, required=False)
    max_attempts = forms.IntegerField(
        label="再試行の上限", min_value=1, max_value=10, initial=3, required=False, help_text="429・5xx などの一時的な失敗を再試行する回数の上限。"
    )


CONNECTOR_FIELDS = ("register_rate", "register_concurrency", "verify_concurrency", "max_attempts")


def sample_remaining() -> int:
    from sampletarget.views import remaining_today

    return remaining_today()


def uses_sample_target(run: TestRun) -> bool:
    """実行の登録画面が、このサービスのサンプル対象サービスか。"""
    from urllib.parse import urlsplit

    url = (run.connector_config or {}).get("signup_url", "")
    return (
        run.mode == RunMode.CONNECTOR
        and urlsplit(url).hostname == urlsplit(settings.PUBLIC_BASE_URL).hostname
        and urlsplit(url).path.startswith("/sample-target/")
    )


def _connector_forms(data=None) -> dict[str, forms.Form]:
    return {key: cls.config_form_class(data, prefix=key) for key, cls in connectors.REGISTRY.items()}


@staff_member_required
def run_list(request):
    run_qs = TestRun.objects.all()[:100]
    unlinked = InboundMail.objects.filter(account__isnull=True).count()
    failed = InboundMail.objects.filter(status=InboundMailStatus.FAILED).count()
    return render(request, "mailinbox/run_list.html", {"runs": run_qs, "unlinked": unlinked, "failed": failed})


@staff_member_required
def run_new(request):
    data = request.POST or None
    form = RunForm(data)
    config_forms = _connector_forms(data)
    if request.method == "POST" and form.is_valid():
        cd = dict(form.cleaned_data)
        kwargs = {k: cd[k] for k in ("count", "mail_timeout_minutes", "memo")}
        config_ok = True
        if cd["mode"] == RunMode.CONNECTOR:
            config_form = config_forms.get(cd["connector"])
            if config_form is None:
                form.add_error("connector", "コネクターを選択してください。")
                config_ok = False
            elif not config_form.is_valid():
                config_ok = False
            else:
                kwargs.update(connector=cd["connector"], connector_config=config_form.cleaned_data)
                kwargs.update({k: cd[k] if cd[k] is not None else RunForm.base_fields[k].initial for k in CONNECTOR_FIELDS})
        if config_ok:
            try:
                run = runs.create_run(user=request.user, **kwargs)
            except (runs.RunError, ValueError) as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f"実行 {run.run_id} を作成しました({run.account_count:,}件)。")
                remaining = sample_remaining()
                if uses_sample_target(run) and run.account_count > remaining:
                    messages.warning(
                        request,
                        f"サンプル対象サービスの確認メールは、直近24時間であと{remaining:,}通しか送れません。"
                        f"超えた分は「要確認(HTTP 429)」になります。時間をおいて「登録待ちに戻す」で再開できます。",
                    )
                return redirect("mailinbox:run_detail", run_id=run.run_id)
    example = runs.make_address(runs.next_run_id(), 1)
    return render(
        request,
        "mailinbox/run_new.html",
        {
            "form": form,
            "example": example,
            "connector_forms": [(key, connectors.REGISTRY[key], f) for key, f in config_forms.items()],
            "connector_fields": [form[name] for name in CONNECTOR_FIELDS],
            "allowed_domains": AllowedTargetDomain.objects.all(),
            "sample_remaining": sample_remaining(),
            "sample_limit": settings.SAMPLE_TARGET_DAILY_LIMIT,
        },
    )


@staff_member_required
def run_detail(request, run_id):
    run = get_object_or_404(TestRun, run_id=run_id)
    status_filter = request.GET.get("status", "")
    accounts = run.accounts.all()
    if status_filter in AccountStatus.values:
        accounts = accounts.filter(status=status_filter)
    page = Paginator(accounts.prefetch_related("mails"), 100).get_page(request.GET.get("page"))
    rows = []
    for a in page:
        first = min(a.mails.all(), key=lambda m: m.received_at, default=None)
        rows.append({"account": a, "mail_count": len(a.mails.all()), "first_mail": first})
    return render(
        request,
        "mailinbox/run_detail.html",
        {
            "run": run,
            "summary": runs.status_summary(run),
            "page": page,
            "rows": rows,
            "status_filter": status_filter,
            "mailpit_search_url": mailpit.search_url(run.run_id),
            "RunStatus": RunStatus,
            "connector": runs.run_connector(run),
            "retryable": runs.retryable_accounts(run).count() if run.mode == RunMode.CONNECTOR else 0,
        },
    )


@staff_member_required
def account_detail(request, run_id, seq):
    run = get_object_or_404(TestRun, run_id=run_id)
    account = get_object_or_404(run.accounts, seq=seq)
    return render(
        request,
        "mailinbox/account_detail.html",
        {
            "run": run,
            "account": account,
            "events": account.events.all(),
            "mails": account.mails.order_by("received_at"),
            "profile_rows": [(label, account.profile.get(key, "")) for key, label in users.FIELDS.items()] if account.profile else [],
        },
    )


@staff_member_required
@require_POST
def run_action(request, run_id, action):
    run = get_object_or_404(TestRun, run_id=run_id)
    handlers = {"start": runs.start_run, "pause": runs.pause_run, "resume": runs.resume_run, "finish": runs.finish_run}
    labels = {"start": "開始", "pause": "停止", "resume": "再開", "finish": "終了"}
    if action == "delete":
        try:
            result = runs.delete_run(run)
        except (runs.RunError, mailpit.MailpitError) as exc:
            messages.error(request, f"削除できませんでした: {exc}")
            return redirect("mailinbox:run_detail", run_id=run_id)
        messages.success(request, f"実行 {run_id} を削除しました(受信メール{result['mails']}件を含む)。")
        return redirect("mailinbox:run_list")
    if action == "retry":
        try:
            n = runs.retry_unregistered(run)
        except runs.RunError as exc:
            messages.error(request, str(exc))
        else:
            run.refresh_from_db()
            hint = "「再開」を押すと登録を始めます。" if run.status == RunStatus.PAUSED else "実行エンジンが順に登録します。"
            messages.success(request, f"{n}件を「登録待ち」に戻しました。{hint}")
        return redirect("mailinbox:run_detail", run_id=run_id)
    if action not in handlers:
        return HttpResponse(status=404)
    try:
        handlers[action](run)
    except runs.RunError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"実行 {run_id} を{labels[action]}しました。")
    return redirect("mailinbox:run_detail", run_id=run_id)


@staff_member_required
def run_csv(request, run_id):
    run = get_object_or_404(TestRun, run_id=run_id)
    response = StreamingHttpResponse(runs.iter_csv(run), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="mailtest_{run.run_id}_result.csv"'
    return response


@staff_member_required
def run_addresses(request, run_id):
    run = get_object_or_404(TestRun, run_id=run_id)
    response = StreamingHttpResponse(runs.iter_addresses(run), content_type="text/plain; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="mailtest_{run.run_id}_addresses.txt"'
    return response


# テストで差し替えられるよう、通信の実装はモジュール変数にしておく
suggest_transport_factory = net.RequestsTransport


@staff_member_required
@require_POST
def suggest_field_mapping(request):
    """登録画面を読み込み、フォームの欄から「欄の対応付け」を推定する(追加入力ありのコネクター用)。"""
    url = (request.POST.get("signup_url") or "").strip()
    if not url:
        return JsonResponse({"error": "先に「登録画面のURL」を入力してください。"}, status=400)
    try:
        runs.check_target_url(url)
        client = net.HttpClient(
            allowed=net.allowed_domains_from(AllowedTargetDomain.objects.all()), transport=suggest_transport_factory()
        )
        page = client.get(url)
    except runs.RunError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except net.TargetNotAllowed as exc:
        return JsonResponse({"error": f"アクセスできません: {exc}"}, status=400)
    except (net.HttpRetryable, net.HttpUnknown) as exc:
        return JsonResponse({"error": f"登録画面を読み込めませんでした: {exc}"}, status=502)
    if page.status >= 400:
        return JsonResponse({"error": f"登録画面を読み込めませんでした(HTTP {page.status})。"}, status=502)
    result = suggest_mapping(page.text, (request.POST.get("email_field") or "").strip())
    if not result.mapping.strip():
        return JsonResponse({"error": "登録画面にメール以外の入力欄が見つかりませんでした。"}, status=422)
    return JsonResponse({"mapping": result.mapping, "matched": result.matched, "unmatched": result.unmatched, "notes": result.notes})
