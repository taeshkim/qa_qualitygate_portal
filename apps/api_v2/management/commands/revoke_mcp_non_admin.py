"""AI Connect(MCP)는 QPE Admin 전용 — 비-admin 사용자의 MCP 연결/키를 모두 회수한다 (멱등).

사용: `python manage.py revoke_mcp_non_admin`
데이터 마이그레이션 0003 과 같은 기준(role != qpe_admin 이고 superuser 아님)이며, 이후 누락분을 다시 쓸어 담을 때 쓴다.
"""

from django.core.management.base import BaseCommand

from apps.api_v2.mcp import revoke_mcp_for_non_admins


class Command(BaseCommand):
    help = "비-admin 사용자의 AI Connect(MCP) 연결을 끄고 MCP 키를 회수한다."

    def handle(self, *args, **options):
        users, keys = revoke_mcp_for_non_admins()
        self.stdout.write(self.style.SUCCESS(f"회수 완료: 사용자 {users}명, 키 {keys}개"))
