"""AI Connect (MCP) 엔드포인트 (`/api/v2/mcp/*` · `/ci-api/mcp/*`) — 서비스 로직은 `apps/api_v2/mcp.py`.

- `GET mcp/setup/<토큰>.sh|.ps1` : 인증 없음(토큰이 곧 자격). 토큰을 소비해 새 MCP 키를 발급하고 설치 스크립트에 박아 내려준다.
  실패는 스크립트 대신 HTTP 상태코드 + 한 줄 text/plain (`curl -f` 가 실패하도록). 응답 본문(평문 키 포함)은 로그에 남기지 않는다.
- `GET mcp/server.py` : 인증 없음. MCP 서버 스크립트(비밀 없음).
- `POST mcp/report/` : MCP 키로 설치 단계(registered/verified) 보고.

문서(Swagger)에는 노출하지 않는다 (`extend_schema(exclude=True)`).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from django.conf import settings
from django.http import HttpResponse
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, serializers
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from .. import mcp as mcp_service
from ..authentication import ApiKeyAuthentication
from ..models import McpConnection
from ..throttling import ReadThrottle

logger = logging.getLogger(__name__)

ASSETS_DIR = Path(__file__).resolve().parent.parent / "mcp_assets"
SETUP_TEMPLATES = {"sh": "setup.sh.tmpl", "ps1": "setup.ps1.tmpl"}
SERVER_SCRIPT = "qg_mcp.py"

_KEY_RE = re.compile(r"^[A-Za-z0-9_]+$")
_BASE_URL_RE = re.compile(r"^https?://[A-Za-z0-9._:/\-\[\]]+$")
_UNSAFE_USERNAME_RE = re.compile(r"[^A-Za-z0-9._@\-]")
_UNSAFE_ROLE_RE = re.compile(r"[^a-z_]")


class McpSetupThrottle(SimpleRateThrottle):
    """설치 토큰 시도 — IP 기준 분당 30회 (토큰 추측/남용 방지)."""

    scope = "api_v2_mcp_setup"
    rate = "30/min"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


def _text(body: str, status: int = 200) -> HttpResponse:
    resp = HttpResponse(body, status=status, content_type="text/plain; charset=utf-8")
    resp["Cache-Control"] = "no-store"
    return resp


def _read_asset(name: str):
    path = ASSETS_DIR / name
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None


def render_setup_script(template: str, *, base_url: str, api_key: str, username: str, role: str) -> str:
    """플레이스홀더 치환. 셸/PowerShell 에서 안전하도록 값을 검증/정규화한다."""
    base_url = (base_url or "").rstrip("/")
    if not _BASE_URL_RE.match(base_url):
        raise ValueError("unsafe base url")
    if not _KEY_RE.match(api_key or ""):
        raise ValueError("unsafe api key")
    values = {
        "@@BASE_URL@@": base_url,
        "@@SERVER_URL@@": f"{base_url}/mcp/server.py",
        "@@API_KEY@@": api_key,
        "@@USERNAME@@": _UNSAFE_USERNAME_RE.sub("_", username or ""),
        "@@ROLE@@": _UNSAFE_ROLE_RE.sub("_", role or ""),
    }
    for placeholder, value in values.items():
        template = template.replace(placeholder, value)
    return template


class _McpSetupView(APIView):
    authentication_classes: list = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [McpSetupThrottle]
    # GET 만 허용 — HEAD/OPTIONS(프리플라이트·링크 미리보기 등)가 1회용 토큰을 소비하지 못하게 405 로 막는다.
    http_method_names = ["get"]
    kind = "sh"  # "sh" | "ps1"

    @extend_schema(exclude=True)
    def get(self, request, token):
        # 토큰을 소비하기 전에 서버 설정/템플릿을 모두 검증 — 설정 오류로 토큰만 소진되지 않도록.
        template = _read_asset(SETUP_TEMPLATES[self.kind])
        if template is None:
            return _text("setup_unavailable: 설치 스크립트 템플릿이 없습니다.\n", 503)
        if not _BASE_URL_RE.match((settings.CI_API_BASE or "").rstrip("/")):
            logger.error("mcp setup unavailable: unsafe CI_API_BASE")
            return _text("setup_unavailable: 서버 주소 설정이 올바르지 않습니다.\n", 503)
        try:
            conn, api_key = mcp_service.consume_setup_token(token, "windows" if self.kind == "ps1" else "unix")
        except mcp_service.McpSetupError as e:
            return _text(f"{e.code}: {e}\n", e.http_status)
        user = conn.user
        try:
            body = render_setup_script(
                template, base_url=settings.CI_API_BASE, api_key=api_key,
                username=user.username, role=user.role,
            )
        except ValueError:
            # 키는 이미 발급됐지만 스크립트로 내려가지 못했다 — 키를 회수해 고아 키를 남기지 않는다.
            if conn.api_key_id:
                conn.api_key.revoke()
            logger.error("mcp setup render failed (unsafe value) user=%s", user.pk)
            return _text("setup_unavailable: 설치 스크립트를 만들 수 없습니다.\n", 500)
        return _text(body)


class McpSetupShView(_McpSetupView):
    kind = "sh"


class McpSetupPs1View(_McpSetupView):
    kind = "ps1"


class McpServerPyView(APIView):
    authentication_classes: list = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [McpSetupThrottle]

    @extend_schema(exclude=True)
    def get(self, request):
        body = _read_asset(SERVER_SCRIPT)
        if body is None:
            return _text("not_found\n", 404)
        return _text(body)


class _ReportSerializer(serializers.Serializer):
    stage = serializers.ChoiceField(choices=["registered", "verified"])
    clients = serializers.ListField(child=serializers.CharField(max_length=40, allow_blank=True), required=False, default=list)
    os = serializers.CharField(required=False, allow_blank=True, default="", max_length=16)
    mcp_version = serializers.CharField(required=False, allow_blank=True, default="", max_length=40)


class McpReportView(APIView):
    authentication_classes = [ApiKeyAuthentication]
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ReadThrottle]

    @extend_schema(exclude=True)
    def post(self, request):
        ser = _ReportSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        key = request.auth
        if not request.user.is_admin:
            raise mcp_service.McpSetupError("role_denied", 403, "AI Connect(MCP)는 QPE Admin 만 사용할 수 있습니다.")
        conn = McpConnection.objects.filter(user=request.user, api_key=key, enabled=True).first()
        if conn is None:
            raise mcp_service.McpSetupError("not_mcp_key", 400, "MCP 설치로 발급된 키가 아닙니다.")
        applied = mcp_service.report_stage(conn, data["stage"], clients=data["clients"], os_kind=data["os"])
        body = {
            "ok": True,
            "stage": data["stage"],
            "user": request.user.username,
            "role": request.user.role,
            "scopes": list(key.scopes or []),
        }
        if data["stage"] == "registered":
            # 허용된 클라이언트가 없으면 ok 는 유지하되 등록 완료로 기록하지 않는다.
            body["registered"] = applied
        return Response(body)
