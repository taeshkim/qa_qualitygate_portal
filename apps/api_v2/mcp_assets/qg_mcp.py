#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=1.2,<2", "httpx>=0.27", "truststore>=0.9", "tomli>=2; python_version<'3.11'"]
# ///
"""QG MCP 서버 (단일 파일) + 설치 보조 CLI.

QA Quality Gate Portal 의 `/ci-api/` REST API 를 사용자 전용 API 키(Bearer)로 호출하는 MCP(stdio) 서버다.
키의 스코프(롤)만큼만 동작하며, 스코프에 없는 툴은 아예 노출하지 않는다.

사용법 (보통 `uv run --script ~/.qg-mcp/qg_mcp.py <서브커맨드>`):
    (인자 없음) / serve   stdio MCP 서버 실행 (AI 도구가 자동으로 띄운다)
    install               이 PC 에 설치된 AI 도구(Claude Code/Desktop, Cursor, Codex)에 `qg` 서버 등록
    check                 키/연결 확인 + 포털에 결과 보고
    uninstall             등록 제거 (~/.qg-mcp 파일은 유지)

환경변수:
    QG_BASE_URL   예) https://qw.jkintra.net/qg/ci-api
    QG_API_KEY    Bearer 키 (명령줄 인자로는 절대 받지 않는다 — ps 노출 방지. `claude mcp add --env` 도 쓰지 않는다)
    QG_CA_BUNDLE  (선택) 사내 보안 프록시 등 추가 루트 CA 의 PEM 파일 경로. 없으면 OS 인증서 저장소(truststore)를 쓴다.

주의: stdio MCP 라 stdout 은 프로토콜 전용이다. 로그는 모두 stderr 로 보낸다.
키 평문은 로그/에러/stdout 어디에도 출력하지 않는다.
"""

import argparse
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

VERSION = "1.0.0"

SERVER_NAME = "qg"
HTTP_TIMEOUT = 30.0
DEFAULT_MAX_CHARS = 20000

# ---------------------------------------------------------------------------
# 툴 -> 필요 스코프 매핑 (포털 화면의 TOOL_GROUPS 와 일치해야 한다)
#   None            : 항상 노출 (qg_whoami)
#   "meta:read" ... : 키 스코프에 포함돼야 노출 ('*' 가 있어도 통과)
#   "owners:manage" : 명시 포함 + 키 소유자 admin 이어야 노출 ('*' 로는 불가)
# ---------------------------------------------------------------------------
TOOL_SCOPES = {
    "qg_whoami": None,
    # meta:read
    "qg_list_folders": "meta:read",
    "qg_list_gates": "meta:read",
    "qg_get_gate": "meta:read",
    "qg_get_gate_params": "meta:read",
    "qg_list_suites": "meta:read",
    "qg_get_suite": "meta:read",
    # runs:read
    "qg_list_gate_runs": "runs:read",
    "qg_get_run": "runs:read",
    "qg_get_run_status": "runs:read",
    "qg_get_run_console": "runs:read",
    "qg_get_suite_run": "runs:read",
    "qg_get_suite_run_status": "runs:read",
    "qg_get_job_run_console": "runs:read",
    # runs:trigger
    "qg_trigger_gate_run": "runs:trigger",
    "qg_trigger_suite_run": "runs:trigger",
    # runs:control
    "qg_cancel_run": "runs:control",
    "qg_rerun_gate": "runs:control",
    "qg_cancel_suite_run": "runs:control",
    "qg_control_run": "runs:control",
    # owners:manage (admin 전용)
    "qg_list_owners": "owners:manage",
    "qg_create_owner": "owners:manage",
    "qg_update_owner": "owners:manage",
    "qg_delete_owner": "owners:manage",
}

WILDCARD = "*"
# '*' 가 암묵 포함하지 않는 스코프 (서버 apps/api_v2/scopes.py EXPLICIT_ONLY_SCOPES 와 동일)
EXPLICIT_ONLY_SCOPES = ("export:read", "owners:manage")
WRITE_SCOPES = ("runs:trigger", "runs:control")  # Viewer 롤은 서버가 role_denied 로 거절
ADMIN_ONLY_SCOPES = ("owners:manage",)

# 도구 힌트(annotations) 용 분류
_DESTRUCTIVE_TOOLS = {
    "qg_cancel_run", "qg_cancel_suite_run", "qg_control_run", "qg_delete_owner",
}

# qg_control_run 액션 -> REST 경로. confirm 필요 액션은 운영/배포에 영향.
CONTROL_ACTIONS = {
    "cancel": "cancel",
    "rerun": "rerun",
    "rerun-test": "rerun-test",
    "rerun-deploy": "rerun-deploy",
    "rerun-prod": "rerun-prod",
    "deploy": "deploy",
    "prod-deploy": "prod-deploy",
}
CONFIRM_REQUIRED_ACTIONS = ("deploy", "prod-deploy", "rerun-prod")
PARAM_ACTIONS = ("rerun-deploy", "rerun-prod", "deploy", "prod-deploy")  # body.parameters 허용

CLIENT_IDS = ("claude-code", "claude-desktop", "cursor", "codex")


def log(msg):
    """stderr 로그 (stdout 은 MCP 프로토콜 전용)."""
    print(f"[qg-mcp] {msg}", file=sys.stderr, flush=True)


# ===========================================================================
# 순수 함수: 스코프 / 툴 선택
# ===========================================================================

def scope_granted(key_scopes, required):
    """서버 scopes.has_scope 와 동일 규칙. '*' 는 export:read/owners:manage 를 포함하지 않는다."""
    if not key_scopes:
        return False
    if required in EXPLICIT_ONLY_SCOPES:
        return required in key_scopes
    if WILDCARD in key_scopes:
        return True
    return required in key_scopes


def _me_scopes(me):
    api_key = (me or {}).get("api_key")
    if isinstance(api_key, dict):
        return list(api_key.get("scopes") or [])
    # 세션 인증(키 없음)이면 서버가 스코프 검사를 건너뛴다 -> 일반 스코프 전체로 간주
    return list((me or {}).get("available_scopes") or [])


def select_tool_names(me):
    """`/me/` 응답으로 노출할 툴 이름 목록을 결정한다. me 가 None/빈값이면 qg_whoami 만."""
    if not isinstance(me, dict) or not me.get("user"):
        return ["qg_whoami"]
    scopes = _me_scopes(me)
    user = me.get("user") or {}
    is_admin = bool(user.get("is_admin"))
    role = user.get("role")
    names = []
    for name, required in TOOL_SCOPES.items():
        if required is None:
            names.append(name)
            continue
        if not scope_granted(scopes, required):
            continue
        if required in ADMIN_ONLY_SCOPES and not is_admin:
            continue
        if required in WRITE_SCOPES and role == "viewer" and not is_admin:
            continue
        names.append(name)
    return names


