"""대시보드 뷰 — Suite 중심 메트릭 카드 + 일별/Suite별 차트 + 최근 실행 내역.

집계 기간은 **최근 14일(`WINDOW_DAYS`)로 일원화**한다:
- 메트릭 카드 : 최근 14일 (started_at 기준, 완료 run)
- 일별 추이 (daily) : 최근 14일 (오늘 포함, 완료 run 의 pass/fail)
- Suite별 통계 (suite_stats) : 최근 14일 (완료 run, 상위 10개)
- API 결과 분포 (dist_quality_api/dist_skip_api) : 최근 14일 **스텝(케이스) 단위** (Pass/Failure, Pass/Skip)
  — Job 콘솔 요약 블록 파싱 통계(JobRunStepStat)·실패 스텝 판정(JobRunFailedStep) 기준.
  통계가 없는 Job(백필 전)·ABORTED 는 종전 Job 단위 1건 규칙
- UI 결과 분포 (dist_quality_ui/dist_skip_ui) : 최근 14일 TAP Run **케이스 단위**
  (Pass/Failure, Pass/Skip) — 최종 시도만. Skip = Skip 으로 판정된 실패 케이스(TapCaseTriage),
  나머지 실패(Failure 판정 + 미분류)는 Failure 로 집계
- 미 장애 판정 대기 (untriaged_count_api/untriaged_count_ui) : 컷오프 이후 미분류 실패
  Jenkins 실패 **스텝**(API, 스텝 1건=1건) / TAP 실패 **케이스**(UI, 케이스 1건=1건) 수 (기간 무관)

- **상단 메트릭 카드 (2026-12-16)** : 케이스(API 는 스텝) 단위 — ``case_metrics``/``ui_case_metrics`` (``_case_metrics``).
  Pass Rate 는 서비스 품질 도넛과 같은 값(Pass ÷ (Pass+장애)), Cases/Failures/오늘 건수도 케이스 수.
  ``metrics``/``ui_metrics`` (Run 단위)는 일별 추이·Suite 통계와 함께 남아 있다.
- **API / UI 탭 (2026-12-16)** : 대시보드는 API 탭(Jenkins Suite Run 기준 `metrics`/`daily`/`suite_stats`
  + API 도넛)과 UI 탭(TAP Run 기준 `ui_metrics`/`ui_daily`/`ui_suite_stats` + UI 도넛)으로 나뉜다.
  UI Run 집계는 완료 · 최종 시도 · 최근 14일 TAP Run 을 보며 "실장애 Run" = Skip 판정 케이스를 뺀 실패
  케이스가 1건 이상(`failed − skip > 0`) — API 의 ``real_failed > 0`` 과 같은 규칙. 마지막 선택 탭은
  ``User.dashboard_tab`` 에 저장(``set_tab``) 되어 다음 접속의 기본 탭이 된다.

날짜 귀속은 timezone.localtime 기준 (Asia/Seoul).
"""

from collections import defaultdict
from datetime import date, timedelta

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.suites.models import TestSuiteRun

# 대시보드 전 지표 공통 집계 기간(일). 카드·차트·분포 모두 이 값으로 통일.
WINDOW_DAYS = 14


# ---------------------------------------------------------------------------
# 내부 헬퍼
# ---------------------------------------------------------------------------

def _date_label(d: date) -> str:
    return f"{d.month}/{d.day}"


# ---------------------------------------------------------------------------
# 집계 함수들
# ---------------------------------------------------------------------------

def _compute_metrics(now) -> dict:
    """최근 14일(WINDOW_DAYS) 완료 Run 기반 메트릭 카드."""
    window_ago = now - timedelta(days=WINDOW_DAYS)
    today_local = timezone.localtime(now).date()

    completed_qs = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(
        started_at__gte=window_ago,
        status=TestSuiteRun.Status.COMPLETED,
    ))
    total_runs = completed_qs.count()
    # verdict=skip 로 분류된 실패는 실패로 세지 않는다 (real_failed = Skip 제외 실패 Job 수).
    failed_count = completed_qs.filter(real_failed__gt=0).count()
    passed_count = total_runs - failed_count  # 순수 PASS + '전부 Skip'/'전부 중단(ABORTED)' 실패
    pass_rate = round(passed_count / total_runs * 100, 1) if total_runs > 0 else 0.0

    running_count = TestSuiteRun.objects.filter(
        status=TestSuiteRun.Status.RUNNING,
    ).count()

    # 오늘 시작 run (로컬 날짜 기준)
    today_count = TestSuiteRun.objects.filter(
        started_at__date=today_local,
    ).count()

    return {
        "total_runs": total_runs,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "pass_rate": pass_rate,
        "running_count": running_count,
        "today_count": today_count,
    }


def _compute_daily(now) -> list:
    """최근 14일 날짜별 pass/fail 집계 (완료 run 만).

    Returns list of dicts: [{label, pass, fail}, ...] 오래된 날짜 → 최근 날짜 순.
    """
    fourteen_days_ago = now - timedelta(days=13)  # 오늘 포함 14일
    qs = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(
        started_at__gte=fourteen_days_ago,
        status=TestSuiteRun.Status.COMPLETED,
    )).values("started_at", "real_failed")

    # 날짜별 집계 (real_failed=0 → 실장애 없음 = pass 쪽; Skip 은 실패로 안 셈)
    by_date: dict = defaultdict(lambda: {"pass": 0, "fail": 0})
    for row in qs:
        local_dt = timezone.localtime(row["started_at"])
        d = local_dt.date()
        if row["real_failed"] == 0:
            by_date[d]["pass"] += 1
        else:
            by_date[d]["fail"] += 1

    today_local = timezone.localtime(now).date()
    result = []
    for i in range(13, -1, -1):
        d = today_local - timedelta(days=i)
        rec = by_date.get(d, {"pass": 0, "fail": 0})
        # date(ISO) 는 대시보드 막대 클릭 → Run 목록 날짜 필터 드릴다운용.
        result.append({"label": _date_label(d), "date": d.isoformat(),
                       "pass": rec["pass"], "fail": rec["fail"]})
    return result


