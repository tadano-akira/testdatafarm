"""メールテストの画面(管理者専用)。"""

from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from . import mailpit, runs
from .models import AccountStatus, InboundMail, InboundMailStatus, RunStatus, TestRun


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


@staff_member_required
def run_list(request):
    run_qs = TestRun.objects.all()[:100]
    unlinked = InboundMail.objects.filter(account__isnull=True).count()
    failed = InboundMail.objects.filter(status=InboundMailStatus.FAILED).count()
    return render(request, "mailinbox/run_list.html", {"runs": run_qs, "unlinked": unlinked, "failed": failed})


@staff_member_required
def run_new(request):
    form = RunForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            run = runs.create_run(user=request.user, **form.cleaned_data)
        except runs.RunError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f"実行 {run.run_id} を作成しました({run.account_count:,}件)。")
            return redirect("mailinbox:run_detail", run_id=run.run_id)
    example = runs.make_address(runs.next_run_id(), 1)
    return render(request, "mailinbox/run_new.html", {"form": form, "example": example})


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