# ===========================================================================
# HTTP 계층
# ===========================================================================

def _env_config():
    base = (os.environ.get("QG_BASE_URL") or "").strip().rstrip("/")
    key = (os.environ.get("QG_API_KEY") or "").strip()
    return base, key


def _redact(text, key):
    text = "" if text is None else str(text)
    if key:
        text = text.replace(key, "***")
    return text


def _json_out(obj):
    return json.dumps(obj, ensure_ascii=False)


def _clean(d):
    """None 값 제거, bool 은 true/false 문자열(쿼리용)."""
    out = {}
    for k, v in (d or {}).items():
        if v is None:
            continue
        out[k] = ("true" if v else "false") if isinstance(v, bool) else v
    return out


def _seg(value):
    """경로 세그먼트 안전 인코딩 (LLM 이 넘긴 id 에 공백/슬래시가 섞여도 경로 주입 방지)."""
    return urllib.parse.quote(str(value).strip(), safe="")


def tail_text(text, max_chars):
    """문자열의 마지막 max_chars 글자만 남긴다. (잘렸는지 여부 포함 반환)"""
    if max_chars is None or max_chars <= 0 or len(text) <= max_chars:
        return text, False
    return text[-max_chars:], True


def convert_http_error(status, body, retry_after=None):
    """서버의 표준 에러 응답 -> {"error": code, "message": ..., "status": N}."""
    code, message, details = None, None, None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            code, message, details = err.get("code"), err.get("message"), err.get("details")
        elif isinstance(err, str):
            code = err
            message = body.get("message") or body.get("detail")
        else:
            message = body.get("detail") or body.get("message")
    code = code or f"http_{status}"
    message = message or f"HTTP {status}"
    out = {"error": code, "message": str(message), "status": status}
    if details:
        out["details"] = details
    if status == 401:
        out["hint"] = ("API 키가 없거나 무효/만료/회수됐습니다. 포털의 MCP 연동 화면에서 설치 명령을 "
                       "다시 실행해 새 키를 발급받으세요.")
    elif status == 403 and code in ("scope_required", "role_denied"):
        out["hint"] = ("이 계정(키)의 권한으로는 할 수 없는 작업입니다. "
                       "필요한 권한은 포털 관리자에게 문의하세요. (다른 방법으로 우회 시도하지 마세요)")
    elif status == 404:
        out.setdefault("hint", "대상 id 가 맞는지 목록 조회 툴로 다시 확인하세요.")
    elif status == 429:
        wait = retry_after or "잠시"
        out["retry_after"] = retry_after
        out["hint"] = f"요청 제한에 걸렸습니다. {wait}초 후 다시 시도하세요." if retry_after else \
            "요청 제한에 걸렸습니다. 잠시 후 다시 시도하세요."
    return out


def _ssl_context():
    """TLS 검증 컨텍스트. 사내 SSL 검사 프록시처럼 루트 CA 가 OS 저장소에만 있는 PC 에서도 동작하도록
    httpx 기본(certifi 번들) 대신 OS 인증서 저장소를 쓴다. 우선순위: QG_CA_BUNDLE > truststore(OS) > 표준 ssl 기본."""
    import ssl
    bundle = os.environ.get("QG_CA_BUNDLE", "").strip()
    if bundle:
        return ssl.create_default_context(cafile=bundle)
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # noqa: BLE001 - truststore 미설치/미지원 환경은 표준 컨텍스트로 폴백
        return ssl.create_default_context()


_SSL_HINT = (
    "TLS 인증서 검증에 실패했습니다. 사내 보안 프록시(SSL 검사)가 있으면 그 루트 인증서가 필요합니다. "
    "IT 에서 받은 루트 CA(PEM) 경로를 QG_CA_BUNDLE 환경변수로 지정하거나(예: export QG_CA_BUNDLE=/path/ca.pem) "
    "OS 인증서 저장소에 설치한 뒤 다시 시도하세요. 접속 주소(QG_BASE_URL)가 https://qw.jkintra.net/qg/ci-api 인지도 확인하세요."
)


def _is_ssl_error(exc):
    text = f"{type(exc).__name__}: {exc}"
    return "CERTIFICATE_VERIFY_FAILED" in text or "SSLError" in text or "certificate verify failed" in text.lower()


def http_call(method, path, *, params=None, json_body=None, base=None, key=None,
              timeout=HTTP_TIMEOUT):
    """REST 호출. 항상 (status, data) 를 돌려주고 예외를 던지지 않는다.

    data 는 성공이면 파싱된 JSON(또는 {"ok": True}), 실패면 convert_http_error 형태 dict.
    status == 0 이면 네트워크/설정 오류.
    """
    env_base, env_key = _env_config()
    base = (base if base is not None else env_base).rstrip("/")
    key = key if key is not None else env_key
    if not base or not key:
        return 0, {
            "error": "missing_config", "status": 0,
            "message": "QG_BASE_URL / QG_API_KEY 환경변수가 설정되지 않았습니다. "
                       "포털의 MCP 연동 화면에서 설치 명령을 다시 실행해 주세요.",
        }
    try:
        import httpx
    except ImportError:  # pragma: no cover - uv 가 의존성을 설치하므로 정상 경로에서는 발생하지 않음
        return 0, {"error": "missing_dependency", "status": 0,
                   "message": "httpx 가 설치되지 않았습니다. `uv run --script qg_mcp.py` 로 실행하세요."}
    url = f"{base}/{path.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": f"qg-mcp/{VERSION}",
    }
    try:
        # 리다이렉트는 따라가지 않는다 (로그인 페이지로의 302 등을 명확히 보고하고 키 재전송 방지)
        with httpx.Client(timeout=timeout, follow_redirects=False, verify=_ssl_context()) as client:
            resp = client.request(method, url, params=_clean(params) or None, json=json_body,
                                  headers=headers)
    except httpx.TimeoutException:
        return 0, {"error": "timeout", "status": 0,
                   "message": f"서버 응답이 {int(timeout)}초 안에 오지 않았습니다. 잠시 후 다시 시도하세요."}
    except Exception as exc:  # noqa: BLE001 - 네트워크 오류 전반
        if _is_ssl_error(exc):
            return 0, {"error": "ssl_error", "status": 0, "message": _SSL_HINT,
                       "detail": _redact(f"{type(exc).__name__}: {exc}", key)}
        return 0, {"error": "network_error", "status": 0,
                   "message": _redact(f"{type(exc).__name__}: {exc}", key)}

    status = resp.status_code
    parsed = None
    if resp.content:
        try:
            parsed = resp.json()
        except ValueError:
            parsed = None

    if 300 <= status < 400:
        return status, {"error": "redirect", "status": status,
                        "message": "서버가 리다이렉트했습니다. QG_BASE_URL 이 올바른 `/ci-api` 주소인지 확인하세요."}
    if status >= 400:
        if parsed is None:
            return status, {"error": f"http_{status}", "status": status,
                            "message": "JSON 이 아닌 응답입니다 (게이트웨이 차단/주소 오류 가능). "
                                       "QG_BASE_URL 이 `/ci-api` 주소인지 확인하세요."}
        return status, convert_http_error(status, parsed, resp.headers.get("Retry-After"))
    if parsed is None:
        if status == 204 or not resp.content:
            return status, {"ok": True, "status": status}
        return status, {"error": "non_json_response", "status": status,
                        "message": "JSON 이 아닌 응답입니다. QG_BASE_URL 을 확인하세요."}
    return status, parsed