def _compute_suite_stats(now) -> list:
    """최근 14일(WINDOW_DAYS) 완료 run 을 suite 별로 집계, run 수 내림차순 상위 10개.

    avg_duration_sec: completed_at - started_at 평균 (둘 다 있는 row 만).
    """
    window_ago = now - timedelta(days=WINDOW_DAYS)
    qs = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(
        started_at__gte=window_ago,
        status=TestSuiteRun.Status.COMPLETED,
    )).values(
        "suite_id", "suite__name", "real_failed",
        "started_at", "completed_at",
    )

    by_suite: dict = defaultdict(lambda: {
        "suite_id": "", "name": "", "total": 0, "pass": 0, "fail": 0, "duration_samples": [],
    })
    for row in qs:
        key = row["suite_id"]
        rec = by_suite[key]
        rec["suite_id"] = str(key)  # 막대 클릭 → Run 목록 suite 필터 드릴다운용
        rec["name"] = rec["name"] or row["suite__name"]
        rec["total"] += 1
        if row["real_failed"] == 0:  # Skip 은 실패로 안 셈
            rec["pass"] += 1
        else:
            rec["fail"] += 1
        if row["started_at"] and row["completed_at"]:
            diff = (row["completed_at"] - row["started_at"]).total_seconds()
            if diff > 0:
                rec["duration_samples"].append(diff)

    result = []
    for rec in by_suite.values():
        samples = rec["duration_samples"]
        avg_dur = round(sum(samples) / len(samples), 1) if samples else None
        pass_rate = round(rec["pass"] / rec["total"] * 100, 1) if rec["total"] else 0.0
        result.append({
            "suite_id": rec["suite_id"],
            "name": rec["name"],
            "total": rec["total"],
            "pass": rec["pass"],
            "fail": rec["fail"],
            "pass_rate": pass_rate,
            "avg_duration_sec": avg_dur,
        })

    result.sort(key=lambda x: x["total"], reverse=True)
    return result[:10]


def _compute_result_dist(now, since=None, until=None) -> tuple:
    """(API Test Automation 전용) 최근 14일(WINDOW_DAYS) 완료 Suite Run 의 **스텝(케이스) 단위** 결과 분포 2종.

    도넛을 둘로 나눈다 — 공통 기준(패스)을 두고 각각 head-to-head:
    - dist_quality (서비스 품질 지표) : 패스 vs 장애(실패 중 Skip 판정 아닌 것, 미분류 포함).
    - dist_skip                        : 패스 vs Skip(자동화 판정 오류 의심). 두 도넛의 '패스' 는 동일.

    **스텝 단위**: Job 콘솔 요약 블록 통계(``JobRunStepStat``)가 있는 success/failure Job 은
    pass = Σpassed (실패 Job 안의 통과 스텝 포함), fail+skip = Σfailed(failure Job 만) 를
    ``JobRunFailedStep.verdict`` 로 나눈다(skip 판정 행 수 = skip, 나머지 = fail). BLOCKED(선행
    실패로 실행 제외)는 어느 쪽에도 세지 않는다.
    통계가 없는 Job(백필 전)과 ABORTED(중단) 는 **종전 Job 단위 1건 규칙**: 미분류 ABORTED 는 어느
    도넛에도 안 세고(스케줄 정지·수동 취소가 품질 지표를 왜곡하지 않게), 사람이 verdict 를 명시
    확정한 ABORTED 만 그 판정을 따른다(failure→장애, skip→Skip).
    """
    from django.db.models import Count, Q, Sum
    from apps.suites.models import JobRunFailedStep, TestSuiteJobRun

    St = TestSuiteJobRun.Status
    window_ago = since or (now - timedelta(days=WINDOW_DAYS))   # since: 카드 '오늘' 등 더 좁은 구간
    base = TestSuiteJobRun.objects.filter(
        suite_run__status=TestSuiteRun.Status.COMPLETED,
        suite_run__started_at__gte=window_ago,
    )
    if until is not None:   # 전기간 비교용 — [since, until) 구간 (기본 호출은 영향 없음)
        base = base.filter(suite_run__started_at__lt=until)

    # 1) 스텝 통계가 있는 success/failure Job — 스텝 단위
    step_jobs = base.filter(step_stat__isnull=False, status__in=[St.SUCCESS, St.FAILURE])
    sagg = step_jobs.aggregate(
        pass_steps=Sum("step_stat__passed"),
        failed_steps=Sum("step_stat__failed", filter=Q(status=St.FAILURE)),
    )
    skip_steps = JobRunFailedStep.objects.filter(
        verdict=JobRunFailedStep.Verdict.SKIP,
        job_run__in=step_jobs.filter(status=St.FAILURE).values("pk"),
    ).count()

    # 2) 그 외(통계 없음 + ABORTED) — 종전 Job 단위 1건 규칙
    legacy = base.filter(Q(step_stat__isnull=True) | Q(status=St.ABORTED))
    lagg = legacy.aggregate(
        pass_jobs=Count("pk", filter=Q(status=St.SUCCESS)),
        fail_jobs=Count("pk", filter=(
            Q(status=St.FAILURE) & ~Q(verdict="skip")
        ) | Q(status=St.ABORTED, verdict="failure")),
        skip_jobs=Count("pk", filter=Q(
            status__in=[St.FAILURE, St.ABORTED], verdict="skip",
        )),
    )

    p = (sagg["pass_steps"] or 0) + (lagg["pass_jobs"] or 0)
    failed_steps = sagg["failed_steps"] or 0
    fail_n = max(0, failed_steps - skip_steps) + (lagg["fail_jobs"] or 0)
    skip_n = skip_steps + (lagg["skip_jobs"] or 0)
    dist_quality = {"pass": p, "fail": fail_n}
    dist_skip = {"pass": p, "skip": skip_n}
    return dist_quality, dist_skip


