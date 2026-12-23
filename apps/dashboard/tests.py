"""apps.dashboard 단위/통합 테스트.

커버 시나리오:
  1. 로그인 후 대시보드 index 200 응답 + "최근 Test Suites 실행 내역" 렌더링
  2. recent_suite_runs 컨텍스트에 최근 Run 포함 여부
  3. DORA 문자열이 응답에 없음 (회귀 방지)
  4. metrics 집계 — pass_rate, total_runs, running_count, today_count
  5. dist 집계 — pass/fail/running 카운트
  6. daily 14일 길이 + 빈 날짜 0 채움
  7. 비로그인 → 로그인 페이지 리다이렉트
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from django.test import override_settings

from apps.suites.models import (
    TapCaseTriage, TapRun, TapSuite, TestSuite, TestSuiteRun, TestSuiteJob, TestSuiteJobRun,
)

from apps.dashboard.views import (
    _compute_metrics,
    _compute_daily,
    _compute_result_dist,
    _compute_suite_stats,
    _compute_ui_result_dist,
    _compute_ui_run_stats,
    _recent_tap_runs,
)


def _make_user(username="dashops"):
    User = get_user_model()
    return User.objects.create_user(
        username=username, password="pw", role="qpe_ops"
    )


def _make_suite(name="DashSuite", path="d/p"):
    return TestSuite.objects.create(name=name, jenkins_folder_path=path)


_jr_counter = {"n": 0}


def _add_job_run(suite_run, suite, *, status, verdict=""):
    """suite_run 에 Job Run 1건 추가 (job 단위 분포 집계 테스트용)."""
    _jr_counter["n"] += 1
    n = _jr_counter["n"]
    job = TestSuiteJob.objects.create(
        suite=suite, job_name=f"job{n}", job_full_path=f"{suite.jenkins_folder_path}/j{n}")
    return TestSuiteJobRun.objects.create(
        suite_run=suite_run, job=job, status=status, verdict=verdict,
        started_at=suite_run.started_at, completed_at=suite_run.completed_at)


def _completed_run(suite, *, failed_jobs=0, offset_days=0, user=None):
    """completed status 의 TestSuiteRun 생성 헬퍼."""
    now = timezone.now() - timedelta(days=offset_days)
    return TestSuiteRun.objects.create(
        suite=suite,
        status=TestSuiteRun.Status.COMPLETED,
        total_jobs=1,
        passed_jobs=(0 if failed_jobs > 0 else 1),
        failed_jobs=failed_jobs,
        started_at=now,
        completed_at=now + timedelta(seconds=30),
        triggered_by=user,
    )


def _running_run(suite, *, offset_days=0):
    """running status 의 TestSuiteRun 생성 헬퍼."""
    now = timezone.now() - timedelta(days=offset_days)
    return TestSuiteRun.objects.create(
        suite=suite,
        status=TestSuiteRun.Status.RUNNING,
        total_jobs=1,
        started_at=now,
    )


# ---------------------------------------------------------------------------
# 1~3: 뷰 HTTP 응답 / 컨텍스트 / DORA 회귀
# ---------------------------------------------------------------------------

class DashboardIndexViewTests(TestCase):
    """대시보드 index 뷰 기본 동작."""

    def setUp(self):
        self.user = _make_user()
        self.client.force_login(self.user)
        self.suite = _make_suite()

    def test_index_returns_200_when_logged_in(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)

    def test_index_renders_recent_suite_runs_heading(self):
        resp = self.client.get("/")
        self.assertContains(resp, "최근 Test Suites 실행 내역")

    def test_index_context_has_recent_suite_runs(self):
        run = _completed_run(self.suite, user=self.user)
        resp = self.client.get("/")
        self.assertIn("recent_suite_runs", resp.context)
        runs = list(resp.context["recent_suite_runs"])
        self.assertIn(run, runs)

    def test_index_does_not_contain_dora_string(self):
        """DORA Metrics 섹션이 완전히 제거됐는지 회귀 확인."""
        resp = self.client.get("/")
        self.assertNotContains(resp, "DORA Metrics")
        self.assertNotContains(resp, "DORA")

    def test_index_context_has_metrics_key(self):
        resp = self.client.get("/")
        self.assertIn("metrics", resp.context)
        m = resp.context["metrics"]
        for key in ("total_runs", "passed_count", "failed_count", "pass_rate",
                    "running_count", "today_count"):
            self.assertIn(key, m, f"metrics 에 '{key}' 키가 없음")

    def test_index_context_has_daily_dist_suite_stats(self):
        resp = self.client.get("/")
        for key in ("daily", "dist_quality_api", "dist_skip_api", "dist_quality_ui", "dist_skip_ui",
                    "untriaged_count_api", "untriaged_count_ui", "suite_stats"):
            self.assertIn(key, resp.context, f"context 에 '{key}' 키가 없음")

    def test_unauthenticated_redirects_to_login(self):
        self.client.logout()
        resp = self.client.get("/")
        self.assertIn(resp.status_code, (302, 301))
        self.assertIn("/accounts/login", resp["Location"])

    def test_untriaged_count_excludes_aborted(self):
        """untriaged_count_api 카드는 untriaged_pending() 재사용 — ABORTED(중단)는 제외된 count."""
        run = _completed_run(self.suite, failed_jobs=1, offset_days=0)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.ABORTED)
        resp = self.client.get("/")
        self.assertEqual(resp.context["untriaged_count_api"], 0)

    def test_untriaged_count_includes_failure(self):
        """대조군 — 같은 상황에서 FAILURE(미분류)는 그대로 카운트된다."""
        run = _completed_run(self.suite, failed_jobs=1, offset_days=0)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE)
        resp = self.client.get("/")
        self.assertEqual(resp.context["untriaged_count_api"], 1)


# ---------------------------------------------------------------------------
# 4: _compute_metrics 단위 테스트
# ---------------------------------------------------------------------------

class ComputeMetricsTests(TestCase):
    """_compute_metrics 집계 정확성."""

    def setUp(self):
        self.suite = _make_suite("MetricsSuite", "m/p")

    def test_empty_db_returns_zero_metrics(self):
        now = timezone.now()
        m = _compute_metrics(now)
        self.assertEqual(m["total_runs"], 0)
        self.assertEqual(m["passed_count"], 0)
        self.assertEqual(m["failed_count"], 0)
        self.assertEqual(m["pass_rate"], 0.0)
        self.assertEqual(m["running_count"], 0)

    def test_counts_within_14_days_only(self):
        now = timezone.now()
        # 최근 14일 내: pass 3, fail 1 (8일 전도 이제 포함)
        for _ in range(3):
            _completed_run(self.suite, failed_jobs=0, offset_days=2)
        _completed_run(self.suite, failed_jobs=1, offset_days=8)
        # 15일 전 — 14일 창 밖이라 포함 안 됨
        _completed_run(self.suite, failed_jobs=0, offset_days=15)

        m = _compute_metrics(now)
        self.assertEqual(m["total_runs"], 4)
        self.assertEqual(m["passed_count"], 3)
        self.assertEqual(m["failed_count"], 1)
        self.assertAlmostEqual(m["pass_rate"], 75.0, places=1)

    def test_running_count_all_regardless_of_date(self):
        """running_count 는 기간 필터 없이 현재 RUNNING 전체."""
        now = timezone.now()
        _running_run(self.suite, offset_days=0)
        _running_run(self.suite, offset_days=0)
        m = _compute_metrics(now)
        self.assertEqual(m["running_count"], 2)

    def test_today_count_includes_running(self):
        """today_count 는 오늘 started_at 인 Run 전체 (상태 무관)."""
        now = timezone.now()
        _completed_run(self.suite, offset_days=0)   # 오늘
        _running_run(self.suite, offset_days=0)      # 오늘 running
        _completed_run(self.suite, offset_days=2)    # 어제 이전
        m = _compute_metrics(now)
        self.assertGreaterEqual(m["today_count"], 2)


# ---------------------------------------------------------------------------
# 5: _compute_result_dist 단위 테스트 (Job 단위 2분포)
# ---------------------------------------------------------------------------

class ComputeResultDistTests(TestCase):
    """_compute_result_dist — 14일 완료 run 의 Job 단위 Pass/Failure, Pass/Skip."""

    def setUp(self):
        self.suite = _make_suite("DistSuite", "dist/p")

    def test_empty_db_all_zeros(self):
        dq, ds = _compute_result_dist(timezone.now())
        self.assertEqual(dq, {"pass": 0, "fail": 0})
        self.assertEqual(ds, {"pass": 0, "skip": 0})

    def test_job_level_split(self):
        """성공/실패(미분류·failure)/skip 이 두 도넛에 올바로 나뉜다."""
        run = _completed_run(self.suite, failed_jobs=3, offset_days=5)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.SUCCESS)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.SUCCESS)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE)                 # 미분류 → 장애
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE, verdict="failure")  # 장애
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE, verdict="skip")     # skip

        dq, ds = _compute_result_dist(timezone.now())
        self.assertEqual(dq, {"pass": 2, "fail": 2})   # 미분류 실패도 장애로 셈
        self.assertEqual(ds, {"pass": 2, "skip": 1})   # 두 도넛의 패스는 동일

    def test_runs_older_than_14_days_excluded(self):
        old = _completed_run(self.suite, failed_jobs=0, offset_days=15)  # 14일 밖 → 제외
        _add_job_run(old, self.suite, status=TestSuiteJobRun.Status.SUCCESS)
        new = _completed_run(self.suite, failed_jobs=0, offset_days=0)   # 포함
        _add_job_run(new, self.suite, status=TestSuiteJobRun.Status.SUCCESS)
        dq, _ = _compute_result_dist(timezone.now())
        self.assertEqual(dq["pass"], 1)

    def test_running_run_jobs_excluded(self):
        """진행 중(running) suite run 의 Job 은 완료 분포에서 제외."""
        run = _running_run(self.suite, offset_days=1)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE)
        dq, _ = _compute_result_dist(timezone.now())
        self.assertEqual(dq["fail"], 0)

    def test_aborted_job_excluded_from_both_donuts(self):
        """ABORTED(중단) Job 은 fail 도넛·skip 도넛 어느 쪽에도 세지 않는다."""
        run = _completed_run(self.suite, failed_jobs=2, offset_days=1)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.SUCCESS)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE)  # 실장애 → fail
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.ABORTED)  # 중단 → 어디도 안 셈

        dq, ds = _compute_result_dist(timezone.now())
        self.assertEqual(dq, {"pass": 1, "fail": 1})
        self.assertEqual(ds, {"pass": 1, "skip": 0})

    def test_aborted_with_explicit_verdict_follows_verdict(self):
        """사람이 verdict 를 명시 확정한 ABORTED 는 그 판정을 따른다 — failure→장애 도넛, skip→Skip 도넛."""
        run = _completed_run(self.suite, failed_jobs=2, offset_days=1)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.SUCCESS)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.ABORTED, verdict="failure")
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.ABORTED, verdict="skip")

        dq, ds = _compute_result_dist(timezone.now())
        self.assertEqual(dq, {"pass": 1, "fail": 1})   # 확정 Failure ABORTED = 장애
        self.assertEqual(ds, {"pass": 1, "skip": 1})   # 확정 Skip ABORTED = Skip


# ---------------------------------------------------------------------------
# 6: _compute_daily 단위 테스트
# ---------------------------------------------------------------------------

class ComputeDailyTests(TestCase):
    """_compute_daily — 14일 길이, 빈 날짜 0 채움."""

    def setUp(self):
        self.suite = _make_suite("DailySuite", "daily/p")

    def test_returns_exactly_14_entries(self):
        now = timezone.now()
        result = _compute_daily(now)
        self.assertEqual(len(result), 14)

    def test_each_entry_has_label_pass_fail(self):
        now = timezone.now()
        result = _compute_daily(now)
        for entry in result:
            self.assertIn("label", entry)
            self.assertIn("pass", entry)
            self.assertIn("fail", entry)

    def test_empty_days_filled_with_zeros(self):
        """Run 이 없으면 14일 모두 pass=0, fail=0."""
        now = timezone.now()
        result = _compute_daily(now)
        for entry in result:
            self.assertEqual(entry["pass"], 0)
            self.assertEqual(entry["fail"], 0)

    def test_run_appears_in_correct_day_slot(self):
        """3일 전 run 이 정확한 날짜 슬롯에 집계된다."""
        now = timezone.now()
        _completed_run(self.suite, failed_jobs=0, offset_days=3)

        result = _compute_daily(now)
        # 인덱스 10 = 오늘(13) - 3 = 10번째 (0-indexed, 0=oldest)
        # result 는 오래된 날짜 → 최근 순, 마지막이 오늘(idx 13)
        target = result[10]
        self.assertEqual(target["pass"], 1)
        self.assertEqual(target["fail"], 0)

    def test_fail_run_in_correct_day_slot(self):
        now = timezone.now()
        _completed_run(self.suite, failed_jobs=1, offset_days=1)

        result = _compute_daily(now)
        yesterday = result[12]  # 인덱스 12 = 오늘-1
        self.assertEqual(yesterday["fail"], 1)
        self.assertEqual(yesterday["pass"], 0)

    def test_runs_outside_14_days_not_counted(self):
        now = timezone.now()
        _completed_run(self.suite, failed_jobs=0, offset_days=14)  # 경계 밖
        _completed_run(self.suite, failed_jobs=0, offset_days=0)   # 오늘

        result = _compute_daily(now)
        total_pass = sum(e["pass"] for e in result)
        # 오늘 1개만 집계돼야 함
        self.assertEqual(total_pass, 1)


# ---------------------------------------------------------------------------
# 추가: recent_suite_runs 최대 15건 제한 확인
# ---------------------------------------------------------------------------

class RecentSuiteRunsLimitTests(TestCase):
    """대시보드 recent_suite_runs 는 최신 15건만 노출된다."""

    def setUp(self):
        self.user = _make_user("limitops")
        self.client.force_login(self.user)
        self.suite = _make_suite("LimitSuite", "lim/p")

    def test_at_most_15_runs_in_context(self):
        for i in range(20):
            _completed_run(self.suite, failed_jobs=0, offset_days=i)
        resp = self.client.get("/")
        runs = list(resp.context["recent_suite_runs"])
        self.assertLessEqual(len(runs), 15)


class ChartDrilldownDataTests(TestCase):
    """차트 클릭 드릴다운용 데이터 — daily[].date(ISO), suite_stats[].suite_id."""

    def setUp(self):
        self.suite = _make_suite("DrillSuite", "drill/p")

    def test_daily_entries_have_iso_date(self):
        result = _compute_daily(timezone.now())
        self.assertEqual(len(result), 14)
        for e in result:
            self.assertIn("date", e)
            self.assertRegex(e["date"], r"^\d{4}-\d{2}-\d{2}$")

    def test_suite_stats_have_suite_id(self):
        _completed_run(self.suite, failed_jobs=0, offset_days=1)
        stats = _compute_suite_stats(timezone.now())
        self.assertTrue(stats)
        self.assertEqual(stats[0]["suite_id"], str(self.suite.pk))


# ---------------------------------------------------------------------------
# UI(TAP) 결과 분포 / API·UI 대시보드 분리
# ---------------------------------------------------------------------------

_tap_counter = {"n": 100000}


def _tap_run(tap_suite, *, passed=0, failed=0, status=TapRun.Status.COMPLETED,
             skip=0, failure=0, offset_days=0, retry_origin=None, attempt=1):
    """TapRun 1건 생성 (started_at = now - offset_days).

    판정은 실패 **케이스 단위**(TapCaseTriage): 실패 케이스 id = 1001.. 중 앞에서부터
    ``skip`` 건을 Skip, 이어서 ``failure`` 건을 Failure 로 판정한다 (나머지는 미분류).
    """
    _tap_counter["n"] += 1
    started = timezone.now() - timedelta(days=offset_days)
    run = TapRun.objects.create(
        tap_suite=tap_suite, session_id=_tap_counter["n"], status=status,
        total_cases=passed + failed, passed=passed, failed=failed,
        started_at=started, finished_at=started + timedelta(minutes=1),
        retry_origin=retry_origin, attempt=attempt,
    )
    assert skip + failure <= failed
    fail_ids = [1000 + i for i in range(1, failed + 1)]
    for cid in fail_ids[:skip]:
        TapCaseTriage.objects.create(run=run, case_id=cid, verdict=TapCaseTriage.Verdict.SKIP)
    for cid in fail_ids[skip:skip + failure]:
        TapCaseTriage.objects.create(run=run, case_id=cid, verdict=TapCaseTriage.Verdict.FAILURE)
    return run


class ComputeUiResultDistTests(TestCase):
    """_compute_ui_result_dist — TAP Run 케이스 단위 분포 (최종 시도만, 14일, 실패 케이스별 skip 판정 분기)."""

    def setUp(self):
        self.ts = TapSuite.objects.create(tap_id=7001, name="DashUi", case_count=10)

    def _dist(self):
        return _compute_ui_result_dist(timezone.now())

    def test_empty_is_all_zero(self):
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 0, "fail": 0})
        self.assertEqual(ds, {"pass": 0, "skip": 0})

    def test_sums_cases_across_runs(self):
        _tap_run(self.ts, passed=8, failed=2)
        _tap_run(self.ts, passed=5, failed=1)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 13, "fail": 3})   # 케이스 단위 합산 (run 수 아님)
        self.assertEqual(ds, {"pass": 13, "skip": 0})

    def test_unclassified_and_failure_count_as_fail(self):
        _tap_run(self.ts, passed=1, failed=2)                 # 미분류 2
        _tap_run(self.ts, passed=1, failed=3, failure=3)      # 장애 판정 3
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 2, "fail": 5})
        self.assertEqual(ds["skip"], 0)

    def test_skip_cases_move_to_skip_donut(self):
        _tap_run(self.ts, passed=4, failed=3, skip=3)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 4, "fail": 0})     # fail 0 — skip 도넛으로 이동
        self.assertEqual(ds, {"pass": 4, "skip": 3})

    def test_partial_skip_within_one_run_splits_case_by_case(self):
        """실패 10건 중 skip 판정 4건 → skip 도넛 4, fail 도넛 6 (run 단위 아님)."""
        _tap_run(self.ts, passed=2, failed=10, skip=4)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 2, "fail": 6})
        self.assertEqual(ds, {"pass": 2, "skip": 4})

    def test_mixed_verdicts_and_pass_identical_in_both(self):
        _tap_run(self.ts, passed=6, failed=2, skip=2)
        _tap_run(self.ts, passed=4, failed=1)
        _tap_run(self.ts, passed=2, failed=4, failure=4)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 12, "fail": 5})
        self.assertEqual(ds, {"pass": 12, "skip": 2})
        self.assertEqual(dq["pass"], ds["pass"])

    def test_skip_total_never_exceeds_failed_so_fail_not_negative(self):
        _tap_run(self.ts, passed=0, failed=5, skip=5)
        dq, ds = self._dist()
        self.assertEqual(dq["fail"], 0)
        self.assertEqual(ds["skip"], 5)
        self.assertEqual(dq["fail"] + ds["skip"], 5)

    def test_skip_judgement_independent_of_untriaged_cutoff(self):
        """도넛은 큐 컷오프(UNTRIAGED_QUEUE_SINCE_UI)와 무관 — 14일 창 안이면 skip 판정이 그대로 반영."""
        _tap_run(self.ts, passed=1, failed=3, skip=2)
        with override_settings(UNTRIAGED_QUEUE_SINCE_UI="2999-01-01T00:00:00+00:00"):
            dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 1, "fail": 1})
        self.assertEqual(ds, {"pass": 1, "skip": 2})

    def test_skip_only_counted_for_runs_in_window_final_attempt_completed(self):
        old = _tap_run(self.ts, passed=1, failed=3, skip=3, offset_days=15)   # 14일 밖
        first = _tap_run(self.ts, passed=1, failed=3, skip=3, attempt=1)      # 재시도된 원본
        _tap_run(self.ts, passed=1, failed=3, skip=1, attempt=2, retry_origin=first)
        _tap_run(self.ts, passed=1, failed=3, skip=3, status=TapRun.Status.RUNNING)  # 미완료
        dq, ds = self._dist()
        self.assertEqual(ds["skip"], 1)
        self.assertEqual(dq, {"pass": 1, "fail": 2})
        self.assertTrue(old.case_triages.exists())   # 판정이 남아 있어도 창 밖이면 제외

    def test_only_final_attempt_counted(self):
        first = _tap_run(self.ts, passed=1, failed=9, attempt=1)         # 재시도된 원본 → 제외
        _tap_run(self.ts, passed=9, failed=1, attempt=2, retry_origin=first)  # 최종 시도
        dq, _ = self._dist()
        self.assertEqual(dq, {"pass": 9, "fail": 1})

    def test_older_than_14_days_excluded(self):
        _tap_run(self.ts, passed=100, failed=100, offset_days=15)
        _tap_run(self.ts, passed=3, failed=1, offset_days=1)
        dq, _ = self._dist()
        self.assertEqual(dq, {"pass": 3, "fail": 1})

    def test_non_completed_excluded(self):
        for st in (TapRun.Status.RUNNING, TapRun.Status.STOPPED, TapRun.Status.ERROR,
                   TapRun.Status.QUEUED, TapRun.Status.PENDING):
            _tap_run(self.ts, passed=5, failed=5, status=st)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 0, "fail": 0})
        self.assertEqual(ds, {"pass": 0, "skip": 0})

    def test_api_distribution_unchanged_by_ui_runs(self):
        """UI(TAP) Run 이 있어도 API(_compute_result_dist) 분포는 불변."""
        suite = _make_suite("ApiUnchanged", "au/p")
        run = _completed_run(suite, failed_jobs=1, offset_days=1)
        _add_job_run(run, suite, status=TestSuiteJobRun.Status.SUCCESS)
        _add_job_run(run, suite, status=TestSuiteJobRun.Status.FAILURE)
        before = _compute_result_dist(timezone.now())
        _tap_run(self.ts, passed=50, failed=50)
        after = _compute_result_dist(timezone.now())
        self.assertEqual(before, after)
        self.assertEqual(after[0], {"pass": 1, "fail": 1})


@override_settings(UNTRIAGED_QUEUE_SINCE="2000-01-01T00:00:00+00:00",
                   UNTRIAGED_QUEUE_SINCE_UI="2000-01-01T00:00:00+00:00")
class DashboardApiUiSplitViewTests(TestCase):
    """대시보드 index — API/UI 그룹 분리 렌더 + 판정 대기 카드 2종."""

    def setUp(self):
        self.user = _make_user("splitops")
        self.client.force_login(self.user)
        self.suite = _make_suite("SplitSuite", "split/p")
        self.ts = TapSuite.objects.create(tap_id=7002, name="SplitUi", case_count=5)

    def test_context_has_six_new_keys(self):
        resp = self.client.get("/")
        for key in ("dist_quality_api", "dist_skip_api", "dist_quality_ui",
                    "dist_skip_ui", "untriaged_count_api", "untriaged_count_ui"):
            self.assertIn(key, resp.context, key)
        self.assertNotIn("untriaged_count", resp.context)   # 구 키 제거 회귀

    def test_html_has_api_ui_groups_and_four_json_script_ids(self):
        resp = self.client.get("/")
        self.assertContains(resp, 'class="dg-badge dg-api"')
        self.assertContains(resp, 'class="dg-badge dg-ui"')
        for sid in ("chart-dist-quality-api", "chart-dist-skip-api",
                    "chart-dist-quality-ui", "chart-dist-skip-ui"):
            self.assertContains(resp, f'id="{sid}"', msg_prefix=sid)

    def test_ui_dist_values_rendered_in_context(self):
        _tap_run(self.ts, passed=7, failed=2, skip=2)
        resp = self.client.get("/")
        self.assertEqual(resp.context["dist_quality_ui"], {"pass": 7, "fail": 0})
        self.assertEqual(resp.context["dist_skip_ui"], {"pass": 7, "skip": 2})

    def test_zero_state_shows_green_message_for_both_cards(self):
        resp = self.client.get("/")
        self.assertEqual(resp.context["untriaged_count_api"], 0)
        self.assertEqual(resp.context["untriaged_count_ui"], 0)
        self.assertContains(resp, "판정 대기 중인 실패가 없습니다", count=2)
        self.assertNotContains(resp, "kind=api")
        self.assertNotContains(resp, "kind=ui")

    def test_ui_card_counts_failed_cases_not_runs(self):
        """실패 34건짜리 run 1개 → 카드 34건. 1건 판정 → 33, 전부 판정 → 0(녹색)."""
        run = _tap_run(self.ts, passed=1, failed=34)
        resp = self.client.get("/")
        self.assertEqual(resp.context["untriaged_count_ui"], 34)
        self.assertContains(resp, "34건")
        TapCaseTriage.objects.create(run=run, case_id=1001, verdict="failure")
        self.assertEqual(self.client.get("/").context["untriaged_count_ui"], 33)
        for cid in range(1002, 1035):
            TapCaseTriage.objects.create(run=run, case_id=cid, verdict="skip")
        resp = self.client.get("/")
        self.assertEqual(resp.context["untriaged_count_ui"], 0)
        self.assertNotContains(resp, "?kind=ui")

    def test_ui_card_sums_cases_across_runs(self):
        _tap_run(self.ts, passed=0, failed=3)
        _tap_run(self.ts, passed=0, failed=4, skip=1)
        self.assertEqual(self.client.get("/").context["untriaged_count_ui"], 6)

    def test_nonzero_ui_card_links_to_kind_ui_only(self):
        _tap_run(self.ts, passed=1, failed=1)
        resp = self.client.get("/")
        self.assertEqual(resp.context["untriaged_count_ui"], 1)
        self.assertEqual(resp.context["untriaged_count_api"], 0)
        self.assertContains(resp, "?kind=ui")
        self.assertNotContains(resp, "?kind=api")
        self.assertContains(resp, "판정 대기 중인 실패가 없습니다", count=1)  # API 카드만 초록
        self.assertContains(resp, "1건")

    def test_nonzero_api_card_links_to_kind_api_only(self):
        run = _completed_run(self.suite, failed_jobs=1, offset_days=0)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE)
        resp = self.client.get("/")
        self.assertEqual(resp.context["untriaged_count_api"], 1)
        self.assertEqual(resp.context["untriaged_count_ui"], 0)
        self.assertContains(resp, "?kind=api")
        self.assertNotContains(resp, "?kind=ui")

    def test_both_cards_nonzero_link_both(self):
        run = _completed_run(self.suite, failed_jobs=1, offset_days=0)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE)
        _tap_run(self.ts, passed=0, failed=3)
        resp = self.client.get("/")
        self.assertContains(resp, "?kind=api")
        self.assertContains(resp, "?kind=ui")
        self.assertNotContains(resp, "판정 대기 중인 실패가 없습니다")


# ---------------------------------------------------------------------------
# 7: API 도넛 = 스텝(케이스) 단위 / untriaged_count_api = 실패 스텝 수
# ---------------------------------------------------------------------------

def _step_console(passes=0, fails=0, blocked=0):
    """Jenkins 콘솔 끝 요약 블록 샘플 (민감 문자열 없음)."""
    lines = ["Started by user", "테스트 결과 요약 (실패)"]
    lines += [f"  ✓ PASS - ok-{i}  → https://example.test/ok/{i}" for i in range(passes)]
    lines += [f"  ✗ FAIL - step-{i}  → https://example.test/step/{i}" for i in range(fails)]
    lines += [f"  ⊘ BLOCKED(선행실패) - blk-{i}" for i in range(blocked)]
    return "\n".join(lines) + "\n"


def _add_step_job(run, suite, *, status=TestSuiteJobRun.Status.FAILURE, passes=0, fails=0,
                  blocked=0, record=True, verdict=""):
    """콘솔 요약을 가진 Job Run 1건 (record=True 면 JobRunStepStat/JobRunFailedStep 기록까지)."""
    from apps.suites.step_parser import record_job_steps

    jr = _add_job_run(run, suite, status=status, verdict=verdict)
    console = _step_console(passes, fails, blocked)
    TestSuiteJobRun.objects.filter(pk=jr.pk).update(console_output=console)
    jr.refresh_from_db()
    if record:
        record_job_steps(jr, console)
    return jr


class ComputeResultDistStepUnitTests(TestCase):
    """_compute_result_dist — 스텝 단위: pass = Σpassed, fail+skip = Σfailed 를 스텝 verdict 로 분할."""

    def setUp(self):
        self.suite = _make_suite("StepDistSuite", "sd/p")
        self.ops = _make_user("stepdist_ops")
        self.run = _completed_run(self.suite, failed_jobs=1, offset_days=1)

    def _dist(self):
        return _compute_result_dist(timezone.now())

    def test_failed_job_splits_into_step_counts(self):
        """실패 Job(stat.failed=4) 중 skip 1 → skip 1 / fail 3, pass = 통과 스텝 합."""
        from apps.suites.models import JobRunFailedStep
        jr = _add_step_job(self.run, self.suite, passes=2, fails=4, blocked=1)
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 2, "fail": 3})
        self.assertEqual(ds, {"pass": 2, "skip": 1})

    def test_unclassified_steps_count_as_fail(self):
        _add_step_job(self.run, self.suite, passes=0, fails=3)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 0, "fail": 3})
        self.assertEqual(ds, {"pass": 0, "skip": 0})

    def test_pass_is_sum_of_passed_over_success_and_failed_jobs(self):
        _add_step_job(self.run, self.suite, status=TestSuiteJobRun.Status.SUCCESS, passes=5)
        _add_step_job(self.run, self.suite, status=TestSuiteJobRun.Status.SUCCESS, passes=3)
        _add_step_job(self.run, self.suite, passes=4, fails=2)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 12, "fail": 2})
        self.assertEqual(ds, {"pass": 12, "skip": 0})

    def test_success_job_failed_lines_not_counted_as_fail(self):
        """SUCCESS Job 은 요약에 FAIL 줄이 있어도 fail 로 세지 않는다(통계 failed 무시)."""
        _add_step_job(self.run, self.suite, status=TestSuiteJobRun.Status.SUCCESS, passes=2, fails=3)
        dq, _ = self._dist()
        self.assertEqual(dq, {"pass": 2, "fail": 0})

    def test_blocked_is_not_counted_anywhere(self):
        _add_step_job(self.run, self.suite, passes=1, fails=1, blocked=9)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 1, "fail": 1})
        self.assertEqual(ds, {"pass": 1, "skip": 0})

    def test_all_steps_skip_via_job_level_verdict(self):
        """Job 단위 판정(Slack/포털)은 모든 스텝 행에 반영 → 스텝 수만큼 skip."""
        jr = _add_step_job(self.run, self.suite, passes=1, fails=4)
        jr.apply_job_verdict("skip", self.ops)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 1, "fail": 0})
        self.assertEqual(ds, {"pass": 1, "skip": 4})

    def test_synthetic_step_counts_one(self):
        """요약 없는 실패 Job → 합성 1건 = fail 1 (Skip 판정하면 skip 1)."""
        from apps.suites.models import JobRunFailedStep
        jr = _add_job_run(self.run, self.suite, status=TestSuiteJobRun.Status.FAILURE)
        from apps.suites.step_parser import record_job_steps
        record_job_steps(jr, "앞단 실패")
        self.assertEqual(self._dist()[0], {"pass": 0, "fail": 1})
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        dq, ds = self._dist()
        self.assertEqual((dq["fail"], ds["skip"]), (0, 1))

    def test_job_without_stat_falls_back_to_one_job_rule(self):
        """통계 없는 Job(백필 전)은 종전 Job 단위 1건 규칙 — 스텝 단위 Job 과 합산."""
        _add_step_job(self.run, self.suite, passes=2, fails=3)                              # 스텝 단위
        _add_job_run(self.run, self.suite, status=TestSuiteJobRun.Status.SUCCESS)            # 구: pass 1
        _add_job_run(self.run, self.suite, status=TestSuiteJobRun.Status.FAILURE)            # 구: fail 1
        _add_job_run(self.run, self.suite, status=TestSuiteJobRun.Status.FAILURE, verdict="skip")  # 구: skip 1
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 3, "fail": 4})
        self.assertEqual(ds, {"pass": 3, "skip": 1})

    def test_aborted_uses_legacy_job_rule_even_with_stat(self):
        """ABORTED 는 종전 규칙 — 미분류는 어디에도 안 세고(통계 통과 스텝도 무시), 확정 verdict 만 1건."""
        _add_step_job(self.run, self.suite, status=TestSuiteJobRun.Status.ABORTED, passes=3, fails=2)
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 0, "fail": 0})
        self.assertEqual(ds, {"pass": 0, "skip": 0})
        _add_step_job(self.run, self.suite, status=TestSuiteJobRun.Status.ABORTED, passes=0,
                      fails=5, verdict="failure")
        _add_job_run(self.run, self.suite, status=TestSuiteJobRun.Status.ABORTED, verdict="skip")
        dq, ds = self._dist()
        self.assertEqual(dq, {"pass": 0, "fail": 1})
        self.assertEqual(ds, {"pass": 0, "skip": 1})

    def test_window_and_run_status_filters(self):
        old = _completed_run(self.suite, offset_days=15)
        _add_step_job(old, self.suite, passes=9, fails=9)                                   # 14일 밖
        running = _running_run(self.suite, offset_days=1)
        _add_step_job(running, self.suite, passes=9, fails=9)                               # 진행 중 run
        _add_step_job(self.run, self.suite, passes=1, fails=1)
        self.assertEqual(self._dist()[0], {"pass": 1, "fail": 1})

    def test_two_donuts_share_same_pass(self):
        from apps.suites.models import JobRunFailedStep
        jr = _add_step_job(self.run, self.suite, passes=7, fails=2)
        JobRunFailedStep.apply(jr, [1], "skip", self.ops)
        dq, ds = self._dist()
        self.assertEqual(dq["pass"], ds["pass"])


@override_settings(UNTRIAGED_QUEUE_SINCE="2000-01-01T00:00:00+00:00")
class UntriagedCountApiStepTests(TestCase):
    """대시보드 untriaged_count_api = 판정 대기 **스텝** 수 (Job 수가 아님)."""

    def setUp(self):
        self.user = _make_user("stepcount_ops")
        self.client.force_login(self.user)
        self.suite = _make_suite("StepCountSuite", "sc/p")
        self.run = _completed_run(self.suite, failed_jobs=1, offset_days=0)

    def _count(self):
        return self.client.get("/").context["untriaged_count_api"]

    def test_count_is_number_of_failed_steps(self):
        _add_step_job(self.run, self.suite, passes=1, fails=4)
        self.assertEqual(self._count(), 4)

    def test_triaging_one_step_decrements(self):
        from apps.suites.models import JobRunFailedStep
        jr = _add_step_job(self.run, self.suite, fails=4)
        JobRunFailedStep.apply(jr, [2], "failure", self.user)
        self.assertEqual(self._count(), 3)
        JobRunFailedStep.apply(jr, [0, 1, 3], "skip", self.user)
        self.assertEqual(self._count(), 0)

    def test_rowless_pending_job_counts_one(self):
        _add_step_job(self.run, self.suite, fails=2, record=False)   # 백필 전 → 합성 1건
        self.assertEqual(self._count(), 1)

    def test_sums_across_jobs_and_excludes_aborted_success(self):
        _add_step_job(self.run, self.suite, fails=2)
        _add_step_job(self.run, self.suite, fails=3)
        _add_step_job(self.run, self.suite, status=TestSuiteJobRun.Status.ABORTED, fails=5)
        _add_step_job(self.run, self.suite, status=TestSuiteJobRun.Status.SUCCESS, passes=4)
        self.assertEqual(self._count(), 5)

    def test_card_links_to_api_queue_when_nonzero(self):
        _add_step_job(self.run, self.suite, fails=2)
        resp = self.client.get("/")
        self.assertContains(resp, "?kind=api")
        self.assertEqual(resp.context["untriaged_count_api"], 2)


# ---------------------------------------------------------------------------
# 대시보드 API/UI 탭 — UI(TAP Run 단위) 집계 / 탭 저장 / 기본 탭 / 드릴다운 date 필터
# ---------------------------------------------------------------------------

class ComputeUiRunStatsTests(TestCase):
    """_compute_ui_run_stats — ui_metrics 는 TAP Run 단위(최종 시도 · 14일 · COMPLETED · Skip 판정 제외 실장애 Run),
    ui_daily / ui_suite_stats 는 **케이스 단위**(pass=Σpassed, fail=Σmax(0, failed−Skip 판정 케이스 수))."""

    def setUp(self):
        self.ts = TapSuite.objects.create(tap_id=7101, name="UiStats", case_count=10)

    def _stats(self):
        return _compute_ui_run_stats(timezone.now())

    def test_empty_db_zero_metrics_and_14_days(self):
        m, daily, suites = self._stats()
        self.assertEqual(m, {"total_runs": 0, "passed_count": 0, "failed_count": 0,
                             "pass_rate": 0, "running_count": 0, "today_count": 0})
        self.assertEqual(len(daily), 14)
        self.assertTrue(all(d["pass"] == 0 and d["fail"] == 0 for d in daily))
        self.assertEqual(suites, [])

    def test_counts_runs_not_cases(self):
        _tap_run(self.ts, passed=9, failed=0)
        _tap_run(self.ts, passed=1, failed=30)                 # 케이스 30건 실패여도 Run 1건
        m, _, _ = self._stats()
        self.assertEqual(m["total_runs"], 2)
        self.assertEqual(m["failed_count"], 1)
        self.assertEqual(m["passed_count"], 1)
        self.assertEqual(m["pass_rate"], 50.0)

    def test_pass_rate_rounded_one_decimal(self):
        for _ in range(2):
            _tap_run(self.ts, passed=5, failed=0)
        _tap_run(self.ts, passed=0, failed=2)
        m, _, _ = self._stats()
        self.assertEqual(m["pass_rate"], 66.7)

    def test_all_failed_cases_skip_judged_is_pass_run(self):
        """실패 케이스가 전부 Skip 판정 → 실장애 Run 아님(pass 쪽)."""
        _tap_run(self.ts, passed=3, failed=2, skip=2)
        m, daily, suites = self._stats()
        self.assertEqual((m["failed_count"], m["passed_count"]), (0, 1))
        # 케이스 단위: 통과 3 / 실패 2 전부 Skip 판정 → fail 0 (Skip 은 어디에도 안 셈)
        self.assertEqual(daily[-1]["pass"], 3)
        self.assertEqual(daily[-1]["fail"], 0)
        self.assertEqual((suites[0]["pass"], suites[0]["fail"], suites[0]["total"]), (3, 0, 3))

    def test_partial_skip_still_failed_run(self):
        """실패 3건 중 Skip 2건 → 남은 1건이 있으므로 실장애 Run."""
        _tap_run(self.ts, passed=3, failed=3, skip=2)
        m, daily, _ = self._stats()
        self.assertEqual(m["failed_count"], 1)
        self.assertEqual(daily[-1]["fail"], 1)          # 케이스 단위: 실패 3 − Skip 2
        self.assertEqual(daily[-1]["pass"], 3)

    def test_failure_verdict_and_untriaged_count_as_failed_run(self):
        _tap_run(self.ts, passed=1, failed=2, failure=2)
        _tap_run(self.ts, passed=1, failed=1)           # 미분류
        m, _, _ = self._stats()
        self.assertEqual((m["total_runs"], m["failed_count"]), (2, 2))

    def test_only_final_attempt_counted(self):
        first = _tap_run(self.ts, passed=1, failed=9, attempt=1)                  # 재시도된 원본 → 제외
        _tap_run(self.ts, passed=9, failed=0, attempt=2, retry_origin=first)       # 최종 시도
        m, _, suites = self._stats()
        self.assertEqual((m["total_runs"], m["failed_count"], m["passed_count"]), (1, 0, 1))
        self.assertEqual((suites[0]["total"], suites[0]["pass"], suites[0]["fail"]), (9, 9, 0))

    def test_older_than_14_days_excluded(self):
        _tap_run(self.ts, passed=1, failed=1, offset_days=15)
        _tap_run(self.ts, passed=1, failed=0, offset_days=1)
        m, _, _ = self._stats()
        self.assertEqual(m["total_runs"], 1)

    def test_non_completed_excluded_from_totals(self):
        for st in (TapRun.Status.STOPPED, TapRun.Status.ERROR,
                   TapRun.Status.QUEUED, TapRun.Status.PENDING):
            _tap_run(self.ts, passed=1, failed=1, status=st)
        m, daily, suites = self._stats()
        self.assertEqual((m["total_runs"], m["failed_count"], m["passed_count"]), (0, 0, 0))
        self.assertEqual(sum(d["pass"] + d["fail"] for d in daily), 0)
        self.assertEqual(suites, [])

    def test_running_and_today_counts(self):
        _tap_run(self.ts, passed=0, failed=0, status=TapRun.Status.RUNNING)
        _tap_run(self.ts, passed=0, failed=0, status=TapRun.Status.RUNNING, offset_days=5)  # 날짜 무관
        _tap_run(self.ts, passed=1, failed=0)                                     # 오늘 완료
        _tap_run(self.ts, passed=1, failed=0, offset_days=3)                      # 오늘 아님
        m, _, _ = self._stats()
        self.assertEqual(m["running_count"], 2)
        self.assertEqual(m["today_count"], 2)    # 오늘 시작: running 1 + completed 1 (offset 5/3 제외)

    def test_daily_slot_oldest_to_newest_and_split(self):
        _tap_run(self.ts, passed=1, failed=0, offset_days=2)
        _tap_run(self.ts, passed=0, failed=2, offset_days=2)
        _tap_run(self.ts, passed=0, failed=1, offset_days=0)
        _, daily, _ = self._stats()   # 케이스 단위: 2일 전 pass 1 / fail 2, 오늘 fail 1
        self.assertEqual(len(daily), 14)
        dates = [d["date"] for d in daily]
        self.assertEqual(dates, sorted(dates))
        today = timezone.localtime(timezone.now()).date()
        by_date = {d["date"]: d for d in daily}
        d2 = by_date[(today - timedelta(days=2)).isoformat()]
        self.assertEqual((d2["pass"], d2["fail"]), (1, 2))
        self.assertEqual((daily[-1]["date"], daily[-1]["pass"], daily[-1]["fail"]),
                         (today.isoformat(), 0, 1))
        for d in daily:
            self.assertIn("label", d)

    def test_suite_stats_per_suite_sorted_by_runs_top10(self):
        a = TapSuite.objects.create(tap_id=7102, name="UiBig", case_count=1)
        _tap_run(a, passed=4, failed=0)
        _tap_run(a, passed=4, failed=0)
        _tap_run(a, passed=0, failed=1)
        _tap_run(self.ts, passed=1, failed=0)
        _, _, suites = self._stats()
        self.assertEqual([s["name"] for s in suites], ["UiBig", "UiStats"])
        big = suites[0]
        self.assertEqual((big["total"], big["pass"], big["fail"]), (9, 8, 1))   # 케이스 단위
        self.assertEqual(big["pass_rate"], 88.9)
        self.assertEqual(big["suite_id"], str(a.pk))
        self.assertEqual(big["avg_duration_sec"], 60.0)   # _tap_run: 1분
        for key in ("suite_id", "name", "total", "pass", "fail", "pass_rate", "avg_duration_sec"):
            self.assertIn(key, big)

    def test_suite_stats_capped_at_10(self):
        for i in range(12):
            _tap_run(TapSuite.objects.create(tap_id=7200 + i, name=f"S{i}", case_count=1), passed=1)
        _, _, suites = self._stats()
        self.assertEqual(len(suites), 10)

    def test_api_aggregates_independent_of_ui_runs(self):
        """UI(TapRun) 을 넣어도 API 집계 3종은 불변, API Run 을 넣어도 UI 집계는 불변."""
        suite = _make_suite("IndepSuite", "ind/p")
        _completed_run(suite, failed_jobs=1, offset_days=1)
        now = timezone.now()
        api_before = (_compute_metrics(now), _compute_daily(now), _compute_suite_stats(now))
        ui_before = _compute_ui_run_stats(now)
        _tap_run(self.ts, passed=5, failed=5)
        _tap_run(self.ts, passed=1, failed=0, status=TapRun.Status.RUNNING)
        api_after = (_compute_metrics(now), _compute_daily(now), _compute_suite_stats(now))
        self.assertEqual(api_before, api_after)
        _completed_run(suite, failed_jobs=0, offset_days=0)
        _running_run(suite)
        ui_final = _compute_ui_run_stats(now)
        self.assertNotEqual(ui_before, ui_final)          # TapRun 추가분만 반영
        self.assertEqual(ui_final[0]["total_runs"], 1)
        self.assertEqual(ui_final[0]["running_count"], 1)


class RecentTapRunsTests(TestCase):
    def setUp(self):
        self.ts = TapSuite.objects.create(tap_id=7301, name="RecentTap", case_count=1)

    def test_limit_15_and_recent_activity_order(self):
        runs = [_tap_run(self.ts, passed=1, offset_days=i) for i in range(20)]
        got = _recent_tap_runs()
        self.assertEqual(len(got), 15)
        self.assertEqual(got[0].pk, runs[0].pk)      # 가장 최근
        self.assertEqual(got[-1].pk, runs[14].pk)

    def test_run_attrs_skip_failure_untriaged(self):
        _tap_run(self.ts, passed=1, failed=6, skip=2, failure=3)
        r = _recent_tap_runs()[0]
        self.assertEqual((r.skip_n, r.failure_n, r.untriaged_n), (2, 3, 1))

    def test_includes_non_completed_runs(self):
        run = _tap_run(self.ts, passed=0, failed=0, status=TapRun.Status.RUNNING)
        self.assertIn(run.pk, [r.pk for r in _recent_tap_runs()])


class DashboardTabViewTests(TestCase):
    """index 의 active_tab / 컨텍스트 / 렌더 + set_tab 엔드포인트."""

    def setUp(self):
        self.user = _make_user("tabops")
        self.client.force_login(self.user)
        self.ts = TapSuite.objects.create(tap_id=7401, name="TabUi", case_count=1)
        self.url = reverse("dashboard:set_tab")

    # --- index 컨텍스트 ---
    def test_context_has_ui_keys_and_api_keys_kept(self):
        resp = self.client.get("/")
        for key in ("ui_metrics", "ui_daily", "ui_suite_stats", "recent_tap_runs",
                    "active_tab", "set_tab_url",
                    "metrics", "daily", "suite_stats", "dist_quality_api", "dist_skip_api",
                    "dist_quality_ui", "dist_skip_ui", "untriaged_count_api", "recent_suite_runs"):
            self.assertIn(key, resp.context, key)
        for key in ("total_runs", "passed_count", "failed_count", "pass_rate",
                    "running_count", "today_count"):
            self.assertIn(key, resp.context["ui_metrics"], key)
        self.assertEqual(len(resp.context["ui_daily"]), 14)
        self.assertEqual(resp.context["set_tab_url"], self.url)

    def test_ui_context_reflects_tap_runs_and_api_unchanged(self):
        suite = _make_suite("TabApi", "tab/p")
        _completed_run(suite, offset_days=1)
        _tap_run(self.ts, passed=2, failed=1)
        _tap_run(self.ts, passed=3, failed=0)
        resp = self.client.get("/")
        self.assertEqual(resp.context["ui_metrics"]["total_runs"], 2)
        self.assertEqual(resp.context["ui_metrics"]["failed_count"], 1)
        self.assertEqual(resp.context["metrics"]["total_runs"], 1)   # API = TestSuiteRun 만
        self.assertEqual(len(resp.context["recent_tap_runs"]), 2)
        self.assertEqual(len(list(resp.context["recent_suite_runs"])), 1)

    # --- active_tab ---
    def test_default_active_tab_is_api(self):
        self.assertEqual(self.user.dashboard_tab, "api")
        self.assertEqual(self.client.get("/").context["active_tab"], "api")

    def test_active_tab_follows_saved_value(self):
        self.user.dashboard_tab = "ui"
        self.user.save(update_fields=["dashboard_tab"])
        self.assertEqual(self.client.get("/").context["active_tab"], "ui")

    def test_query_tab_overrides_saved_without_persisting(self):
        self.assertEqual(self.client.get("/?tab=ui").context["active_tab"], "ui")
        self.user.refresh_from_db()
        self.assertEqual(self.user.dashboard_tab, "api")     # 저장은 안 함
        self.user.dashboard_tab = "ui"
        self.user.save(update_fields=["dashboard_tab"])
        self.assertEqual(self.client.get("/?tab=api").context["active_tab"], "api")
        self.user.refresh_from_db()
        self.assertEqual(self.user.dashboard_tab, "ui")

    def test_invalid_query_tab_ignored(self):
        self.user.dashboard_tab = "ui"
        self.user.save(update_fields=["dashboard_tab"])
        self.assertEqual(self.client.get("/?tab=bogus").context["active_tab"], "ui")
        self.assertEqual(self.client.get("/?tab=").context["active_tab"], "ui")

    def test_corrupt_saved_value_falls_back_to_api(self):
        self.user.dashboard_tab = "zzz"
        self.user.save(update_fields=["dashboard_tab"])
        self.assertEqual(self.client.get("/").context["active_tab"], "api")

    # --- 렌더 ---
    def test_render_has_both_tab_buttons_and_panels(self):
        resp = self.client.get("/")
        self.assertContains(resp, 'data-tab="api"')
        self.assertContains(resp, 'data-tab="ui"')
        self.assertContains(resp, 'data-panel="api"')
        self.assertContains(resp, 'data-panel="ui"')
        self.assertContains(resp, "최근 Test Suites 실행 내역")   # API 패널 유지

    def test_render_with_ui_tab_and_data_does_not_crash(self):
        _tap_run(self.ts, passed=2, failed=1, skip=1)
        resp = self.client.get("/?tab=ui")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "TabUi")

    # --- set_tab ---
    def test_set_tab_saves_ui_then_api_returns_204(self):
        resp = self.client.post(self.url, {"tab": "ui"})
        self.assertEqual(resp.status_code, 204)
        self.user.refresh_from_db()
        self.assertEqual(self.user.dashboard_tab, "ui")
        self.assertEqual(self.client.get("/").context["active_tab"], "ui")   # 다음 접속 기본 탭
        resp = self.client.post(self.url, {"tab": "api"})
        self.assertEqual(resp.status_code, 204)
        self.user.refresh_from_db()
        self.assertEqual(self.user.dashboard_tab, "api")

    def test_set_tab_invalid_or_missing_400_and_not_saved(self):
        self.user.dashboard_tab = "ui"
        self.user.save(update_fields=["dashboard_tab"])
        for data in ({"tab": "bogus"}, {"tab": ""}, {}, {"tab": "UI"}):
            resp = self.client.post(self.url, data)
            self.assertEqual(resp.status_code, 400, data)
        self.user.refresh_from_db()
        self.assertEqual(self.user.dashboard_tab, "ui")

    def test_set_tab_get_is_405(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_set_tab_unauthenticated_redirects_to_login(self):
        self.client.logout()
        resp = self.client.post(self.url, {"tab": "ui"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("login", resp.headers["Location"])

    def test_set_tab_allowed_for_viewer(self):
        viewer = get_user_model().objects.create_user(
            username="tabviewer", password="pw", role="viewer")
        self.client.force_login(viewer)
        resp = self.client.post(self.url, {"tab": "ui"})
        self.assertEqual(resp.status_code, 204)
        viewer.refresh_from_db()
        self.assertEqual(viewer.dashboard_tab, "ui")

    def test_set_tab_only_changes_own_user(self):
        other = _make_user("tabother")
        self.client.post(self.url, {"tab": "ui"})
        other.refresh_from_db()
        self.assertEqual(other.dashboard_tab, "api")


class TapRunListDateFilterTests(TestCase):
    """suites:tap_run_list ?date=YYYY-MM-DD (로컬 날짜, started_at 기준) — 대시보드 UI 일별 막대 드릴다운."""

    def setUp(self):
        self.user = _make_user("dateops")
        self.client.force_login(self.user)
        self.ts = TapSuite.objects.create(tap_id=7501, name="DateUi", case_count=1)
        self.today_run = _tap_run(self.ts, passed=1, offset_days=0)
        self.two_days = _tap_run(self.ts, passed=1, offset_days=2)
        self.url = reverse("suites:tap_run_list")

    def _pks(self, query):
        resp = self.client.get(self.url + query)
        self.assertEqual(resp.status_code, 200)
        return {r.pk for r in resp.context["tap_runs"]}

    def test_filters_by_local_date(self):
        d = timezone.localtime(self.two_days.started_at).date().isoformat()
        self.assertEqual(self._pks(f"?date={d}"), {self.two_days.pk})
        d0 = timezone.localtime(self.today_run.started_at).date().isoformat()
        self.assertEqual(self._pks(f"?date={d0}"), {self.today_run.pk})

    def test_date_without_runs_is_empty(self):
        d = (timezone.localtime(timezone.now()).date() - timedelta(days=9)).isoformat()
        self.assertEqual(self._pks(f"?date={d}"), set())

    def test_invalid_date_ignored(self):
        both = {self.today_run.pk, self.two_days.pk}
        for q in ("?date=garbage", "?date=2026-13-45", "?date="):
            self.assertEqual(self._pks(q), both, q)

    def test_local_midnight_boundary_uses_local_date(self):
        """UTC 기준 전날 15:30 = KST 당일 00:30 → 로컬 날짜(KST) 로 분류돼야 한다."""
        from datetime import datetime, timezone as dt_tz
        local_day = timezone.localtime(timezone.now()).date() - timedelta(days=4)
        # KST 00:30 of local_day == UTC 15:30 of the previous day
        utc_dt = datetime(local_day.year, local_day.month, local_day.day, 0, 30,
                          tzinfo=timezone.get_current_timezone())
        run = _tap_run(self.ts, passed=1)
        TapRun.objects.filter(pk=run.pk).update(started_at=utc_dt.astimezone(dt_tz.utc))
        self.assertIn(run.pk, self._pks(f"?date={local_day.isoformat()}"))
        prev = (local_day - timedelta(days=1)).isoformat()
        self.assertNotIn(run.pk, self._pks(f"?date={prev}"))


class CaseLevelTopCardsTests(TestCase):
    """상단 메트릭 카드는 Run/Job 이 아니라 **케이스(API=스텝) 단위** — 도넛과 같은 정의."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="cm_admin", password="pw", role="qpe_admin")
        self.client.login(username="cm_admin", password="pw")
        self.ts = TapSuite.objects.create(tap_id=7301, name="CaseCards", case_count=10)

    def test_case_metrics_pure_function(self):
        from apps.dashboard.views import _case_metrics
        m = _case_metrics({"pass": 90, "fail": 10}, {"pass": 90, "skip": 5},
                          ({"pass": 9, "fail": 1}, {"pass": 9, "skip": 2}), 3)
        self.assertEqual(m, {
            "pass_rate": 90.0, "passed_cases": 90, "failed_cases": 10, "skip_cases": 5,
            "judged_cases": 100, "total_cases": 105, "today_cases": 12, "running_count": 3})
        empty = _case_metrics({"pass": 0, "fail": 0}, {"pass": 0, "skip": 0},
                              ({"pass": 0, "fail": 0}, {"pass": 0, "skip": 0}), 0)
        self.assertEqual((empty["pass_rate"], empty["total_cases"]), (0.0, 0))

    def test_ui_cards_count_cases_not_runs_and_match_donut(self):
        _tap_run(self.ts, passed=90, failed=10, skip=4, failure=3)   # Run 1건, 케이스 100건
        _tap_run(self.ts, passed=50, failed=0)
        resp = self.client.get("/")
        m = resp.context["ui_case_metrics"]
        self.assertEqual((m["passed_cases"], m["failed_cases"], m["skip_cases"]), (140, 6, 4))
        self.assertEqual(m["judged_cases"], 146)
        self.assertEqual(m["total_cases"], 150)
        self.assertEqual(m["today_cases"], 150)
        self.assertEqual(m["pass_rate"], round(140 / 146 * 100, 1))
        dq = resp.context["dist_quality_ui"]
        self.assertEqual((dq["pass"], dq["fail"]), (m["passed_cases"], m["failed_cases"]))
        self.assertEqual(resp.context["ui_metrics"]["total_runs"], 2)   # Run 단위 수치는 별도로 유지

    def test_today_cases_excludes_older_runs(self):
        _tap_run(self.ts, passed=10, failed=2)
        _tap_run(self.ts, passed=100, failed=20, offset_days=3)
        m = self.client.get("/").context["ui_case_metrics"]
        self.assertEqual(m["today_cases"], 12)
        self.assertEqual(m["total_cases"], 132)

    def test_api_cards_do_not_include_ui_cases(self):
        _tap_run(self.ts, passed=500, failed=5)
        m = self.client.get("/").context["case_metrics"]
        self.assertEqual((m["total_cases"], m["today_cases"]), (0, 0))

    def test_render_labels_cases(self):
        resp = self.client.get("/")
        self.assertContains(resp, "14d Cases")
        self.assertContains(resp, "cases</div>")
        self.assertNotContains(resp, "14d Runs")


