"""AI Connect (MCP) 서비스 레이어 (포털 `/accounts/mcp/` + ci-api `mcp/setup|server|report`).

흐름: 사용자가 [켜기] → [설치 명령 만들기](1회용 토큰, 30분) → 자기 PC 에서 `curl ... | bash`(또는 PowerShell) 실행
→ 서버가 토큰을 소비하며 그 사용자 소유 API Key(`MCP · {username}`)를 새로 발급해 스크립트에 박아 내려준다
→ 스크립트가 Claude Code/Desktop/Cursor/Codex 에 QG MCP 를 등록 → `mcp/report/` 로 단계 보고.
MCP 는 기존 `/ci-api/` 를 그 키로 호출하므로 **키 소유자의 롤에 맞는 스코프만** 쓰게 된다 (`scopes_for_user`).

평문 규칙(CLAUDE.md): 토큰/키 평문은 이 모듈 반환값(호출자가 응답 1회로만 사용) 외 어디에도 저장·로그하지 않는다.
DB 에는 토큰 SHA-256 해시, 키는 ApiKey 의 해시+prefix 뿐. ActivityLog detail 에는 prefix 만 넣는다.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.activitylog.models import ActivityLog

from . import scopes as S
from .models import MCP_KEY_NAME_PREFIX, ApiKey, McpConnection

logger = logging.getLogger(__name__)

SETUP_TOKEN_TTL_MINUTES = 30
MCP_KEY_EXPIRES_IN_DAYS = 90
MCP_KEY_NAME_FMT = MCP_KEY_NAME_PREFIX + "{username}"
API_KEY_NAME_MAX = 80  # ApiKey.name max_length — issue() 가 name[:80] 으로 자르므로 조회 이름도 같게 맞춘다.

# `mcp/report/` 가 받아들이는 클라이언트 식별자 (그 외 값은 버린다).
ALLOWED_CLIENTS = ("claude-code", "claude-desktop", "cursor", "codex")
CLIENT_OS_CHOICES = ("unix", "windows")

# 포털 화면용 툴 그룹 메타데이터.
# !! `apps/api_v2/mcp_assets/qg_mcp.py` 에 구현된 MCP 툴 이름과 반드시 일치시킬 것 (툴을 추가/삭제하면 여기도 갱신). !!
TOOL_GROUPS = [
    {
        "label": "조회 · 메타",
        "scope": S.META_READ,
        "tools": [
            "qg_whoami", "qg_list_folders", "qg_list_gates", "qg_get_gate", "qg_get_gate_params",
            "qg_list_suites", "qg_get_suite",
        ],
    },
    {
        "label": "조회 · Run",
        "scope": S.RUNS_READ,
        "tools": [
            "qg_list_gate_runs", "qg_get_run", "qg_get_run_status", "qg_get_run_console",
            "qg_get_suite_run", "qg_get_suite_run_status", "qg_get_job_run_console",
        ],
    },
    {
        "label": "실행 · 트리거",
        "scope": S.RUNS_TRIGGER,
        "tools": ["qg_trigger_gate_run", "qg_trigger_suite_run"],
    },
    {
        "label": "제어",
        "scope": S.RUNS_CONTROL,
        "tools": ["qg_cancel_run", "qg_rerun_gate", "qg_control_run", "qg_cancel_suite_run"],
    },
    {
        "label": "담당자 관리 (Admin 전용)",
        "scope": S.OWNERS_MANAGE,
        "tools": ["qg_list_owners", "qg_create_owner", "qg_update_owner", "qg_delete_owner"],
    },
]

# 화면의 '받게 될 권한' 표시 순서.
SCOPE_DISPLAY_ORDER = (S.META_READ, S.RUNS_READ, S.RUNS_TRIGGER, S.RUNS_CONTROL, S.OWNERS_MANAGE)


def mcp_key_name(username: str) -> str:
    """MCP 키 이름 — ApiKey.issue 가 저장하는 값(80자 절단)과 동일해야 이전 키를 정확히 찾아 회수할 수 있다."""
    return MCP_KEY_NAME_FMT.format(username=username)[:API_KEY_NAME_MAX]


class McpSetupError(Exception):
    """MCP 설치/보고 도메인 오류. `exceptions._code_for` 의 code/http_status 규약을 따른다.

    code: token_invalid(404) / token_expired(410) / token_used(410) / mcp_disabled(403) / not_mcp_key(400)
    / role_denied(403, QPE Admin 이 아님 — AI Connect 는 admin 전용)
    / setup_conflict(409, 키 이름 충돌 — 트랜잭션이 롤백되어 토큰은 소비되지 않는다)
    """

    def __init__(self, code: str, http_status: int, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.http_status = http_status


# ---- 스코프 / 연결 ----

def scopes_for_user(user) -> list[str]:
    """MCP 키에 부여할 스코프. AI Connect 는 QPE Admin 전용 — admin 이 아니면 빈 목록.
    export:read 와 `*` 는 절대 부여하지 않는다."""
    if not user.is_admin:
        return []
    return [S.META_READ, S.RUNS_READ, S.RUNS_TRIGGER, S.RUNS_CONTROL, S.OWNERS_MANAGE]


def _require_admin(user) -> None:
    if not user.is_admin:
        raise McpSetupError("role_denied", 403, "AI Connect(MCP)는 QPE Admin 만 사용할 수 있습니다.")


def get_or_create_connection(user) -> McpConnection:
    conn, _ = McpConnection.objects.get_or_create(user=user)
    return conn


def _hash_token(plaintext: str) -> str:
    return hashlib.sha256((plaintext or "").encode("utf-8")).hexdigest()


def _log(user, action, conn, detail=""):
    ActivityLog.log(
        user=user,
        action=action,
        target_type=ActivityLog.TargetType.USER,
        target=user,
        target_name=f"{user.username}/MCP",
        detail=detail,
    )


def enable(conn: McpConnection) -> McpConnection:
    _require_admin(conn.user)
    if not conn.enabled:
        conn.enabled = True
        conn.save(update_fields=["enabled", "updated_at"])
        _log(conn.user, ActivityLog.Action.UPDATE, conn, "mcp=enabled")
    return conn


def _reset_steps(conn: McpConnection) -> None:
    conn.token_hash = ""
    conn.token_created_at = None
    conn.token_expires_at = None
    conn.token_used_at = None
    conn.client_os = ""
    conn.registered_at = None
    conn.registered_clients = []
    conn.verified_at = None


def disable(conn: McpConnection) -> McpConnection:
    """끄기 — 키 revoke + 토큰 해시 비움 + 단계 타임스탬프 초기화."""
    revoked_prefix = ""
    if conn.api_key_id:
        key = conn.api_key
        if key is not None and not key.is_revoked:
            key.revoke()
            revoked_prefix = key.key_prefix
    was_enabled = conn.enabled
    conn.enabled = False
    conn.api_key = None
    _reset_steps(conn)
    conn.save()
    if was_enabled:
        _log(conn.user, ActivityLog.Action.UPDATE, conn, "mcp=disabled")
    if revoked_prefix:
        _log(conn.user, ActivityLog.Action.API_KEY_REVOKED, conn, f"prefix={revoked_prefix} via=mcp_disable")
    return conn


# ---- 설치 토큰 ----

def create_setup_token(conn: McpConnection) -> str:
    """1회용 설치 토큰 생성. 평문은 반환만 하고 해시만 저장한다 (이전 토큰은 덮어씀)."""
    _require_admin(conn.user)
    if not conn.enabled:
        raise McpSetupError("mcp_disabled", 403, "MCP 연결이 꺼져 있습니다.")
    plaintext = secrets.token_urlsafe(32)
    now = timezone.now()
    conn.token_hash = _hash_token(plaintext)
    conn.token_created_at = now
    conn.token_expires_at = now + timedelta(minutes=SETUP_TOKEN_TTL_MINUTES)
    conn.token_used_at = None
    # 새 토큰 = 새 설치 사이클 — 이전 사이클의 단계 표시는 초기화(키는 소비 시점에 교체).
    conn.registered_at = None
    conn.registered_clients = []
    conn.verified_at = None
    conn.save()
    # 토큰 평문은 기록하지 않는다 (생성 사실과 TTL 만).
    _log(conn.user, ActivityLog.Action.CREATE, conn, f"mcp=setup_token_created ttl={SETUP_TOKEN_TTL_MINUTES}m")
    return plaintext


def consume_setup_token(plaintext: str, os_kind: str):
    """토큰을 소비하고 새 MCP 키를 발급한다. (conn, api_key_plaintext) 반환.

    검사(만료/사용됨/미활성)와 사용 처리는 한 트랜잭션 안의 조건부 UPDATE 로 원자적으로 수행 — 동시에 두 번 불러도
    하나만 성공한다. 키 평문은 반환값으로만 전달된다.
    """
    token_hash = _hash_token(plaintext)
    os_kind = os_kind if os_kind in CLIENT_OS_CHOICES else "unix"
    now = timezone.now()
    with transaction.atomic():
        conn = None
        if plaintext:
            conn = (
                McpConnection.objects.select_for_update()
                .select_related("user")
                .filter(token_hash=token_hash)
                .first()
            )
        if conn is None:
            raise McpSetupError("token_invalid", 404, "유효하지 않은 설치 토큰입니다.")
        _require_admin(conn.user)  # 강등된 사용자의 미사용 토큰은 소비하지 않는다
        if not conn.enabled or not conn.user.is_active:
            raise McpSetupError("mcp_disabled", 403, "MCP 연결이 꺼져 있거나 비활성 사용자입니다.")
        if conn.token_used_at is not None:
            raise McpSetupError("token_used", 410, "이미 사용된 설치 토큰입니다. 포털에서 새로 만드세요.")
        if conn.token_expires_at is None or conn.token_expires_at <= now:
            raise McpSetupError("token_expired", 410, "설치 토큰이 만료되었습니다. 포털에서 새로 만드세요.")
        # 원자적 선점 — SQLite(select_for_update 무시)에서도 한 요청만 rowcount 1.
        claimed = McpConnection.objects.filter(
            pk=conn.pk, token_hash=token_hash, token_used_at__isnull=True,
            token_expires_at__gt=now, enabled=True,
        ).update(token_used_at=now)
        if claimed != 1:
            raise McpSetupError("token_used", 410, "이미 사용된 설치 토큰입니다. 포털에서 새로 만드세요.")

        user = conn.user
        name = mcp_key_name(user.username)
        for old in ApiKey.objects.filter(user=user, name=name):
            old.revoke()
            # (user, name) unique 제약 — 회수된 옛 키는 이름을 바꿔 새 키에 자리를 내준다.
            # 접미사가 잘리지 않도록 이름 쪽을 줄인다 (긴 username 에서도 옛 키끼리 충돌하지 않게).
            suffix = f" · {old.key_prefix}"
            old.name = name[: API_KEY_NAME_MAX - len(suffix)] + suffix
            old.save(update_fields=["name", "updated_at"])
        scopes = scopes_for_user(user)
        try:
            with transaction.atomic():
                key, key_plaintext = ApiKey.issue(
                    user=user, name=name, scopes=scopes, expires_in_days=MCP_KEY_EXPIRES_IN_DAYS,
                )
        except IntegrityError:
            # 동시 설치 등으로 이름 충돌 — 예외가 바깥 atomic 을 롤백시켜 토큰 사용 처리도 취소된다.
            raise McpSetupError("setup_conflict", 409, "다른 설치 요청과 충돌했습니다. 잠시 후 다시 시도하세요.")
        conn.api_key = key
        conn.token_used_at = now
        conn.client_os = os_kind
        conn.registered_at = None
        conn.registered_clients = []
        conn.verified_at = None
        conn.save()
        _log(
            user, ActivityLog.Action.API_KEY_CREATED, conn,
            f"prefix={key.key_prefix} scopes={','.join(scopes)} via=mcp_setup os={os_kind}",
        )
    return conn, key_plaintext


# ---- 단계 보고 ----

def report_stage(conn: McpConnection, stage: str, clients=None, os_kind: str = "") -> bool:
    """단계 보고 반영. registered 는 허용된 클라이언트가 1개 이상일 때만 기록하고, 반영 여부(bool)를 돌려준다."""
    now = timezone.now()
    if stage == "registered":
        valid = [c for c in dict.fromkeys(clients or []) if c in ALLOWED_CLIENTS]
        if not valid:
            return False  # 빈 보고로 '등록 완료' 를 찍지 않는다
        conn.registered_at = now
        conn.registered_clients = valid
        if os_kind in CLIENT_OS_CHOICES:
            conn.client_os = os_kind
        conn.save(update_fields=["registered_at", "registered_clients", "client_os", "updated_at"])
        return True
    if stage == "verified":
        conn.verified_at = now
        conn.save(update_fields=["verified_at", "updated_at"])
        return True
    return False


# ---- 화면용 헬퍼 ----

def build_steps(conn) -> list[dict]:
    """설치 진행 4단계. conn 이 None 이면 모두 미완료."""
    def step(key, label, at, detail=""):
        return {"key": key, "label": label, "done": bool(at), "at": at, "detail": detail}

    if conn is None:
        return [
            step("created", "설치 명령 만들기", None),
            step("fetched", "PC 에서 명령 실행", None),
            step("registered", "AI 도구에 등록", None),
            step("verified", "QG 연결 확인", None),
        ]
    # 키가 회수/만료됐으면 '연결 확인' 은 더 이상 유효하지 않으므로 완료로 표시하지 않는다.
    verified_at = conn.verified_at if key_state(conn.api_key if conn.api_key_id else None) in ("active", "none") else None
    return [
        step("created", "설치 명령 만들기", conn.token_created_at),
        step("fetched", "PC 에서 명령 실행", conn.token_used_at),
        step("registered", "AI 도구에 등록", conn.registered_at,
             ", ".join(conn.registered_clients or [])),
        step("verified", "QG 연결 확인", verified_at),
    ]


def scope_rows_for_user(user) -> list[dict]:
    granted = set(scopes_for_user(user))
    return [
        {"value": s, "label": S.SCOPE_LABELS[s], "granted": s in granted}
        for s in SCOPE_DISPLAY_ORDER
    ]


def tool_groups_for_user(user) -> list[dict]:
    granted = set(scopes_for_user(user))
    return [
        {"label": g["label"], "scope": g["scope"], "available": g["scope"] in granted, "tools": list(g["tools"])}
        for g in TOOL_GROUPS
    ]


def setup_commands(base_url: str, token: str) -> dict:
    base = base_url.rstrip("/")
    return {
        "unix": f'curl -fsSL "{base}/mcp/setup/{token}.sh" | bash',
        "windows": f'irm "{base}/mcp/setup/{token}.ps1" | iex',
    }


def key_state(key) -> str:
    """화면용 키 상태: active | revoked | expired | none."""
    if key is None:
        return "none"
    if key.is_revoked:
        return "revoked"
    if key.is_expired:
        return "expired"
    return "active"


def scope_drift(user, key) -> bool:
    """키 스코프가 현재 롤의 `scopes_for_user` 와 다른가 (롤이 바뀐 뒤 재설치 전)."""
    if key is None:
        return False
    return set(key.scopes or []) != set(scopes_for_user(user))


# ---- 비-admin 권한 회수 (AI Connect 는 QPE Admin 전용) ----

def _non_admin_users():
    """is_admin 이 아닌 사용자 queryset (role != qpe_admin 이고 superuser 아님 — User.is_admin 과 동일 기준)."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    return User.objects.exclude(role=User.Role.QPE_ADMIN).filter(is_superuser=False)