def _call(method, path, *, params=None, body=None, max_chars=None):
    """툴 공통: http_call -> JSON 문자열. max_chars 가 있으면 output 필드를 뒤에서부터 자른다."""
    status, data = http_call(method, path, params=params, json_body=body)
    if max_chars and isinstance(data, dict) and isinstance(data.get("output"), str):
        text, cut = tail_text(data["output"], max_chars)
        if cut:
            data = dict(data)
            data["output"] = text
            data["truncated"] = True
            data["returned_chars"] = len(text)
    return _json_out(data)


def _to_str_params(parameters):
    """Jenkins 파라미터는 문자열 — 값을 문자열화 (bool -> true/false, None -> "")."""
    out = {}
    for k, v in (parameters or {}).items():
        if v is None:
            out[str(k)] = ""
        elif isinstance(v, bool):
            out[str(k)] = "true" if v else "false"
        else:
            out[str(k)] = str(v)
    return out


# ===========================================================================
# MCP 툴 정의 (docstring = LLM 이 읽는 설명)
# ===========================================================================

def qg_whoami() -> str:
    """현재 연결된 QG(Quality Gate Portal) 계정과 API 키 권한(스코프)을 확인한다.
    QG 툴이 권한 오류(403)로 거절되거나, 어떤 작업이 가능한지 궁금할 때 가장 먼저 호출한다.
    반환: user(username/role/is_admin), api_key(이름/스코프/만료), 사용 가능한 툴 목록, 서버 버전.
    """
    status, me = http_call("GET", "me/")
    if status != 200 or not isinstance(me, dict) or "user" not in me:
        out = dict(me) if isinstance(me, dict) else {"error": "unexpected_response"}
        out["note"] = "키/연결 확인에 실패해 qg_whoami 만 노출됩니다. 위 오류를 사용자에게 설명하세요."
        return _json_out(out)
    out = dict(me)
    out["available_tools"] = select_tool_names(me)
    out["mcp_version"] = VERSION
    return _json_out(out)


def qg_list_folders(page: int | None = None) -> str:
    """QG 의 인스턴스(Folder, 폴더) 목록을 조회한다. 게이트를 찾는 첫 단계
    (인스턴스 -> 하위폴더 -> 게이트). 각 항목은 id, name, gate_count, subfolder_count.
    page: 결과가 많을 때 페이지 번호(1부터, 기본 20건/페이지).
    """
    return _call("GET", "folders/", params={"page": page})


def qg_list_gates(q: str | None = None, folder_id: str | None = None,
                  subfolder_id: str | None = None, gate_type: str | None = None,
                  is_active: bool | None = None, page: int | None = None) -> str:
    """Quality Gate(배포 전 품질 검증 파이프라인) 목록을 조회/검색한다. Run 을 트리거하거나
    상태를 보려면 먼저 여기서 gate id 를 찾는다.
    q: 게이트 이름 부분일치 검색어. folder_id/subfolder_id: 인스턴스/하위폴더 id(qg_list_folders 결과).
    gate_type: 게이트 유형 필터. is_active: true 면 활성 게이트만. page: 페이지 번호(1부터, 20건/페이지).
    """
    return _call("GET", "gates/", params={
        "q": q, "folder": folder_id, "subfolder": subfolder_id,
        "gate_type": gate_type, "is_active": is_active, "page": page})


def qg_get_gate(gate_id: str, include_latest_run: bool = True,
                include_test_suites: bool = False) -> str:
    """게이트 상세(Jenkins Job 경로, Argo CD 정보, auto_mode 등)를 조회한다.
    gate_id: 게이트 id (qg_list_gates 결과의 id).
    include_latest_run: 최신 Run 요약 포함 여부. include_test_suites: 연결된 Test Suite 목록 포함 여부.
    """
    inc = [n for n, on in (("latest_run", include_latest_run), ("test_suites", include_test_suites)) if on]
    return _call("GET", f"gates/{_seg(gate_id)}/", params={"include": ",".join(inc) or None})


def qg_get_gate_params(gate_id: str, stage: str = "deploy", refresh: bool = False) -> str:
    """게이트를 실행(qg_trigger_gate_run)하기 전에, 단계별로 입력 가능한 Jenkins 빌드 파라미터
    (이름/타입/기본값) 를 미리 본다. 기본값이 아닌 값을 지정해 실행하려면 먼저 이 툴로 파라미터 이름을 확인한다.
    gate_id: 게이트 id. stage: image(이미지 빌드) | deploy(검수대상 배포) | prod(운영 반영 배포).
    refresh: true 면 120초 서버 캐시를 무시하고 Jenkins 에서 다시 읽는다(느림, 필요할 때만).
    """
    if stage not in ("image", "deploy", "prod"):
        return _json_out({"error": "invalid_parameters", "status": 0,
                          "message": "stage 는 image / deploy / prod 중 하나여야 합니다."})
    return _call("GET", f"gates/{_seg(gate_id)}/params/",
                 params={"stage": stage, "refresh": "1" if refresh else None})


def qg_list_suites(q: str | None = None, service_id: str | None = None,
                   is_active: bool | None = None, page: int | None = None) -> str:
    """Test Suite(자동화 테스트 묶음) 목록을 조회/검색한다. 각 항목: id, name, is_active, job_count, service_name.
    q: 이름 부분일치. service_id: 서비스 id 필터. is_active: 활성 Suite 만. page: 페이지 번호(1부터).
    """
    return _call("GET", "suites/", params={
        "q": q, "service": service_id, "is_active": is_active, "page": page})