def _case_groups(since, until=None) -> tuple:
    """(API) ``[since, until)`` 구간 완료 Suite Run 의 Job 을 **(로컬 날짜, Suite)** 로 묶은 스텝(케이스) 집계.

    → ``(groups, names)``. ``groups[(date, suite_id)] = {"p", "f", "skip", "f_legacy"}`` — 정의는
    `_compute_case_series` docstring 참고. ``until=None`` 이면 상한 없음(현재 윈도우, 종전 동작 그대로).
    """
    from django.db.models import Count, Q, Sum
    from django.db.models.functions import TruncDate
    from apps.suites.models import JobRunFailedStep, TestSuiteJobRun

    St = TestSuiteJobRun.Status
    base = TestSuiteJobRun.objects.filter(
        suite_run__status=TestSuiteRun.Status.COMPLETED,
        suite_run__started_at__gte=since,
    )
    if until is not None:
        base = base.filter(suite_run__started_at__lt=until)
    day = TruncDate("suite_run__started_at")
    names, groups = {}, defaultdict(lambda: {"p": 0, "f": 0, "skip": 0})

    # 1) 스텝 통계가 있는 success/failure Job — 스텝 단위
    step_jobs = base.filter(step_stat__isnull=False, status__in=[St.SUCCESS, St.FAILURE])
    for r in (step_jobs.annotate(_d=day)
              .values("_d", "suite_run__suite_id", "suite_run__suite__name")
              .annotate(p=Sum("step_stat__passed"),
                        f=Sum("step_stat__failed", filter=Q(status=St.FAILURE)))):
        g = groups[(r["_d"], r["suite_run__suite_id"])]
        names[r["suite_run__suite_id"]] = r["suite_run__suite__name"]
        g["p"] += r["p"] or 0
        g["f"] += r["f"] or 0
    for r in (JobRunFailedStep.objects
              .filter(verdict=JobRunFailedStep.Verdict.SKIP,
                      job_run__in=step_jobs.filter(status=St.FAILURE).values("pk"))
              .annotate(_d=TruncDate("job_run__suite_run__started_at"))
              .values("_d", "job_run__suite_run__suite_id").annotate(n=Count("pk"))):
        groups[(r["_d"], r["job_run__suite_run__suite_id"])]["skip"] += r["n"]

    # 2) 그 외(통계 없음 + ABORTED) — 종전 Job 단위 1건 규칙
    for r in (base.filter(Q(step_stat__isnull=True) | Q(status=St.ABORTED))
              .annotate(_d=day)
              .values("_d", "suite_run__suite_id", "suite_run__suite__name")
              .annotate(pass_jobs=Count("pk", filter=Q(status=St.SUCCESS)),
                        fail_jobs=Count("pk", filter=(
                            Q(status=St.FAILURE) & ~Q(verdict="skip")
                        ) | Q(status=St.ABORTED, verdict="failure")))):
        g = groups[(r["_d"], r["suite_run__suite_id"])]
        names[r["suite_run__suite_id"]] = r["suite_run__suite__name"]
        g["p"] += r["pass_jobs"] or 0
        g["f_legacy"] = g.get("f_legacy", 0) + (r["fail_jobs"] or 0)
    return groups, names


def _group_pf(g):
    return g["p"], max(0, g["f"] - g["skip"]) + g.get("f_legacy", 0)


def _suite_totals_from_groups(groups, names) -> dict:
    """`_case_groups` 결과 → ``{suite_id: {"suite_id", "name", "pass", "fail"}}`` (Suite 별 합계, 정렬 없음)."""
    by_suite = {}
    for (_d, sid), g in groups.items():
        p, f = _group_pf(g)
        rec = by_suite.setdefault(sid, {"suite_id": str(sid), "name": names.get(sid, ""),
                                        "pass": 0, "fail": 0})
        rec["pass"] += p
        rec["fail"] += f
    return by_suite


def _compute_case_series(now, full=False) -> tuple:
    """(API) 일별 추이 + Suite 별 통계 — **스텝(케이스) 단위** → ``(daily, suite_stats)``.

    도넛(`_compute_result_dist`)과 같은 정의를 (로컬 날짜, Suite) 로 묶어 집계한다:
    pass = Σ통과 스텝(+통계 없는 Job 은 성공 1건), fail = 실패 스텝 − Skip 판정 스텝(+종전 Job 단위 규칙의
    장애 Job 1건). Skip 판정은 pass/fail 어느 쪽에도 세지 않는다(도넛·카드와 동일, Pass Rate 분모 제외).
    ``daily`` 는 오늘 포함 14일 버킷, ``suite_stats`` 는 14일(`WINDOW_DAYS`) 케이스 수 내림차순 상위 10개.
    평균 소요는 Suite Run 의 (completed_at − started_at) 평균(Run 단위 시간).
    ``full=True`` 면 같은 집계를 재사용해 3번째 값으로 **전체 Suite 합계**(`_suite_totals_from_groups`)를
    함께 돌려준다 — 영향 큰 Suite(상위 실패) 패널용(추가 쿼리 없음).
    """
    window_ago = now - timedelta(days=WINDOW_DAYS)
    groups, names = _case_groups(window_ago)

    today_local = timezone.localtime(now).date()
    by_date = defaultdict(lambda: {"pass": 0, "fail": 0})
    by_suite = _suite_totals_from_groups(groups, names)
    for (d, _sid), g in groups.items():
        p, f = _group_pf(g)
        by_date[d]["pass"] += p
        by_date[d]["fail"] += f
    daily = []
    for i in range(13, -1, -1):
        d = today_local - timedelta(days=i)
        rec = by_date.get(d, {"pass": 0, "fail": 0})
        daily.append({"label": _date_label(d), "date": d.isoformat(),
                      "pass": rec["pass"], "fail": rec["fail"]})

    # Suite 별 평균 소요(Run 단위 시간)
    durs = defaultdict(list)
    for sid, st, ct in (TestSuiteRun.objects
                        .filter(started_at__gte=window_ago, status=TestSuiteRun.Status.COMPLETED)
                        .values_list("suite_id", "started_at", "completed_at")):
        if st and ct and (ct - st).total_seconds() > 0:
            durs[sid].append((ct - st).total_seconds())
    suite_stats = []
    all_totals = {sid: dict(rec) for sid, rec in by_suite.items()} if full else None
    for sid, rec in by_suite.items():
        total = rec["pass"] + rec["fail"]
        if not total:
            continue
        rec["total"] = total
        rec["pass_rate"] = round(rec["pass"] / total * 100, 1)
        dl = durs.get(sid)
        rec["avg_duration_sec"] = round(sum(dl) / len(dl), 1) if dl else None
        suite_stats.append(rec)
    suite_stats.sort(key=lambda x: x["total"], reverse=True)
    if full:
        return daily, suite_stats[:10], all_totals
    return daily, suite_stats[:10]


