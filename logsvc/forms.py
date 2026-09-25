"""条件入力フォーム。

各フィールドは文字列として受け取り、検証は generator.config に一本化する。
ConfigError のフィールドパスを、対応するフォーム・フォームセット行へ割り当てる。
"""

from __future__ import annotations

from typing import Any

from django import forms

from generator.config import BAND_KINDS, HTTP_METHODS, ConfigError, GenerationConfig

HOUR_START_CHOICES = [("", "--")] + [(str(h), f"{h:02d}:00") for h in range(24)]
HOUR_END_CHOICES = [("", "--")] + [(str(h), f"{h:02d}:00") for h in range(1, 25)]


def _text(size: str = "", **attrs) -> forms.TextInput:
    if size:
        attrs["class"] = size
    return forms.TextInput(attrs=attrs)


class BasicForm(forms.Form):
    avg_requests_per_hour = forms.CharField(label="平均リクエスト数(件/時)", required=False, widget=_text("num", inputmode="numeric"))
    start_date = forms.CharField(label="開始日", required=False, widget=_text("date", placeholder="YYYYMMDD または YYYY-MM-DD"))
    num_days = forms.CharField(label="生成日数", required=False, widget=_text("num", inputmode="numeric"))
    error_rate_percent = forms.CharField(label="通常エラー率(%)", required=False, widget=_text("num", inputmode="decimal"))
    spike_rate_percent = forms.CharField(label="スパイク発生率(%)", required=False, widget=_text("num", inputmode="decimal"))
    base_url = forms.CharField(label="base URL", required=False, max_length=600, widget=_text("wide"))
    seed = forms.CharField(label="乱数シード(任意)", required=False, widget=_text("num", inputmode="numeric", placeholder="未指定なら新規発行"))
    preset_name = forms.CharField(label="保存条件名", required=False, max_length=100, widget=_text("wide"))


class TimeBandForm(forms.Form):
    kind = forms.ChoiceField(label="区分", required=False, choices=[("", "--")] + list(BAND_KINDS.items()))
    start = forms.ChoiceField(label="開始", required=False, choices=HOUR_START_CHOICES)
    end = forms.ChoiceField(label="終了", required=False, choices=HOUR_END_CHOICES)
    percent = forms.CharField(label="1日内割合(%)", required=False, widget=_text("num", inputmode="decimal"))


class EndpointForm(forms.Form):
    method = forms.ChoiceField(label="メソッド", required=False, choices=[("", "--")] + [(m, m) for m in HTTP_METHODS])
    path = forms.CharField(label="相対パス", required=False, max_length=600, widget=_text("wide"))
    weight = forms.CharField(label="重み", required=False, widget=_text("num", inputmode="decimal"))


class ErrorStatusForm(forms.Form):
    code = forms.CharField(label="ステータスコード", required=False, widget=_text("num", inputmode="numeric"))
    weight = forms.CharField(label="重み", required=False, widget=_text("num", inputmode="decimal"))


SECTIONS = {
    # 設定キー: (フォームクラス, prefix, 最大件数, 行の値に含めるフィールド)
    "time_bands": (TimeBandForm, "bands", 24, ("kind", "start", "end", "percent")),
    "endpoints": (EndpointForm, "endpoints", 100, ("method", "path", "weight")),
    "error_statuses": (ErrorStatusForm, "errors", 200, ("code", "weight")),
}
BASIC_KEYS = ("avg_requests_per_hour", "start_date", "num_days", "error_rate_percent", "spike_rate_percent", "base_url", "seed")


def _formset_class(form_cls, max_num: int, extra: int):
    return forms.formset_factory(form_cls, extra=extra, can_delete=True, max_num=max_num, absolute_max=max_num, validate_max=True)


class ConditionForms:
    """基本条件フォームと3つのフォームセットをまとめて扱う。"""

    def __init__(self, data=None, *, config: dict[str, Any] | None = None, preset_name: str = ""):
        config = config or {}
        basic_initial = {k: ("" if config.get(k) is None else config.get(k)) for k in BASIC_KEYS}
        basic_initial["preset_name"] = preset_name
        self.basic = BasicForm(data, initial=basic_initial)
        self.formsets = {}
        for key, (form_cls, prefix, max_num, _fields) in SECTIONS.items():
            initial = [dict(row) for row in config.get(key, [])]
            for row in initial:
                for k, v in row.items():
                    row[k] = "" if v is None else str(v)
            extra = 3 if (key == "time_bands" and not initial) else 1
            self.formsets[key] = _formset_class(form_cls, max_num, extra)(data, prefix=prefix, initial=initial)
        self.section_errors: dict[str, list[str]] = {}
        self.config: GenerationConfig | None = None
        self._row_forms: dict[str, list[forms.Form]] = {}

    @property
    def bands(self):
        return self.formsets["time_bands"]

    @property
    def endpoints(self):
        return self.formsets["endpoints"]

    @property
    def error_statuses(self):
        return self.formsets["error_statuses"]

    @property
    def has_errors(self) -> bool:
        return bool(self.section_errors) or bool(self.basic.errors) or any(
            fs.non_form_errors() or any(f.errors for f in fs.forms) for fs in self.formsets.values()
        )

    def raw_config(self) -> dict[str, Any]:
        """入力値を GenerationConfig.from_dict へ渡す辞書にする(空行・削除行は除外)。"""
        cd = self.basic.cleaned_data
        data: dict[str, Any] = {k: (cd.get(k) or "").strip() for k in BASIC_KEYS}
        data["seed"] = data["seed"] or None
        for key, (_cls, _prefix, _max, fields) in SECTIONS.items():
            rows, row_forms = [], []
            for form in self.formsets[key].forms:
                fcd = getattr(form, "cleaned_data", None) or {}
                if fcd.get("DELETE"):
                    continue
                values = {f: (fcd.get(f) or "").strip() for f in fields}
                if key != "endpoints" and not any(values.values()):
                    continue
                if key == "endpoints" and not values["method"] and not values["path"] and not values["weight"]:
                    continue
                rows.append(values)
                row_forms.append(form)
            data[key] = rows
            self._row_forms[key] = row_forms
        return data

    def is_valid(self) -> bool:
        ok = self.basic.is_valid()
        for fs in self.formsets.values():
            ok = fs.is_valid() and ok
        if not ok:
            return False
        try:
            self.config = GenerationConfig.from_dict(self.raw_config())
        except ConfigError as exc:
            self._assign_errors(exc)
            return False
        return True

    def _assign_errors(self, exc: ConfigError) -> None:
        for path, msg in exc.errors:
            parts = path.split(".")
            if parts[0] in SECTIONS:
                if len(parts) == 3:
                    form = self._row_forms[parts[0]][int(parts[1])]
                    form.add_error(parts[2], msg)
                else:
                    self.section_errors.setdefault(parts[0], []).append(msg)
            elif parts[0] in self.basic.fields:
                self.basic.add_error(parts[0], msg)
            else:
                self.section_errors.setdefault("general", []).append(msg)