# ---------------------------------------------------------------------------
# 8: 일별 추이 / Suite 별 Pass Rate — 케이스(API=스텝, UI=케이스) 단위
# ---------------------------------------------------------------------------

def _set_started_local(run, local_date, hour=0, minute=30):
    """run.started_at 을 로컬(Asia/Seoul 등 현재 TZ) 날짜 ``local_date`` 의 hh:mm 으로 이동."""
    from datetime import datetime, timezone as dt_tz
    dt = datetime(local_date.year, local_date.month, local_date.day, hour, minute,
                  tzinfo=timezone.get_current_timezone())
    TestSuiteRun.objects.filter(pk=run.pk).update(
        started_at=dt.astimezone(dt_tz.utc), completed_at=dt.astimezone(dt_tz.utc) + timedelta(seconds=30))
    run.refresh_from_db()
    return run


class ComputeCaseSeriesTests(TestCase):
    """_compute_case_series — (daily, suite_stats) 가 도넛과 같은 스텝(케이스) 단위 정의."""

    def setUp(self):
        from apps.dashboard.views import _compute_case_series
        self._fn = _compute_case_series
        self.suite = _make_suite("CaseSeries", "cs/p")
        self.ops = _make_user("cs_ops")
        self.today = timezone.localtime(timezone.now()).date()

    def _series(self):
        return self._fn(timezone.now())

    def _today_bucket(self, daily):
        return daily[-1]

    # --- 스텝 단위 정의 ---
    def test_empty_db_14_buckets_zero_and_no_suites(self):
        daily, suites = self._series()
        self.assertEqual(len(daily), 14)
        self.assertTrue(all(d["pass"] == 0 and d["fail"] == 0 for d in daily))
        self.assertEqual(suites, [])

    def test_step_unit_pass_fail_not_job_unit(self):
        """Job 1건(실패 스텝 4 · 통과 스텝 2) → Run/Job 단위(fail 1)가 아니라 pass 2 / fail 4."""
        run = _completed_run(self.suite, failed_jobs=1)
        _add_step_job(run, self.suite, passes=2, fails=4)
        daily, suites = self._series()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (2, 4))
        s = suites[0]
        self.assertEqual((s["total"], s["pass"], s["fail"]), (6, 2, 4))
        self.assertEqual(s["pass_rate"], 33.3)

    def test_skip_verdict_steps_excluded_from_both(self):
        from apps.suites.models import JobRunFailedStep
        run = _completed_run(self.suite, failed_jobs=1)
        jr = _add_step_job(run, self.suite, passes=2, fails=4)
        JobRunFailedStep.apply(jr, [0, 1], "skip", self.ops)
        daily, suites = self._series()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (2, 2))
        self.assertEqual((suites[0]["total"], suites[0]["pass"], suites[0]["fail"]), (4, 2, 2))

    def test_all_steps_skip_leaves_only_pass(self):
        run = _completed_run(self.suite, failed_jobs=1)
        jr = _add_step_job(run, self.suite, passes=3, fails=2)
        jr.apply_job_verdict("skip", self.ops)
        daily, suites = self._series()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (3, 0))
        self.assertEqual(suites[0]["pass_rate"], 100.0)

    def test_blocked_not_counted(self):
        run = _completed_run(self.suite, failed_jobs=1)
        _add_step_job(run, self.suite, passes=1, fails=1, blocked=9)
        daily, _ = self._series()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (1, 1))

    def test_success_job_fail_lines_ignored(self):
        run = _completed_run(self.suite)
        _add_step_job(run, self.suite, status=TestSuiteJobRun.Status.SUCCESS, passes=4, fails=3)
        daily, _ = self._series()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (4, 0))

    # --- 통계 없는 Job / ABORTED (종전 Job 1건 규칙) ---
    def test_job_without_stat_legacy_one_job_rule(self):
        run = _completed_run(self.suite, failed_jobs=2)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.SUCCESS)                  # pass 1
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE)                  # fail 1
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE, verdict="skip")  # 제외
        daily, suites = self._series()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (1, 1))
        self.assertEqual(suites[0]["total"], 2)

    def test_aborted_only_failure_verdict_counts_fail(self):
        run = _completed_run(self.suite)
        # 스텝 통계가 있어도 ABORTED 는 통계 무시
        _add_step_job(run, self.suite, status=TestSuiteJobRun.Status.ABORTED, passes=5, fails=5)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.ABORTED, verdict="skip")
        daily, suites = self._series()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (0, 0))
        self.assertEqual(suites, [])                      # total 0 → Suite 제외
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.ABORTED, verdict="failure")
        daily, _ = self._series()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (0, 1))

    def test_step_and_legacy_jobs_sum_in_same_bucket(self):
        run = _completed_run(self.suite, failed_jobs=2)
        _add_step_job(run, self.suite, passes=2, fails=3)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.SUCCESS)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE)
        daily, suites = self._series()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (3, 4))
        self.assertEqual(suites[0]["total"], 7)

    # --- 필터 ---
    def test_older_than_window_and_non_completed_runs_excluded(self):
        old = _completed_run(self.suite, offset_days=15)
        _add_step_job(old, self.suite, passes=9, fails=9)
        running = _running_run(self.suite, offset_days=1)
        _add_step_job(running, self.suite, passes=9, fails=9)
        pending = _completed_run(self.suite, offset_days=1)
        TestSuiteRun.objects.filter(pk=pending.pk).update(status=TestSuiteRun.Status.PENDING)
        _add_step_job(pending, self.suite, passes=9, fails=9)
        daily, suites = self._series()
        self.assertEqual(sum(d["pass"] + d["fail"] for d in daily), 0)
        self.assertEqual(suites, [])

    # --- daily 버킷 ---
    def test_daily_14_buckets_oldest_to_newest_with_fields(self):
        daily, _ = self._series()
        self.assertEqual([d["date"] for d in daily],
                         [(self.today - timedelta(days=i)).isoformat() for i in range(13, -1, -1)])
        for d in daily:
            for key in ("label", "date", "pass", "fail"):
                self.assertIn(key, d)

    def test_daily_attribution_by_local_date_midnight_boundary(self):
        """KST 00:30(= UTC 전날 15:30) 시작 Run 은 로컬 날짜 버킷에 들어간다."""
        d = self.today - timedelta(days=4)
        run = _set_started_local(_completed_run(self.suite), d)
        _add_step_job(run, self.suite, passes=2, fails=1)
        daily, _ = self._series()
        by = {x["date"]: x for x in daily}
        self.assertEqual((by[d.isoformat()]["pass"], by[d.isoformat()]["fail"]), (2, 1))
        prev = by[(d - timedelta(days=1)).isoformat()]
        self.assertEqual((prev["pass"], prev["fail"]), (0, 0))

    def test_daily_buckets_split_across_days(self):
        r1 = _completed_run(self.suite, offset_days=2)
        _add_step_job(r1, self.suite, passes=3, fails=1)
        r0 = _completed_run(self.suite, offset_days=0)
        _add_step_job(r0, self.suite, status=TestSuiteJobRun.Status.SUCCESS, passes=5)
        daily, _ = self._series()
        by = {x["date"]: x for x in daily}
        d2 = by[(self.today - timedelta(days=2)).isoformat()]
        self.assertEqual((d2["pass"], d2["fail"]), (3, 1))
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (5, 0))

    # --- suite_stats ---
    def test_suite_stats_sorted_by_total_desc_and_fields(self):
        small = _make_suite("SmallSuite", "cs/small")
        run_s = _completed_run(small)
        _add_step_job(run_s, small, passes=1, fails=1)
        run_b = _completed_run(self.suite)
        _add_step_job(run_b, self.suite, passes=8, fails=2)
        _, suites = self._series()
        self.assertEqual([s["name"] for s in suites], ["CaseSeries", "SmallSuite"])
        big = suites[0]
        for key in ("suite_id", "name", "total", "pass", "fail", "pass_rate", "avg_duration_sec"):
            self.assertIn(key, big)
        self.assertEqual(big["suite_id"], str(self.suite.pk))
        self.assertEqual((big["total"], big["pass"], big["fail"], big["pass_rate"]), (10, 8, 2, 80.0))
        self.assertEqual(big["avg_duration_sec"], 30.0)
        self.assertEqual(suites[1]["pass_rate"], 50.0)

    def test_suite_stats_ordering_is_by_cases_not_runs(self):
        """Run 이 많아도 케이스 수가 적으면 뒤로."""
        many_runs = _make_suite("ManyRuns", "cs/many")
        for _ in range(3):
            _add_step_job(_completed_run(many_runs), many_runs,
                          status=TestSuiteJobRun.Status.SUCCESS, passes=1)
        few_runs = _make_suite("FewRuns", "cs/few")
        _add_step_job(_completed_run(few_runs), few_runs,
                      status=TestSuiteJobRun.Status.SUCCESS, passes=50)
        _, suites = self._series()
        self.assertEqual([s["name"] for s in suites], ["FewRuns", "ManyRuns"])

    def test_suite_stats_capped_at_10(self):
        for i in range(12):
            s = _make_suite(f"Cap{i}", f"cs/cap{i}")
            _add_step_job(_completed_run(s), s, status=TestSuiteJobRun.Status.SUCCESS, passes=i + 1)
        _, suites = self._series()
        self.assertEqual(len(suites), 10)
        totals = [s["total"] for s in suites]
        self.assertEqual(totals, sorted(totals, reverse=True))
        self.assertEqual(totals[0], 12)

    def test_suite_with_zero_cases_excluded(self):
        """Run 은 있지만 케이스(pass+fail) 0 인 Suite(전부 Skip 판정된 실패 + 통과 0) 는 제외."""
        run = _completed_run(self.suite, failed_jobs=1)
        jr = _add_step_job(run, self.suite, passes=0, fails=2)
        jr.apply_job_verdict("skip", self.ops)
        other = _make_suite("HasCases", "cs/has")
        _add_step_job(_completed_run(other), other, status=TestSuiteJobRun.Status.SUCCESS, passes=1)
        _, suites = self._series()
        self.assertEqual([s["name"] for s in suites], ["HasCases"])

    def test_suite_stats_window_is_14_days_daily_is_14_buckets(self):
        """오늘-14일 에 시작한 Run 은 suite_stats(14일 창) 엔 들어갈 수 있어도 daily 14버킷엔 없을 수 있다 — daily ⊂ suite 합."""
        run = _completed_run(self.suite, offset_days=13)
        _add_step_job(run, self.suite, passes=2, fails=2)
        daily, suites = self._series()
        self.assertEqual(sum(d["pass"] + d["fail"] for d in daily), 4)
        self.assertEqual(suites[0]["total"], 4)

    # --- 도넛과의 일치 ---
    def test_matches_donut_when_all_data_within_recent_days(self):
        from apps.suites.models import JobRunFailedStep
        other = _make_suite("OtherCS", "cs/other")
        r1 = _completed_run(self.suite, failed_jobs=1, offset_days=1)
        jr = _add_step_job(r1, self.suite, passes=3, fails=4, blocked=2)
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        _add_step_job(r1, self.suite, status=TestSuiteJobRun.Status.SUCCESS, passes=6)
        _add_job_run(r1, self.suite, status=TestSuiteJobRun.Status.FAILURE)                 # 레거시 fail
        _add_job_run(r1, self.suite, status=TestSuiteJobRun.Status.FAILURE, verdict="skip")  # 레거시 skip
        _add_job_run(r1, self.suite, status=TestSuiteJobRun.Status.SUCCESS)                  # 레거시 pass
        r2 = _completed_run(other, failed_jobs=1, offset_days=0)
        _add_step_job(r2, other, passes=1, fails=2)
        _add_step_job(r2, other, status=TestSuiteJobRun.Status.ABORTED, passes=4, fails=4, verdict="failure")
        _add_job_run(r2, other, status=TestSuiteJobRun.Status.ABORTED)                       # 미분류 → 0
        daily, suites = self._series()
        dq, _ = _compute_result_dist(timezone.now())
        self.assertEqual(sum(d["pass"] for d in daily), dq["pass"])
        self.assertEqual(sum(d["fail"] for d in daily), dq["fail"])
        self.assertEqual(sum(s["pass"] for s in suites), dq["pass"])
        self.assertEqual(sum(s["fail"] for s in suites), dq["fail"])

    def test_independent_of_tap_runs(self):
        ts = TapSuite.objects.create(tap_id=7601, name="CsUi", case_count=1)
        before = self._series()
        _tap_run(ts, passed=50, failed=5)
        self.assertEqual(self._series(), before)