def _compute_ui_result_dist(now, since=None, until=None) -> tuple:
    """최근 14일(WINDOW_DAYS) 완료 TAP Run 의 **케이스 단위** 결과 분포 2종 (UI Test Automation).

    - 대상: status=COMPLETED, **최종 시도만**(`retries__isnull=True` — 재시도된 이전
      시도 제외), started_at 기준.
    - pass = sum(passed)
    - 판정은 **실패 케이스별**(`TapCaseTriage`): Skip 판정 케이스 수 = skip,
      나머지 실패(Failure 판정 + 미분류) = fail = sum(failed) − skip
    반환 `(dist_quality_ui={"pass","fail"}, dist_skip_ui={"pass","skip"})` — 두 도넛의 pass 동일.
    """
    from django.db.models import Sum
    from apps.suites.models import TapCaseTriage, TapRun

    window_ago = since or (now - timedelta(days=WINDOW_DAYS))   # since: 카드 '오늘' 등 더 좁은 구간
    runs = TapRun.objects.filter(
        status=TapRun.Status.COMPLETED,
        started_at__gte=window_ago,
        retries__isnull=True,
    )
    if until is not None:   # 전기간 비교용 — [since, until) 구간 (기본 호출은 영향 없음)
        runs = runs.filter(started_at__lt=until)
    agg = runs.aggregate(pass_cases=Sum("passed"), failed_cases=Sum("failed"))
    skip_n = TapCaseTriage.objects.filter(
        verdict=TapCaseTriage.Verdict.SKIP, run__in=runs.values("pk")).count()
    agg["skip_cases"] = skip_n
    agg["fail_cases"] = max(0, (agg["failed_cases"] or 0) - skip_n)
    p = agg["pass_cases"] or 0
    dist_quality_ui = {"pass": p, "fail": agg["fail_cases"] or 0}
    dist_skip_ui = {"pass": p, "skip": agg["skip_cases"] or 0}
    return dist_quality_ui, dist_skip_ui


def _compute_ui_run_stats(now) -> tuple:
    """UI 탭 — TAP Run 단위 메트릭 카드 / 일별 추이 / Suite 별 통계 → ``(ui_metrics, ui_daily, ui_suite_stats)``.

    API 탭(`_compute_metrics`/`_compute_daily`/`_compute_suite_stats`, Suite Run 단위)과 같은 산식:
    대상 = COMPLETED · **최종 시도만**(`retries__isnull=True`) · 최근 14일(started_at). "실장애 Run" =
    ``failed − Skip 판정 케이스 수 > 0`` (Skip 판정 케이스는 실패로 안 센다), 그 외는 pass 쪽.
    run 행은 ``values()`` 로 작은 컬럼만 읽는다(케이스 JSON 은 별도 테이블).
    """
    from apps.suites.models import TapCaseTriage, TapRun

    window_ago = now - timedelta(days=WINDOW_DAYS)
    today_local = timezone.localtime(now).date()
    rows = list(
        TapRun.objects.filter(
            status=TapRun.Status.COMPLETED, started_at__gte=window_ago, retries__isnull=True,
        ).annotate(_skip=TapCaseTriage.count_subquery(TapCaseTriage.Verdict.SKIP))
        .values("started_at", "finished_at", "tap_suite_id", "tap_suite__name",
                "passed", "failed", "_skip")
    )

    total = len(rows)
    failed_n = sum(1 for r in rows if r["failed"] - r["_skip"] > 0)
    ui_metrics = {
        "total_runs": total,
        "passed_count": total - failed_n,
        "failed_count": failed_n,
        "pass_rate": round((total - failed_n) / total * 100, 1) if total else 0.0,
        "running_count": TapRun.objects.filter(status=TapRun.Status.RUNNING).count(),
        "today_count": TapRun.objects.filter(started_at__date=today_local).count(),
    }

    # 일별 (오늘 포함 14일) — API `_compute_daily` 와 같은 구간
    daily_from = now - timedelta(days=13)
    by_date = defaultdict(lambda: {"pass": 0, "fail": 0})
    for r in rows:
        if r["started_at"] < daily_from:
            continue
        d = timezone.localtime(r["started_at"]).date()
        # 케이스 단위: pass = 통과 케이스, fail = 실패 − Skip 판정 (Skip 은 어느 쪽에도 안 셈)
        by_date[d]["pass"] += r["passed"]
        by_date[d]["fail"] += max(0, r["failed"] - r["_skip"])
    ui_daily = []
    for i in range(13, -1, -1):
        d = today_local - timedelta(days=i)
        rec = by_date.get(d, {"pass": 0, "fail": 0})
        ui_daily.append({"label": _date_label(d), "date": d.isoformat(),
                         "pass": rec["pass"], "fail": rec["fail"]})

    # Suite 별 (run 수 내림차순 상위 10)
    by_suite = {}
    for r in rows:
        rec = by_suite.setdefault(r["tap_suite_id"], {
            "suite_id": str(r["tap_suite_id"]), "name": r["tap_suite__name"],
            "pass": 0, "fail": 0, "durations": []})
        rec["pass"] += r["passed"]                               # 케이스 단위
        rec["fail"] += max(0, r["failed"] - r["_skip"])
        if r["started_at"] and r["finished_at"]:
            diff = (r["finished_at"] - r["started_at"]).total_seconds()
            if diff > 0:
                rec["durations"].append(diff)
    ui_suite_stats = []
    for rec in by_suite.values():
        dur = rec.pop("durations")
        rec["total"] = rec["pass"] + rec["fail"]
        rec["pass_rate"] = round(rec["pass"] / rec["total"] * 100, 1) if rec["total"] else 0.0
        rec["avg_duration_sec"] = round(sum(dur) / len(dur), 1) if dur else None
        ui_suite_stats.append(rec)
    ui_suite_stats = [r for r in ui_suite_stats if r["total"]]
    ui_suite_stats.sort(key=lambda x: x["total"], reverse=True)
    return ui_metrics, ui_daily, ui_suite_stats[:10]


