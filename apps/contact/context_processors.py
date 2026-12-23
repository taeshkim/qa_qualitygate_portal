"""사이드바/Admin 탭줄 배지용 — 관리자에게만 Contact 미처리(접수+처리 중) 건수를 주입한다."""

from __future__ import annotations


def contact_counts(request):
    count = 0
    try:
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated and user.is_admin:
            from .models import ContactItem

            count = ContactItem.objects.filter(
                status__in=[ContactItem.Status.RECEIVED, ContactItem.Status.IN_PROGRESS]).count()
    except Exception:
        # 마이그레이션 전/DB 오류 — 배지만 숨기고 페이지는 정상 렌더.
        count = 0
    return {"contact_unhandled_count": count}