class ComputeUiCaseSeriesTests(TestCase):
    """_compute_ui_run_stats 의 ui_daily / ui_suite_stats — 케이스 단위 (ui_metrics 는 Run 단위 유지)."""

    def setUp(self):
        self.ts = TapSuite.objects.create(tap_id=7611, name="UiCase", case_count=10)

    def _stats(self):
        return _compute_ui_run_stats(timezone.now())

    def test_daily_and_suite_count_cases(self):
        _tap_run(self.ts, passed=8, failed=2)
        _tap_run(self.ts, passed=5, failed=0)
        m, daily, suites = self._stats()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (13, 2))
        s = suites[0]
        self.assertEqual((s["total"], s["pass"], s["fail"], s["pass_rate"]), (15, 13, 2, 86.7))
        self.assertEqual(m["total_runs"], 2)               # Run 단위 수치는 그대로
        self.assertEqual(m["failed_count"], 1)

    def test_skip_judged_cases_excluded_from_fail(self):
        _tap_run(self.ts, passed=4, failed=5, skip=3, failure=1)   # 미분류 1
        _, daily, suites = self._stats()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (4, 2))
        self.assertEqual((suites[0]["total"], suites[0]["fail"]), (6, 2))

    def test_retried_origin_excluded_only_final_attempt(self):
        first = _tap_run(self.ts, passed=1, failed=9, attempt=1)
        _tap_run(self.ts, passed=7, failed=1, attempt=2, retry_origin=first)
        _, daily, suites = self._stats()
        self.assertEqual((daily[-1]["pass"], daily[-1]["fail"]), (7, 1))
        self.assertEqual((suites[0]["pass"], suites[0]["fail"]), (7, 1))

    def test_suite_with_zero_cases_excluded(self):
        _tap_run(self.ts, passed=0, failed=2, skip=2)        # 통과 0 · 실패 전부 Skip → 0건
        other = TapSuite.objects.create(tap_id=7612, name="UiHas", case_count=1)
        _tap_run(other, passed=1)
        _, _, suites = self._stats()
        self.assertEqual([s["name"] for s in suites], ["UiHas"])

    def test_suite_ordering_by_cases_not_runs(self):
        many = TapSuite.objects.create(tap_id=7613, name="UiMany", case_count=1)
        for _ in range(3):
            _tap_run(many, passed=1)
        _tap_run(self.ts, passed=40, failed=0)
        _, _, suites = self._stats()
        self.assertEqual([s["name"] for s in suites], ["UiCase", "UiMany"])

    def test_daily_sum_matches_ui_donut_within_recent_days(self):
        _tap_run(self.ts, passed=6, failed=4, skip=1, failure=2, offset_days=1)
        _tap_run(self.ts, passed=3, failed=0)
        _, daily, suites = self._stats()
        dq, _ = _compute_ui_result_dist(timezone.now())
        self.assertEqual(sum(d["pass"] for d in daily), dq["pass"])
        self.assertEqual(sum(d["fail"] for d in daily), dq["fail"])
        self.assertEqual(sum(s["pass"] for s in suites), dq["pass"])
        self.assertEqual(sum(s["fail"] for s in suites), dq["fail"])