def _recent_tap_runs(limit=15) -> list:
    """UI 탭 '최근 실행' — 최근 활동(완료 시각, 없으면 시작 시각)순 TAP Run. 행마다 판정 현황 속성 부여."""
    from django.db.models.functions import Coalesce
    from apps.suites.models import TapCaseTriage, TapRun

    runs = list(
        TapRun.objects.select_related("tap_suite")
        .defer("raw_cases_json", "excluded_case_ids")
        .annotate(_skip_n=TapCaseTriage.count_subquery(TapCaseTriage.Verdict.SKIP),
                  _failure_n=TapCaseTriage.count_subquery(TapCaseTriage.Verdict.FAILURE),
                  _last_activity=Coalesce("finished_at", "started_at"))
        .order_by("-_last_activity")[:limit]
    )
    for r in runs:  # 템플릿은 '_' 시작 속성에 접근 못 하므로 공개 이름으로 복사
        r.skip_n, r.failure_n = r._skip_n, r._failure_n
        r.untriaged_n = max(0, r.failed - r.skip_n - r.failure_n)
    return runs


def _case_metrics(dist_quality, dist_skip, today, running_count) -> dict:
    """상단 메트릭 카드(14일) — **케이스(API 는 스텝) 단위** 수치. 도넛과 같은 정의라 숫자가 일치한다.

    - ``pass_rate`` = Pass ÷ (Pass + 장애) — 서비스 품질 도넛 가운데 값과 동일(Skip 판정은 분모에서 제외)
    - ``judged_cases`` = Pass + 장애 / ``total_cases`` = Pass + 장애 + Skip(실행된 전체)
    - ``failed_cases`` = 장애(실패 중 Skip 판정 아닌 것, 미분류 포함) / ``skip_cases`` = Skip 판정
    - ``today_cases`` = 오늘(로컬) 시작한 완료 Run 의 케이스 수 / ``running_count`` 는 Run 단위 현재 진행 수
    ``dist_*`` 는 ``_compute_result_dist``/``_compute_ui_result_dist`` 결과, ``today`` 는 같은 함수를 오늘 구간으로 호출한 결과.
    """
    p, f, sk = dist_quality["pass"], dist_quality["fail"], dist_skip["skip"]
    judged = p + f
    t_q, t_s = today
    return {
        "pass_rate": round(p / judged * 100, 1) if judged else 0.0,
        "passed_cases": p,
        "failed_cases": f,
        "skip_cases": sk,
        "judged_cases": judged,
        "total_cases": judged + sk,
        "today_cases": t_q["pass"] + t_q["fail"] + t_s["skip"],
        "running_count": running_count,
    }


# ---------------------------------------------------------------------------
# 전기간(직전 14일) 대비 증감 + 영향 큰 Suite(상위 실패) — 추가 표기 전용 (기존 카드·차트 수치 불변)
# ---------------------------------------------------------------------------

TOP_FAIL_LIMIT = 5
_ZERO_DIST = ({"pass": 0, "fail": 0}, {"pass": 0, "skip": 0})


def _prev_window(now) -> tuple:
    """직전 비교 구간 ``[now-2*WINDOW_DAYS, now-WINDOW_DAYS)`` — 현재 윈도우 ``[now-WINDOW_DAYS, ∞)`` 와 겹치지 않는다."""
    return now - timedelta(days=2 * WINDOW_DAYS), now - timedelta(days=WINDOW_DAYS)


def _delta(cur, prev, *, unit, better=None, pct=True, ndigits=0) -> dict:
    """현재·이전 값의 증감 → ``{"dir": up|down|flat, "arrow", "label", "tone", "text"}``.

    ``text`` 는 화면에 그대로 쓰는 문장("▲ 상승 3.2%p" / "▼ 하락 12건 (-4.1%)" / "― 변동 없음") — 화살표만이 아니라
    «상승/하락/변동 없음» 단어를 항상 포함한다(색만으로 구분 금지). ``better`` = 값이 오르면 좋은 쪽("up": Pass Rate) /
    내리면 좋은 쪽("down": Failures) / ``None``(중립: Cases) → ``tone`` good|bad|neutral(색은 보조).
    ``pct=True`` 면 이전 값이 0 이 아닐 때 증감률(±x.x%)을 괄호로 덧붙인다.
    """
    diff = round(cur - prev, ndigits) if ndigits else int(cur - prev)
    if diff == 0:
        return {"dir": "flat", "arrow": "―", "label": "변동 없음", "tone": "flat", "text": "― 변동 없음"}
    up = diff > 0
    amount = f"{abs(diff):,.{ndigits}f}" if ndigits else f"{abs(diff):,}"
    text = f"{'▲ 상승' if up else '▼ 하락'} {amount}{unit}"
    if pct and prev:
        text += f" ({'+' if up else '-'}{abs(diff) / prev * 100:.1f}%)"
    tone = "neutral" if better is None else ("good" if (up == (better == "up")) else "bad")
    return {"dir": "up" if up else "down", "arrow": "▲" if up else "▼",
            "label": "상승" if up else "하락", "tone": tone, "text": text}


