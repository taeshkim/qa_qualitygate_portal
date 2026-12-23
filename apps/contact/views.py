"""Contact(개선·의견 접수) 뷰 — 작성자 화면(`/contact/`)과 관리자 처리 화면(`/contact/admin/`).

권한: 모든 뷰 로그인 필수. 작성자 판정은 서버에서만(`item.author_id == request.user.id`). 관리자 뷰는
`request.user.is_admin` 아니면 403. 남의 글(작성자·관리자 아님)은 404 로 존재 자체를 숨긴다.
검증은 전부 `forms.py` 헬퍼. 접수/수정 실패 시 글·첨부 모두 만들지 않는다(트랜잭션 + 저장 파일 정리).
"""

from __future__ import annotations

import logging
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Prefetch, Q, Value
from django.db.models.functions import Concat
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.activitylog.models import ActivityLog

from . import forms as cf
from . import slack
from .models import (
    AUTHOR_COMMENT_LIMIT, HANDLER_COMMENT_LIMIT, ContactAttachment, ContactComment, ContactHistory,
    ContactItem, display_name,
)

logger = logging.getLogger(__name__)

PAGE_SIZE = 50
UNHANDLED = (ContactItem.Status.RECEIVED, ContactItem.Status.IN_PROGRESS)


# ── 공통 헬퍼 ──────────────────────────────────────────────────────────────

def _require_admin(request):
    if not request.user.is_admin:
        raise PermissionDenied


def _is_author(request, item) -> bool:
    return item.author_id == request.user.id


def _page_window(page, num_pages, span=2):
    keep = sorted({1, num_pages} | set(range(max(1, page - span), min(num_pages, page + span) + 1)))
    out, prev = [], 0
    for n in keep:
        if n - prev > 1:
            out.append(None)
        out.append(n)
        prev = n
    return out