class IndexCaseSeriesViewTests(TestCase):
    """index 컨텍스트 — daily/suite_stats 는 API 스텝 단위, ui_* 는 TAP 케이스 단위, 서로 섞이지 않음."""

    def setUp(self):
        self.user = _make_user("idx_cs")
        self.client.force_login(self.user)
        self.suite = _make_suite("IdxApi", "idx/p")
        self.ts = TapSuite.objects.create(tap_id=7621, name="IdxUi", case_count=1)

    def test_context_uses_step_unit_for_api_series(self):
        run = _completed_run(self.suite, failed_jobs=1)
        _add_step_job(run, self.suite, passes=2, fails=4)
        resp = self.client.get("/")
        self.assertEqual((resp.context["daily"][-1]["pass"], resp.context["daily"][-1]["fail"]), (2, 4))
        s = resp.context["suite_stats"][0]
        self.assertEqual((s["name"], s["total"], s["pass"], s["fail"]), ("IdxApi", 6, 2, 4))
        # 상단 카드 / 도넛과 같은 정의
        dq = resp.context["dist_quality_api"]
        self.assertEqual((dq["pass"], dq["fail"]), (2, 4))
        self.assertEqual(resp.context["case_metrics"]["failed_cases"], 4)
        self.assertEqual(resp.context["metrics"]["total_runs"], 1)    # Run 단위 metrics 는 별도 유지

    def test_api_and_ui_series_do_not_mix(self):
        run = _completed_run(self.suite)
        _add_step_job(run, self.suite, status=TestSuiteJobRun.Status.SUCCESS, passes=3)
        _tap_run(self.ts, passed=10, failed=5)
        resp = self.client.get("/")
        ctx = resp.context
        self.assertEqual((ctx["daily"][-1]["pass"], ctx["daily"][-1]["fail"]), (3, 0))
        self.assertEqual([s["name"] for s in ctx["suite_stats"]], ["IdxApi"])
        self.assertEqual((ctx["ui_daily"][-1]["pass"], ctx["ui_daily"][-1]["fail"]), (10, 5))
        self.assertEqual([s["name"] for s in ctx["ui_suite_stats"]], ["IdxUi"])
        self.assertEqual(ctx["case_metrics"]["total_cases"], 3)
        self.assertEqual(ctx["ui_case_metrics"]["total_cases"], 15)
        self.assertEqual(ctx["dist_quality_ui"]["pass"], 10)
        self.assertEqual(ctx["dist_quality_api"]["pass"], 3)

    def test_empty_db_renders(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context["daily"]), 14)
        self.assertEqual(resp.context["suite_stats"], [])