def _compare_cards(cur: dict, prev: dict) -> dict:
    """카드 3종(Pass Rate/Cases/Failures)의 전기간 대비 → ``{"pass_rate", "cases", "failures"}``.

    ``cur``/``prev`` 는 `_case_metrics` 결과. 이전 구간에 데이터가 없으면(판정 대상 케이스 0) 각 값이 ``None`` —
    템플릿이 «비교 데이터 없음» 을 보인다. Pass Rate 는 화면에 보이는 소수 1자리 값끼리의 차(%p).
    """
    out = {"pass_rate": None, "cases": None, "failures": None}
    if prev["judged_cases"] and cur["judged_cases"]:  # 현재 구간이 비면 0.0% 와 비교한 «하락 95%p» 오해를 막는다
        out["pass_rate"] = _delta(cur["pass_rate"], prev["pass_rate"], unit="%p", better="up",
                                  pct=False, ndigits=1)
    if prev["total_cases"]:
        out["cases"] = _delta(cur["total_cases"], prev["total_cases"], unit="건")
        out["failures"] = _delta(cur["failed_cases"], prev["failed_cases"], unit="건", better="down")
    return out


def _top_fail_suites(cur: dict, prev: dict, limit: int = TOP_FAIL_LIMIT) -> list:
    """영향 큰 Suite — 14일 **실패 케이스 수** 상위 ``limit`` 개 (실패 0건 Suite 제외).

    ``cur``/``prev`` = ``{suite_id: {"suite_id", "name", "pass", "fail"}}`` (현재·직전 구간 Suite 합계).
    정렬: 실패 건수 내림차순 → Pass Rate 오름차순 → 이름. Pass Rate = Pass ÷ (Pass + 장애) (Skip 제외, 카드와 동일).
    ``delta`` = 직전 구간 실패 대비 증감(`_delta`), 직전 구간에 그 Suite 의 판정 대상 케이스가 없으면 ``None``.
    """
    rows = []
    for sid, rec in cur.items():
        if rec["fail"] <= 0:
            continue
        judged = rec["pass"] + rec["fail"]
        pv = prev.get(sid)
        has_prev = bool(pv and (pv["pass"] + pv["fail"]))
        rows.append({
            "suite_id": rec["suite_id"], "name": rec["name"],
            "fail": rec["fail"], "pass": rec["pass"],
            "pass_rate": round(rec["pass"] / judged * 100, 1),
            "delta": _delta(rec["fail"], pv["fail"], unit="건", better="down") if has_prev else None,
        })
    rows.sort(key=lambda r: (-r["fail"], r["pass_rate"], r["name"]))
    for i, r in enumerate(rows[:limit], 1):
        r["rank"] = i
    return rows[:limit]


def _ui_suite_totals(since, until=None) -> dict:
    """(UI) ``[since, until)`` 완료 · 최종 시도 TAP Run 의 Suite 별 케이스 합계 — `_compute_ui_run_stats` 와 같은 정의
    (pass = Σpassed, fail = Σ(failed − Skip 판정)). ``{suite_id(str): {"suite_id", "name", "pass", "fail"}}``."""
    from apps.suites.models import TapCaseTriage, TapRun

    qs = TapRun.objects.filter(
        status=TapRun.Status.COMPLETED, started_at__gte=since, retries__isnull=True)
    if until is not None:
        qs = qs.filter(started_at__lt=until)
    out = {}
    for r in (qs.annotate(_skip=TapCaseTriage.count_subquery(TapCaseTriage.Verdict.SKIP))
              .values("tap_suite_id", "tap_suite__name", "passed", "failed", "_skip")):
        sid = str(r["tap_suite_id"])
        rec = out.setdefault(sid, {"suite_id": sid, "name": r["tap_suite__name"], "pass": 0, "fail": 0})
        rec["pass"] += r["passed"]
        rec["fail"] += max(0, r["failed"] - r["_skip"])
    return out


# ---------------------------------------------------------------------------
# 뷰
# ---------------------------------------------------------------------------

def _chart_alt(daily, suite_stats, dist_quality, dist_skip) -> dict:
    """차트 접근성용 요약(aria-label)·대체 표 데이터 — **이미 계산된 차트 데이터만 재사용**(새 쿼리·산식 변경 없음).

    ``daily``(``[{label,date,pass,fail}]``)·``suite_stats``·도넛 2종(``{"pass","fail"}``/``{"pass","skip"}``)을
    받아 ``{"days","pass","fail","first","last","peak","suites_n","low","dq","ds"}`` 로 돌려준다.
    도넛 항목 ``dq``/``ds`` = ``{"total","rate","rows":[{"label","n","pct"}]}`` — ``total==0`` 이면 ``rate=None``
    (빈 데이터 — 0% 통과율과 구분). 비율 표기는 도넛 툴팁과 같은 소수점 3자리.
    """
    def _dist(d, key, label):
        p, o = d.get("pass", 0) or 0, d.get(key, 0) or 0
        total = p + o
        pct = (lambda n: f"{n / total * 100:.3f}%") if total else (lambda n: "—")
        return {"total": total, "rate": (f"{p / total * 100:.3f}" if total else None),
                "rows": [{"label": "Pass", "n": p, "pct": pct(p)}, {"label": label, "n": o, "pct": pct(o)}]}

    peak = max(daily, key=lambda r: r["fail"], default=None)
    low = min(suite_stats, key=lambda r: r["pass_rate"], default=None)
    return {
        "days": len(daily),
        "pass": sum(r["pass"] for r in daily),
        "fail": sum(r["fail"] for r in daily),
        "first": daily[0]["label"] if daily else "", "last": daily[-1]["label"] if daily else "",
        "peak": peak if peak and peak["fail"] > 0 else None,
        "suites_n": len(suite_stats),
        "low": low,
        "dq": _dist(dist_quality, "fail", "Failure"),
        "ds": _dist(dist_skip, "skip", "Skip"),
    }


