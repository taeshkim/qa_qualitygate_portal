"""QS(통합 스킬) 전용 서버 간 API — `GET /ci-api/integration/mcp-access?email=<이메일>&realm=<world|ext>`.

QS 설치 화면이 «이 사람이 QG MCP 를 어디서 설치하면 되는지» 안내하려고 부른다. **조회 전용**(계정 생성·키 변경 없음).

자격은 기존 API Key 체계를 쓴다 — Admin → API Keys 에서 스코프 `qs:mcp-access` **하나만** 가진 키를 발급해 QS 에 전달한다
(DB 에 해시만 보관·만료·회수·마지막 사용 표시는 기존 화면 그대로, `.env`·재시작 불필요). 이 스코프는 `*` 에 포함되지 않고 다른
스코프와 섞인 키는 거절하므로, 사용자 키·MCP 키로는 통하지 않고 이 키로는 다른 API 를 쓸 수 없다.

검사 순서: 출발지(REMOTE_ADDR ∈ QS_MCP_ACCESS_CIDRS, X-Forwarded-For 는 보지 않음) 403 → 쓸 수 있는 QS 키가 하나도 없음(= 꺼짐) 404
→ 자격 401 → 파라미터 400 → 조회 200. 응답은 전부 JSON(오류 포함)·`no-store`.
감사: 200 응답마다 ActivityLog(대상 사용자·via=qs·키 prefix·X-Request-Id)를 남긴다. 401/403 은 서버 로그(출발지만)만.
"""

from __future__ import annotations

import logging
import re
from ipaddress import ip_address, ip_network

from django.conf import settings
from django.http import Http404, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.accounts.models import User
from apps.activitylog.models import ActivityLog

from .. import scopes as S
from ..models import MCP_KEY_NAME_PREFIX, ApiKey

logger = logging.getLogger(__name__)

SCREEN_PATH = "/accounts/mcp/"
REALMS = ("world", "ext")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,64}$")

MSG_ADMIN = "QPE Admin은 AI Connect 화면에서 직접 설치하세요"
MSG_ROLE = "QG MCP는 QPE Admin만 쓸 수 있습니다. 역할 변경은 QG 관리자에게 요청하세요"
MSG_NO_ACCOUNT = "QG에 로그인한 적이 없는 계정입니다. QG에 한 번 로그인한 뒤 다시 확인하세요"
MSG_INACTIVE = "QG에서 비활성화된 계정입니다. QG 관리자에게 문의하세요"
MSG_AMBIGUOUS = "같은 이메일의 QG 계정이 여러 개라 확인할 수 없습니다. QG 관리자에게 문의하세요"
MSG_REALM = "QG는 사내(world) 계정만 지원합니다"


def _json(payload: dict, status: int = 200) -> JsonResponse:
    resp = JsonResponse(payload, status=status, json_dumps_params={"ensure_ascii": False})
    resp["Cache-Control"] = "no-store"
    return resp


def _error(status: int, code: str, message: str) -> JsonResponse:
    resp = _json({"error": code, "message": message}, status)
    if status == 401:
        resp["WWW-Authenticate"] = "Bearer"
    return resp


def _source_allowed(request) -> bool:
    """TCP 상대(REMOTE_ADDR)만 본다. 게이트웨이를 거치면 상대가 게이트웨이라 QS 와 구분되지 않으므로 허용 목록에 넣지 않는다."""
    try:
        peer = ip_address(request.META.get("REMOTE_ADDR", ""))
    except ValueError:
        return False
    peer = getattr(peer, "ipv4_mapped", None) or peer
    for cidr in settings.QS_MCP_ACCESS_CIDRS:
        try:
            if peer in ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def _is_qs_key(key: ApiKey) -> bool:
    """QS 전용 키 = 회수·만료 전이고 소유자가 활성 QPE Admin 이며 스코프가 `qs:mcp-access` 하나뿐인 키."""
    return (
        key.is_active and key.user.is_active and key.user.is_admin
        and list(key.scopes or []) == [S.QS_MCP_ACCESS]
    )


def _qs_enabled() -> bool:
    """쓸 수 있는 QS 키가 하나라도 있으면 켜진 것(없으면 404). 키 표는 작다."""
    now = timezone.now()
    rows = ApiKey.objects.filter(revoked_at__isnull=True, user__is_active=True).exclude(
        expires_at__lte=now).select_related("user")
    return any(_is_qs_key(k) for k in rows)