# ---------------------------------------------------------------------------
# 9: 상단 카드 링크 + tap_run_list?status=running
# ---------------------------------------------------------------------------

class DashboardCardLinksTests(TestCase):
    """14d Cases / 14d Failures / Running Now 카드는 해당 목록으로 가는 <a class="metric-card ... metric-link">."""

    def setUp(self):
        self.user = _make_user("card_links")
        self.client.force_login(self.user)

    def _html(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def _card_hrefs(self, html):
        import re
        return re.findall(r'<a class="metric-card [^"]*metric-link"\s+href="([^"]*)"', html)

    def test_six_card_links_present(self):
        hrefs = self._card_hrefs(self._html())
        run_list = reverse("suites:run_list")
        job_list = reverse("suites:job_run_list")
        tap_list = reverse("suites:tap_run_list")
        self.assertEqual(sorted(hrefs), sorted([
            run_list, f"{job_list}?result=failure", f"{run_list}?status=running",
            tap_list, f"{tap_list}?result=failure", f"{tap_list}?status=running",
        ]))

    def test_pass_rate_card_not_a_link(self):
        html = self._html()
        self.assertNotIn('class="metric-card card-pass metric-link"', html)
        self.assertIn('<div class="metric-card card-pass">', html)

    def test_link_targets_resolve_200(self):
        for url in (reverse("suites:run_list"), reverse("suites:run_list") + "?status=running",
                    reverse("suites:job_run_list") + "?result=failure",
                    reverse("suites:tap_run_list"), reverse("suites:tap_run_list") + "?result=failure",
                    reverse("suites:tap_run_list") + "?status=running"):
            self.assertEqual(self.client.get(url).status_code, 200, url)


class TapRunListRunningStatusTests(TestCase):
    """suites:tap_run_list ?status=running — 진행 중(queued/pending/running) Run 만, 14일·최종시도·result/date 무시, suite 필터 유효."""

    def setUp(self):
        self.user = _make_user("tap_running")
        self.client.force_login(self.user)
        self.ts = TapSuite.objects.create(tap_id=7631, name="RunA", case_count=1)
        self.ts2 = TapSuite.objects.create(tap_id=7632, name="RunB", case_count=1)
        self.url = reverse("suites:tap_run_list")

    def _get(self, **params):
        resp = self.client.get(self.url, params)
        self.assertEqual(resp.status_code, 200)
        return resp, {r.pk for r in resp.context["tap_runs"]}

    def test_only_active_runs_listed(self):
        running = _tap_run(self.ts, status=TapRun.Status.RUNNING)
        queued = _tap_run(self.ts, status=TapRun.Status.QUEUED)
        pending = _tap_run(self.ts2, status=TapRun.Status.PENDING)
        for st in (TapRun.Status.COMPLETED, TapRun.Status.STOPPED, TapRun.Status.ERROR):
            _tap_run(self.ts, passed=1, failed=1, status=st)
        resp, pks = self._get(status="running")
        self.assertEqual(pks, {running.pk, queued.pk, pending.pk})
        self.assertEqual(resp.context["f_status"], "running")
        self.assertContains(resp, "Running Now")

    def test_default_list_unchanged_and_f_status_empty(self):
        running = _tap_run(self.ts, status=TapRun.Status.RUNNING)
        done = _tap_run(self.ts, passed=1)
        resp, pks = self._get()
        self.assertEqual(resp.context["f_status"], "")
        self.assertEqual(pks, {done.pk})
        self.assertNotIn(running.pk, pks)
        self.assertNotContains(resp, "Running Now")

    def test_invalid_status_value_ignored(self):
        done = _tap_run(self.ts, passed=1)
        _tap_run(self.ts, status=TapRun.Status.RUNNING)
        resp, pks = self._get(status="bogus")
        self.assertEqual(resp.context["f_status"], "")
        self.assertEqual(pks, {done.pk})

    def test_ignores_14_day_window_and_final_attempt_rule(self):
        old = _tap_run(self.ts, status=TapRun.Status.RUNNING, offset_days=30)
        _, pks = self._get(status="running")
        self.assertEqual(pks, {old.pk})

    def test_result_and_date_filters_ignored(self):
        running = _tap_run(self.ts, status=TapRun.Status.RUNNING, offset_days=3)
        d = timezone.localtime(timezone.now()).date().isoformat()
        resp, pks = self._get(status="running", result="failure", date=d)
        self.assertEqual(pks, {running.pk})
        self.assertEqual(resp.context["f_result"], "")
        self.assertEqual(resp.context["f_date"], "")

    def test_suite_filter_still_applies(self):
        a = _tap_run(self.ts, status=TapRun.Status.RUNNING)
        b = _tap_run(self.ts2, status=TapRun.Status.RUNNING)
        _, pks = self._get(status="running", suite=str(self.ts.pk))
        self.assertEqual(pks, {a.pk})
        _, pks = self._get(status="running", suite="not-a-uuid")
        self.assertEqual(pks, {a.pk, b.pk})

    def test_active_row_shows_result_label_badge_not_pass(self):
        _tap_run(self.ts, status=TapRun.Status.RUNNING)
        _tap_run(self.ts2, status=TapRun.Status.QUEUED)
        resp, _ = self._get(status="running")
        self.assertContains(resp, "실행 중")
        self.assertContains(resp, "대기")
        self.assertNotContains(resp, "status-pass")

    def test_empty_running_list_renders(self):
        resp, pks = self._get(status="running")
        self.assertEqual(pks, set())


# ===========================================================================
# 10: Weekly 지표 (주간 실패 집계) — 주차 계산 / 집계 / 목록 / 권한 / 렌더
#
# 주 = 목요일 00:00 ~ 다음 목요일 00:00 직전(Asia/Seoul). 현재 시각은 ``timezone.now`` 를 mock 으로
# 고정해 주차가 실행 시점에 흔들리지 않게 한다. Run 시각은 UTC 로 저장해 KST 경계를 검증한다.
# ===========================================================================

import re
from datetime import date, datetime, timezone as _dt_utc
from zoneinfo import ZoneInfo

_KST = ZoneInfo("Asia/Seoul")


def _kst(y, m, d, h=0, mi=0, s=0):
    """KST 벽시계 시각을 UTC aware datetime 으로 (DB 저장 형태)."""
    return datetime(y, m, d, h, mi, s, tzinfo=_KST).astimezone(_dt_utc.utc)


# 2026-12-12(토) 14:00 KST → 현재 주 = 12/10(목) ~ 12/16(수), 오늘 이후(일~수)는 미집계
NOW_SAT = _kst(2026, 12, 12, 14)
# 2026-12-16(수) 15:00 KST → 현재 주의 마지막 날
NOW_WED = _kst(2026, 12, 16, 15)
CUR = date(2026, 12, 10)        # 현재 주 시작(목)
PREV = date(2026, 12, 3)        # 직전 주
NEXT = date(2026, 12, 17)       # 다음(미래) 주
XSS = "<script>alert(1)</script>"
XSS_ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"


def _api_run_at(suite, when, status=TestSuiteRun.Status.COMPLETED):
    return TestSuiteRun.objects.create(
        suite=suite, status=status, total_jobs=1, started_at=when,
        completed_at=when + timedelta(seconds=30) if status == TestSuiteRun.Status.COMPLETED else None)


def _api_fails(suite, when, *, fails, passes=0, skip=(), failure=(), reason="사유",
               status=TestSuiteRun.Status.COMPLETED, ops=None):
    """``when`` 에 시작한 Suite Run 1건 + 실패 스텝 ``fails`` 개짜리 Job. seq ``skip``/``failure`` 를 판정."""
    from apps.suites.models import JobRunFailedStep
    run = _api_run_at(suite, when, status)
    jr = _add_step_job(run, suite, passes=passes, fails=fails)
    ops = ops or _make_user("weekly_ops")
    if skip:
        JobRunFailedStep.apply(jr, list(skip), "skip", ops, reason=reason)
    if failure:
        JobRunFailedStep.apply(jr, list(failure), "failure", ops)
    return run, jr


def _ui_run_at(ts, when, *, passed=0, failed=0, skip=0, failure=0, status=TapRun.Status.COMPLETED,
               retry_origin=None, attempt=1):
    """``when`` 에 시작한 TapRun (판정 skip/failure 건수는 ``_tap_run`` 규칙: 실패 케이스 id 1001.. 순)."""
    run = _tap_run(ts, passed=passed, failed=failed, skip=skip, failure=failure, status=status,
                   retry_origin=retry_origin, attempt=attempt)
    TapRun.objects.filter(pk=run.pk).update(started_at=when, finished_at=when + timedelta(minutes=1))
    run.refresh_from_db()
    return run


class _WeeklyBase(TestCase):
    """공통: 로그인 + 시각 고정 GET 헬퍼."""

    role = "qpe_ops"

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username=f"wk_{self.role}", password="pw", role=self.role)
        self.client.force_login(self.user)
        self.suite = _make_suite("WkApi", "wk/p")
        self.ts = TapSuite.objects.create(tap_id=9101, name="WkUi", case_count=10)
        self.ops = _make_user("wk_triager")

    def get(self, name="dashboard:weekly", now=NOW_SAT, **params):
        with mock.patch("django.utils.timezone.now", return_value=now):
            return self.client.get(reverse(name), params)

    @staticmethod
    def _with_current_week(now, params):
        """기본 주차는 «마감된 최근 주» 로 바뀌었다 — 이 도우미를 쓰는 기존 테스트는 *현재 주(집계 중)* 를 보는 것이
        의도이므로 ``week`` 가 없으면 현재 주를 명시한다(기본 동작은 WeeklyDefaultWeekTests 가 따로 고정)."""
        if "week" not in params:
            from apps.dashboard import weekly as W
            params = dict(params, week=W.week_start_of(timezone.localtime(now).date()).isoformat())
        return params

    def weekly(self, now=NOW_SAT, **params):
        resp = self.get("dashboard:weekly", now=now, **self._with_current_week(now, params))
        self.assertEqual(resp.status_code, 200)
        return resp

    def items(self, now=NOW_SAT, **params):
        resp = self.get("dashboard:weekly_items", now=now, **self._with_current_week(now, params))
        self.assertEqual(resp.status_code, 200)
        return resp

    @staticmethod
    def day_map(resp):
        return {d["date"]: d for d in resp.context["days"]}