@login_required
def index(request):
    now = timezone.now()

    metrics = _compute_metrics(now)
    # 일별 추이·Suite Pass Rate — 스텝(케이스) 단위 (full=True: 전체 Suite 합계도 함께 — 상위 실패 패널용)
    daily, suite_stats, api_suite_totals = _compute_case_series(now, full=True)
    dist_quality_api, dist_skip_api = _compute_result_dist(now)
    dist_quality_ui, dist_skip_ui = _compute_ui_result_dist(now)
    ui_metrics, ui_daily, ui_suite_stats = _compute_ui_run_stats(now)
    # 상단 카드는 케이스 단위(API=스텝) — 도넛과 같은 정의. '오늘' 도 같은 함수를 오늘 구간으로.
    today_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    case_metrics = _case_metrics(
        dist_quality_api, dist_skip_api, _compute_result_dist(now, since=today_start),
        metrics["running_count"])
    ui_case_metrics = _case_metrics(
        dist_quality_ui, dist_skip_ui, _compute_ui_result_dist(now, since=today_start),
        ui_metrics["running_count"])

    # 전기간(직전 14일) 대비 증감 + 영향 큰 Suite(상위 실패) — 추가 표기. 같은 정의를 직전 구간에 한 번 더 집계.
    prev_since, prev_until = _prev_window(now)
    compare_api = _compare_cards(case_metrics, _case_metrics(
        *_compute_result_dist(now, since=prev_since, until=prev_until), _ZERO_DIST, 0))
    compare_ui = _compare_cards(ui_case_metrics, _case_metrics(
        *_compute_ui_result_dist(now, since=prev_since, until=prev_until), _ZERO_DIST, 0))
    g_prev, n_prev = _case_groups(prev_since, prev_until)
    top_fail_api = _top_fail_suites(api_suite_totals, _suite_totals_from_groups(g_prev, n_prev))
    top_fail_ui = _top_fail_suites(_ui_suite_totals(now - timedelta(days=WINDOW_DAYS)),
                                   _ui_suite_totals(prev_since, prev_until))

    # 미 장애 판정 대기 큐 (컷오프 이후 미분류 실패) — API(Jenkins 실패 스텝)/UI(TAP 실패 케이스) 각각 카드 + 판정 화면 링크.
    from apps.suites.models import TapRun, TestSuiteJobRun
    untriaged_count_api = TestSuiteJobRun.untriaged_step_count()  # 실패 스텝 건수
    ui_brand_counts = TapRun.untriaged_case_counts_by_brand()
    untriaged_count_ui = sum(ui_brand_counts.values())  # 실패 케이스 건수
    from apps.suites.brands import brand_tabs
    # 카드의 브랜드별 건수(잡코리아/알바몬/…) — 대기 있는 브랜드만, 전체 탭 제외.
    untriaged_ui_brands = [t for t in brand_tabs(ui_brand_counts)[1:] if t["count"]]

    # 정렬 = 최근 활동(완료 시각, 없으면 시작 시각). long-running 실패가 뒤늦게 완료돼도
    # 최근 항목으로 노출된다 — started_at 정렬이면 시작 시각 자리에 묻혀(그 사이 다른 run
    # 이 많이 시작되면 최근 15 에서 밀려남) 방금 실패한 run 이 대시보드에 안 보이던 문제.
    from django.db.models.functions import Coalesce
    recent_suite_runs = (
        TestSuiteRun.annotate_triage(
            TestSuiteRun.objects.select_related("suite", "triggered_by"))
        .annotate(_last_activity=Coalesce("completed_at", "started_at"))
        .order_by("-_last_activity")[:15]
    )

    # 차트 데이터는 템플릿에서 |json_script 로 직접 직렬화한다 (XSS 안전).
    context = {
        "metrics": metrics,
        "daily": daily,
        "suite_stats": suite_stats,
        "dist_quality_api": dist_quality_api,
        "dist_skip_api": dist_skip_api,
        "dist_quality_ui": dist_quality_ui,
        "dist_skip_ui": dist_skip_ui,
        "untriaged_count_api": untriaged_count_api,
        "untriaged_count_ui": untriaged_count_ui,
        "untriaged_ui_brands": untriaged_ui_brands,
        "recent_suite_runs": recent_suite_runs,
        # UI(TAP) 탭 — API 탭과 같은 구성의 UI 집계
        "ui_metrics": ui_metrics,
        "case_metrics": case_metrics,
        "ui_case_metrics": ui_case_metrics,
        "compare_api": compare_api,
        "compare_ui": compare_ui,
        "top_fail_api": top_fail_api,
        "top_fail_ui": top_fail_ui,
        "ui_daily": ui_daily,
        "ui_suite_stats": ui_suite_stats,
        "recent_tap_runs": _recent_tap_runs(),
        # 탭: ?tab= 이 우선, 없으면 계정에 저장된 마지막 선택(기본 api)
        "active_tab": _active_tab(request),
        "set_tab_url": reverse("dashboard:set_tab"),
        # 집계 기준 안내(표기 전용) — 데이터는 요청 시점에 직접 집계하므로 '조회 시각' 이다.
        "basis_at": timezone.localtime(now),
        "window_days": WINDOW_DAYS,
        # 차트 접근성(aria-label 요약 + «표로 보기» 대체 표) — 위 차트 데이터를 그대로 재사용
        "alt_api": _chart_alt(daily, suite_stats, dist_quality_api, dist_skip_api),
        "alt_ui": _chart_alt(ui_daily, ui_suite_stats, dist_quality_ui, dist_skip_ui),
    }
    return render(request, "dashboard/index.html", context)


