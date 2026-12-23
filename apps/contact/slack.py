"""Contact Slack 알림 — 환경변수만으로 설정한다(코드에 토큰 금지, 토큰 값은 로그에 남기지 않는다).

환경변수(호출 시점에 ``os.getenv`` 로 읽는다):
  CONTACT_SLACK_NOTIFY        정확히 ``true`` 일 때만 동작(기본 꺼짐 — 꺼져 있으면 Slack 호출 없음)
  SLACK_BOT_TOKEN             기존 변수 재사용. 없으면 건너뛰고 경고 1줄
  (채널 게시는 없다 — 전부 개인 DM. 처리 담당 = 활성 QPE Admin 계정 전원, 작성자·처리 담당 모두
   ``User.slack_user_id`` 우선, 없으면 이메일 조회로 Slack 사용자를 찾는다)
  CONTACT_LINK_BASE           링크 기준(기본 https://qw.jkintra.net/qg)

공개 진입점은 ``notify_created`` / ``notify_status_changed`` / ``notify_comment`` 세 개. 각각 DB 커밋 후
(``transaction.on_commit``) daemon thread 에서 보내고 예외는 절대 위로 올리지 않는다. 실제 HTTP 는 ``_slack_api``
한 함수에 모아 테스트가 mock 하기 쉽게 했다. 스레드 시작은 ``_run_async`` 한 곳(테스트에서 동기 실행으로 patch 가능).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from urllib import parse as urlparse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.db import transaction

from .models import ContactItem, display_name

logger = logging.getLogger(__name__)

SLACK_API_BASE = "https://slack.com/api"
DEFAULT_LINK_BASE = "https://qw.jkintra.net/qg"
HTTP_TIMEOUT = 5
COMMENT_CUT = 2500
MAX_INFLIGHT = 100
_TRUNCATED_NOTE = "… 전체는 내 처리 현황에서 확인해 주세요"
_NOT_FOUND_ERRORS = ("user_not_found", "users_not_found", "cannot_dm_bot")

_inflight = 0
_threads: set = set()
_inflight_lock = threading.Lock()
# 이메일 → Slack user id 조회 캐시는 알림 한 건(= 한 작업 스레드) 안에서만 유효하다(_begin_job 이 비운다).
# 프로세스 캐시로 두면 Slack 계정 변경·테스트 mock 이 stale 값에 가려진다.
_local = threading.local()


# ── 설정 ──────────────────────────────────────────────────────────────────

def _enabled() -> bool:
    return os.getenv("CONTACT_SLACK_NOTIFY", "") == "true"


def _link_base() -> str:
    base = (os.getenv("CONTACT_LINK_BASE", "") or "").strip().rstrip("/")
    if not base.startswith("https://") or re.search(r"[<>|\s]", base):
        return DEFAULT_LINK_BASE
    return base


def _handler_targets() -> list[dict]:
    """처리 담당(= 활성 QPE Admin·superuser) 의 DM 수신 정보. 요청 스레드(on_commit)에서 만들어 스냅샷에 싣는다."""
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    User = get_user_model()
    users = User.objects.filter(is_active=True).filter(Q(role=User.Role.QPE_ADMIN) | Q(is_superuser=True))
    return [{
        "id": str(u.pk), "email": (u.email or "").strip(),
        "slack_id": (u.slack_user_id or "").strip(),
    } for u in users.only("id", "email", "slack_user_id")]


# ── 문구 ──────────────────────────────────────────────────────────────────

def _esc(text) -> str:
    """Slack mrkdwn 이스케이프 — 사용자 입력(제목·코멘트·이름)은 반드시 거친다."""
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _quote(body: str) -> str:
    """코멘트 인용(`> `) — 2,500자에서 자르고 안내 문구를 붙인다."""
    body = (body or "").strip()
    note = ""
    if len(body) > COMMENT_CUT:
        body = body[:COMMENT_CUT]
        note = "\n" + _esc(_TRUNCATED_NOTE)
    return "\n".join("> " + line for line in _esc(body).split("\n")) + note


def _mask_email(email: str) -> str:
    email = email or ""
    return (email[:1] + "***") if email else "(없음)"


def _status_label(code: str) -> str:
    return dict(ContactItem.Status.choices).get(code, code)


def _head(snap: dict) -> str:
    return f"#{snap['id']} · {_esc(snap['category'])} · {_esc(snap['title'])}"


def _link_mine(snap: dict) -> str:
    return f"<{_link_base()}/contact/{snap['id']}/|내 처리 현황에서 보기>"


def _link_admin(snap: dict) -> str:
    return f"<{_link_base()}/contact/admin/{snap['id']}/|처리 화면에서 보기>"


# ── HTTP (테스트는 이 함수 하나만 mock) ─────────────────────────────────────

def _slack_api(method: str, payload: dict) -> dict:
    """Slack Web API 한 번 호출 → 응답 dict(``ok``/``error``). 예외는 올리지 않고 ``{"ok": False, "error": ...}``.

    timeout 5초, 429 는 Retry-After(최대 5초) 후 1회, 5xx·연결 오류는 1회 재시도. 토큰 값은 로그에 남기지 않는다.
    """
    token = os.getenv("SLACK_BOT_TOKEN", "")
    if not token:
        return {"ok": False, "error": "no_token"}
    url = f"{SLACK_API_BASE}/{method}"
    if method == "chat.postMessage":
        data = json.dumps(payload).encode("utf-8")
        ctype = "application/json; charset=utf-8"
    else:  # users.lookupByEmail 등은 JSON 본문을 받지 않는다
        data = urlparse.urlencode(payload).encode("utf-8")
        ctype = "application/x-www-form-urlencoded"
    headers = {"Content-Type": ctype, "Authorization": f"Bearer {token}"}

    for attempt in (1, 2):
        try:
            with urlopen(Request(url, data=data, headers=headers, method="POST"), timeout=HTTP_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8") or "{}")
        except HTTPError as exc:
            if attempt == 1 and exc.code == 429:
                try:
                    wait = min(float(exc.headers.get("Retry-After", "1")), 5.0)
                except (TypeError, ValueError):
                    wait = 1.0
                time.sleep(max(wait, 0))
                continue
            if attempt == 1 and exc.code >= 500:
                continue
            return {"ok": False, "error": f"http_{exc.code}"}
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            if attempt == 1:
                continue
            return {"ok": False, "error": f"request_failed:{type(exc).__name__}"}
    return {"ok": False, "error": "request_failed"}


# ── 수신자 해석 · 전송 ────────────────────────────────────────────────────

def _job_cache() -> dict:
    cache = getattr(_local, "cache", None)
    if cache is None:
        cache = _local.cache = {}
    return cache


def _begin_job() -> None:
    _local.cache = {}


def _lookup_by_email(email: str) -> str | None:
    key = (email or "").strip().lower()
    if not key:
        return None
    cache = _job_cache()
    if key in cache:
        return cache[key]
    resp = _slack_api("users.lookupByEmail", {"email": key})
    uid = (resp.get("user") or {}).get("id") if resp.get("ok") else None
    if not uid:
        logger.warning("contact slack: 이메일로 Slack 사용자를 찾지 못했습니다 email=%s error=%s",
                       _mask_email(key), resp.get("error"))
    cache[key] = uid
    return uid


def _author_target(snap: dict) -> str | None:
    """글 작성자 DM 채널(= Slack user id). slack_user_id 우선, 없으면 이메일 조회."""
    return snap.get("author_slack_id") or _lookup_by_email(snap.get("author_email", ""))


def _post(channel: str, text: str) -> bool:
    resp = _slack_api("chat.postMessage", {
        "channel": channel, "text": text, "parse": "none",
        "unfurl_links": False, "unfurl_media": False,
    })
    if resp.get("ok"):
        return True
    err = resp.get("error")
    if err in _NOT_FOUND_ERRORS:
        logger.warning("contact slack: 대상을 찾을 수 없어 건너뜁니다 error=%s", err)
    else:
        logger.warning("contact slack: 전송 실패 error=%s", err)
    return False


def _send_to_author(snap: dict, text: str) -> None:
    target = _author_target(snap)  # 못 찾으면 _lookup_by_email 이 경고(이메일 마스킹)를 남기고 None
    if target:
        _post(target, text)


def _send_to_handlers(snap: dict, text: str, exclude_user_id: str = "") -> None:
    """처리 담당(활성 Admin 계정 전원)에게 개인 DM. exclude_user_id 계정은 건너뛴다(자기 글·자기 코멘트)."""
    for h in snap.get("handlers", []):
        if exclude_user_id and h["id"] == exclude_user_id:
            continue
        uid = h["slack_id"] or _lookup_by_email(h["email"])
        if uid:
            _post(uid, text)


# ── 스냅샷 · 비동기 실행 ──────────────────────────────────────────────────

def _snapshot(item: ContactItem) -> dict:
    author = item.author
    return {
        "id": item.pk,
        "title": item.title,
        "category": item.get_category_display(),
        "status": item.status,
        "author_id": str(item.author_id),
        "author_name": display_name(author),
        "author_email": (author.email or "").strip(),
        "author_slack_id": (author.slack_user_id or "").strip(),
        "handlers": _handler_targets(),
    }


def _run_async(fn, *args) -> None:
    """daemon thread 로 실행. 동시 처리 중 알림이 MAX_INFLIGHT 를 넘으면 새 알림은 버린다. 예외는 삼킨다."""
    global _inflight
    with _inflight_lock:
        if _inflight >= MAX_INFLIGHT:
            logger.warning("contact slack: 처리 중인 알림이 %d건을 넘어 새 알림을 버립니다", MAX_INFLIGHT)
            return
        _inflight += 1

    def runner():
        global _inflight
        try:
            if not os.getenv("SLACK_BOT_TOKEN", ""):
                logger.warning("contact slack: SLACK_BOT_TOKEN 이 없어 알림을 건너뜁니다")
                return
            fn(*args)
        except Exception:
            logger.warning("contact slack: 알림 처리 중 예외(무시)", exc_info=True)
        finally:
            with _inflight_lock:
                _inflight -= 1
                _threads.discard(threading.current_thread())

    try:
        t = threading.Thread(target=runner, name="contact-slack", daemon=True)
        with _inflight_lock:
            _threads.add(t)
        t.start()
    except Exception:
        with _inflight_lock:
            _inflight -= 1
        logger.warning("contact slack: 스레드 시작 실패", exc_info=True)


def flush(timeout: float = 5.0) -> None:
    """진행 중인 알림 스레드가 끝나길 기다린다(테스트·종료용)."""
    with _inflight_lock:
        pending = list(_threads)
    for t in pending:
        t.join(timeout)


def _schedule(builder, *args) -> None:
    """커밋 후 builder(*args) 가 만든 스냅샷/전송 함수를 비동기 실행. builder 는 전송 함수와 인자를 돌려준다."""
    if not _enabled():
        return

    def after_commit():
        try:
            job = builder(*args)
            if job is not None:
                _run_async(*job)
        except Exception:
            logger.warning("contact slack: 알림 준비 중 예외(무시)", exc_info=True)

    try:
        transaction.on_commit(after_commit)
    except Exception:
        logger.warning("contact slack: on_commit 등록 실패", exc_info=True)


# ── 전송 본체(스레드 안) ─────────────────────────────────────────────────

def _do_created(snap: dict) -> None:
    _begin_job()
    _send_to_author(snap, "\n".join([
        "*개선·의견이 접수되었습니다*", _head(snap), _link_mine(snap)]))
    _send_to_handlers(snap, "\n".join([
        "*새 개선·의견이 접수되었습니다*", _head(snap),
        f"작성자: {_esc(snap['author_name'])}", _link_admin(snap)]),
        exclude_user_id=snap["author_id"])


def _do_status(snap: dict, old: str, new: str, comment_body: str | None) -> None:
    _begin_job()
    if new == ContactItem.Status.DONE:
        title = f"*개선·의견 #{snap['id']} 처리가 완료되었습니다* ✅"
    else:
        title = f"*개선·의견 #{snap['id']} 의 상태가 «{_esc(_status_label(new))}» 으로 바뀌었습니다*"
    lines = [title, _head(snap)]
    if comment_body:
        lines += ["*처리 답변*", _quote(comment_body)]
    lines.append(_link_mine(snap))
    _send_to_author(snap, "\n".join(lines))


def _do_comment(snap: dict, kind: str, comment_body: str, commenter_name: str, commenter_id: str) -> None:
    _begin_job()
    if kind == "handler":
        _send_to_author(snap, "\n".join([
            f"*개선·의견 #{snap['id']} 에 처리 담당의 코멘트가 달렸습니다*", _head(snap),
            _quote(comment_body), _link_mine(snap)]))
    else:
        _send_to_handlers(snap, "\n".join([
            f"*개선·의견 #{snap['id']} 에 작성자의 코멘트가 달렸습니다*", _head(snap),
            f"작성자: {_esc(commenter_name)}", _quote(comment_body), _link_admin(snap)]),
            exclude_user_id=commenter_id)


# ── 공개 진입점 ──────────────────────────────────────────────────────────

def notify_created(item: ContactItem) -> None:
    """새 접수 — 작성자 DM + 처리 담당(Admin 계정) DM."""
    _schedule(lambda it: (_do_created, _snapshot(it)), item)


def notify_status_changed(item: ContactItem, old_status: str, comment, actor) -> None:
    """관리자 처리 저장으로 상태가 바뀐 때 1회 — 같은 저장이 만든 코멘트(없으면 None)가 함께 실린다.
    작성자가 처리자 본인이면 보내지 않는다."""
    if old_status == item.status:
        return
    if actor is not None and str(getattr(actor, "pk", "")) == str(item.author_id):
        return
    body = comment.body if comment is not None else None
    _schedule(lambda it: (_do_status, _snapshot(it), old_status, it.status, body), item)


def notify_comment(item: ContactItem, comment) -> None:
    """코멘트만 추가 — 처리 담당 코멘트 → 작성자 DM(자기 글 자기 코멘트면 생략), 작성자 코멘트 → 처리 담당."""
    if comment.kind == "handler" and str(comment.author_id) == str(item.author_id):
        return
    _schedule(lambda it: (
        _do_comment, _snapshot(it), comment.kind, comment.body,
        display_name(comment.author), str(comment.author_id)), item)