# ---------------------------------------------------------------------------
# ① 주차 계산
# ---------------------------------------------------------------------------

class WeeklyWeekMathTests(_WeeklyBase):

    def test_any_weekday_input_snaps_to_that_weeks_thursday(self):
        """목(당일)·금·토·일·월·화·수 어느 날을 넘겨도 그 주의 목요일(12/10)로 보정."""
        for day in range(10, 17):   # 12/10(목) ~ 12/16(수)
            resp = self.weekly(week=f"2026-12-{day}")
            self.assertEqual(resp.context["week"]["start"], CUR, f"week=2026-12-{day}")
            self.assertEqual(resp.context["week"]["end"], date(2026, 12, 16))

    def test_sunday_input_belongs_to_previous_thursday_not_next(self):
        """일요일(12/13)은 앞선 목요일(12/10) 주 — 다음 목요일(12/17)로 가지 않는다."""
        self.assertEqual(self.weekly(week="2026-12-13").context["week"]["start"], CUR)
        # 수요일(12/9)은 직전 주(12/3)
        self.assertEqual(self.weekly(week="2026-12-09").context["week"]["start"], PREV)

    def test_current_week_start_formula(self):
        """현재 주 시작 = today - ((weekday-3) % 7). 목 00:00:00 에 새 주, 수 23:59:59 는 이전 주."""
        cases = [
            (_kst(2026, 12, 10, 0, 0, 0), CUR),                # 목 00:00:00 → 새 주
            (_kst(2026, 12, 9, 23, 59, 59), PREV),             # 수 23:59:59 → 이전 주
            (_kst(2026, 12, 11, 8), CUR),                      # 금
            (_kst(2026, 12, 13, 8), CUR),                      # 일
            (_kst(2026, 12, 16, 23, 59, 59), CUR),             # 수 23:59:59 → 아직 같은 주
            (_kst(2026, 12, 17, 0, 0, 0), NEXT),               # 다음 목 00:00:00 → 넘어감
        ]
        for now, expected in cases:
            resp = self.weekly(now=now)
            w = resp.context["week"]
            self.assertEqual(w["start"], expected, f"now={now.astimezone(_KST)}")
            self.assertTrue(w["is_current"])
            self.assertFalse(w["is_future"])
            self.assertTrue(w["aggregated"])

    def test_current_week_boundary_uses_kst_not_utc(self):
        """UTC 수 15:00 은 KST 목 00:00 — UTC 날짜 기준이면 하루 늦게 주가 바뀐다(버그 재현용)."""
        now = datetime(2026, 12, 9, 15, 0, 0, tzinfo=_dt_utc.utc)   # = KST 12/10 00:00
        self.assertEqual(self.weekly(now=now).context["week"]["start"], CUR)
        now = datetime(2026, 12, 9, 14, 59, 59, tzinfo=_dt_utc.utc)  # = KST 12/9 23:59:59
        self.assertEqual(self.weekly(now=now).context["week"]["start"], PREV)

    def test_labels_nth_thursday_and_month_boundary(self):
        """라벨 = «YYYY년 M월 N주차», N = 그 달의 N번째 목요일(시작 목요일이 속한 달 기준)."""
        expected = {
            "2026-12-10": "2026년 12월 2주차",
            "2026-12-03": "2026년 12월 1주차",     # 12/3 = 12월 첫 목요일
            "2026-11-26": "2026년 11월 4주차",     # 11/26(목) 시작 — 12/2 까지 걸쳐도 11월
            "2026-12-31": "2026년 12월 5주차",
            "2027-01-07": "2027년 1월 1주차",
            "2026-11-05": "2026년 11월 1주차",
        }
        for week, label in expected.items():
            self.assertEqual(self.weekly(week=week).context["week"]["label"], label, week)

    def test_range_label(self):
        w = self.weekly(week="2026-12-10").context["week"]
        self.assertEqual(w["range_label"], "12/10(목) ~ 12/16(수)")
        w = self.weekly(week="2026-12-31").context["week"]
        self.assertEqual(w["range_label"], "12/31(목) ~ 1/6(수)")

    def test_invalid_or_missing_week_falls_back_to_latest_finished_week(self):
        """기본 화면 = 집계가 마감된 최근 주(현재 주는 «이번 주(집계 중)» 로만 본다)."""
        prev = CUR - timedelta(days=7)
        for bad in ("", "abc", "2026-13-40", "2026/12/10", "99999-01-01"):
            w = self.weekly(week=bad).context["week"]
            self.assertEqual(w["start"], prev, bad)
            self.assertFalse(w["is_current"], bad)
            self.assertTrue(w["aggregated"], bad)
        resp = self.get("dashboard:weekly")        # week 파라미터 자체가 없음(사이드바 링크)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["week"]["start"], prev)
        self.assertIsNone(resp.context["week"]["latest_url"])     # 이미 최근 마감 주 → 버튼 없음
        self.assertIn(f"week={CUR.isoformat()}", resp.context["week"]["current_url"])   # «이번 주(집계 중)» 버튼

    def test_days_order_thu_to_wed(self):
        days = self.weekly().context["days"]
        self.assertEqual([d["label"] for d in days], ["목", "금", "토", "일", "월", "화", "수"])
        self.assertEqual([d["date"] for d in days], [CUR + timedelta(days=i) for i in range(7)])
        self.assertEqual(days[0]["date_label"], "12/10")
        self.assertEqual(days[-1]["date_label"], "12/16")

    def test_prev_next_current_urls(self):
        w = self.weekly(week="2026-12-03", kind="ui").context["week"]
        self.assertIn("week=2026-11-26", w["prev_url"])
        self.assertIn("week=2026-12-10", w["next_url"])
        self.assertIn("kind=ui", w["prev_url"])
        self.assertIn("kind=ui", w["next_url"])
        self.assertTrue(w["current_url"])                    # 과거 주 → '이번 주' 버튼 있음
        self.assertIn("week=2026-12-10", w["current_url"])
        cur = self.weekly().context["week"]
        self.assertIsNone(cur["current_url"])                # 현재 주 → 버튼 없음
        self.assertIn("week=2026-12-03", cur["prev_url"])
        self.assertIn("week=2026-12-17", cur["next_url"])    # 미래 주도 이동은 가능(미집계 화면)

    def test_kind_default_follows_saved_tab_and_validates(self):
        self.assertEqual(self.weekly().context["kind"], "api")
        self.assertEqual(self.weekly(kind="ui").context["kind"], "ui")
        self.assertEqual(self.weekly(kind="bogus").context["kind"], "api")
        self.user.dashboard_tab = "ui"
        self.user.save(update_fields=["dashboard_tab"])
        self.assertEqual(self.weekly().context["kind"], "ui")
        self.assertEqual(self.weekly(kind="api").context["kind"], "api")   # 명시 kind 가 우선

    def test_tabs_switch_kind_and_keep_week(self):
        tabs = {t["key"]: t for t in self.weekly(week="2026-12-03", kind="api").context["tabs"]}
        self.assertEqual(set(tabs), {"api", "ui"})
        self.assertTrue(tabs["api"]["active"])
        self.assertFalse(tabs["ui"]["active"])
        self.assertIn("kind=ui", tabs["ui"]["url"])
        self.assertIn("week=2026-12-03", tabs["ui"]["url"])


# ---------------------------------------------------------------------------
# ② API 집계
# ---------------------------------------------------------------------------

class WeeklyApiAggregationTests(_WeeklyBase):

    def _seed(self):
        # 12/10(목): 실패 스텝 4 (skip 1 · failure 판정 1 · 미판정 2) + 실패 2(미판정) → 장애 5(판정 대기 4) / skip 1
        _api_fails(self.suite, _kst(2026, 12, 10, 10), fails=4, passes=3, skip=[0], failure=[1], ops=self.ops)
        _api_fails(self.suite, _kst(2026, 12, 10, 11), fails=2, passes=5, ops=self.ops)
        # 12/11(금): 전부 skip 3 → 장애 0 / skip 3
        _api_fails(self.suite, _kst(2026, 12, 11, 12), fails=3, skip=[0, 1, 2], ops=self.ops)
        # 제외 대상: RUNNING Run, 직전 주(12/9 23:59:59), 다음 주(12/17 00:00:00)
        _api_fails(self.suite, _kst(2026, 12, 12, 9), fails=9, status=TestSuiteRun.Status.RUNNING, ops=self.ops)
        _api_fails(self.suite, _kst(2026, 12, 9, 23, 59, 59), fails=7, ops=self.ops)
        _api_fails(self.suite, _kst(2026, 12, 17, 0, 0, 0), fails=6, ops=self.ops)

    def test_daily_failure_skip_total_and_pending(self):
        self._seed()
        resp = self.weekly(kind="api")
        dm = self.day_map(resp)
        self.assertEqual((dm[date(2026, 12, 10)]["failure"], dm[date(2026, 12, 10)]["skip"],
                          dm[date(2026, 12, 10)]["total"]), (5, 1, 6))
        self.assertEqual((dm[date(2026, 12, 11)]["failure"], dm[date(2026, 12, 11)]["skip"],
                          dm[date(2026, 12, 11)]["total"]), (0, 3, 3))
        self.assertEqual((dm[date(2026, 12, 12)]["failure"], dm[date(2026, 12, 12)]["skip"]), (0, 0))  # RUNNING 제외
        t = resp.context["totals"]
        self.assertEqual((t["failure"], t["skip"], t["total"]), (5, 4, 9))
        self.assertEqual(resp.context["pending_in_failure"], 4)    # 장애 5 중 미판정 4 (failure 판정 1 제외)

    def test_pending_counts_as_failure_not_dropped(self):
        """판정 대기(미분류) 실패도 장애에 포함 — 대시보드 «Failures» 와 같은 정의."""
        _api_fails(self.suite, _kst(2026, 12, 10, 10), fails=3, ops=self.ops)
        resp = self.weekly()
        self.assertEqual(resp.context["totals"]["failure"], 3)
        self.assertEqual(resp.context["totals"]["skip"], 0)
        self.assertEqual(resp.context["pending_in_failure"], 3)

    def test_out_of_range_and_non_completed_runs_excluded(self):
        self._seed()
        # 직전 주(12/3~12/9) 에는 12/9 23:59:59 의 7건만
        resp = self.weekly(week="2026-12-03")
        self.assertEqual(self.day_map(resp)[date(2026, 12, 9)]["failure"], 7)
        self.assertEqual(resp.context["totals"]["failure"], 7)
        self.assertEqual(resp.context["totals"]["skip"], 0)
        # 다음 주(12/17 ~)는 미래 — 12/17 00:00:00 의 6건도 보이지 않는다
        resp = self.weekly(week="2026-12-17")
        self.assertFalse(resp.context["week"]["aggregated"])
        self.assertIsNone(resp.context["totals"]["failure"])

    def test_pending_status_run_excluded(self):
        _api_fails(self.suite, _kst(2026, 12, 10, 10), fails=4, status=TestSuiteRun.Status.PENDING, ops=self.ops)
        self.assertEqual(self.weekly().context["totals"]["total"], 0)

    def test_boundary_thursday_midnight_starts_new_week(self):
        """KST 목 00:00:00 는 새 주, 수 23:59:59 는 이전 주 — UTC 저장 시각(수 15:00 / 14:59:59)으로 검증."""
        _api_fails(self.suite, _kst(2026, 12, 10, 0, 0, 0), fails=2, ops=self.ops)     # = UTC 12/9 15:00:00
        _api_fails(self.suite, _kst(2026, 12, 9, 23, 59, 59), fails=1, ops=self.ops)   # = UTC 12/9 14:59:59
        cur = self.weekly(now=NOW_WED, week="2026-12-10")
        self.assertEqual(self.day_map(cur)[CUR]["failure"], 2)
        self.assertEqual(cur.context["totals"]["failure"], 2)
        prev = self.weekly(now=NOW_WED, week="2026-12-03")
        self.assertEqual(self.day_map(prev)[date(2026, 12, 9)]["failure"], 1)
        self.assertEqual(prev.context["totals"]["failure"], 1)

    def test_last_second_of_week_belongs_to_wednesday(self):
        _api_fails(self.suite, _kst(2026, 12, 16, 23, 59, 59), fails=2, ops=self.ops)
        _api_fails(self.suite, _kst(2026, 12, 17, 0, 0, 0), fails=5, ops=self.ops)
        resp = self.weekly(now=NOW_WED)
        self.assertEqual(self.day_map(resp)[date(2026, 12, 16)]["failure"], 2)
        self.assertEqual(resp.context["totals"]["failure"], 2)

    def test_run_attributed_by_start_date_not_completion(self):
        """Run 시작일 귀속 — 12/9 23:50 에 시작해 12/10 에 끝난 Run 은 직전 주."""
        run, _ = _api_fails(self.suite, _kst(2026, 12, 9, 23, 50), fails=2, ops=self.ops)
        TestSuiteRun.objects.filter(pk=run.pk).update(completed_at=_kst(2026, 12, 10, 0, 20))
        self.assertEqual(self.weekly(now=NOW_WED, week="2026-12-10").context["totals"]["failure"], 0)
        self.assertEqual(self.weekly(now=NOW_WED, week="2026-12-03").context["totals"]["failure"], 2)

    def test_totals_equal_sum_of_days(self):
        self._seed()
        resp = self.weekly()
        days = [d for d in resp.context["days"] if d["failure"] is not None]
        t = resp.context["totals"]
        self.assertEqual(t["failure"], sum(d["failure"] for d in days))
        self.assertEqual(t["skip"], sum(d["skip"] for d in days))
        self.assertEqual(t["total"], t["failure"] + t["skip"])
        for d in days:
            self.assertEqual(d["total"], d["failure"] + d["skip"])

    def test_empty_db_zeros(self):
        resp = self.weekly(week="2026-12-03")
        t = resp.context["totals"]
        self.assertEqual((t["failure"], t["skip"], t["total"]), (0, 0, 0))
        self.assertEqual(resp.context["pending_in_failure"], 0)