_TABS = ("api", "ui")


def _active_tab(request) -> str:
    tab = request.GET.get("tab", "")
    if tab not in _TABS:
        tab = getattr(request.user, "dashboard_tab", "") or "api"
    return tab if tab in _TABS else "api"


@login_required
@require_POST
def set_tab(request):
    """대시보드 탭(api|ui) 선택을 계정에 저장 — 다음 접속 때 기본 탭. 성공 204, 잘못된 값 400."""
    tab = request.POST.get("tab", "")
    if tab not in _TABS:
        return HttpResponseBadRequest("invalid tab")
    if request.user.dashboard_tab != tab:
        request.user.dashboard_tab = tab
        request.user.save(update_fields=["dashboard_tab"])
    return HttpResponse(status=204)


# ---------------------------------------------------------------------------
# Weekly 지표 (주간 실패 집계) — 집계·목록 로직은 apps/dashboard/weekly.py
# ---------------------------------------------------------------------------

def _weekly_kind(request) -> str:
    kind = request.GET.get("kind", "")
    if kind not in _TABS:
        kind = getattr(request.user, "dashboard_tab", "") or "api"
    return kind if kind in _TABS else "api"


@login_required
def weekly(request):
    """Weekly 지표 — 주(목~수)별 장애/Skip 일별 건수 표. ``?kind=api|ui&week=YYYY-MM-DD``. Viewer 도 열람 가능."""
    from . import weekly as wk

    today = wk.local_today()
    kind = _weekly_kind(request)
    start = wk.resolve_week(request.GET.get("week"), today)
    (days, totals, pending), env_tables = wk.weekly_overview(kind, start, today)
    tabs = [{"key": k, "label": label, "url": wk.weekly_url(k, start), "active": k == kind}
            for k, label in (("api", "API"), ("ui", "UI"))]
    week = wk.week_context(kind, start, today)
    from .weekly_ai import ai_comment_context
    try:   # AI 코멘트는 부가 정보 — 조회 오류가 Weekly 표를 막지 않는다. 미래 주차에는 없음.
        ai_comment = None if week["is_future"] else ai_comment_context(kind, start)
    except Exception:
        ai_comment = None
    # «판정 대기» = 대시보드·판정 큐에 올라오는 것(컷오프 이후). 컷오프 이전 미판정은 따로 센다(합 = pending).
    legacy = sum(t["legacy"] for t in env_tables) if week["aggregated"] else 0
    cutoff = wk.queue_cutoff(kind)
    return render(request, "dashboard/weekly.html", {
        "kind": kind, "tabs": tabs,
        "week": week, "ai_comment": ai_comment,
        "days": days, "totals": totals, "pending_in_failure": pending - legacy,
        "legacy_in_failure": legacy,
        "queue_cutoff_label": timezone.localtime(cutoff).strftime("%Y-%m-%d") if cutoff else "",
        "env_tables": env_tables if week["aggregated"] else [],
        "has_etc": week["aggregated"] and any(t["env"] == "etc" for t in env_tables),
    })


@login_required
def weekly_items(request):
    """Weekly 목록 — ``?kind&week&type=failure|skip|all&day=YYYY-MM-DD&page``. 50건/페이지, 최신 Run 순."""
    from apps.suites.views import _queue_pagination

    from . import weekly as wk

    today = wk.local_today()
    kind = _weekly_kind(request)
    start = wk.resolve_week(request.GET.get("week"), today)
    type_ = request.GET.get("type", "all")
    if type_ not in ("failure", "skip", "all"):
        type_ = "all"
    day = wk.parse_iso_date(request.GET.get("day"))
    if day is not None and not (start <= day <= start + timedelta(days=6)):
        day = None
    from apps.suites.brands import brand_label, env_label, valid_brand, valid_env
    env = valid_env(request.GET.get("env", ""))
    brand = valid_brand(request.GET.get("brand", ""))   # 무효 값은 «전체 브랜드»
    week = wk.week_context(kind, start, today, env)
    title = (" ".join(p for p in (wk.short_week_label(start), env_label(env),
                                  brand_label(brand) if brand else "", wk.TYPE_LABELS[type_]) if p)
             + (f" · {wk.day_text(day)}" if day else ""))
    ctx = {
        "kind": kind, "week": week, "type": type_, "day": day, "title": title,
        "env": env, "env_label": env_label(env),
        "brand": brand, "brand_label": brand_label(brand) if brand else "",
        "back_url": wk.weekly_url(kind, start),
        "pg_base": reverse("dashboard:weekly_items"),
        "counts": {"failure": 0, "skip": 0, "total": 0}, "rows": [], "pg": None, "page_obj": None,
    }
    if week["is_future"]:   # 미집계 주차 — 목록 없음
        return render(request, "dashboard/weekly_items.html", ctx)

    def page_func(total):
        return _queue_pagination(request, total, [
            ("kind", kind), ("week", start.isoformat()), ("type", type_),
            ("day", day.isoformat() if day else ""), ("env", env), ("brand", brand)])

    fn = wk.ui_items if kind == "ui" else wk.api_items
    counts, rows, pg = fn(start, day, type_, page_func, env, brand)
    ctx.update({"counts": counts, "rows": rows, "pg": pg})
    return render(request, "dashboard/weekly_items.html", ctx)