def _authenticate(request) -> ApiKey | None:
    parts = (request.META.get("HTTP_AUTHORIZATION") or "").split()
    if len(parts) != 2 or parts[0] != "Bearer":
        return None
    key = ApiKey.find_by_plaintext(parts[1])  # prefix 조회 + 비밀 해시 상수시간 비교
    if key is None or not _is_qs_key(key):
        return None
    key.touch_last_used()
    return key


def _screen_url() -> str:
    """AI Connect 화면 주소 — CI_API_BASE(`<QGP_BASE_URL>/ci-api`)에서 기준 주소를 얻는다."""
    base = settings.CI_API_BASE.rstrip("/")
    if base.endswith("/ci-api"):
        base = base[: -len("/ci-api")]
    return f"{base}{SCREEN_PATH}"


def _installed(user) -> dict:
    """활성(회수·만료 아님) MCP 키 현황 — 키 값·prefix 는 내보내지 않는다."""
    now = timezone.now()
    keys = list(
        ApiKey.objects.filter(user=user, name__startswith=MCP_KEY_NAME_PREFIX, revoked_at__isnull=True)
        .exclude(expires_at__lte=now)
        .values_list("last_used_at", "expires_at")
    )
    used = [u for u, _ in keys if u]
    expiries = [e for _, e in keys if e]
    return {
        "active_keys": len(keys),
        "last_used_at": max(used).isoformat() if used else None,
        "nearest_expiry": min(expiries).isoformat() if expiries else None,
    }


def evaluate(email: str, realm: str) -> tuple[dict, User | None]:
    """(응답 본문, 대상 사용자). DB 를 읽기만 한다.

    지금 규칙에서는 allowed=true 가 나오지 않는다(QG MCP 는 QPE Admin 전용이고 Admin 은 QS 로 설치하지 않는다).
    관리자가 아닌 사람에게 MCP 를 열게 되면 그 분기에서 reason_code=ok 로 답하도록 여기를 바꾼다.
    """
    def body(reason_code: str, message: str, **extra) -> dict:
        return {"allowed": False, "reason_code": reason_code, "reason_message": message, **extra}

    if realm != "world":
        return body("realm_not_allowed", MSG_REALM), None
    matches = list(User.objects.filter(email__iexact=email)[:2])
    if not matches:
        return body("no_account", MSG_NO_ACCOUNT), None
    if len(matches) > 1:
        return body("ambiguous_account", MSG_AMBIGUOUS), None
    user = matches[0]
    if not user.is_active:
        return body("inactive", MSG_INACTIVE), user
    extra = {"screen_url": _screen_url()}
    if user.is_admin:
        return body("role_not_allowed", MSG_ADMIN, installed=_installed(user), **extra), user
    return body("role_not_allowed", MSG_ROLE, **extra), user


def _audit(request, key: ApiKey, email: str, realm: str, user, result: str) -> None:
    rid = request.META.get("HTTP_X_REQUEST_ID", "").strip()
    rid = rid if _REQUEST_ID_RE.match(rid) else "-"
    ActivityLog.log(
        user, ActivityLog.Action.MCP_ACCESS_QUERIED, ActivityLog.TargetType.USER, target=user,
        target_name=email[:300], detail=f"via=qs key={key.key_prefix} request_id={rid} realm={realm} result={result}",
    )


@require_GET
def mcp_access(request):
    if not _source_allowed(request):
        logger.warning("qs mcp-access 허용 밖 출발지 peer=%s", request.META.get("REMOTE_ADDR", ""))
        return _error(403, "forbidden_source", "허용되지 않은 출발지입니다.")
    if not _qs_enabled():
        raise Http404  # QS 키가 없으면 꺼진 것 — 존재 자체를 숨긴다(404)
    key = _authenticate(request)
    if key is None:
        return _error(401, "unauthorized", "자격이 없거나 올바르지 않습니다.")
    email = (request.GET.get("email") or "").strip().lower()
    realm = (request.GET.get("realm") or "").strip().lower()
    if not email or "@" not in email or len(email) > 254:
        return _error(400, "bad_request", "email 을 확인하세요.")
    if realm not in REALMS:
        return _error(400, "bad_request", "realm 은 world 또는 ext 여야 합니다.")
    payload, user = evaluate(email, realm)
    _audit(request, key, email, realm, user, payload["reason_code"])
    return _json(payload)
