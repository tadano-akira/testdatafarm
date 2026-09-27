from django.http import HttpResponse


def staff_check(request):
    """nginx の auth_request から呼ばれる。Mailpit の画面を管理者だけに見せるための判定。

    204: 管理者 / 401: 未ログイン(nginx がログイン画面へ転送) / 403: 管理者以外
    """
    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    if not (request.user.is_active and request.user.is_staff):
        return HttpResponse(status=403)
    return HttpResponse(status=204)