def qg_get_suite(suite_id: str) -> str:
    """Test Suite 상세(포함된 Job 목록 포함)를 조회한다. suite_id: qg_list_suites 결과의 id."""
    return _call("GET", f"suites/{_seg(suite_id)}/")


def qg_list_gate_runs(gate_id: str, status: str | None = None, since: str | None = None,
                      limit: int = 20) -> str:
    """게이트의 Run(파이프라인 1회 실행 기록) 목록을 최신순으로 조회한다. 최근 실패한 Run 을 찾거나,
    새 Run 을 만들기 전에 진행 중인 Run 이 있는지 확인할 때 쓴다.
    gate_id: 게이트 id.
    status: 콤마로 여러 상태 지정 가능(OR). 예: 'failed,deploy_failed'. 값: pending, building_image,
      image_build_failed, waiting_deploy, deploying, deploy_failed, waiting_test, testing, qg_passed,
      failed, prod_deploying, prod_deploy_failed, completed, cancelled.
    since: 이 시각 이후 생성된 Run 만 (ISO 8601, 예 2026-07-01T00:00:00Z).
    limit: 최대 개수(기본 20, 최대 200).
    """
    return _call("GET", f"gates/{_seg(gate_id)}/runs/",
                 params={"status": status, "since": since, "limit": limit})


def qg_get_run(run_id: str) -> str:
    """Run 상세(단계별 상태, 빌드 번호/URL, 테스트 결과, 실패 사유 등)를 조회한다.
    run_id: Run id (qg_list_gate_runs 결과의 run_id 또는 트리거 응답의 run_id).
    """
    return _call("GET", f"runs/{_seg(run_id)}/")


def qg_get_run_status(run_id: str) -> str:
    """Run 의 현재 status/phase/result 만 가볍게 조회한다 (진행 상황 폴링용).
    phase 가 succeeded/failed/cancelled 면 종료. 진행 중이면 5초 이상 간격으로 다시 호출한다.
    """
    return _call("GET", f"runs/{_seg(run_id)}/status/")


def qg_get_run_console(run_id: str, stage: str, tail: int = DEFAULT_MAX_CHARS) -> str:
    """Run 단계별 Jenkins 콘솔 로그를 조회한다. 실패 원인을 찾을 때 사용.
    run_id: Run id. stage: image(이미지 빌드) | deploy(검수대상 배포) | prod(운영 반영 배포).
    tail: 로그 끝에서 N 글자만 가져온다(기본 20000, 실패 직전 메시지를 보기에 충분). 더 필요하면 늘린다.
    반환: output(로그), length(원본 전체 길이), truncated(잘림 여부), build_url.
    """
    if stage not in ("image", "deploy", "prod"):
        return _json_out({"error": "invalid_parameters", "status": 0,
                          "message": "stage 는 image / deploy / prod 중 하나여야 합니다."})
    return _call("GET", f"runs/{_seg(run_id)}/console/{stage}/",
                 params={"tail": tail if tail and tail > 0 else None},
                 max_chars=tail if tail and tail > 0 else None)


def qg_get_suite_run(suite_run_id: str) -> str:
    """Test Suite Run 상세(Job Run 목록, 통과/실패 수 등)를 조회한다.
    suite_run_id: Suite Run id (qg_trigger_suite_run 응답의 suite_run_id). 응답의 job_runs[].id 는
    qg_get_job_run_console 에서 쓴다.
    """
    return _call("GET", f"suite-runs/{_seg(suite_run_id)}/")


def qg_get_suite_run_status(suite_run_id: str) -> str:
    """Suite Run 의 status/phase/result 와 통과/실패/전체 Job 수만 가볍게 조회한다 (폴링용)."""
    return _call("GET", f"suite-runs/{_seg(suite_run_id)}/status/")