def _revoke_mcp(user) -> tuple[bool, int]:
    """(변경 여부, 회수한 키 수). 할 일이 없으면 아무것도 기록하지 않는다. 평문은 다루지 않음 — prefix 만 로그."""
    conn = McpConnection.objects.filter(user=user).select_related("api_key").first()
    keys = {k.pk: k for k in ApiKey.objects.filter(
        user=user, name__startswith=MCP_KEY_NAME_PREFIX, revoked_at__isnull=True)}
    if conn is not None and conn.api_key_id and conn.api_key is not None and not conn.api_key.is_revoked:
        keys[conn.api_key.pk] = conn.api_key
    for key in keys.values():
        key.revoke()
    dirty = conn is not None and (
        conn.enabled or conn.api_key_id or conn.token_hash or conn.registered_at or conn.verified_at
        or conn.token_used_at or conn.registered_clients)
    if dirty:
        disable(conn)
    if keys:
        prefixes = ",".join(sorted(k.key_prefix for k in keys.values()))
        _log(user, ActivityLog.Action.API_KEY_REVOKED, conn, f"prefix={prefixes} via=mcp_non_admin")
    return bool(dirty or keys), len(keys)


def revoke_mcp_for_user(user) -> int:
    """사용자의 MCP 연결을 끄고 MCP 키(연결된 키 + 이름이 `MCP · ` 로 시작하는 활성 키)를 모두 회수한다.
    회수한 키 수 반환 (강등 시그널/관리 명령/일괄 회수가 공유)."""
    return _revoke_mcp(user)[1]


def revoke_mcp_for_non_admins() -> tuple[int, int]:
    """모든 비-admin 사용자의 MCP 연결/키를 회수한다. (영향받은 사용자 수, 회수한 키 수) 반환. 멱등."""
    ids = set(
        McpConnection.objects.filter(user__in=_non_admin_users()).values_list("user_id", flat=True)
    ) | set(
        ApiKey.objects.filter(
            user__in=_non_admin_users(), name__startswith=MCP_KEY_NAME_PREFIX, revoked_at__isnull=True,
        ).values_list("user_id", flat=True)
    )
    users = keys = 0
    for user in _non_admin_users().filter(pk__in=ids):
        changed, n = _revoke_mcp(user)
        if changed:
            users += 1
            keys += n
    return users, keys
