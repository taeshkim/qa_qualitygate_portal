from django.contrib.auth.signals import (
    user_logged_in, user_logged_out, user_login_failed,
)
from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.activitylog.models import ActivityLog


def _client_ip(request):
    if request is None:
        return ""
    xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")


@receiver(user_logged_in)
def log_login(sender, request, user, **kwargs):
    ActivityLog.log(
        user=user, action=ActivityLog.Action.LOGIN,
        target_type=ActivityLog.TargetType.USER, target=user,
        target_name=user.get_username(),
        detail=f"ip={_client_ip(request)}",
    )


@receiver(user_logged_out)
def log_logout(sender, request, user, **kwargs):
    if user is None:
        return
    ActivityLog.log(
        user=user, action=ActivityLog.Action.LOGOUT,
        target_type=ActivityLog.TargetType.USER, target=user,
        target_name=user.get_username(),
        detail=f"ip={_client_ip(request)}",
    )


@receiver(user_login_failed)
def log_login_failed(sender, credentials, request=None, **kwargs):
    username = (credentials or {}).get("username", "") or "?"
    ActivityLog.log(
        user=None, action=ActivityLog.Action.LOGIN_FAILED,
        target_type=ActivityLog.TargetType.USER,
        target_name=str(username)[:300],
        detail=f"ip={_client_ip(request)}",
    )


@receiver(post_save, sender="accounts.User")
def revoke_mcp_on_demotion(sender, instance, created, update_fields=None, **kwargs):
    """AI Connect(MCP)는 QPE Admin 전용 — 사용자가 admin 이 아니게 되면 MCP 연결/키를 즉시 회수한다.

    last_login 등 role 과 무관한 부분 저장(update_fields)에서는 아무것도 하지 않는다.
    (queryset.update() 로 role 을 바꾸면 시그널이 안 뜬다 — 그 경우에도 인증 단계가 비-admin MCP 키를 막는다.)
    """
    if created or instance.is_admin:
        return
    if update_fields is not None and not ({"role", "is_superuser"} & set(update_fields)):
        return
    from apps.api_v2.mcp import revoke_mcp_for_user

    revoke_mcp_for_user(instance)
