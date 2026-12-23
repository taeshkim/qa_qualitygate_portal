"""Weekly 지표(주간 실패 집계) — 집계·목록 로직 (뷰는 ``views.weekly`` / ``views.weekly_items``).

- 주차: **목요일 00:00 ~ 다음 목요일 00:00 직전**(목~수 7일, 로컬 Asia/Seoul).
- 단위: 케이스(API=실패 스텝, UI=TAP 케이스). 날짜 귀속은 **Run 시작일(로컬 날짜)** — 대시보드와 같은 기준.
- **장애** = 실패 − Skip 판정(확정 장애 + 판정 대기 포함), **Skip** = verdict=skip. 정의는 대시보드
  ``_compute_case_series``(API) / ``_compute_result_dist`` / ``_compute_ui_run_stats``·``_compute_ui_result_dist``(UI) 와 같다:
  * API: 스텝 통계(JobRunStepStat) 있는 FAILURE Job 은 장애 = max(0, stat.failed − Skip 판정 스텝 수), Skip = Skip 판정 스텝 수.
    통계 없는 Job · ABORTED 는 **종전 Job 단위 1건** 규칙(FAILURE 이고 verdict≠skip → 장애 1건, ABORTED 는 verdict=failure 로
    확정된 것만 장애, verdict=skip 은 Skip 1건. 미분류 ABORTED 는 어느 쪽도 아님).
  * UI: 완료(COMPLETED) · 최종 시도(retries__isnull=True) TAP Run — 장애 = max(0, failed − Skip 판정 케이스 수), Skip = Skip 판정 케이스 수.
- 목록 행 수 == 집계 건수가 되도록, 상세 행이 모자라면(스텝 행/케이스 JSON 없음) «상세 없음» 행으로 채운다.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta

from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from apps.suites.brands import BRANDS, ETC as BRAND_ETC, ENVS, ENV_ETC, brand_label, brand_of, env_label, env_of

WEEK_START_WEEKDAY = 3          # 목요일
DAY_LABELS = ("월", "화", "수", "목", "금", "토", "일")   # date.weekday() 인덱스
NO_DETAIL = "(상세 없음)"

VERDICT_LABELS = {"failure": "장애", "pending": "판정 대기", "skip": "Skip"}
TYPE_LABELS = {"failure": "장애", "skip": "Skip", "all": "실패"}
# 판정 큐 컷오프(`UNTRIAGED_QUEUE_SINCE[_UI]`) 이전 발생분의 미판정 — 대시보드·판정 큐에는 올라오지 않는다.
LEGACY_LABEL = "미판정 (컷오프 이전)"


def queue_cutoff(kind: str):
    """판정 큐 컷오프 시각(tz-aware) — 대시보드·판정 큐 화면과 같은 설정값. 없으면 ``None``."""
    from django.conf import settings
    from django.utils.dateparse import parse_datetime

    raw = settings.UNTRIAGED_QUEUE_SINCE_UI if kind == "ui" else settings.UNTRIAGED_QUEUE_SINCE
    return parse_datetime(raw) if raw else None


def _is_legacy(evt, cutoff) -> bool:
    """발생 시각이 컷오프보다 앞이면 True — 큐 대상이 아닌 과거 미판정."""
    return bool(cutoff is not None and evt is not None and evt < cutoff)


# ---------------------------------------------------------------------------
# 주차 계산
# ---------------------------------------------------------------------------

def week_start_of(d: date) -> date:
    """``d`` 가 속한 주(목~수)의 시작 목요일."""
    return d - timedelta(days=(d.weekday() - WEEK_START_WEEKDAY) % 7)


def local_today() -> date:
    return timezone.localtime(timezone.now()).date()


def parse_iso_date(raw):
    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def latest_finished_week(today: date) -> date:
    """집계가 **마감된 가장 최근 주**의 시작 목요일 — 현재 주(집계 중)의 직전 주."""
    return week_start_of(today) - timedelta(days=7)


def resolve_week(raw, today: date) -> date:
    """``week=YYYY-MM-DD`` → 그날이 속한 주의 목요일. 없거나 잘못된 값이면 **마감된 최근 주**(기본 화면).

    현재 주(집계 중)는 명시적으로 ``week=`` 를 주거나 «이번 주» 버튼으로 본다."""
    d = parse_iso_date(raw)
    return week_start_of(d) if d else latest_finished_week(today)


def week_bounds(start: date):
    """주 구간 ``[시작 00:00, 시작+7일 00:00)`` (로컬 aware datetime)."""
    tz = timezone.get_current_timezone()
    lo = timezone.make_aware(datetime.combine(start, datetime.min.time()), tz)
    hi = timezone.make_aware(datetime.combine(start + timedelta(days=7), datetime.min.time()), tz)
    return lo, hi


def day_bounds(d: date):
    tz = timezone.get_current_timezone()
    lo = timezone.make_aware(datetime.combine(d, datetime.min.time()), tz)
    hi = timezone.make_aware(datetime.combine(d + timedelta(days=1), datetime.min.time()), tz)
    return lo, hi


def week_label(start: date) -> str:
    """«YYYY년 M월 N주차» — M = 시작 목요일의 달, N = 그 달의 N번째 목요일."""
    return f"{start.year}년 {start.month}월 {(start.day - 1) // 7 + 1}주차"


def short_week_label(start: date) -> str:
    return f"{start.month}월 {(start.day - 1) // 7 + 1}주차"


def day_text(d: date) -> str:
    return f"{d.month}/{d.day}({DAY_LABELS[d.weekday()]})"


# 브랜드 표시 순서 JK → AM → GJ → 기타 — 판별은 ``suites.brands.brand_of``(Suite 이름 접두) 재사용
BRAND_ORDER = [k for k, _l, _a in BRANDS] + [BRAND_ETC]


def _match(name, env: str = "", brand: str = "") -> bool:
    """Suite 이름이 환경(``env``)·브랜드(``brand``) 조건에 맞는가 — 빈 값은 조건 없음."""
    return (not env or env_of(name) == env) and (not brand or brand_of(name) == brand)


def _qs(**params) -> str:
    from urllib.parse import urlencode
    return urlencode([(k, v) for k, v in params.items() if v not in ("", None)])


def weekly_url(kind: str, start: date, env: str = "") -> str:
    return f"{reverse('dashboard:weekly')}?{_qs(kind=kind, week=start.isoformat(), env=env)}"


def items_url(kind: str, start: date, type_="all", day=None, env: str = "", brand: str = "") -> str:
    return f"{reverse('dashboard:weekly_items')}?" + _qs(
        kind=kind, week=start.isoformat(), type=type_, day=day.isoformat() if day else "", env=env, brand=brand)


def week_context(kind: str, start: date, today: date, env: str = "") -> dict:
    """템플릿 ``week`` 객체 (명세 §컨텍스트)."""
    cur = week_start_of(today)
    end = start + timedelta(days=6)
    is_current = start == cur
    is_future = start > cur
    return {
        "start": start, "end": end,
        "label": week_label(start),
        "range_label": f"{day_text(start)} ~ {day_text(end)}",
        "is_current": is_current, "is_future": is_future, "aggregated": not is_future,
        "prev_url": weekly_url(kind, start - timedelta(days=7), env),
        "next_url": weekly_url(kind, start + timedelta(days=7), env),
        "current_url": None if is_current else weekly_url(kind, cur, env),
        "latest_url": None if start == latest_finished_week(today) else weekly_url(kind, latest_finished_week(today), env),
    }


# ---------------------------------------------------------------------------
# 집계: 행 단위(API) / Run 단위(UI) → 일별 {failure, skip, pending}
# ---------------------------------------------------------------------------

def _user_name(first, last, username) -> str:
    return (f"{last or ''}{first or ''}").strip() or (username or "")


def _new_counts():
    return {"failure": 0, "skip": 0, "pending": 0}


def api_rows(lo, hi, env: str = "", brand: str = "") -> list:
    """(API) 구간 내 장애/Skip 행 전체 — 최신 Run 순. 행 dict 에 ``date`` (로컬 Run 시작일) 포함.

    큰 컬럼(console_output)은 읽지 않는다 — Job/스텝 행은 ``values()`` 로 작은 컬럼만.
    """
    from apps.suites.models import JobRunFailedStep, TestSuiteJobRun, TestSuiteRun

    St = TestSuiteJobRun.Status
    cutoff = queue_cutoff("api")
    jobs = list(
        TestSuiteJobRun.objects.filter(
            suite_run__status=TestSuiteRun.Status.COMPLETED,
            suite_run__started_at__gte=lo, suite_run__started_at__lt=hi,
            status__in=[St.FAILURE, St.ABORTED],
        ).filter(Q(status=St.FAILURE) | Q(verdict__in=["skip", "failure"]))
        .order_by()
        .values("pk", "status", "verdict", "triaged_at",
                "triaged_by__first_name", "triaged_by__last_name", "triaged_by__username",
                "job__job_name", "suite_run_id", "suite_run__started_at",
                "suite_run__suite__name", "step_stat__failed", "completed_at", "started_at")
    )
    step_job_ids = [j["pk"] for j in jobs
                    if j["status"] == St.FAILURE and j["step_stat__failed"] is not None]
    steps_by_job = defaultdict(list)
    if step_job_ids:
        for s in (JobRunFailedStep.objects.filter(job_run_id__in=step_job_ids).order_by("seq")
                  .values("job_run_id", "seq", "name", "verdict", "reason", "action", "triaged_at",
                          "triaged_by__first_name", "triaged_by__last_name", "triaged_by__username")):
            steps_by_job[s["job_run_id"]].append(s)

    out = []

    def add(j, target, verdict, reason="", by="", at=None, order=0, action=""):
        started = j["suite_run__started_at"]
        # 큐 컷오프 판단은 판정 큐와 같은 발생 시각(Job 완료→시작→Run 시작)으로 한다
        legacy = verdict == "pending" and _is_legacy(j["completed_at"] or j["started_at"] or started, cutoff)
        out.append({
            "date": timezone.localtime(started).date(),
            "when": started,
            "suite_name": j["suite_run__suite__name"] or "",
            "job_name": j["job__job_name"] or "",
            "target": target,
            "verdict": verdict, "verdict_label": LEGACY_LABEL if legacy else VERDICT_LABELS[verdict],
            "legacy": legacy,
            "reason": reason if verdict in ("skip", "failure") else "",   # Skip=원인 / 장애=장애 사유
            "action": action if verdict == "skip" else "",   # 조치사항(구 데이터는 "" → 화면에 «조치 미기재»)
            "triaged_by": by, "triaged_at": at,
            "detail_url": reverse("suites:job_run_error_log", args=[j["pk"]]),
            "tap_url": None,
            "_sort": (started, str(j["pk"]), order),
        })

    for j in jobs:
        job_by = _user_name(j["triaged_by__first_name"], j["triaged_by__last_name"], j["triaged_by__username"])
        job_verdict = j["verdict"]
        if j["status"] == St.FAILURE and j["step_stat__failed"] is not None:
            # 스텝 단위 — 대시보드 `_compute_case_series`/`_compute_result_dist` 와 같은 정의
            steps = steps_by_job.get(j["pk"], [])
            skips = [s for s in steps if s["verdict"] == "skip"]
            others = [s for s in steps if s["verdict"] != "skip"]
            fail_n = max(0, j["step_stat__failed"] - len(skips))
            for s in skips:
                add(j, s["name"], "skip", s["reason"] or "",
                    _user_name(s["triaged_by__first_name"], s["triaged_by__last_name"], s["triaged_by__username"]),
                    s["triaged_at"], order=s["seq"], action=s["action"] or "")
            for s in others[:fail_n]:
                add(j, s["name"], "failure" if s["verdict"] == "failure" else "pending",
                    s["reason"] if s["verdict"] == "failure" else "",
                    _user_name(s["triaged_by__first_name"], s["triaged_by__last_name"], s["triaged_by__username"]),
                    s["triaged_at"], order=s["seq"])
            # 집계 건수(stat.failed − skip)보다 스텝 행이 모자라면 «상세 없음» 행으로 채운다.
            pad_verdict = "failure" if job_verdict == "failure" else "pending"
            for i in range(max(0, fail_n - len(others))):
                add(j, NO_DETAIL, pad_verdict, "", job_by if pad_verdict == "failure" else "",
                    j["triaged_at"] if pad_verdict == "failure" else None, order=10_000 + i)
        else:
            # 종전 Job 단위 1건 규칙 (통계 없는 FAILURE · ABORTED)
            if job_verdict == "skip":
                add(j, j["job__job_name"] or NO_DETAIL, "skip", "", job_by, j["triaged_at"])
            elif j["status"] == St.FAILURE or job_verdict == "failure":
                v = "failure" if job_verdict == "failure" else "pending"
                add(j, j["job__job_name"] or NO_DETAIL, v, "", job_by if v == "failure" else "",
                    j["triaged_at"] if v == "failure" else None)
    # 최신 Run 순 (같은 Run 안에서는 Job → 스텝 순서)
    out.sort(key=lambda r: (r["_sort"][1], r["_sort"][2]))
    out.sort(key=lambda r: r["when"], reverse=True)
    for r in out:
        r.pop("_sort")
    if env or brand:
        out = [r for r in out if _match(r["suite_name"], env, brand)]
    return out


def pass_counts(kind: str, lo, hi) -> list:
    """구간 내 **통과 케이스** 수 ``[(로컬 날짜, Suite 이름, n)]`` — «전체 실행(분모)» = 통과 + 장애 + Skip(대시보드 «Cases» 와 같은 정의).

    API: 스텝 통계 있는 success/failure Job 의 통과 스텝 합 + (통계 없음·ABORTED) 성공 Job 1건씩(대시보드 ``_compute_case_series`` 와 동일).
    UI: 완료·최종 시도 TAP Run 의 passed 합(실패 없는 Run 포함).
    """
    from django.db.models import Count, Sum
    from django.db.models.functions import TruncDate

    out = []
    if kind == "ui":
        from apps.suites.models import TapRun

        for r in (TapRun.objects.filter(status=TapRun.Status.COMPLETED, started_at__gte=lo, started_at__lt=hi,
                                        retries__isnull=True)
                  .annotate(_d=TruncDate("started_at")).values("_d", "tap_suite__name")
                  .annotate(n=Sum("passed"))):
            out.append((r["_d"], r["tap_suite__name"] or "", r["n"] or 0))
        return out
    from apps.suites.models import TestSuiteJobRun, TestSuiteRun

    St = TestSuiteJobRun.Status
    base = TestSuiteJobRun.objects.filter(
        suite_run__status=TestSuiteRun.Status.COMPLETED,
        suite_run__started_at__gte=lo, suite_run__started_at__lt=hi)
    day = TruncDate("suite_run__started_at")
    for r in (base.filter(step_stat__isnull=False, status__in=[St.SUCCESS, St.FAILURE]).annotate(_d=day)
              .values("_d", "suite_run__suite__name").annotate(n=Sum("step_stat__passed"))):
        out.append((r["_d"], r["suite_run__suite__name"] or "", r["n"] or 0))
    for r in (base.filter(Q(step_stat__isnull=True) | Q(status=St.ABORTED)).annotate(_d=day)
              .values("_d", "suite_run__suite__name").annotate(n=Count("pk", filter=Q(status=St.SUCCESS)))):
        out.append((r["_d"], r["suite_run__suite__name"] or "", r["n"] or 0))
    return out


def _ui_run_values(lo, hi, env: str = "", brand: str = ""):
    from django.db.models.functions import Coalesce

    from apps.suites.models import TapCaseTriage, TapRun

    rows = list(
        TapRun.objects.filter(
            status=TapRun.Status.COMPLETED, started_at__gte=lo, started_at__lt=hi,
            retries__isnull=True, failed__gt=0,
        ).annotate(_skip=TapCaseTriage.count_subquery(TapCaseTriage.Verdict.SKIP),
                   _fail_t=TapCaseTriage.count_subquery(TapCaseTriage.Verdict.FAILURE),
                   _evt=Coalesce("finished_at", "started_at"))   # 판정 큐와 같은 발생 시각
        .order_by("-started_at", "-pk")
        .values("pk", "started_at", "tap_suite__name", "failed", "_skip", "_fail_t", "_evt")
    )
    if env or brand:
        rows = [r for r in rows if _match(r["tap_suite__name"], env, brand)]
    return rows


def _ui_run_counts(r) -> dict:
    fail_n = max(0, r["failed"] - r["_skip"])
    return {"failure": fail_n, "skip": r["_skip"], "pending": max(0, fail_n - r["_fail_t"])}


def _fetch_all(kind: str, lo, hi) -> list:
    """주 구간의 (환경 필터 없는) 원본 행 — 환경별 표가 한 번의 조회를 나눠 쓴다."""
    return _ui_run_values(lo, hi) if kind == "ui" else api_rows(lo, hi)


def _name_of(kind: str, r) -> str:
    return r["tap_suite__name"] if kind == "ui" else r["suite_name"]


def day_counts(kind: str, start: date, env: str = "", _data=None, brand: str = "") -> dict:
    """주 7일 ``{date: {failure, skip, pending}}`` (장애 = 확정 장애 + 판정 대기).

    ``_data`` 가 오면(환경별 표가 공유하는 원본 행) DB 를 다시 읽지 않고 ``env`` 로만 걸러 쓴다."""
    lo, hi = week_bounds(start)
    by_day = defaultdict(_new_counts)
    if _data is not None:
        data = [r for r in _data if _match(_name_of(kind, r), env, brand)]
    elif kind == "ui":
        data = _ui_run_values(lo, hi, env, brand)
    else:
        data = api_rows(lo, hi, env, brand)
    if kind == "ui":
        for r in data:
            c = _ui_run_counts(r)
            d = timezone.localtime(r["started_at"]).date()
            for k in c:
                by_day[d][k] += c[k]
    else:
        for r in data:
            by_day[r["date"]]["skip" if r["verdict"] == "skip" else "failure"] += 1
            if r["verdict"] == "pending":
                by_day[r["date"]]["pending"] += 1
    return by_day


def legacy_count(kind: str, data, env: str = "", brand: str = "") -> int:
    """``pending`` 중 **큐 컷오프 이전** 발생분 건수 — 대시보드·판정 큐에는 없는 과거 미판정.

    ``data`` = ``_fetch_all`` 원본 행(주 전체). 집계 정의(``day_counts``)와 같은 행·같은 판정 대기 정의를 쓴다."""
    cutoff = queue_cutoff(kind)
    n = 0
    for r in data:
        if not _match(_name_of(kind, r), env, brand):
            continue
        if kind == "ui":
            if _is_legacy(r["_evt"], cutoff):
                n += _ui_run_counts(r)["pending"]
        elif r.get("legacy"):
            n += 1
    return n


def weekly_table(kind: str, start: date, today: date, env: str = "", _data=None, _pass=None, brand: str = "") -> tuple:
    """``(days, totals, pending_in_failure)`` — 명세 §``weekly`` 컨텍스트."""
    wk = week_context(kind, start, today, env)
    by_day = day_counts(kind, start, env, _data, brand) if wk["aggregated"] else {}
    pass_by_day = defaultdict(int)
    if wk["aggregated"]:
        plo, phi = week_bounds(start)
        for d, name, n in (_pass if _pass is not None else pass_counts(kind, plo, phi)):
            if _match(name, env, brand):
                pass_by_day[d] += n
    days, tf, ts, tp, te = [], 0, 0, 0, 0
    for i in range(7):
        d = start + timedelta(days=i)
        state = "future" if d > today else ("today" if d == today else "past")
        if state == "future":   # 미래 주차 전체 / 현재 주의 오늘 이후
            days.append({"date": d, "label": DAY_LABELS[d.weekday()], "date_label": f"{d.month}/{d.day}",
                         "state": state, "failure": None, "skip": None, "total": None, "executed": None,
                         "failure_url": None, "skip_url": None})
            continue
        c = by_day.get(d) or _new_counts()
        executed = pass_by_day.get(d, 0) + c["failure"] + c["skip"]   # 전체 실행 = 통과 + 장애 + Skip
        tf += c["failure"]
        ts += c["skip"]
        tp += c["pending"]
        te += executed
        days.append({
            "date": d, "label": DAY_LABELS[d.weekday()], "date_label": f"{d.month}/{d.day}", "state": state,
            "failure": c["failure"], "skip": c["skip"], "total": c["failure"] + c["skip"], "executed": executed,
            "failure_url": items_url(kind, start, "failure", d, env, brand) if c["failure"] else None,
            "skip_url": items_url(kind, start, "skip", d, env, brand) if c["skip"] else None,
        })
    if wk["aggregated"]:
        totals = {"failure": tf, "skip": ts, "total": tf + ts, "executed": te,
                  "failure_url": items_url(kind, start, "failure", env=env, brand=brand) if tf else None,
                  "skip_url": items_url(kind, start, "skip", env=env, brand=brand) if ts else None,
                  "total_url": items_url(kind, start, "all", env=env, brand=brand) if tf + ts else None}
    else:
        totals = {"failure": None, "skip": None, "total": None, "executed": None,
                  "failure_url": None, "skip_url": None, "total_url": None}
        tp = 0
    return days, totals, tp


def weekly_overview(kind: str, start: date, today: date) -> tuple:
    """``((days, totals, pending), env_tables)`` — 전체 합계 표 + 환경(DEV/STG/PRD)별 표를 **한 번의 조회**로 만든다.

    ``env_tables = [{env, label, days, totals, pending}]``. 이름에서 환경을 못 찾은 Suite 는 «기타» 표로 따로 묶고
    그 표는 장애·Skip·판정 대기 또는 전체 실행(executed)이 있을 때만 노출 — 통과만 있는 Suite 도 빠뜨리지 않아
    환경 표 합(executed)이 전체와 같도록 한다.

    각 환경 표에는 ``brands = [{brand, label, days, totals, pending}]`` 가 붙는다 — 그 환경 안의 브랜드(JK → AM → GJ → 기타,
    ``brand_of`` = Suite 이름 접두)별 같은 구조 표. **그 환경·주차에 데이터(장애·Skip·판정 대기·전체 실행)가 없는 브랜드는 없다**
    (브랜드 합 == 환경 합계). 같은 조회 결과를 파이썬에서 나눌 뿐 쿼리는 늘지 않는다.
    """
    aggregated = start <= week_start_of(today)
    lo, hi = week_bounds(start)
    data = _fetch_all(kind, lo, hi) if aggregated else None
    passes = pass_counts(kind, lo, hi) if aggregated else None
    overall = weekly_table(kind, start, today, "", data, passes)
    present = set()   # 데이터가 한 번이라도 나온 (환경, 브랜드) — 빈 조합은 표를 만들지 않는다
    if aggregated:
        for r in data:
            n = _name_of(kind, r)
            present.add((env_of(n), brand_of(n)))
        for _d, n, cnt in passes:
            if cnt:
                present.add((env_of(n), brand_of(n)))
    tables = []
    for key, label in list(ENVS) + [(ENV_ETC, env_label(ENV_ETC))]:
        days, totals, pending = weekly_table(kind, start, today, key, data, passes)
        legacy = legacy_count(kind, data, key) if aggregated else 0
        if key == ENV_ETC and not (totals["total"] or pending or totals["executed"]):
            continue
        brands = []
        for b in BRAND_ORDER:
            if (key, b) not in present:
                continue
            bd, bt, bp = weekly_table(kind, start, today, key, data, passes, brand=b)
            if not (bt["total"] or bp or bt["executed"]):
                continue
            bl = legacy_count(kind, data, key, b)
            brands.append({"brand": b, "label": brand_label(b), "days": bd, "totals": bt, "pending": bp,
                           "legacy": bl, "queue_pending": bp - bl})
        tables.append({"env": key, "label": label, "days": days, "totals": totals, "pending": pending,
                       "legacy": legacy, "queue_pending": pending - legacy, "brands": brands})
    return overall, tables


# ---------------------------------------------------------------------------
# 목록
# ---------------------------------------------------------------------------

def _type_filter(rows, type_):
    if type_ == "skip":
        return [r for r in rows if r["verdict"] == "skip"]
    if type_ == "failure":
        return [r for r in rows if r["verdict"] != "skip"]
    return rows


def api_items(start: date, day, type_, page_func, env: str = "", brand: str = "") -> tuple:
    """(API) ``(counts, rows, pg)`` — 행을 전부 만들고(작은 컬럼뿐) 파이썬에서 페이지 슬라이스."""
    lo, hi = day_bounds(day) if day else week_bounds(start)
    rows = api_rows(lo, hi, env, brand)
    counts = _counts_from_rows(rows)
    shown = _type_filter(rows, type_)
    pg, offset, size = page_func(len(shown))
    return counts, shown[offset:offset + size], pg


def _counts_from_rows(rows) -> dict:
    sk = sum(1 for r in rows if r["verdict"] == "skip")
    return {"failure": len(rows) - sk, "skip": sk, "total": len(rows)}


def ui_items(start: date, day, type_, page_func, env: str = "", brand: str = "") -> tuple:
    """(UI) ``(counts, rows, pg)`` — Run 별 건수(SQL)로 앞 페이지 Run 을 건너뛰고, 페이지에 걸치는
    Run 의 케이스 JSON 만 읽는다."""
    lo, hi = day_bounds(day) if day else week_bounds(start)
    runs = _ui_run_values(lo, hi, env, brand)
    per_run = []
    cf = cs = 0
    for r in runs:
        c = _ui_run_counts(r)
        cf += c["failure"]
        cs += c["skip"]
        n = c["skip"] if type_ == "skip" else c["failure"] if type_ == "failure" else c["failure"] + c["skip"]
        per_run.append((r, c, n))
    counts = {"failure": cf, "skip": cs, "total": cf + cs}
    total = {"skip": cs, "failure": cf}.get(type_, cf + cs)
    pg, offset, size = page_func(total)

    rows, skip_left = [], offset
    for r, c, n in per_run:
        if len(rows) >= size:
            break
        if n <= 0:
            continue
        if skip_left >= n:
            skip_left -= n
            continue
        run_rows = _ui_run_rows(r, c, type_)
        rows.extend(run_rows[skip_left:skip_left + (size - len(rows))])
        skip_left = 0
    return counts, rows, pg


def _ui_run_rows(r, c, type_) -> list:
    """한 TAP Run 의 행(케이스) — 케이스 JSON·판정 행으로 만들고, 건수(c)에 맞춰 «상세 없음» 으로 채우거나 자른다."""
    from apps.suites.models import TAP_FAILED_STATUSES, TapCaseTriage, TapRunCases

    cases_json = (TapRunCases.objects.filter(run_id=r["pk"])
                  .values_list("cases_json", flat=True).first()) or []
    triages = {t["case_id"]: t for t in TapCaseTriage.objects.filter(run_id=r["pk"]).values(
        "case_id", "case_title", "verdict", "reason", "action", "triaged_at",
        "triaged_by__first_name", "triaged_by__last_name", "triaged_by__username")}

    def _cid(v):
        return int(v) if isinstance(v, str) and v.strip().isdigit() else v

    run_url = reverse("suites:tap_run_detail", args=[r["pk"]])
    cutoff = queue_cutoff("ui")
    when = r["started_at"]
    suite_name = r["tap_suite__name"] or ""

    def make(cid, title, verdict, t=None, tap_url=None):
        by = ""
        if t is not None and verdict != "pending":
            by = _user_name(t["triaged_by__first_name"], t["triaged_by__last_name"], t["triaged_by__username"])
        show = {"skip": "skip", "failure": "failure", "pending": "pending"}[verdict]
        return {
            "when": when, "suite_name": suite_name,
            "target": title or (f"case {cid}" if cid is not None else NO_DETAIL),
            "verdict": verdict,
            "verdict_label": LEGACY_LABEL if verdict == "pending" and _is_legacy(r["_evt"], cutoff) else VERDICT_LABELS[verdict],
            "reason": (t["reason"] if t is not None and verdict in ("skip", "failure") else "") or "",
            "action": (t["action"] if t is not None and verdict == "skip" else "") or "",
            "triaged_by": by, "triaged_at": t["triaged_at"] if t is not None and verdict != "pending" else None,
            "detail_url": f"{run_url}?show={show}" + (f"#case-{cid}" if cid is not None else ""),
            "tap_url": tap_url or None,
        }

    items, seen = [], set()
    for cs in cases_json:
        if cs.get("status") not in TAP_FAILED_STATUSES:
            continue
        cid = _cid(cs.get("case_id"))
        t = triages.get(cid) if cid is not None else None
        v = t["verdict"] if t else "pending"
        if cid is not None:
            seen.add(cid)
        items.append(make(cid, cs.get("title") or (t["case_title"] if t else ""), v, t,
                          cs.get("tap_case_url")))
    for cid, t in triages.items():   # JSON 에 없는(또는 JSON 자체가 없는) 판정 행
        if cid not in seen:
            items.append(make(cid, t["case_title"], t["verdict"], t))

    skip_items = [i for i in items if i["verdict"] == "skip"]
    fail_items = [i for i in items if i["verdict"] != "skip"]
    # 집계 건수(c)와 행 수를 일치시킨다 — 모자라면 «상세 없음» 행, 넘치면 자른다.
    if len(fail_items) > c["failure"]:
        drop = len(fail_items) - c["failure"]
        for it in reversed(fail_items):
            if drop and it["verdict"] == "pending":
                items.remove(it)
                drop -= 1
        for it in reversed([i for i in items if i["verdict"] == "failure"]):
            if drop:
                items.remove(it)
                drop -= 1
    for _ in range(max(0, c["failure"] - len(fail_items))):
        items.append(make(None, NO_DETAIL, "pending"))
    return _type_filter(items, type_)