def _pagination(request, total, base_params):
    """`suites.views._queue_pagination` 과 같은 모양 — ``(pg, offset, size)``. 범위 초과 page 는 마지막으로 보정."""
    size = PAGE_SIZE
    num_pages = max(1, -(-total // size))
    try:
        page = max(1, int(request.GET.get("page", "")))
    except (TypeError, ValueError):
        page = 1
    page = min(page, num_pages)
    offset = (page - 1) * size
    params = [(k, v) for k, v in base_params if v != ""]
    return {
        "page": page, "num_pages": num_pages, "size": size,
        "start": offset + 1 if total else 0, "end": min(offset + size, total),
        "has_prev": page > 1, "has_next": page < num_pages,
        "prev": page - 1, "next": page + 1,
        "window": _page_window(page, num_pages),
        "qs": urlencode(params),
    }, offset, size


def _form_ctx(category="", title="", body=""):
    return {"category": category, "title": title, "body": body}


def _stage_attachments(files, user, saved_names):
    """업로드 파일을 **DB 트랜잭션 밖에서** 먼저 저장소에 쓰고(SQLite 쓰기 잠금을 파일 I/O 동안 잡지 않기 위해)
    아직 글에 안 붙은 ``ContactAttachment`` 객체 목록을 돌려준다. 실패/롤백 시 ``_discard_files`` 로 정리."""
    staged = []
    for f in files:
        att = ContactAttachment(
            original_name=cf.clean_original_name(f.name),
            size=f.size,
            content_type=(getattr(f, "content_type", "") or "")[:100],
            uploaded_by=user,
        )
        att.file.save(f.name or "file", f, save=False)  # 저장명은 upload_to 가 uuid 로 새로 짓는다
        saved_names.append((att.file.storage, att.file.name))
        staged.append(att)
    return staged


def _attach_staged(item, staged):
    for att in staged:
        att.item = item
        att.save()


def _discard_files(saved_names):
    for storage, name in saved_names:
        try:
            storage.delete(name)
        except Exception:
            logger.warning("contact: 롤백 파일 정리 실패", exc_info=True)


def _comment_error(item, kind) -> str:
    n = item.comments.filter(kind=kind).count()
    if kind == ContactComment.Kind.AUTHOR and n >= AUTHOR_COMMENT_LIMIT:
        return f"작성자 코멘트는 글당 {AUTHOR_COMMENT_LIMIT}건까지 남길 수 있습니다."
    if kind == ContactComment.Kind.HANDLER and n >= HANDLER_COMMENT_LIMIT:
        return f"처리 담당 코멘트는 글당 {HANDLER_COMMENT_LIMIT}건까지 남길 수 있습니다."
    return ""


def _comment_kind(request, item) -> str:
    return ContactComment.Kind.AUTHOR if _is_author(request, item) else ContactComment.Kind.HANDLER


def _visible_item(request, pk, *related):
    """작성자·관리자만 볼 수 있는 글 — 그 외는 404."""
    item = get_object_or_404(ContactItem.objects.select_related("author", *related), pk=pk)
    if not (_is_author(request, item) or request.user.is_admin):
        raise Http404
    return item


def _author_label(user) -> str:
    return f"{display_name(user)} ({user.email})" if user.email else display_name(user)


# ── 작성자: 접수·내 목록 ───────────────────────────────────────────────────

def _render_index(request, form=None, form_error=""):
    qs = ContactItem.objects.filter(author=request.user).select_related("author")
    total = qs.count()
    pg, offset, size = _pagination(request, total, [])
    items = list(qs.order_by("-created_at", "-id")[offset:offset + size])
    return render(request, "contact/index.html", {
        "tab": "mine",
        "pg_base": reverse("contact:index"),  # 접수 실패 재렌더(POST /contact/new/)에서도 페이지 링크가 index 를 가리키게
        "items": items,
        "pg": pg,
        "total_count": total,
        "categories": ContactItem.Category.choices,
        "form": form or _form_ctx(),
        "form_error": form_error,
        "max_files": cf.MAX_FILES,
        "max_file_mb": cf.MAX_FILE_MB,
        "author_label": _author_label(request.user),
    })


@login_required
@require_GET
def index(request):
    return _render_index(request)


@login_required
@require_POST
def create(request):
    raw = _form_ctx(request.POST.get("category", ""), request.POST.get("title", ""), request.POST.get("body", ""))
    files = request.FILES.getlist("files")
    cleaned, err = cf.clean_item_fields(raw["category"], raw["title"], raw["body"])
    if not err:
        err = cf.validate_files(files)
    if err:
        return _render_index(request, form=raw, form_error=err)

    saved = []
    try:
        staged = _stage_attachments(files, request.user, saved)   # 파일 I/O 는 트랜잭션 밖
        with transaction.atomic():
            item = ContactItem.objects.create(author=request.user, **cleaned)
            ContactHistory.objects.create(
                item=item, actor=request.user, from_status="", to_status=ContactItem.Status.RECEIVED)
            _attach_staged(item, staged)
    except Exception:
        _discard_files(saved)
        logger.exception("contact create failed")
        return _render_index(request, form=raw, form_error="접수 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.")

    try:  # 감사 기록 실패가 이미 저장된 접수를 500 으로 만들거나 Slack 알림을 막지 않게
        ActivityLog.log(
            request.user, ActivityLog.Action.CONTACT_CREATED, ActivityLog.TargetType.CONTACT, target=item,
            target_name=f"#{item.pk}",
            detail=f"분류 {item.category} · 첨부 {len(files)}개 · 내용 {len(item.body)}자")
    except Exception:
        logger.warning("contact: ActivityLog 기록 실패 (접수는 저장됨)", exc_info=True)
    slack.notify_created(item)
    messages.success(request, f"개선·의견 #{item.pk} 이(가) 접수되었습니다. 처리 상황은 아래 목록에서 확인할 수 있습니다.")
    return redirect("contact:index")


# ── 전체 보기(읽기 전용 게시판) ────────────────────────────────────────────

@login_required
@require_GET
def board(request):
    f_status = request.GET.get("status", "")
    if f_status not in ContactItem.Status.values:
        f_status = ""
    qs = ContactItem.objects.select_related("author")
    if f_status:
        qs = qs.filter(status=f_status)
    total = qs.count()
    pg, offset, size = _pagination(request, total, [("status", f_status)])
    handler_comments = Prefetch(
        "comments",
        queryset=ContactComment.objects.filter(kind=ContactComment.Kind.HANDLER)
        .select_related("author").order_by("created_at", "id"),
        to_attr="handler_comments",
    )
    items = list(qs.order_by("-created_at", "-id").prefetch_related(handler_comments)[offset:offset + size])
    return render(request, "contact/board.html", {
        "tab": "board",
        "items": items,
        "pg": pg,
        "total_count": total,
        "f_status": f_status,
        "status_choices": ContactItem.Status.choices,
        "categories": ContactItem.Category.choices,
    })


# ── 작성자: 상세·수정·삭제·코멘트 ─────────────────────────────────────────

@login_required
@require_GET
def detail(request, pk):
    item = _visible_item(request, pk, "handled_by")
    is_author = _is_author(request, item)
    is_admin = request.user.is_admin
    if is_admin and not is_author:
        return redirect("contact:admin_detail", pk=item.pk)
    comments = list(item.comments.select_related("author").order_by("created_at", "id"))
    return render(request, "contact/detail.html", {
        "item": item,
        "comments": comments,
        "history": list(item.history.select_related("actor").order_by("created_at", "id")),
        "attachments": list(item.attachments.all()),
        "is_author": is_author,
        "is_admin": is_admin,
        "can_delete": is_admin or (is_author and item.status == ContactItem.Status.RECEIVED),
        "categories": ContactItem.Category.choices,
        "status_choices": ContactItem.Status.choices,
        "comment_count_author": sum(1 for c in comments if c.kind == ContactComment.Kind.AUTHOR),
        "comment_count_handler": sum(1 for c in comments if c.kind == ContactComment.Kind.HANDLER),
        "max_files": cf.MAX_FILES,
        "max_file_mb": cf.MAX_FILE_MB,
    })


@login_required
@require_POST
def edit(request, pk):
    item = _visible_item(request, pk)
    if not _is_author(request, item):
        raise PermissionDenied  # 처리 권한자도 남의 글 내용은 고치지 못한다
    cleaned, err = cf.clean_item_fields(
        request.POST.get("category", ""), request.POST.get("title", ""), request.POST.get("body", ""))
    files = request.FILES.getlist("files")

    existing = {a.pk: a for a in item.attachments.all()}
    remove_ids = set()
    for v in request.POST.getlist("remove_attachment"):
        try:
            aid = int(v)
        except (TypeError, ValueError):
            continue
        if aid in existing:
            remove_ids.add(aid)
    if not err:
        err = cf.validate_files(files, existing_count=len(existing) - len(remove_ids))
    if err:
        messages.error(request, err)
        return redirect("contact:detail", pk=item.pk)

    changed = (
        cleaned["category"] != item.category or cleaned["title"] != item.title
        or cleaned["body"] != item.body or bool(remove_ids) or bool(files)
    )
    if not changed:
        messages.info(request, "바뀐 내용이 없습니다.")
        return redirect("contact:detail", pk=item.pk)

    saved = []
    try:
        staged = _stage_attachments(files, request.user, saved)   # 파일 I/O 는 트랜잭션 밖
        with transaction.atomic():
            now = timezone.now()
            # 동시 처리(상태 변경)·삭제와 경합해도 status/handled_* 를 옛 값으로 덮어쓰거나 지워진 글을 되살리지
            # 않도록 필요한 컬럼만 UPDATE 한다(0행이면 이미 삭제된 글).
            n = ContactItem.objects.filter(pk=item.pk).update(
                category=cleaned["category"], title=cleaned["title"], body=cleaned["body"],
                edited_at=now, updated_at=now)
            if not n:
                raise ContactItem.DoesNotExist
            item.category, item.title, item.body = cleaned["category"], cleaned["title"], cleaned["body"]
            item.edited_at = item.updated_at = now
            for aid in remove_ids:
                existing[aid].delete()  # post_delete 시그널이 커밋 뒤 파일도 지운다
            _attach_staged(item, staged)
    except ContactItem.DoesNotExist:
        _discard_files(saved)
        messages.error(request, "글이 이미 삭제되었습니다.")
        return redirect("contact:index")
    except Exception:
        _discard_files(saved)
        logger.exception("contact edit failed")
        messages.error(request, "수정 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.")
        return redirect("contact:detail", pk=item.pk)
    messages.success(request, "수정했습니다.")
    return redirect("contact:detail", pk=item.pk)


def _delete_item(item):
    """글 삭제 — 첨부 행·파일·코멘트·이력까지 cascade (파일은 post_delete 시그널이 지운다)."""
    with transaction.atomic():
        item.delete()


@login_required
@require_POST
def delete(request, pk):
    item = _visible_item(request, pk)
    is_admin = request.user.is_admin
    if is_admin:
        return _admin_delete_impl(request, item)
    # 지우는 순간의 상태로 판정한다 — 조회와 삭제 사이에 관리자가 처리를 시작했으면 삭제하지 않는다.
    with transaction.atomic():
        deleted, _ = ContactItem.objects.filter(pk=item.pk, status=ContactItem.Status.RECEIVED).delete()
    if not deleted:
        messages.error(request, "처리가 시작된 글은 지울 수 없습니다. 처리 담당에게 코멘트로 알려 주세요.")
        return redirect("contact:detail", pk=item.pk)
    messages.success(request, "삭제했습니다.")
    return redirect("contact:index")


def _add_comment(request, item, raw_body):
    """코멘트 한 건 추가 → (comment|None, 오류 문구). kind 는 서버가 결정."""
    body, err = cf.clean_long_text(raw_body, "코멘트")
    if err:
        return None, err
    kind = _comment_kind(request, item)
    err = _comment_error(item, kind)
    if err:
        return None, err
    return ContactComment.objects.create(item=item, author=request.user, kind=kind, body=body), ""


@login_required
@require_POST
def comment(request, pk):
    item = _visible_item(request, pk)  # 작성자·관리자 외 404
    is_author = _is_author(request, item)
    back = ("contact:detail" if is_author else "contact:admin_detail")
    with transaction.atomic():
        c, err = _add_comment(request, item, request.POST.get("body", ""))
    if err:
        messages.error(request, err)
        return redirect(back, pk=item.pk)
    slack.notify_comment(item, c)
    messages.success(request, "코멘트를 남겼습니다.")
    return redirect(back, pk=item.pk)


# ── 첨부 다운로드 ─────────────────────────────────────────────────────────

@login_required
@require_GET
def attachment(request, pk, aid):
    item = _visible_item(request, pk)
    att = get_object_or_404(ContactAttachment, pk=aid, item=item)
    try:
        fh = att.file.storage.open(att.file.name, "rb")
    except (FileNotFoundError, OSError):
        raise Http404
    mime = cf.image_mime(att.original_name)
    if request.GET.get("inline") == "1" and mime:
        resp = FileResponse(fh, content_type=mime)
        resp["Content-Disposition"] = "inline"
        resp["Content-Security-Policy"] = "sandbox"
    else:
        resp = FileResponse(fh, as_attachment=True, filename=att.original_name,
                            content_type="application/octet-stream")
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


# ── 관리자 ────────────────────────────────────────────────────────────────

def _status_counts():
    agg = ContactItem.objects.aggregate(
        received=Count("pk", filter=Q(status=ContactItem.Status.RECEIVED)),
        in_progress=Count("pk", filter=Q(status=ContactItem.Status.IN_PROGRESS)),
        done=Count("pk", filter=Q(status=ContactItem.Status.DONE)),
        declined=Count("pk", filter=Q(status=ContactItem.Status.DECLINED)),
        all=Count("pk"),
    )
    agg["unhandled"] = agg["received"] + agg["in_progress"]
    return agg


@login_required
@require_GET
def admin_list(request):
    _require_admin(request)
    f_status = request.GET.get("status", "unhandled")
    if f_status not in ("unhandled", "all", *ContactItem.Status.values):
        f_status = "unhandled"
    f_category = request.GET.get("category", "")
    if f_category not in ContactItem.Category.values:
        f_category = ""
    q = (request.GET.get("q", "") or "").strip()

    qs = ContactItem.objects.select_related("author")
    if f_status == "unhandled":
        qs = qs.filter(status__in=UNHANDLED)
    elif f_status != "all":
        qs = qs.filter(status=f_status)
    if f_category:
        qs = qs.filter(category=f_category)
    if q:
        qs = qs.annotate(_full=Concat("author__first_name", Value(" "), "author__last_name")).filter(
            Q(title__icontains=q) | Q(body__icontains=q) | Q(author__email__icontains=q)
            | Q(author__username__icontains=q) | Q(_full__icontains=q))
    total = qs.count()
    pg, offset, size = _pagination(request, total, [("status", f_status), ("category", f_category), ("q", q)])
    items = list(qs.order_by("-created_at", "-id")[offset:offset + size])
    return render(request, "contact/admin_list.html", {
        "items": items,
        "pg": pg,
        "counts": _status_counts(),
        "f_status": f_status,
        "f_category": f_category,
        "q": q,
        "categories": ContactItem.Category.choices,
        "status_choices": ContactItem.Status.choices,
        "total_count": total,
    })


@login_required
@require_GET
def admin_detail(request, pk):
    _require_admin(request)
    item = get_object_or_404(ContactItem.objects.select_related("author", "handled_by"), pk=pk)
    return render(request, "contact/admin_detail.html", {
        "item": item,
        "comments": list(item.comments.select_related("author").order_by("created_at", "id")),
        "history": list(item.history.select_related("actor").order_by("created_at", "id")),
        "attachments": list(item.attachments.all()),
        "status_choices": ContactItem.Status.choices,
        "categories": ContactItem.Category.choices,
    })


@login_required
@require_POST
def admin_process(request, pk):
    _require_admin(request)
    new_status = request.POST.get("status", "")
    raw_comment = request.POST.get("comment", "")
    back = redirect("contact:admin_detail", pk=pk)
    if new_status not in ContactItem.Status.values:
        messages.error(request, "상태를 선택해 주세요.")
        return back
    has_comment = bool(cf.normalize_newlines(raw_comment).strip())
    if new_status == ContactItem.Status.DECLINED and not has_comment:
        messages.error(request, "반려하려면 사유를 코멘트로 남겨 주세요.")
        return back

    new_comment = None
    with transaction.atomic():
        item = get_object_or_404(ContactItem.objects.select_for_update().select_related("author"), pk=pk)
        old_status = item.status
        changed = new_status != old_status
        if not changed and not has_comment:
            messages.info(request, "바뀐 내용이 없습니다.")
            return back
        if has_comment:
            new_comment, err = _add_comment(request, item, raw_comment)
            if err:
                messages.error(request, err)
                return back
        if changed:
            item.status = new_status
            if new_status in (ContactItem.Status.DONE, ContactItem.Status.DECLINED):
                item.handled_by, item.handled_at = request.user, timezone.now()
            else:
                item.handled_by, item.handled_at = None, None
            item.save()
            ContactHistory.objects.create(
                item=item, actor=request.user, from_status=old_status, to_status=new_status)

    ActivityLog.log(
        request.user, ActivityLog.Action.CONTACT_PROCESSED, ActivityLog.TargetType.CONTACT, target=item,
        target_name=f"#{item.pk}",
        detail=f"상태 {old_status} → {new_status} · 코멘트 {len(new_comment.body) if new_comment else 0}자")
    if changed:
        slack.notify_status_changed(item, old_status, new_comment, request.user)
    elif new_comment is not None:
        slack.notify_comment(item, new_comment)
    messages.success(request, "저장했습니다.")
    return back


@login_required
@require_POST
def admin_comment(request, pk):
    _require_admin(request)
    item = get_object_or_404(ContactItem.objects.select_related("author"), pk=pk)
    with transaction.atomic():
        c, err = _add_comment(request, item, request.POST.get("body", ""))
    if err:
        messages.error(request, err)
    else:
        slack.notify_comment(item, c)
        messages.success(request, "코멘트를 남겼습니다.")
    return redirect("contact:admin_detail", pk=item.pk)


def _admin_delete_impl(request, item):
    pk, category, status = item.pk, item.category, item.status
    _delete_item(item)
    ActivityLog.log(
        request.user, ActivityLog.Action.CONTACT_DELETED, ActivityLog.TargetType.CONTACT,
        target_name=f"#{pk}", detail=f"번호 {pk} · 분류 {category} · 상태 {status}")
    messages.success(request, f"#{pk} 을(를) 삭제했습니다.")
    return redirect("contact:admin_list")


@login_required
@require_POST
def admin_delete(request, pk):
    _require_admin(request)
    item = get_object_or_404(ContactItem, pk=pk)
    return _admin_delete_impl(request, item)