# ---------------------------------------------------------------------------
# ③ UI 집계
# ---------------------------------------------------------------------------

class WeeklyUiAggregationTests(_WeeklyBase):

    def test_failed_minus_skip_with_pending(self):
        # 12/10: failed 5 = skip 1 + failure 1 + 미분류 3 → 장애 4(대기 3) / skip 1
        _ui_run_at(self.ts, _kst(2026, 12, 10, 9), passed=5, failed=5, skip=1, failure=1)
        # 12/11: failed 2 = skip 2 → 장애 0 / skip 2
        _ui_run_at(self.ts, _kst(2026, 12, 11, 9), passed=1, failed=2, skip=2)
        resp = self.weekly(kind="ui")
        dm = self.day_map(resp)
        self.assertEqual((dm[CUR]["failure"], dm[CUR]["skip"], dm[CUR]["total"]), (4, 1, 5))
        d11 = dm[date(2026, 12, 11)]
        self.assertEqual((d11["failure"], d11["skip"], d11["total"]), (0, 2, 2))
        t = resp.context["totals"]
        self.assertEqual((t["failure"], t["skip"], t["total"]), (4, 3, 7))
        # 미판정 3건 = 큐 대상 판정 대기 + 컷오프 이전 미판정. 12/10 은 UI 컷오프(12/14) 이전이라 전부 후자.
        self.assertEqual(resp.context["pending_in_failure"] + resp.context["legacy_in_failure"], 3)
        self.assertEqual((resp.context["pending_in_failure"], resp.context["legacy_in_failure"]), (0, 3))

    def test_retried_previous_attempt_excluded(self):
        """재시도된 이전 시도(`retries` 있는 run)는 제외 — 최종 시도만."""
        first = _ui_run_at(self.ts, _kst(2026, 12, 10, 9), passed=0, failed=4)
        _ui_run_at(self.ts, _kst(2026, 12, 10, 9, 30), passed=2, failed=1, retry_origin=first, attempt=2)
        resp = self.weekly(kind="ui")
        self.assertEqual(self.day_map(resp)[CUR]["failure"], 1)
        self.assertEqual(resp.context["totals"]["failure"], 1)

    def test_non_completed_statuses_excluded(self):
        for st in (TapRun.Status.RUNNING, TapRun.Status.ERROR, TapRun.Status.STOPPED,
                   TapRun.Status.QUEUED, TapRun.Status.PENDING):
            _ui_run_at(self.ts, _kst(2026, 12, 10, 9), failed=3, status=st)
        self.assertEqual(self.weekly(kind="ui").context["totals"]["total"], 0)

    def test_range_boundaries(self):
        _ui_run_at(self.ts, _kst(2026, 12, 10, 0, 0, 0), failed=2)        # 새 주 첫 순간
        _ui_run_at(self.ts, _kst(2026, 12, 9, 23, 59, 59), failed=3)      # 직전 주 마지막 순간
        _ui_run_at(self.ts, _kst(2026, 12, 17, 0, 0, 0), failed=4)        # 다음 주
        cur = self.weekly(now=NOW_WED, kind="ui", week="2026-12-10")
        self.assertEqual(cur.context["totals"]["failure"], 2)
        prev = self.weekly(now=NOW_WED, kind="ui", week="2026-12-03")
        self.assertEqual(prev.context["totals"]["failure"], 3)
        self.assertEqual(self.day_map(prev)[date(2026, 12, 9)]["failure"], 3)

    def test_api_and_ui_are_separate(self):
        _api_fails(self.suite, _kst(2026, 12, 10, 10), fails=2, ops=self.ops)
        _ui_run_at(self.ts, _kst(2026, 12, 10, 10), failed=5)
        self.assertEqual(self.weekly(kind="api").context["totals"]["failure"], 2)
        self.assertEqual(self.weekly(kind="ui").context["totals"]["failure"], 5)


# ---------------------------------------------------------------------------
# ④ 상태: 미래 주 / 현재 주 / 과거 주
# ---------------------------------------------------------------------------

class WeeklyWeekStateTests(_WeeklyBase):

    def test_future_week_is_not_aggregated(self):
        _api_fails(self.suite, _kst(2026, 12, 18, 10), fails=3, ops=self.ops)    # 미래 데이터가 있어도 숨김
        for kind in ("api", "ui"):
            resp = self.weekly(kind=kind, week="2026-12-17")
            w = resp.context["week"]
            self.assertTrue(w["is_future"], kind)
            self.assertFalse(w["is_current"], kind)
            self.assertFalse(w["aggregated"], kind)
            self.assertTrue(all(d["state"] == "future" for d in resp.context["days"]))
            for d in resp.context["days"]:
                for k in ("failure", "skip", "total"):
                    self.assertIsNone(d[k], (kind, k))
                self.assertFalse(d["failure_url"])
                self.assertFalse(d["skip_url"])
            t = resp.context["totals"]
            self.assertTrue(all(t[k] is None for k in ("failure", "skip", "total")))
            self.assertContains(resp, "미집계")

    def test_far_future_and_old_weeks_do_not_error(self):
        self.assertTrue(self.weekly(week="2030-06-06").context["week"]["is_future"])
        resp = self.weekly(week="2020-01-02")
        self.assertFalse(resp.context["week"]["is_future"])
        self.assertTrue(resp.context["week"]["aggregated"])

    def test_current_week_days_after_today_are_none(self):
        """현재 주: 오늘(토)까지 숫자, 일~수 는 None(미집계). 오늘은 'today'."""
        _api_fails(self.suite, _kst(2026, 12, 12, 9), fails=2, ops=self.ops)
        resp = self.weekly()
        days = resp.context["days"]
        self.assertEqual([d["state"] for d in days],
                         ["past", "past", "today", "future", "future", "future", "future"])
        for d in days[:3]:
            self.assertIsInstance(d["failure"], int)
            self.assertIsInstance(d["skip"], int)
        for d in days[3:]:
            self.assertIsNone(d["failure"])
            self.assertIsNone(d["skip"])
            self.assertIsNone(d["total"])
            self.assertFalse(d["failure_url"])
        self.assertEqual(days[2]["failure"], 2)                 # 오늘은 집계 중 — 숫자
        self.assertTrue(resp.context["week"]["aggregated"])
        t = resp.context["totals"]
        self.assertEqual(t["failure"], 2)                       # 합계는 오늘까지의 합 (None 아님)

    def test_current_week_on_wednesday_has_no_future_days(self):
        resp = self.weekly(now=NOW_WED)
        self.assertEqual([d["state"] for d in resp.context["days"]],
                         ["past"] * 6 + ["today"])

    def test_current_week_on_thursday_midnight_only_today(self):
        resp = self.weekly(now=_kst(2026, 12, 10, 0, 0, 0))
        self.assertEqual(resp.context["days"][0]["state"], "today")
        self.assertTrue(all(d["state"] == "future" for d in resp.context["days"][1:]))

    def test_past_week_zero_is_zero_without_links(self):
        resp = self.weekly(week="2026-12-03")
        for d in resp.context["days"]:
            self.assertEqual(d["state"], "past")
            self.assertEqual((d["failure"], d["skip"], d["total"]), (0, 0, 0))
            self.assertFalse(d["failure_url"])
            self.assertFalse(d["skip_url"])
        t = resp.context["totals"]
        self.assertEqual((t["failure"], t["skip"], t["total"]), (0, 0, 0))
        self.assertFalse(t["failure_url"])
        self.assertFalse(t["skip_url"])
        self.assertFalse(t["total_url"])

    def test_links_only_for_positive_counts(self):
        _api_fails(self.suite, _kst(2026, 12, 10, 10), fails=2, skip=[0], ops=self.ops)   # 장애 1 · skip 1
        _api_fails(self.suite, _kst(2026, 12, 11, 10), fails=1, ops=self.ops)             # 장애 1
        dm = self.day_map(self.weekly())
        d10, d11, d12 = dm[CUR], dm[date(2026, 12, 11)], dm[date(2026, 12, 12)]
        self.assertIn("day=2026-12-10", d10["failure_url"])
        self.assertIn("type=failure", d10["failure_url"])
        self.assertIn("day=2026-12-10", d10["skip_url"])
        self.assertIn("type=skip", d10["skip_url"])
        self.assertIn("day=2026-12-11", d11["failure_url"])
        self.assertFalse(d11["skip_url"])                       # skip 0 → 링크 없음
        self.assertFalse(d12["failure_url"])
        self.assertFalse(d12["skip_url"])
        t = self.weekly().context["totals"]
        self.assertTrue(t["failure_url"])
        self.assertTrue(t["skip_url"])
        self.assertTrue(t["total_url"])
        self.assertNotIn("day=", t["failure_url"])              # 주 합계 링크는 day 없이 주 전체


# ---------------------------------------------------------------------------
# ⑤ 대시보드(도넛/일별)와 같은 데이터에서 같은 건수
# ---------------------------------------------------------------------------

class WeeklyMatchesDashboardTests(_WeeklyBase):

    def test_api_matches_case_series_and_result_dist(self):
        from apps.dashboard.views import _compute_case_series
        _api_fails(self.suite, _kst(2026, 12, 10, 10), fails=4, passes=3, skip=[0, 1], failure=[2], ops=self.ops)
        _api_fails(self.suite, _kst(2026, 12, 11, 10), fails=2, passes=1, ops=self.ops)
        _api_fails(self.suite, _kst(2026, 12, 12, 9), fails=3, skip=[0], ops=self.ops)
        # 실패 스텝이 없는 성공 Job 도 섞는다
        run = _api_run_at(self.suite, _kst(2026, 12, 11, 15))
        _add_step_job(run, self.suite, status=TestSuiteJobRun.Status.SUCCESS, passes=6)

        daily, _ = _compute_case_series(NOW_SAT)
        dq, ds = _compute_result_dist(NOW_SAT)
        resp = self.weekly(kind="api")
        dm = self.day_map(resp)
        for b in daily:
            d = date.fromisoformat(b["date"])
            if d in dm and dm[d]["failure"] is not None:
                self.assertEqual(dm[d]["failure"], b["fail"], f"{d} 장애 건수가 대시보드 일별과 다름")
        t = resp.context["totals"]
        self.assertEqual(t["failure"], dq["fail"])
        self.assertEqual(t["skip"], ds["skip"])

    def test_legacy_job_without_step_stat_matches_dashboard(self):
        """콘솔 요약이 없는 실패 Job(종전 Job 1건 규칙)도 대시보드와 같이 장애 1건 / skip 판정은 skip 1건."""
        run = _api_run_at(self.suite, _kst(2026, 12, 10, 10))
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE)
        _add_job_run(run, self.suite, status=TestSuiteJobRun.Status.FAILURE, verdict="skip")
        dq, ds = _compute_result_dist(NOW_SAT)
        resp = self.weekly(kind="api")
        t = resp.context["totals"]
        self.assertEqual((dq["fail"], ds["skip"]), (1, 1))      # 전제: 대시보드 정의
        self.assertEqual((t["failure"], t["skip"]), (dq["fail"], ds["skip"]))

    def test_ui_matches_run_stats_and_result_dist(self):
        _ui_run_at(self.ts, _kst(2026, 12, 10, 9), passed=5, failed=5, skip=1, failure=1)
        _ui_run_at(self.ts, _kst(2026, 12, 11, 9), passed=2, failed=2, skip=2)
        first = _ui_run_at(self.ts, _kst(2026, 12, 12, 9), failed=4)
        _ui_run_at(self.ts, _kst(2026, 12, 12, 10), passed=1, failed=1, retry_origin=first, attempt=2)
        _ui_run_at(self.ts, _kst(2026, 12, 12, 11), failed=9, status=TapRun.Status.ERROR)

        _, ui_daily, _ = _compute_ui_run_stats(NOW_SAT)
        dq, ds = _compute_ui_result_dist(NOW_SAT)
        resp = self.weekly(kind="ui")
        dm = self.day_map(resp)
        for b in ui_daily:
            d = date.fromisoformat(b["date"])
            if d in dm and dm[d]["failure"] is not None:
                self.assertEqual(dm[d]["failure"], b["fail"], f"{d} 장애 건수가 대시보드 일별과 다름")
        t = resp.context["totals"]
        self.assertEqual(t["failure"], dq["fail"])
        self.assertEqual(t["skip"], ds["skip"])


# ---------------------------------------------------------------------------
# ⑥ weekly_items 목록
# ---------------------------------------------------------------------------

