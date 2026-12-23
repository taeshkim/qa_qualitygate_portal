"""AI Connect(MCP)는 QPE Admin 전용 — 기존 비-admin 의 MCP 연결/키를 회수한다 (데이터 마이그레이션).

판정: User.is_admin 과 같은 기준 (role != 'qpe_admin' 이고 is_superuser=False) 을 historical 모델 필드로 직접 적용.
- 비-admin 의 McpConnection: 연결된 키 revoke, enabled=False, token_hash 비움, 단계 타임스탬프/registered_clients 초기화.
- 이름이 'MCP · ' 로 시작하는 비-admin 소유 활성 키 전부 revoke (연결 레코드가 없어도).
역방향은 no-op (회수한 키는 되살리지 않는다).
"""

from django.conf import settings
from django.db import migrations
from django.utils import timezone

MCP_KEY_NAME_PREFIX = "MCP · "


def revoke_for_non_admins(apps, schema_editor):
    app_label, model_name = settings.AUTH_USER_MODEL.split(".")
    User = apps.get_model(app_label, model_name)
    ApiKey = apps.get_model("api_v2", "ApiKey")
    McpConnection = apps.get_model("api_v2", "McpConnection")
    now = timezone.now()

    non_admin = User.objects.exclude(role="qpe_admin").filter(is_superuser=False)

    for conn in McpConnection.objects.filter(user__in=non_admin):
        if conn.api_key_id:
            ApiKey.objects.filter(pk=conn.api_key_id, revoked_at__isnull=True).update(revoked_at=now)
        conn.enabled = False
        conn.api_key = None
        conn.token_hash = ""
        conn.token_created_at = None
        conn.token_expires_at = None
        conn.token_used_at = None
        conn.client_os = ""
        conn.registered_at = None
        conn.registered_clients = []
        conn.verified_at = None
        conn.save()

    ApiKey.objects.filter(
        user__in=non_admin, name__startswith=MCP_KEY_NAME_PREFIX, revoked_at__isnull=True,
    ).update(revoked_at=now)


class Migration(migrations.Migration):

    dependencies = [
        ("api_v2", "0002_mcpconnection"),
    ]

    operations = [
        migrations.RunPython(revoke_for_non_admins, migrations.RunPython.noop),
    ]
