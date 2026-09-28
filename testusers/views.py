"""テストユーザー生成の画面(当面は管理者専用)。条件は URL に含め、同じ URL で同じデータを再現できる。"""

from __future__ import annotations

import secrets
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from testdata import users

from . import sets
from .models import TestUserSet

PREVIEW_ROWS = 20


class UserSpecForm(forms.Form):
    count = forms.IntegerField(label="件数", min_value=1, max_value=users.MAX_COUNT, initial=100)
    seed = forms.IntegerField(
        label="乱数シード", min_value=0, max_value=2**32 - 1, required=False,
        help_text="同じシード・同じ条件なら同じデータになります。空欄なら自動で決めます。",
    )
    reference_date = forms.DateField(label="年齢の基準日", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    fields = forms.MultipleChoiceField(
        label="出力する項目", choices=list(users.FIELDS.items()), initial=list(users.DEFAULT_FIELDS), widget=forms.CheckboxSelectMultiple
    )
    age_min = forms.IntegerField(label="年齢(下限)", min_value=0, max_value=120, initial=20)
    age_max = forms.IntegerField(label="年齢(上限)", min_value=0, max_value=120, initial=69)
    female_percent = forms.IntegerField(label="女性の割合(%)", min_value=0, max_value=100, initial=50)
    phone_mode = forms.ChoiceField(
        label="電話番号",
        choices=[("fixed", "固定のダミー番号(推奨)"), ("random", "形式だけ正しいランダム番号")],
        initial="fixed",
        widget=forms.RadioSelect,
        help_text="ランダム番号は実在の番号に当たる可能性があります。SMSや電話をかけるサービスには使わないでください。",
    )
    fixed_phone = forms.CharField(label="固定の番号", max_length=20, initial=users.DEFAULT_FIXED_PHONE)
    phone_hyphen = forms.BooleanField(label="電話番号にハイフンを付ける", required=False, initial=True)
    postal_hyphen = forms.BooleanField(label="郵便番号にハイフンを付ける", required=False, initial=True)
    email_domain = forms.ChoiceField(
        label="メールアドレスのドメイン", choices=[(d, d) for d in users.EMAIL_DOMAINS], initial="example.com",
        help_text="どこにも届かない予約済みドメインです。",
    )
    email_prefix = forms.CharField(label="メールアドレスの接頭辞", max_length=31, initial="user")
    encoding = forms.ChoiceField(
        label="CSVの文字コード", choices=[("utf8bom", "UTF-8(BOM付き・Excel向け)"), ("utf8", "UTF-8")], initial="utf8bom"
    )

    def to_spec(self) -> users.UserSpec:
        cd = self.cleaned_data
        return users.UserSpec(
            count=cd["count"],
            seed=cd["seed"],
            reference_date=cd["reference_date"] or timezone.localdate(),
            fields=tuple(f for f in users.FIELDS if f in cd["fields"]),  # 列の順序は定義順
            age_min=cd["age_min"],
            age_max=cd["age_max"],
            female_ratio=cd["female_percent"] / 100,
            phone_mode=cd["phone_mode"],
            fixed_phone=cd["fixed_phone"].strip(),
            phone_hyphen=cd["phone_hyphen"],
            postal_hyphen=cd["postal_hyphen"],
            email_domain=cd["email_domain"],
            email_prefix=cd["email_prefix"].strip(),
        )


def _bound_form(request) -> UserSpecForm | None:
    """条件が指定されていれば、その条件でフォームを作る(未指定なら None)。"""
    if "count" not in request.GET:
        return None
    data = request.GET.copy()
    return UserSpecForm(data)


@staff_member_required
def users_page(request):
    form = _bound_form(request)
    if form is None:
        return render(request, "testusers/users.html", {"form": UserSpecForm(), "rows": None})
    if not form.is_valid():
        return render(request, "testusers/users.html", {"form": form, "rows": None}, status=400)
    if form.cleaned_data["seed"] is None or not form.cleaned_data["reference_date"]:
        # 再現できるよう、シードと基準日を URL に固定してから表示する
        params = request.GET.copy()
        if form.cleaned_data["seed"] is None:
            params["seed"] = str(secrets.randbelow(2**32))
        if not form.cleaned_data["reference_date"]:
            params["reference_date"] = timezone.localdate().isoformat()
        return redirect(f"{request.path}?{params.urlencode()}")
    spec = form.to_spec()
    try:
        spec.validate()
    except users.SpecError as exc:
        form.add_error(None, str(exc))
        return render(request, "testusers/users.html", {"form": form, "rows": None}, status=400)
    preview = users.UserSpec(**{**spec.__dict__, "count": min(spec.count, PREVIEW_ROWS)})
    rows = [[i] + [u[f] for f in spec.fields] for i, u in enumerate(users.iter_users(preview), start=1)]
    return render(
        request,
        "testusers/users.html",
        {
            "form": form,
            "spec": spec,
            "headers": ["no"] + [users.FIELDS[f] for f in spec.fields],
            "rows": rows,
            "download_query": request.GET.urlencode(),
            "postal_meta": users.postal_meta(),
            "save_form": SaveTargetForm(),
        },
    )


@staff_member_required
def users_download(request):
    form = _bound_form(request)
    if form is None or not form.is_valid() or form.cleaned_data["seed"] is None:
        return redirect("testusers:users")
    spec = form.to_spec()
    try:
        spec.validate()
    except users.SpecError:
        return redirect(f"{redirect('testusers:users').url}?{request.GET.urlencode()}")
    bom = form.cleaned_data["encoding"] == "utf8bom"
    response = StreamingHttpResponse(users.iter_csv(spec, bom=bom), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="testusers_{spec.count}_seed{spec.seed}.csv"'
    return response


# ---------------------------------------------------------------------------
# 保存したテストユーザー(セット)
# ---------------------------------------------------------------------------


def _set_choices():
    return [("", "選択してください")] + [(str(s.pk), str(s)) for s in TestUserSet.objects.order_by("name")]


class SaveTargetForm(forms.Form):
    """保存先:新しいセット(名前)か、既存のセットへの追加。"""

    target = forms.ChoiceField(
        label="保存先", choices=[("new", "新しいセットとして保存"), ("append", "既存のセットに追加")], initial="new", widget=forms.RadioSelect
    )
    name = forms.CharField(label="新しいセットの名前", max_length=100, required=False)
    memo = forms.CharField(label="メモ", max_length=200, required=False, widget=forms.TextInput(attrs={"class": "wide"}))
    user_set = forms.ChoiceField(label="追加先のセット", required=False, choices=())

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["user_set"].choices = _set_choices()

    def clean(self):
        cd = super().clean()
        if cd.get("target") == "new" and not (cd.get("name") or "").strip():
            self.add_error("name", "名前を入力してください。")
        if cd.get("target") == "append" and not cd.get("user_set"):
            self.add_error("user_set", "追加先のセットを選んでください。")
        return cd

    def destination(self) -> dict:
        cd = self.cleaned_data
        if cd["target"] == "append":
            return {"user_set": get_object_or_404(TestUserSet, pk=cd["user_set"])}
        return {"name": cd["name"], "memo": cd["memo"]}


class UploadForm(SaveTargetForm):
    file = forms.FileField(label="CSVファイル", help_text="テストユーザーのCSV(見出し行つき)。UTF-8 と Shift_JIS に対応しています。")


@staff_member_required
@require_POST
def users_save(request):
    """生成画面の条件で作ったユーザーを、セットに保存する(条件はクエリーで受け取る)。"""
    form = _bound_form(request)
    target = SaveTargetForm(request.POST)
    if form is None or not form.is_valid() or form.cleaned_data["seed"] is None or not target.is_valid():
        messages.error(request, "保存できませんでした。保存先と条件を確認してください。")
        return redirect(f"{redirect('testusers:users').url}?{request.GET.urlencode()}")
    try:
        user_set = sets.save_generated(form.to_spec(), user=request.user, **target.destination())
    except (sets.SetError, users.SpecError) as exc:
        messages.error(request, str(exc))
        return redirect(f"{redirect('testusers:users').url}?{request.GET.urlencode()}")
    messages.success(request, f"{form.cleaned_data['count']:,}名を「{user_set.name}」に保存しました(合計{user_set.count:,}名)。")
    return redirect("testusers:set_detail", pk=user_set.pk)


@staff_member_required
def set_list(request):
    form = UploadForm(request.POST or None, request.FILES or None)
    import_errors = None
    if request.method == "POST" and form.is_valid():
        upload = form.cleaned_data["file"]
        try:
            user_set = sets.import_csv(upload.read(), filename=upload.name, user=request.user, **form.destination())
        except users.ImportError_ as exc:
            import_errors = exc.errors
        except sets.SetError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f"CSVを取り込みました(「{user_set.name}」合計{user_set.count:,}名)。")
            return redirect("testusers:set_detail", pk=user_set.pk)
    return render(
        request,
        "testusers/set_list.html",
        {"sets": TestUserSet.objects.all(), "form": form, "import_errors": import_errors},
        status=400 if request.method == "POST" else 200,
    )


@staff_member_required
def set_detail(request, pk):
    user_set = get_object_or_404(TestUserSet, pk=pk)
    page = Paginator(user_set.users.order_by("no"), 50).get_page(request.GET.get("page"))
    columns = [k for k in users.FIELDS if k not in ("last_name_hira", "first_name_hira", "full_name", "full_name_kana", "address")]
    return render(
        request,
        "testusers/set_detail.html",
        {
            "user_set": user_set,
            "page": page,
            "headers": [users.FIELDS[k] for k in columns],
            "rows": [(u.no, [u.data.get(k, "") for k in columns]) for u in page],
            "upload_form": UploadForm(initial={"target": "append", "user_set": str(user_set.pk)}),
        },
    )


@staff_member_required
def set_download(request, pk):
    user_set = get_object_or_404(TestUserSet, pk=pk)
    response = StreamingHttpResponse(users.export_csv(sets.iter_rows(user_set)), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="testusers_set{user_set.pk}_{user_set.count}.csv"'
    return response


@staff_member_required
@require_POST
def set_delete(request, pk):
    user_set = get_object_or_404(TestUserSet, pk=pk)
    name = user_set.name
    user_set.delete()  # 作成済みのメールテストの実行は、作成時に写し取ったデータを持つので影響しない
    messages.success(request, f"「{name}」を削除しました。")
    return redirect("testusers:set_list")
