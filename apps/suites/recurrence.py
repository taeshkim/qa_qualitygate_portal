"""조치 후 재발생 판정 — «조치사항이 기재된 Skip 판정» 이후 **다음 날 이후** 같은 실패가 다시 난 건을 찾는다.

정의 (2026-12-22)
- **조치한 건** = Skip 판정이면서 조치사항(``action``)이 있는 행. (2026-12-22 이전 Skip 은 조치사항이 없어 대상이 아니다.)
- **같은 실패** = API: 같은 Suite + 같은 실패 스텝 이름 / UI(TAP): 같은 TAP Suite + 같은 케이스 ID.
- **재발생** = 그 실패의 발생일(로컬 날짜, KST)이 조치 판정일(로컬 날짜)보다 **뒤**. 같은 날 다시 난 것은 재발생이 아니다.
  조치 판정보다 먼저 난 실패(과거 발생분을 나중에 판정)도 재발생이 아니다 — 발생일 > 판정일 일 때만.
- 같은 키에 조치 이력이 여럿이면 **발생일보다 앞선 판정 중 가장 최근 것**을 «이전 조치»로 보여 준다.

색인(index)은 ``{키: [info, ...]}`` 이고 info 는 triaged_at 오름차순. info = dict(reason, action, triaged_at, triaged_by).
"""
from django.utils import timezone


def _name(first, last, username):
    return (f"{last or ''}{first or ''}").strip() or (username or "")


def _local_date(dt):
    return timezone.localtime(dt).date() if timezone.is_aware(dt) else dt.date()


def norm_case_id(v):
    """TAP 케이스 ID 정규화 — JSON 에는 숫자 문자열로 올 수 있어 판정 테이블(int)과 맞춘다."""
    return int(v) if isinstance(v, str) and v.strip().isdigit() else v


def find_recurrence(index, key, occurred_at):
    """``index[key]`` 중 발생일(``occurred_at`` 로컬 날짜)보다 판정일이 앞선 가장 최근 조치 → info 또는 None."""
    if not index or occurred_at is None:
        return None
    day = _local_date(occurred_at)
    found = None
    for info in index.get(key, ()):
        if _local_date(info["triaged_at"]) < day:
            found = info
        else:
            break
    return found


def api_actioned_index(suite_ids=None, names=None):
    """API — ``{(suite_id(str), 스텝 이름): [info…]}``. ``suite_ids``/``names`` 로 좁힐 수 있다(상세 화면용)."""
    from .models import JobRunFailedStep

    qs = (JobRunFailedStep.objects.filter(verdict="skip", triaged_at__isnull=False)
          .exclude(action=""))
    if suite_ids is not None:
        qs = qs.filter(job_run__suite_run__suite_id__in=list(suite_ids))
    if names is not None:
        qs = qs.filter(name__in=list(names))
    out = {}
    for r in (qs.order_by("triaged_at", "pk").values(
            "name", "reason", "action", "triaged_at", "job_run__suite_run__suite_id",
            "triaged_by__first_name", "triaged_by__last_name", "triaged_by__username")):
        key = (str(r["job_run__suite_run__suite_id"]), r["name"])
        out.setdefault(key, []).append({
            "reason": r["reason"], "action": r["action"], "triaged_at": r["triaged_at"],
            "triaged_by": _name(r["triaged_by__first_name"], r["triaged_by__last_name"], r["triaged_by__username"]),
        })
    return out


def ui_actioned_index(suite_ids=None, case_ids=None):
    """UI(TAP) — ``{(tap_suite_id, case_id): [info…]}``."""
    from .models import TapCaseTriage

    qs = TapCaseTriage.objects.filter(verdict="skip").exclude(action="")
    if suite_ids is not None:
        qs = qs.filter(run__tap_suite_id__in=list(suite_ids))
    if case_ids is not None:
        qs = qs.filter(case_id__in=list(case_ids))
    out = {}
    for r in (qs.order_by("triaged_at", "pk").values(
            "case_id", "reason", "action", "triaged_at", "run__tap_suite_id",
            "triaged_by__first_name", "triaged_by__last_name", "triaged_by__username")):
        key = (r["run__tap_suite_id"], r["case_id"])
        out.setdefault(key, []).append({
            "reason": r["reason"], "action": r["action"], "triaged_at": r["triaged_at"],
            "triaged_by": _name(r["triaged_by__first_name"], r["triaged_by__last_name"], r["triaged_by__username"]),
        })
    return out