class WeeklyItemsTests(_WeeklyBase):

    def setUp(self):
        super().setUp()
        self.sb = _make_suite("WkApiB", "wk/b")
        # 12/10: 스텝 4 → seq0 skip(사유) · seq1 failure · seq2,3 판정 대기
        self.run_a, self.jr_a = _api_fails(
            self.suite, _kst(2026, 12, 10, 10), fails=4, skip=[0], failure=[1],
            reason="셀렉터 변경으로 인한 자동화 오류", ops=self.ops)
        # 12/11: 스텝 1 → 판정 대기
        self.run_b, self.jr_b = _api_fails(self.sb, _kst(2026, 12, 11, 10), fails=1, ops=self.ops)

    def rows(self, **params):
        resp = self.items(**{"kind": "api", "week": "2026-12-10", **params})
        return resp, resp.context["rows"]

    def test_all_rows_with_verdict_labels(self):
        resp, rows = self.rows()
        self.assertEqual(len(rows), 5)
        self.assertEqual(resp.context["type"], "all")
        self.assertIsNone(resp.context["day"])
        by = {}
        for r in rows:
            by.setdefault(r["verdict"], []).append(r)
        self.assertEqual({k: len(v) for k, v in by.items()}, {"failure": 1, "pending": 3, "skip": 1})
        self.assertEqual(by["failure"][0]["verdict_label"], "장애")
        self.assertEqual(by["pending"][0]["verdict_label"], "판정 대기")
        self.assertEqual(by["skip"][0]["verdict_label"], "Skip")
        self.assertEqual(resp.context["counts"]["total"], 5)

    def test_newest_run_first(self):
        _, rows = self.rows()
        self.assertEqual(rows[0]["suite_name"], "WkApiB")        # 12/11 이 12/10 보다 먼저
        whens = [r["when"] for r in rows]
        self.assertEqual(whens, sorted(whens, reverse=True))

    def test_skip_reason_exposed_only_for_skip(self):
        _, rows = self.rows()
        for r in rows:
            if r["verdict"] == "skip":
                self.assertEqual(r["reason"], "셀렉터 변경으로 인한 자동화 오류")
                self.assertEqual(r["triaged_by"], self.ops.username)
                self.assertIsNotNone(r["triaged_at"])
            else:
                self.assertFalse(r["reason"])
        resp = self.items(kind="api", week="2026-12-10", type="skip")
        self.assertContains(resp, "셀렉터 변경으로 인한 자동화 오류")

    def test_type_filter(self):
        resp, rows = self.rows(type="skip")
        self.assertEqual([r["verdict"] for r in rows], ["skip"])
        self.assertEqual(resp.context["type"], "skip")
        self.assertEqual(resp.context["counts"]["skip"], 1)
        resp, rows = self.rows(type="failure")                   # 장애 = failure 판정 + 판정 대기
        self.assertEqual(sorted(r["verdict"] for r in rows), ["failure", "pending", "pending", "pending"])
        self.assertEqual(resp.context["counts"]["failure"], 4)

    def test_day_filter(self):
        resp, rows = self.rows(day="2026-12-10")
        self.assertEqual(len(rows), 4)
        self.assertEqual(resp.context["day"], date(2026, 12, 10))
        resp, rows = self.rows(day="2026-12-11")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["verdict"], "pending")
        resp, rows = self.rows(day="2026-12-10", type="skip")
        self.assertEqual(len(rows), 1)
        resp, rows = self.rows(day="2026-12-12")                  # 데이터 없는 날 — 빈 목록, 에러 아님
        self.assertEqual(rows, [])
        self.assertEqual(resp.context["counts"]["total"], 0)

    def test_day_outside_week_or_malformed_is_ignored(self):
        for bad in ("2026-12-09", "2026-12-17", "abc", "2026-99-99", ""):
            resp, rows = self.rows(day=bad)
            self.assertIsNone(resp.context["day"], bad)
            self.assertEqual(len(rows), 5, bad)

    def test_bad_params_use_defaults(self):
        resp = self.items(kind="zzz", week="garbage", type="zzz", page="abc")
        self.assertEqual(resp.context["kind"], "api")
        self.assertEqual(resp.context["type"], "all")
        self.assertFalse(resp.context["week"]["is_current"])     # 잘못된 week → 마감된 최근 주
        self.assertEqual(resp.context["week"]["start"], CUR - timedelta(days=7))
        for page in ("0", "-3", "999", ""):
            self.assertEqual(self.get("dashboard:weekly_items", kind="api", week="2026-12-10",
                                      page=page).status_code, 200, page)

    def test_title_and_back_url(self):
        resp = self.items(kind="api", week="2026-12-10", type="failure", day="2026-12-10")
        title = resp.context["title"]
        for part in ("12월 2주차", "장애", "12/10(목)"):
            self.assertIn(part, title)
        self.assertIn("week=2026-12-10", resp.context["back_url"])
        self.assertIn("kind=api", resp.context["back_url"])
        self.assertIn(reverse("dashboard:weekly"), resp.context["back_url"])

    def test_detail_url_points_to_run(self):
        _, rows = self.rows()
        urls = {r["suite_name"]: r["detail_url"] for r in rows}
        self.assertTrue(all(urls.values()))
        a = urls["WkApi"]
        self.assertTrue(str(self.run_a.pk) in a or str(self.jr_a.pk) in a, a)
        self.assertFalse(any(r["tap_url"] for r in rows))        # API 행엔 TAP 링크 없음

    def test_future_week_shows_not_aggregated_and_no_rows(self):
        _api_fails(self.suite, _kst(2026, 12, 18, 10), fails=2, ops=self.ops)
        resp = self.items(kind="api", week="2026-12-17")
        self.assertTrue(resp.context["week"]["is_future"])
        self.assertFalse(resp.context["rows"])
        self.assertContains(resp, "미집계")

    def test_pagination_50_per_page(self):
        _api_fails(self.suite, _kst(2026, 12, 12, 9), fails=60, ops=self.ops)
        resp, rows = self.rows(day="2026-12-12")
        self.assertEqual(len(rows), 50)
        self.assertEqual(resp.context["counts"]["total"], 60)    # 헤더 요약은 페이지와 무관하게 전체
        resp2, rows2 = self.rows(day="2026-12-12", page="2")
        self.assertEqual(len(rows2), 10)
        self.assertEqual(resp2.context["counts"]["total"], 60)
        # 두 페이지가 겹치지 않고 합치면 60 건
        keys = [(r["detail_url"], r["target"]) for r in rows + rows2]
        self.assertEqual(len(set(keys)), 60)

    def test_pagination_beyond_last_page_does_not_error(self):
        resp, rows = self.rows(page="99")
        self.assertLessEqual(len(rows), 50)

    # --- UI ---
    def _ui_data(self):
        run = _ui_run_at(self.ts, _kst(2026, 12, 10, 9), passed=2, failed=4, skip=1, failure=1)
        run.set_cases([
            {"case_id": 1001, "title": "skip-case", "status": "failed"},
            {"case_id": 1002, "title": "failure-case", "status": "failed"},
            {"case_id": 1003, "title": "pending-case", "status": "failed",
             "tap_case_url": "http://tap/h/?session=1&case=1003"},
            {"case_id": 1004, "title": "pending-error-case", "status": "error"},
            {"case_id": 1005, "title": "passed-case", "status": "passed"},
        ])
        TapCaseTriage.objects.filter(run=run, case_id=1001).update(
            case_title="skip-case", reason="UI 로케이터 불안정", triaged_by=self.ops)
        TapCaseTriage.objects.filter(run=run, case_id=1002).update(case_title="failure-case", triaged_by=self.ops)
        return run

    def test_ui_rows_verdicts_titles_and_reason(self):
        run = self._ui_data()
        resp = self.items(kind="ui", week="2026-12-10")
        rows = resp.context["rows"]
        self.assertEqual(len(rows), 4)
        by_target = {r["target"]: r for r in rows}
        self.assertEqual(by_target["skip-case"]["verdict"], "skip")
        self.assertEqual(by_target["skip-case"]["reason"], "UI 로케이터 불안정")
        self.assertEqual(by_target["failure-case"]["verdict"], "failure")
        self.assertEqual(by_target["pending-case"]["verdict"], "pending")
        self.assertEqual(by_target["pending-error-case"]["verdict"], "pending")   # case status=error 도 실패 케이스
        self.assertNotIn("passed-case", by_target)
        self.assertTrue(by_target["pending-case"]["tap_url"])
        self.assertTrue(all(str(run.pk) in r["detail_url"] for r in rows))
        self.assertEqual(rows[0]["suite_name"], "WkUi")
        self.assertEqual(resp.context["counts"]["total"], 4)

    def test_ui_retried_previous_attempt_not_listed(self):
        first = _ui_run_at(self.ts, _kst(2026, 12, 10, 9), failed=2)
        first.set_cases([{"case_id": 1, "title": "old-attempt", "status": "failed"},
                         {"case_id": 2, "title": "old-attempt-2", "status": "failed"}])
        last = _ui_run_at(self.ts, _kst(2026, 12, 10, 9, 30), failed=1, retry_origin=first, attempt=2)
        last.set_cases([{"case_id": 1, "title": "final-attempt", "status": "failed"}])
        rows = self.items(kind="ui", week="2026-12-10").context["rows"]
        self.assertEqual([r["target"] for r in rows], ["final-attempt"])

    def test_ui_type_and_day_filters(self):
        self._ui_data()
        rows = self.items(kind="ui", week="2026-12-10", type="skip").context["rows"]
        self.assertEqual([r["verdict"] for r in rows], ["skip"])
        rows = self.items(kind="ui", week="2026-12-10", type="failure").context["rows"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(self.items(kind="ui", week="2026-12-10", day="2026-12-11").context["rows"]), 0)

    def test_ui_pending_case_json_only_read_for_needed_runs(self):
        """skip/failure 로 모두 판정된 run 은 케이스 JSON 이 없어도 목록이 만들어진다(JSON 의존 최소화)."""
        run = _ui_run_at(self.ts, _kst(2026, 12, 10, 9), failed=2, skip=1, failure=1)   # JSON 없음, 전부 판정
        TapCaseTriage.objects.filter(run=run).update(case_title="judged")
        rows = self.items(kind="ui", week="2026-12-10").context["rows"]
        self.assertEqual(sorted(r["verdict"] for r in rows), ["failure", "skip"])


# ---------------------------------------------------------------------------
# ⑦ 권한
# ---------------------------------------------------------------------------

class WeeklyAccessTests(TestCase):

    def _user(self, role):
        return get_user_model().objects.create_user(username=f"acc_{role}", password="pw", role=role)

    def test_anonymous_redirects_to_login(self):
        for name in ("dashboard:weekly", "dashboard:weekly_items"):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302, name)
            self.assertIn("/accounts/login", resp["Location"], name)

    def test_viewer_can_get_both_pages(self):
        """Viewer(조회 전용)도 대시보드를 보는 계정이면 Weekly 를 볼 수 있어야 한다 — 미들웨어 허용 prefix."""
        self.client.force_login(self._user("viewer"))
        for name in ("dashboard:weekly", "dashboard:weekly_items"):
            resp = self.client.get(reverse(name), {"kind": "ui"})
            self.assertEqual(resp.status_code, 200, f"{name}: viewer GET 이 막힘 → {resp.status_code} {resp.get('Location', '')}")

    def test_regular_user_can_get(self):
        for role in ("qpe_ops", "qpe_admin"):
            self.client.force_login(self._user(role))
            self.assertEqual(self.client.get(reverse("dashboard:weekly")).status_code, 200, role)
            self.assertEqual(self.client.get(reverse("dashboard:weekly_items")).status_code, 200, role)

    def test_post_is_not_accepted(self):
        for role in ("viewer", "qpe_ops"):
            self.client.force_login(self._user(role))
            for name in ("dashboard:weekly", "dashboard:weekly_items"):
                resp = self.client.post(reverse(name), {"kind": "api"})
                self.assertIn(resp.status_code, (302, 403, 405), f"{role} {name}")
                self.assertNotEqual(resp.status_code, 200, f"{role} {name}")

    def test_viewer_is_still_blocked_from_other_pages(self):
        """회귀: Weekly 허용이 다른 비허용 경로(예: Test Suites 설정)까지 열지 않는다."""
        self.client.force_login(self._user("viewer"))
        self.assertEqual(self.client.get(reverse("suites:suite_list")).status_code, 302)


# ---------------------------------------------------------------------------
# ⑧ ⑨ 렌더 / 링크 / 이스케이프
# ---------------------------------------------------------------------------

class WeeklyRenderTests(_WeeklyBase):

    def _day_links(self, html):
        return set(re.findall(r'href="[^"]*weekly/items/[^"]*day=(\d{4}-\d{2}-\d{2})', html))

    def test_empty_pages_render_for_both_kinds_and_states(self):
        for kind in ("api", "ui"):
            for week in ("2026-12-10", "2026-12-03", "2026-12-17"):
                resp = self.weekly(kind=kind, week=week)
                self.assertContains(resp, resp.context["week"]["label"])
                self.assertContains(resp, resp.context["week"]["range_label"])
                resp = self.items(kind=kind, week=week)
                self.assertEqual(resp.status_code, 200)

    def test_table_shows_headers_and_links_only_on_cells_with_items(self):
        _api_fails(self.suite, _kst(2026, 12, 10, 10), fails=3, skip=[0], ops=self.ops)
        _api_fails(self.suite, _kst(2026, 12, 12, 10), fails=2, skip=[0, 1], ops=self.ops)
        resp = self.weekly(kind="api")
        html = resp.content.decode()
        for label in ("목", "금", "토", "일", "월", "화", "수", "합계"):
            self.assertIn(label, html)
        self.assertEqual(self._day_links(html), {"2026-12-10", "2026-12-12"})   # 12/11(건수 0) 링크 없음
        self.assertIn(reverse("dashboard:weekly_items"), html)
        # 현재 주의 오늘 이후 칸(일~수 4일 x 3행)은 숫자 대신 «–»(wk-na) — 표(환경별 DEV/STG/PRD/기타)마다 12개.
        # 템플릿은 '미집계' 글자를 주 단위(미래 주)에만 쓴다
        # (환경 표마다 12개 + 그 안 브랜드 블록마다 12개 — 브랜드 분리 2026-12-21)
        blocks = len(resp.context["env_tables"]) + sum(len(t["brands"]) for t in resp.context["env_tables"])
        self.assertEqual(html.count('class="wk-na"'), 12 * blocks)
        self.assertNotContains(resp, "미집계")

    def test_pending_note_rendered(self):
        _api_fails(self.suite, _kst(2026, 12, 10, 10), fails=3, ops=self.ops)
        self.assertContains(self.weekly(), "판정 대기 3건")

    def test_past_zero_week_has_no_item_links(self):
        html = self.weekly(week="2026-12-03").content.decode()
        self.assertEqual(self._day_links(html), set())
        self.assertNotRegex(html, r'href="[^"]*weekly/items/')

    def test_future_week_has_no_item_links(self):
        html = self.weekly(week="2026-12-17").content.decode()
        self.assertNotRegex(html, r'href="[^"]*weekly/items/')
        self.assertIn("미집계", html)

    def test_cell_link_leads_to_matching_items_page(self):
        _api_fails(self.suite, _kst(2026, 12, 10, 10), fails=2, skip=[0], reason="사유X", ops=self.ops)
        d = self.day_map(self.weekly())[CUR]
        resp = self.client.get(d["skip_url"])
        self.assertEqual(resp.status_code, 200)
        with mock.patch("django.utils.timezone.now", return_value=NOW_SAT):
            resp = self.client.get(d["skip_url"])
            self.assertEqual([r["verdict"] for r in resp.context["rows"]], ["skip"])
            resp = self.client.get(d["failure_url"])
            self.assertEqual([r["verdict"] for r in resp.context["rows"]], ["pending"])

    def test_xss_in_reason_step_name_and_suite_name_is_escaped(self):
        suite = _make_suite(f"S{XSS}", "wk/x")
        run, jr = _api_fails(suite, _kst(2026, 12, 10, 10), fails=2, skip=[0], reason=XSS, ops=self.ops)
        from apps.suites.models import JobRunFailedStep
        JobRunFailedStep.objects.filter(job_run=jr, seq=1).update(name=XSS)
        JobRunFailedStep.objects.filter(job_run=jr, seq=0).update(name=f"img {XSS}")
        html = self.items(kind="api", week="2026-12-10").content.decode()
        self.assertNotIn(XSS, html)
        self.assertIn(XSS_ESCAPED, html)
        self.assertNotIn(XSS, self.weekly(kind="api").content.decode())

    def test_xss_in_ui_case_title_and_reason_is_escaped(self):
        run = _ui_run_at(self.ts, _kst(2026, 12, 10, 9), failed=2, skip=1)
        run.set_cases([{"case_id": 1001, "title": XSS, "status": "failed"},
                       {"case_id": 1002, "title": XSS, "status": "failed"}])
        TapCaseTriage.objects.filter(run=run, case_id=1001).update(reason=XSS, case_title=XSS)
        html = self.items(kind="ui", week="2026-12-10").content.decode()
        self.assertNotIn(XSS, html)
        self.assertIn(XSS_ESCAPED, html)

    def test_week_param_with_html_is_not_reflected(self):
        resp = self.weekly(week=XSS, kind=XSS)
        self.assertNotIn(XSS, resp.content.decode())
        resp = self.items(week=XSS, kind=XSS, type=XSS, day=XSS)
        self.assertNotIn(XSS, resp.content.decode())


class WeeklyDefaultWeekTests(_WeeklyBase):
    """Weekly 기본 화면 — 집계가 마감된 최근 주차(목요일이 되면 막 마감된 주가 기본)."""

    def test_wednesday_default_is_previous_week_and_nav_buttons(self):
        resp = self.get("dashboard:weekly", now=NOW_WED)              # 12/16(수): 현재 주 12/10 진행 중
        w = resp.context["week"]
        self.assertEqual(w["start"], CUR - timedelta(days=7))        # 12/3 주 = 12월 1주차
        self.assertFalse(w["is_current"])
        self.assertFalse(w["is_future"])
        self.assertIsNone(w["latest_url"])
        self.assertIn(f"week={CUR.isoformat()}", w["current_url"])
        self.assertContains(resp, "이번 주(집계 중)")
        self.assertNotContains(resp, "최근 마감 주차")

    def test_thursday_after_midnight_default_flips_to_just_finished_week(self):
        thu = _kst(2026, 12, 17, 0, 5)     # 12/17(목) 00:05 — 12/10 주 마감 직후
        w = self.get("dashboard:weekly", now=thu).context["week"]
        self.assertEqual(w["start"], CUR)                              # 12월 2주차(12/10~12/16)가 기본
        self.assertEqual(w["label"], "2026년 12월 2주차")
        self.assertFalse(w["is_current"])
        # 직전 수요일 23:59 까지는 아직 12/3 주가 기본
        wed = _kst(2026, 12, 16, 23, 59)
        self.assertEqual(self.get("dashboard:weekly", now=wed).context["week"]["start"], CUR - timedelta(days=7))

    def test_current_week_still_reachable_and_latest_button_appears(self):
        thu = _kst(2026, 12, 17, 9, 0)
        cur_start = CUR + timedelta(days=7)                            # 12/17 — 새 주(집계 중)
        resp = self.get("dashboard:weekly", now=thu, week=cur_start.isoformat())
        w = resp.context["week"]
        self.assertTrue(w["is_current"])
        self.assertIsNone(w["current_url"])
        self.assertIn(f"week={CUR.isoformat()}", w["latest_url"])      # «최근 마감 주차» 로 돌아가는 버튼
        self.assertContains(resp, "최근 마감 주차")
        self.assertContains(resp, "집계 중")

    def test_default_without_week_keeps_kind_and_tab_links(self):
        resp = self.get("dashboard:weekly", now=NOW_WED, kind="ui")
        urls = [t["url"] for t in resp.context["tabs"]]
        self.assertTrue(all(f"week={(CUR - timedelta(days=7)).isoformat()}" in u for u in urls))
        self.assertEqual(resp.context["kind"], "ui")
