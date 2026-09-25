"""各画面が描画できることの確認。"""

import uuid

import pytest
from django.urls import reverse

from logsvc import services
from tests.test_web import make_user, small_config

pytestmark = pytest.mark.django_db


def test_pages_render(client):
    user = make_user()
    client.force_login(user)
    job = services.create_job(user, small_config(), submit_token=uuid.uuid4())
    queued_html = client.get(reverse("logsvc:job_detail", args=[job.id])).content.decode()
    assert "data-status-url" in queued_html
    services.execute_job(job.id)
    for url in [
        reverse("logsvc:mypage"),
        reverse("logsvc:job_new"),
        reverse("logsvc:preset_list"),
        reverse("logsvc:job_detail", args=[job.id]),
        reverse("account_email"),
    ]:
        resp = client.get(url)
        assert resp.status_code == 200, url
    html = client.get(reverse("logsvc:job_detail", args=[job.id])).content.decode()
    assert "access_logs_2026-06-01_1d.zip" in html and "実測集計" in html
    assert client.get(reverse("logsvc:job_status", args=[job.id])).json()["status"] == "completed"


def test_login_page_renders(client):
    resp = client.get(reverse("account_login"))
    assert resp.status_code == 200
    assert "TestDataFarm" in resp.content.decode()