def qg_get_job_run_console(job_run_id: str, tail_lines: int = 200,
                           max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Suite 안 개별 Job Run 의 Jenkins 콘솔 로그를 조회한다 (테스트 실패 원인 확인용).
    job_run_id: qg_get_suite_run 응답의 job_runs[].id (Suite Run id 가 아님).
    tail_lines: 로그 끝에서 N 줄만(기본 200). max_chars: 응답 output 을 끝에서 이 글자 수로 한 번 더 제한(기본 20000).
    """
    return _call("GET", f"suite-job-runs/{_seg(job_run_id)}/console/",
                 params={"tail": tail_lines if tail_lines and tail_lines > 0 else None},
                 max_chars=max_chars)


def qg_trigger_gate_run(gate_id: str, parameters: dict[str, str] | None = None,
                        skip_image_build: bool = False,
                        auto_mode_override: bool | None = None) -> str:
    """게이트의 새 Run 을 시작한다. 실제 Jenkins 빌드/배포가 시작되므로 반드시 사용자 확인 후 호출한다.
    gate_id: 게이트 id. 이미 진행 중인 Run 이 있으면 409 active_run_exists 로 거절된다.
    parameters: Jenkins 파라미터 덮어쓰기 {이름: 값}. 비우면 기본값 사용. 이름은 qg_get_gate_params 로 확인.
    skip_image_build: true 면 이미지 빌드 단계를 건너뛴다.
    auto_mode_override: true/false 로 게이트의 auto_mode(자동 진행) 설정을 이번 Run 에만 덮어쓴다. 생략하면 게이트 설정.
    반환: run_id, seq_no, status. 이후 qg_get_run_status 로 진행을 확인한다.
    """
    body = {"parameters": _to_str_params(parameters), "skip_image_build": bool(skip_image_build)}
    if auto_mode_override is not None:
        body["auto_mode_override"] = bool(auto_mode_override)
    return _call("POST", f"gates/{_seg(gate_id)}/runs/", body=body)


def qg_trigger_suite_run(suite_id: str, job_id: str | None = None, run_all: bool = False) -> str:
    """Test Suite Run 을 시작한다. Jenkins 테스트 Job 이 실행되므로 사용자 확인 후 호출한다.
    suite_id: Suite id. job_id: 특정 Job 1개만 실행(생략하면 비어 있는 worker 1개 자동 선택).
    run_all: true 면 활성 Job 전체를 순차 실행(이미 진행 중이면 409 run_already_active).
    모든 worker 가 바쁘면 409 all_workers_busy — 잠시 후 재시도.
    반환: suite_run_id, status. 이후 qg_get_suite_run_status 로 확인한다.
    """
    body = {"run_all": bool(run_all)}
    if job_id:
        body["job_id"] = str(job_id).strip()
    return _call("POST", f"suites/{_seg(suite_id)}/runs/", body=body)


def qg_cancel_run(run_id: str) -> str:
    """진행 중인 게이트 Run 을 취소한다. 되돌릴 수 없으므로 사용자 확인 후 호출한다.
    이미 종료된 Run 이면 409 cannot_cancel. run_id: Run id.
    """
    return _call("POST", f"runs/{_seg(run_id)}/cancel/")


def qg_rerun_gate(run_id: str) -> str:
    """종료된 Run 을 처음부터 다시 실행해 새 Run 을 만든다. 사용자 확인 후 호출한다.
    현재 상태에서 재실행 불가면 409 cannot_rerun. run_id: 기준이 되는 기존 Run id. 반환: 새 Run 상세.
    """
    return _call("POST", f"runs/{_seg(run_id)}/rerun/")


def qg_cancel_suite_run(suite_run_id: str) -> str:
    """진행 중인 Suite Run 을 취소한다. 사용자 확인 후 호출한다. 이미 종료됐으면 409 not_actionable."""
    return _call("POST", f"suite-runs/{_seg(suite_run_id)}/cancel/")


def qg_control_run(run_id: str, action: str, confirm: bool = False,
                   parameters: dict[str, str] | None = None) -> str:
    """게이트 Run 의 세부 제어를 수행한다. 모든 동작은 사용자 확인 후 호출한다.
    action:
      cancel        Run 취소
      rerun         처음부터 재실행(새 Run 생성)
      rerun-test    테스트 단계만 재실행
      rerun-deploy  검수대상 배포만 재실행 (배포 실패 상태에서만)
      rerun-prod    운영 반영 배포만 재실행 (운영 반영 실패 상태에서만) -- confirm=True 필요
      deploy        검수대상 배포 수동 시작 (배포 대기 상태에서만) -- confirm=True 필요
      prod-deploy   운영 반영 배포 수동 시작 (검수 통과 상태에서만) -- confirm=True 필요
    confirm: deploy / prod-deploy / rerun-prod 는 실제 환경에 배포되므로 사용자에게 명시적으로 확인받은
      뒤에만 True 로 호출한다. True 가 아니면 호출을 거부한다.
    parameters: rerun-deploy/rerun-prod/deploy/prod-deploy 에서 Jenkins 파라미터 덮어쓰기 {이름: 값}(선택).
    현재 상태와 맞지 않으면 409 run_not_actionable (details.current_status 참고).
    """
    act = (action or "").strip().lower()
    if act not in CONTROL_ACTIONS:
        return _json_out({"error": "invalid_parameters", "status": 0,
                          "message": f"action 은 {' | '.join(CONTROL_ACTIONS)} 중 하나여야 합니다."})
    if act in CONFIRM_REQUIRED_ACTIONS and confirm is not True:
        return _json_out({
            "error": "confirmation_required", "status": 0,
            "message": f"'{act}' 는 실제 환경에 배포를 일으킵니다. 운영 배포이므로 사용자에게 명시 확인을 "
                       "받은 뒤 confirm=True 로 다시 호출하세요. (사용자 확인 없이 confirm=True 를 넣지 마세요)",
        })
    body = None
    if act in PARAM_ACTIONS and parameters:
        body = {"parameters": _to_str_params(parameters)}
    return _call("POST", f"runs/{_seg(run_id)}/{CONTROL_ACTIONS[act]}/", body=body)


def qg_list_owners(q: str | None = None, repo: str | None = None, method: str | None = None,
                   mapped_app: str | None = None, is_imported: bool | None = None,
                   page: int | None = None, page_size: int | None = None) -> str:
    """(admin 전용) API 엔드포인트 담당자 매핑 목록을 검색/조회한다. Error Log 에서 API 실패 시 멘션할
    FE/BE 담당자 정보다.
    q: 통합 검색어(레포/카테고리/엔드포인트/영역/담당자 부분일치). repo: 레포 정확히 일치(예 'JK PC').
    method: HTTP Method. mapped_app: 매핑 앱 정확히 일치.
    is_imported: true=Google Sheet 동기화 row, false=수동 등록 row. page/page_size: 페이지(기본 50, 최대 200).
    """
    return _call("GET", "owners/", params={
        "q": q, "repo": repo, "method": method, "mapped_app": mapped_app,
        "is_imported": is_imported, "page": page, "page_size": page_size})


def _owner_body(**fields):
    return {k: v for k, v in fields.items() if v is not None}


def qg_create_owner(repo: str, method: str, endpoint: str, fe_owner: str | None = None,
                    be_owner: str | None = None, category: str | None = None,
                    area: str | None = None, mapped_app: str | None = None,
                    usage_count: int | None = None, step_ids: str | None = None,
                    notes: str | None = None) -> str:
    """(admin 전용) API 엔드포인트 담당자 매핑을 새로 등록한다. 운영 데이터를 바꾸므로 사용자 확인 후 호출한다.
    repo: 레포 구분(예 'JK PC', 'AM Mobile'). method: HTTP Method(GET/POST/...). endpoint: 경로(예 '/member/users/edit').
    (method, endpoint) 가 이미 있으면 409 already_exists(details.existing_id 로 수정 대상 확인).
    fe_owner: 4xx 실패 시 멘션할 FE 담당자(콤마로 여러 명, 미정이면 생략). be_owner: 5xx 실패 시 BE 담당자.
    category/area/mapped_app/step_ids/notes: 선택. usage_count: 선택.
    """
    return _call("POST", "owners/", body=_owner_body(
        repo=repo, method=method, endpoint=endpoint, fe_owner=fe_owner, be_owner=be_owner,
        category=category, area=area, mapped_app=mapped_app, usage_count=usage_count,
        step_ids=step_ids, notes=notes))


def qg_update_owner(owner_id: str, repo: str | None = None, method: str | None = None,
                    endpoint: str | None = None, fe_owner: str | None = None,
                    be_owner: str | None = None, category: str | None = None,
                    area: str | None = None, mapped_app: str | None = None,
                    usage_count: int | None = None, step_ids: str | None = None,
                    notes: str | None = None) -> str:
    """(admin 전용) 담당자 매핑을 부분 수정한다 — 넘긴 필드만 바뀐다(생략=변경 없음, 빈 문자열 ''=값 비우기).
    운영 데이터를 바꾸므로 사용자 확인 후 호출한다. owner_id: qg_list_owners 결과의 id.
    예) 담당자만 교체: fe_owner='홍길동', be_owner='김백엔드'.
    """
    body = _owner_body(
        repo=repo, method=method, endpoint=endpoint, fe_owner=fe_owner, be_owner=be_owner,
        category=category, area=area, mapped_app=mapped_app, usage_count=usage_count,
        step_ids=step_ids, notes=notes)
    if not body:
        return _json_out({"error": "invalid_parameters", "status": 0,
                          "message": "수정할 필드를 하나 이상 지정하세요."})
    return _call("PATCH", f"owners/{_seg(owner_id)}/", body=body)


def qg_delete_owner(owner_id: str, confirm: bool = False) -> str:
    """(admin 전용) 담당자 매핑을 삭제한다. 되돌릴 수 없으므로 사용자에게 어떤 row(method/endpoint)를
    지울지 명시 확인을 받은 뒤 confirm=True 로 호출한다. confirm 이 True 가 아니면 거부된다.
    owner_id: qg_list_owners 결과의 id.
    """
    if confirm is not True:
        return _json_out({
            "error": "confirmation_required", "status": 0,
            "message": "담당자 삭제는 되돌릴 수 없습니다. 사용자에게 삭제 대상을 명시 확인받은 뒤 "
                       "confirm=True 로 다시 호출하세요.",
        })
    return _call("DELETE", f"owners/{_seg(owner_id)}/")


TOOL_FUNCS = {
    fn.__name__: fn for fn in (
        qg_whoami, qg_list_folders, qg_list_gates, qg_get_gate, qg_get_gate_params,
        qg_list_suites, qg_get_suite, qg_list_gate_runs, qg_get_run, qg_get_run_status,
        qg_get_run_console, qg_get_suite_run, qg_get_suite_run_status, qg_get_job_run_console,
        qg_trigger_gate_run, qg_trigger_suite_run, qg_cancel_run, qg_rerun_gate,
        qg_cancel_suite_run, qg_control_run, qg_list_owners, qg_create_owner,
        qg_update_owner, qg_delete_owner,
    )
}
assert set(TOOL_FUNCS) == set(TOOL_SCOPES), "TOOL_FUNCS 와 TOOL_SCOPES 불일치"

SERVER_INSTRUCTIONS = (
    "QA Quality Gate Portal(QG) 연동 서버. 게이트/Test Suite 조회, Run 상태·콘솔 확인, (권한이 있으면) "
    "Run 트리거/제어를 한다. 실패 원인 분석은 qg_list_gate_runs -> qg_get_run -> qg_get_run_console 순서가 "
    "효율적이다. 트리거/취소/재실행/배포/삭제처럼 상태를 바꾸는 툴은 반드시 사용자에게 먼저 확인받고, "
    "운영(prod) 배포는 사용자의 명시적 승인 없이 confirm=True 를 넣지 않는다. "
    "403 은 이 계정 권한으로는 불가라는 뜻이므로 우회하지 말고 사용자에게 알린다."
)


def fetch_me():
    """시작 시 `/me/` 조회. 성공이면 (me, None), 실패면 (None, 오류 dict)."""
    status, data = http_call("GET", "me/")
    if status == 200 and isinstance(data, dict) and data.get("user"):
        return data, None
    return None, data if isinstance(data, dict) else {"error": "unexpected_response"}


def build_server(me):
    """스코프에 맞는 툴만 등록한 FastMCP 인스턴스를 만든다."""
    from mcp.server.fastmcp import FastMCP
    try:
        from mcp.types import ToolAnnotations
    except ImportError:  # pragma: no cover
        ToolAnnotations = None

    server = FastMCP(SERVER_NAME, instructions=SERVER_INSTRUCTIONS)
    names = select_tool_names(me)
    for name in names:
        fn = TOOL_FUNCS[name]
        kwargs = {}
        if ToolAnnotations is not None:
            read_only = TOOL_SCOPES[name] in (None, "meta:read", "runs:read") or name == "qg_list_owners"
            kwargs["annotations"] = ToolAnnotations(
                readOnlyHint=read_only,
                destructiveHint=(not read_only) and name in _DESTRUCTIVE_TOOLS,
                openWorldHint=False,
            )
        server.add_tool(fn, name=name, **kwargs)
    return server, names


def cmd_serve(_args):
    try:
        import mcp  # noqa: F401
    except ImportError:
        log("mcp 패키지가 없습니다. `uv run --script qg_mcp.py` 로 실행하세요.")
        return 1
    me, err = fetch_me()
    if me is None:
        log(f"키/연결 확인 실패 — qg_whoami 만 노출합니다: "
            f"{(err or {}).get('error')}: {(err or {}).get('message')}")
    else:
        u = me["user"]
        log(f"연결됨: user={u.get('username')} role={u.get('role')}")
    server, names = build_server(me)
    log(f"툴 {len(names)}개 등록")
    server.run()  # stdio
    return 0


# ===========================================================================
# 설치 보조: 클라이언트 설정 병합 (순수 함수)
# ===========================================================================

def build_entry(command, script_path, base_url, api_key, *, with_type=False):
    entry = {
        "command": command,
        "args": ["run", "--script", str(script_path)],
        "env": {"QG_BASE_URL": base_url, "QG_API_KEY": api_key},
    }
    if with_type:
        entry = {"type": "stdio", **entry}
    return entry


def merge_json_config(text, entry):
    """JSON 설정 텍스트에 mcpServers.qg 를 추가/교체한 새 텍스트를 돌려준다.
    파싱 불가/형식 이상이면 ValueError (호출자는 파일을 건드리지 않고 skip)."""
    data = _load_json_root(text)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("mcpServers 가 객체가 아님")
    servers[SERVER_NAME] = entry
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def remove_json_entry(text):
    """JSON 설정에서 mcpServers.qg 만 제거. (새 텍스트, 제거 여부)."""
    data = _load_json_root(text)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or SERVER_NAME not in servers:
        return text, False
    del servers[SERVER_NAME]
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n", True


def _load_json_root(text):
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"JSON 파싱 실패: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("최상위가 객체가 아님")
    return data


_TOML_HEADER_RE = re.compile(r"^\s*\[\[?\s*([^\[\]]+?)\s*\]\]?\s*(?:#.*)?$")


def _toml_table_key(raw):
    """헤더 문자열을 따옴표/공백 제거한 점 표기 키로 정규화. 예) mcp_servers . "qg" -> mcp_servers.qg"""
    parts = [p.strip().strip('"').strip("'") for p in raw.split(".")]
    return ".".join(parts)


def _toml_strip_qg(text):
    """`[mcp_servers.qg]` 및 그 하위 테이블(`[mcp_servers.qg.env]` 등)을 제거한 텍스트와 제거 여부."""
    out, skipping, removed = [], False, False
    for line in text.splitlines(keepends=True):
        m = _TOML_HEADER_RE.match(line)
        if m:
            key = _toml_table_key(m.group(1))
            if key == f"mcp_servers.{SERVER_NAME}" or key.startswith(f"mcp_servers.{SERVER_NAME}."):
                skipping = removed = True
                continue
            skipping = False
        if not skipping:
            out.append(line)
    return "".join(out), removed


def _toml_str(value):
    # JSON 문자열 이스케이프는 TOML basic string 과 호환 (ensure_ascii=True 로 비ASCII 는 \uXXXX)
    return json.dumps(str(value))


def render_toml_block(entry):
    lines = [
        f"[mcp_servers.{SERVER_NAME}]",
        f"command = {_toml_str(entry['command'])}",
        "args = [" + ", ".join(_toml_str(a) for a in entry["args"]) + "]",
        "startup_timeout_sec = 30",
        "",
        f"[mcp_servers.{SERVER_NAME}.env]",
    ]
    for k, v in entry["env"].items():
        lines.append(f"{k} = {_toml_str(v)}")
    return "\n".join(lines) + "\n"


def _toml_loads(text):
    """tomllib(3.11+) 또는 tomli 로 파싱. 사용 가능한 파서가 없으면 None 반환(검증 생략)."""
    try:
        import tomllib as _t
    except ImportError:
        try:
            import tomli as _t  # type: ignore
        except ImportError:
            return None
    return _t.loads(text)


def upsert_toml_config(text, entry):
    """Codex config.toml 텍스트에 [mcp_servers.qg] 를 추가/교체 (기존 내용 보존).
    원본/결과가 TOML 로 파싱되지 않으면 ValueError."""
    if text.strip():
        try:
            _toml_loads(text)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"기존 TOML 파싱 실패: {exc}") from exc
    stripped, _ = _toml_strip_qg(text)
    base = stripped.rstrip("\n")
    new_text = (base + "\n\n" if base else "") + render_toml_block(entry)
    try:
        parsed = _toml_loads(new_text)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"결과 TOML 검증 실패: {exc}") from exc
    if parsed is not None:
        got = (parsed.get("mcp_servers") or {}).get(SERVER_NAME)
        if not isinstance(got, dict) or got.get("command") != entry["command"] \
                or (got.get("env") or {}).get("QG_BASE_URL") != entry["env"]["QG_BASE_URL"]:
            raise ValueError("결과 TOML 에 qg 항목이 올바르게 들어가지 않음")
    return new_text


def remove_toml_entry(text):
    """Codex config.toml 에서 [mcp_servers.qg] 만 제거. (새 텍스트, 제거 여부)."""
    if text.strip():
        try:
            _toml_loads(text)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"기존 TOML 파싱 실패: {exc}") from exc
    stripped, removed = _toml_strip_qg(text)
    if not removed:
        return text, False
    stripped = stripped.rstrip("\n")
    stripped = stripped + "\n" if stripped else ""
    try:
        _toml_loads(stripped)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"결과 TOML 검증 실패: {exc}") from exc
    return stripped, True


# ===========================================================================
# 설치 보조: 파일 I/O
# ===========================================================================

def client_specs(home, system=None, env=None):
    """클라이언트별 설정 위치. detect_dir 이 존재할 때만 설정 파일을 만든다/수정한다."""
    system = system or platform.system()
    env = env if env is not None else os.environ
    if system == "Darwin":
        desktop_dir = home / "Library" / "Application Support" / "Claude"
    elif system == "Windows":
        appdata = env.get("APPDATA")
        desktop_dir = (Path(appdata) if appdata else home / "AppData" / "Roaming") / "Claude"
    else:
        desktop_dir = home / ".config" / "Claude"
    return [
        {"id": "claude-code", "kind": "json", "path": home / ".claude.json", "detect_dir": None,
         "with_type": True},
        {"id": "claude-desktop", "kind": "json", "path": desktop_dir / "claude_desktop_config.json",
         "detect_dir": desktop_dir, "with_type": False},
        {"id": "cursor", "kind": "json", "path": home / ".cursor" / "mcp.json",
         "detect_dir": home / ".cursor", "with_type": False},
        {"id": "codex", "kind": "toml", "path": home / ".codex" / "config.toml",
         "detect_dir": home / ".codex", "with_type": False},
    ]


def _backup(path):
    stamp = time.strftime("%Y%m%d%H%M%S")
    bak = path.with_name(f"{path.name}.bak-qg-{stamp}")
    n = 1
    while bak.exists():  # 같은 초에 재실행돼도 덮어쓰지 않음
        bak = path.with_name(f"{path.name}.bak-qg-{stamp}-{n}")
        n += 1
    shutil.copy2(path, bak)
    _chmod600(bak)
    return bak


def _chmod600(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        _chmod600(Path(tmp))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _chmod600(path)


def _apply_text_change(path, transform):
    """파일을 읽어 transform(text)->new_text 를 적용. 변경이 있으면 백업 후 원자적 기록.
    반환: (changed, backup_path|None). transform 의 ValueError 는 그대로 전파(파일 무변경)."""
    exists = path.exists()
    old = path.read_text(encoding="utf-8") if exists else ""
    new = transform(old)
    if exists and new == old:
        _chmod600(path)
        return False, None
    bak = _backup(path) if exists else None
    _atomic_write(path, new)
    return True, bak


def default_script_path(home):
    override = os.environ.get("QG_MCP_SCRIPT")
    return Path(override) if override else home / ".qg-mcp" / "qg_mcp.py"


def find_uv(home):
    found = shutil.which("uv")
    if found:
        return found
    for cand in (home / ".local" / "bin" / "uv", home / ".cargo" / "bin" / "uv",
                 home / ".local" / "bin" / "uv.exe", home / ".cargo" / "bin" / "uv.exe"):
        if cand.exists():
            return str(cand)
    return "uv"


def install_clients(home, base_url, api_key, *, system=None, env=None, say=print):
    """설치된 클라이언트에 qg 등록. 등록된(이미 동일한 경우 포함) 클라이언트 id 목록을 돌려준다."""
    uv = find_uv(home)
    script = default_script_path(home)
    registered = []
    for spec in client_specs(home, system, env):
        cid, path = spec["id"], spec["path"]
        entry = build_entry(uv, script, base_url, api_key, with_type=spec["with_type"])
        try:
            if cid == "claude-code" and not path.exists():
                # `claude mcp add --env KEY=...` 는 키를 프로세스 인자(ps)에 노출하므로 CLI 는 쓰지 않는다.
                # ~/.claude.json 은 Claude Code 를 한 번 실행하면 생기므로, 그 뒤에 다시 실행하게 안내한다.
                say(f"  - {cid}: 건너뜀 (~/.claude.json 이 아직 없음 — Claude Code 를 한 번 실행한 뒤 "
                    f"이 명령을 다시 실행하세요)")
                continue
            if spec["detect_dir"] is not None and not spec["detect_dir"].is_dir():
                say(f"  - {cid}: 건너뜀 (설치 흔적 없음: {spec['detect_dir']})")
                continue
            if spec["kind"] == "json":
                changed, bak = _apply_text_change(path, lambda t, e=entry: merge_json_config(t, e))
            else:
                changed, bak = _apply_text_change(path, lambda t, e=entry: upsert_toml_config(t, e))
            note = "변경 없음(이미 등록)" if not changed else "등록됨"
            if bak:
                note += f", 백업: {bak.name}"
            say(f"  - {cid}: {note} ({path})")
            registered.append(cid)
        except ValueError as exc:
            say(f"  - {cid}: 건너뜀 — 설정 파일을 건드리지 않았습니다 ({exc}) [{path}]")
        except Exception as exc:  # noqa: BLE001
            say(f"  - {cid}: 실패 — {_redact(f'{type(exc).__name__}: {exc}', api_key)}")
    return registered


def uninstall_clients(home, *, system=None, env=None, say=print):
    removed = []
    for spec in client_specs(home, system, env):
        cid, path = spec["id"], spec["path"]
        try:
            if not path.exists():
                say(f"  - {cid}: 설정 파일 없음")
                continue
            hit = {"v": False}

            def tf(text, kind=spec["kind"]):
                new, did = remove_json_entry(text) if kind == "json" else remove_toml_entry(text)
                hit["v"] = did
                return new

            _apply_text_change(path, tf)
            if hit["v"]:
                say(f"  - {cid}: 제거됨 ({path})")
                removed.append(cid)
            else:
                say(f"  - {cid}: qg 항목 없음")
        except ValueError as exc:
            say(f"  - {cid}: 건너뜀 — 설정 파일을 건드리지 않았습니다 ({exc}) [{path}]")
        except Exception as exc:  # noqa: BLE001
            say(f"  - {cid}: 실패 — {type(exc).__name__}: {exc}")
    return removed


# ===========================================================================
# CLI 서브커맨드
# ===========================================================================

def cmd_install(_args):
    base, key = _env_config()
    if not base or not key:
        print("QG_BASE_URL / QG_API_KEY 환경변수가 필요합니다 (포털의 설치 명령으로 실행하세요).")
        print("QG_REGISTERED=")
        return 2
    home = Path.home()
    print("AI 도구에 QG MCP 서버를 등록합니다.")
    registered = install_clients(home, base, key)
    if not registered:
        print("등록할 AI 도구를 찾지 못했습니다. Claude Code / Claude Desktop / Cursor / Codex 중 "
              "하나를 먼저 설치한 뒤 이 설치 명령을 다시 실행하세요.")
    print("QG_REGISTERED=" + ",".join(registered))
    return 0


def cmd_uninstall(_args):
    home = Path.home()
    print("AI 도구에서 QG MCP 서버 등록을 제거합니다. (~/.qg-mcp 파일은 유지)")
    removed = uninstall_clients(home)
    print("QG_UNREGISTERED=" + ",".join(removed))
    return 0


def _os_name():
    return platform.system().lower() or "unknown"


def report(payload):
    """POST mcp/report/. 실패는 경고만 (True/False 반환)."""
    status, data = http_call("POST", "mcp/report/", json_body=payload)
    if status and status < 400:
        return True
    msg = (data or {}).get("message") if isinstance(data, dict) else ""
    print(f"경고: 포털 보고에 실패했습니다 (status={status}, {msg})", file=sys.stderr)
    return False


def cmd_check(args):
    base, key = _env_config()
    if not base or not key:
        print("QG_BASE_URL / QG_API_KEY 환경변수가 필요합니다.")
        return 2
    no_client = False
    if args.report_registered is not None:
        clients = [c.strip() for c in args.report_registered.split(",") if c.strip()]
        if clients:
            report({"stage": "registered", "clients": clients, "os": _os_name(), "mcp_version": VERSION})
        else:
            # 등록된 AI 도구가 없으면 포털에 'registered/verified' 를 보고하지 않는다 (연결 확인이 거짓이 되지 않게).
            no_client = True
    status, me = http_call("GET", "me/")
    if status != 200 or not isinstance(me, dict) or "user" not in me:
        err = me if isinstance(me, dict) else {}
        print(f"연결 확인 실패: {err.get('error')} - {err.get('message')}")
        if err.get("hint"):
            print(err["hint"])
        return 1
    user = me["user"]
    scopes = _me_scopes(me)
    names = select_tool_names(me)
    print(f"연결 확인 OK — 사용자: {user.get('username')} (role={user.get('role')}"
          f"{', admin' if user.get('is_admin') else ''})")
    print(f"  스코프: {', '.join(scopes) if scopes else '(없음)'}")
    print(f"  사용 가능한 툴: {len(names)}개")
    if no_client:
        print("  등록된 AI 도구가 없어 포털에는 연결 확인을 보고하지 않았습니다. "
              "지원 AI 도구(Claude Code / Claude Desktop / Cursor / Codex)를 먼저 설치한 뒤 "
              "설치 명령을 다시 실행하세요.")
        return 0
    report({"stage": "verified", "os": _os_name(), "mcp_version": VERSION})
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="qg_mcp.py",
        description="QG MCP 서버 + 설치 보조. 인자 없이 실행하면 stdio MCP 서버로 동작합니다. "
                    "환경변수: QG_BASE_URL, QG_API_KEY",
    )
    p.add_argument("--version", action="version", version=f"qg-mcp {VERSION}")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="stdio MCP 서버 실행 (기본)")
    sub.add_parser("install", help="설치된 AI 도구(Claude Code/Desktop, Cursor, Codex)에 qg 등록")
    c = sub.add_parser("check", help="키/연결 확인 + 포털에 결과 보고")
    c.add_argument("--report-registered", metavar="IDS", default=None,
                   help="install 결과(예: claude-code,cursor)를 포털에 보고")
    sub.add_parser("uninstall", help="AI 도구 설정에서 qg 항목 제거")
    return p


def main(argv=None):
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)  # 요청 URL 로그 소음 제거
    args = build_parser().parse_args(argv)
    handler = {
        None: cmd_serve, "serve": cmd_serve, "install": cmd_install,
        "check": cmd_check, "uninstall": cmd_uninstall,
    }[args.cmd]
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
