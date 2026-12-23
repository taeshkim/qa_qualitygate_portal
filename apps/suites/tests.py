import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from apps.activitylog.models import ActivityLog
from apps.integrations.jenkins import JenkinsError
from apps.integrations.tapilot import TapError

from .diagnostics import analyze_console_output
from .models import TapRun, TapSuite, TestSuite, TestSuiteJob, TestSuiteJobRun, TestSuiteRun
from .services_sync import sync_api_suites
from .services_tap import (
    cancel_tap_run,
    poll_active_tap_runs,
    poll_tap_run,
    sync_tap_suites,
    trigger_tap_suite,
)
from .views import pick_idle_job


class _FakeJenkinsClient:
    """get_last_build_info 만 흉내내는 fake — behavior 로 job 별 상태 지정.

    behavior[path] ∈ {"idle","busy","404","error"}; 기본은 "idle".
    """

    def __init__(self, behavior):
        self.behavior = behavior

    def get_last_build_info(self, path):
        kind = self.behavior.get(path, "idle")
        if kind == "idle":
            return {"building": False}
        if kind == "busy":
            return {"building": True}
        if kind == "404":
            raise JenkinsError("no build", status=404)
        raise JenkinsError("connection failed")  # status=None → 검증 불가


class PickIdleJobTests(TestCase):
    """pick_idle_job — 검증된 idle worker 만 선택, 조회 실패는 실행하지 않음."""

    def setUp(self):
        self.suite = TestSuite.objects.create(name="S", jenkins_folder_path="f/p")
        self.j1 = TestSuiteJob.objects.create(
            suite=self.suite, job_name="w1", job_full_path="f/p/w1", order=0)
        self.j2 = TestSuiteJob.objects.create(
            suite=self.suite, job_name="w2", job_full_path="f/p/w2", order=1)
        self.j3 = TestSuiteJob.objects.create(
            suite=self.suite, job_name="w3", job_full_path="f/p/w3", order=2)

    def _jobs(self):
        return list(self.suite.jobs.order_by("order"))

    def _patch(self, behavior):
        return mock.patch.object(
            self.suite, "get_jenkins_client",
            return_value=_FakeJenkinsClient(behavior),
        )

    def test_returns_first_idle(self):
        with self._patch({"f/p/w1": "idle"}):
            self.assertEqual(pick_idle_job(self.suite, self._jobs()), self.j1)

    def test_skips_busy_returns_next_idle(self):
        with self._patch({"f/p/w1": "busy", "f/p/w2": "idle"}):
            self.assertEqual(pick_idle_job(self.suite, self._jobs()), self.j2)

    def test_never_built_404_counts_as_idle(self):
        with self._patch({"f/p/w1": "busy", "f/p/w2": "404"}):
            self.assertEqual(pick_idle_job(self.suite, self._jobs()), self.j2)

    def test_all_busy_returns_none(self):
        with self._patch({"f/p/w1": "busy", "f/p/w2": "busy", "f/p/w3": "busy"}):
            self.assertIsNone(pick_idle_job(self.suite, self._jobs()))

    def test_unverifiable_error_is_not_run(self):
        # 조회 실패(상태 확인 불가)는 idle 로 보지 않고 건너뜀 → 전부 실패면 None.
        with self._patch({"f/p/w1": "error", "f/p/w2": "error", "f/p/w3": "error"}):
            self.assertIsNone(pick_idle_job(self.suite, self._jobs()))

    def test_busy_then_error_then_idle(self):
        with self._patch({"f/p/w1": "busy", "f/p/w2": "error", "f/p/w3": "idle"}):
            self.assertEqual(pick_idle_job(self.suite, self._jobs()), self.j3)


class SuiteRunListViewTests(TestCase):
    """단독 Test Suite Run 전용 '최근 실행' 뷰 — 노출/필터 회귀 방지."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="ops", password="pw", role="qpe_ops")
        self.client.force_login(self.user)
        self.suite_a = TestSuite.objects.create(name="Suite-Alpha", jenkins_folder_path="a/p")
        self.suite_b = TestSuite.objects.create(name="Suite-Bravo", jenkins_folder_path="b/p")
        # 단독(API/UI) — triggered_by 있음
        self.manual = TestSuiteRun.objects.create(
            suite=self.suite_a, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, passed_jobs=1, started_at=timezone.now(),
            completed_at=timezone.now(), triggered_by=self.user)
        # 스케줄/자동 — triggered_by 없음
        self.scheduled = TestSuiteRun.objects.create(
            suite=self.suite_b, status=TestSuiteRun.Status.RUNNING,
            total_jobs=5, started_at=timezone.now())

    def test_list_shows_both_runs(self):
        resp = self.client.get("/suites/runs/")
        self.assertEqual(resp.status_code, 200)
        runs = list(resp.context["runs"])
        self.assertIn(self.manual, runs)
        self.assertIn(self.scheduled, runs)
        self.assertContains(resp, "Suite-Alpha")
        self.assertContains(resp, "Suite-Bravo")

    def test_filter_source_manual(self):
        resp = self.client.get("/suites/runs/?source=manual")
        runs = list(resp.context["runs"])
        self.assertIn(self.manual, runs)
        self.assertNotIn(self.scheduled, runs)

    def test_filter_source_scheduled(self):
        resp = self.client.get("/suites/runs/?source=scheduled")
        runs = list(resp.context["runs"])
        self.assertIn(self.scheduled, runs)
        self.assertNotIn(self.manual, runs)

    def test_filter_by_suite(self):
        resp = self.client.get(f"/suites/runs/?suite={self.suite_a.pk}")
        self.assertEqual(list(resp.context["runs"]), [self.manual])

    def test_invalid_suite_uuid_does_not_500(self):
        # 비-UUID suite 필터가 와도 500 이 아니라 200 (필터 무시).
        resp = self.client.get("/suites/runs/?suite=not-a-uuid")
        self.assertEqual(resp.status_code, 200)

    def test_orders_by_last_activity_not_started_at(self):
        """먼저 시작했지만 늦게 완료된 run(long-running FAIL)이 나중에 시작해 일찍
        끝난 run 보다 위에 나와야 한다 — Slack 알림(완료 시점)과 목록 순서 일치."""
        from datetime import timedelta
        base = timezone.now() - timedelta(hours=5)
        # A: 먼저 시작(base) + 늦게 완료(+3h) — 뒤늦게 완료된 실패
        run_a = TestSuiteRun.objects.create(
            suite=self.suite_a, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, failed_jobs=1, started_at=base,
            completed_at=base + timedelta(hours=3), triggered_by=self.user)
        # B: 나중에 시작(+1h) + 일찍 완료(+1h5m)
        run_b = TestSuiteRun.objects.create(
            suite=self.suite_b, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, failed_jobs=0, started_at=base + timedelta(hours=1),
            completed_at=base + timedelta(hours=1, minutes=5), triggered_by=self.user)
        runs = list(self.client.get("/suites/runs/").context["runs"])
        self.assertLess(runs.index(run_a), runs.index(run_b),
                        "늦게 완료된 A(FAIL)가 B보다 위에 있어야 함")

    def test_filter_by_date(self):
        # 대시보드 일별 막대 드릴다운 — started_at 로컬 날짜로 필터.
        today = timezone.localtime(self.manual.started_at).date().isoformat()
        resp = self.client.get("/suites/runs/", {"date": today})
        self.assertIn(self.manual, list(resp.context["runs"]))
        resp2 = self.client.get("/suites/runs/", {"date": "2020-01-01"})
        self.assertNotIn(self.manual, list(resp2.context["runs"]))

    def test_filter_by_invalid_date_ignored(self):
        resp = self.client.get("/suites/runs/", {"date": "not-a-date"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["f_date"], "")


class TriggerSingleIdleRunTests(TestCase):
    """_trigger_single_idle_run — 이미 진행 중인 worker 는 후보에서 제외(HIGH-3)."""

    def setUp(self):
        from . import services as _services
        self.services = _services
        User = get_user_model()
        self.user = User.objects.create_user(username="ops", password="pw", role="qpe_ops")
        self.suite = TestSuite.objects.create(name="S", jenkins_folder_path="f/p")
        self.j1 = TestSuiteJob.objects.create(
            suite=self.suite, job_name="w1", job_full_path="f/p/w1", order=0)
        self.j2 = TestSuiteJob.objects.create(
            suite=self.suite, job_name="w2", job_full_path="f/p/w2", order=1)

    def test_active_worker_excluded_from_candidates(self):
        # j1 이 진행 중인 SuiteRun 에 active job_run 으로 잡혀 있으면 후보에서 빠진다.
        running = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.RUNNING,
            total_jobs=1, started_at=timezone.now())
        TestSuiteJobRun.objects.create(
            suite_run=running, job=self.j1, status=TestSuiteJobRun.Status.RUNNING)

        with mock.patch(
            "apps.suites.views.pick_idle_job",
            side_effect=lambda s, cands: cands[0] if cands else None,
        ), mock.patch("apps.suites.views._try_trigger_next", return_value=False):
            run = self.services.trigger_suite_run(suite=self.suite, user=self.user)

        # 후보는 [j2] 뿐 → j2 로 Run 생성, total_jobs=1.
        self.assertEqual(run.total_jobs, 1)
        self.assertEqual(run.job_runs.first().job_id, self.j2.id)

    def test_all_workers_busy_raises_409_without_creating_run(self):
        # 모든 worker 가 진행 중 → 후보 0개 → 409, Run 생성 안 함.
        running = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.RUNNING,
            total_jobs=2, started_at=timezone.now())
        for j in (self.j1, self.j2):
            TestSuiteJobRun.objects.create(
                suite_run=running, job=j, status=TestSuiteJobRun.Status.RUNNING)

        before = TestSuiteRun.objects.count()
        with mock.patch("apps.suites.views._try_trigger_next", return_value=False):
            with self.assertRaises(self.services.SuiteRunError) as ctx:
                self.services.trigger_suite_run(suite=self.suite, user=self.user)
        self.assertEqual(ctx.exception.code, "all_workers_busy")
        self.assertEqual(ctx.exception.http_status, 409)
        # 새 Run 은 만들어지지 않았다.
        self.assertEqual(TestSuiteRun.objects.count(), before)


# =============================================
# 재시도 (retry_count / retry_limit) 테스트
# =============================================

class _StatefulFakeJenkins:
    """여러 빌드 결과를 순차로 돌려주는 stateful fake Jenkins Client.

    results: [("SUCCESS"|"FAILURE"|"ABORTED"), ...]  — 폴링마다 순서대로 사용.
    마지막 결과 이후는 마지막 값을 반복.
    get_build_info 는 단일 잡(build_number=1) 기준으로만 사용한다고 가정.
    """

    def __init__(self, results):
        self._results = list(results)
        self._call_count = 0  # get_build_info 호출 횟수

    def get_last_build_info(self, path):
        return {"building": False}

    def get_build_info(self, path, build_number):
        idx = min(self._call_count, len(self._results) - 1)
        result = self._results[idx]
        self._call_count += 1
        return {"building": False, "result": result, "url": f"http://j/{build_number}", "duration": 1000}

    def get_build_stages(self, path, build_number):
        return []

    def get_console_output(self, path, build_number):
        return "console-log"

    def trigger_build(self, path, parameters=None):
        return {"build_number": 1}

    def trigger_job(self, path, gwt_token=None):
        return self.trigger_build(path)


def _make_suite_run(suite, retry_limit, n_jobs=1):
    """suite_run + n_jobs 개의 QUEUED job_run 을 만들어 반환."""
    from django.utils import timezone
    suite_run = TestSuiteRun.objects.create(
        suite=suite,
        status=TestSuiteRun.Status.RUNNING,
        total_jobs=n_jobs,
        retry_limit=retry_limit,
        started_at=timezone.now(),
    )
    jobs = list(suite.jobs.order_by("order")[:n_jobs])
    for job in jobs:
        TestSuiteJobRun.objects.create(
            suite_run=suite_run,
            job=job,
            status=TestSuiteJobRun.Status.QUEUED,
            jenkins_build_number=1,
        )
    return suite_run


class PollRunStatusRetryTests(TestCase):
    """`_poll_run_status` 재시도 로직 회귀 테스트.

    `send_suite_run_event_async` 는 데몬 스레드에서 DB 락을 유발할 수 있으므로 전부 mock.
    Jenkins Client 는 stateful fake 로 교체해 실제 네트워크 호출 없이 결과를 시뮬레이션.
    """

    def setUp(self):
        from .views import _poll_run_status
        self._poll = _poll_run_status
        self.suite = TestSuite.objects.create(
            name="RetryTestSuite", jenkins_folder_path="r/p")
        # 이 테스트는 재시도 로직만 검증 — 실행 지연 throttle 과 무관하게 즉시 재트리거
        # 되도록 delay=0(throttle off). throttle 동작은 별도 ClaimTriggerSlotTests 등에서.
        self.job = TestSuiteJob.objects.create(
            suite=self.suite, job_name="w1", job_full_path="r/p/w1", order=0,
            trigger_delay_seconds=0)

    def _patch(self, results):
        """stateful fake Jenkins 를 TestSuite 클래스 레벨로 패치해 모든 인스턴스에 적용."""
        fake = _StatefulFakeJenkins(results)
        return mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake)

    # -----------------------------------------------------------
    # (1) retry_limit=1: FAILURE 1회 → COMPLETED, failed_jobs=1, attempt=1
    # -----------------------------------------------------------
    def test_retry_limit_1_failure_once_completes(self):
        suite_run = _make_suite_run(self.suite, retry_limit=1)
        with (
            self._patch(["FAILURE"]),
            mock.patch("apps.suites.views.send_suite_run_event_async"),
        ):
            self._poll(suite_run)
        suite_run.refresh_from_db()
        self.assertEqual(suite_run.status, TestSuiteRun.Status.COMPLETED)
        self.assertEqual(suite_run.failed_jobs, 1)
        job_run = suite_run.job_runs.first()
        self.assertEqual(job_run.attempt, 1)
        self.assertEqual(job_run.status, TestSuiteJobRun.Status.FAILURE)

    # -----------------------------------------------------------
    # (2) retry_limit=3: FAIL→FAIL→PASS → COMPLETED, passed=1, failed=0, attempt=3
    # -----------------------------------------------------------
    def test_retry_limit_3_fail_fail_pass(self):
        suite_run = _make_suite_run(self.suite, retry_limit=3)
        fake = _StatefulFakeJenkins(["FAILURE", "FAILURE", "SUCCESS"])
        with (
            mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake),
            mock.patch("apps.suites.views.send_suite_run_event_async"),
        ):
            # 1차 폴링: FAILURE → PENDING(attempt=2), retried=True → _try_trigger_next
            self._poll(suite_run)
            suite_run.refresh_from_db()
            # 아직 RUNNING (재시도 중)
            self.assertEqual(suite_run.status, TestSuiteRun.Status.RUNNING)
            self.assertEqual(suite_run.failed_jobs, 0)

            # job_run 을 다시 QUEUED 로 올리기 (실제 _try_trigger_next 가 하는 일을 수동 반영)
            jr = suite_run.job_runs.first()
            jr.refresh_from_db()
            if jr.status == TestSuiteJobRun.Status.PENDING:
                jr.status = TestSuiteJobRun.Status.QUEUED
                jr.jenkins_build_number = 1
                jr.save()

            # 2차 폴링: FAILURE → PENDING(attempt=3), retried=True → _try_trigger_next
            self._poll(suite_run)
            suite_run.refresh_from_db()
            self.assertEqual(suite_run.status, TestSuiteRun.Status.RUNNING)
            self.assertEqual(suite_run.failed_jobs, 0)

            jr.refresh_from_db()
            if jr.status == TestSuiteJobRun.Status.PENDING:
                jr.status = TestSuiteJobRun.Status.QUEUED
                jr.jenkins_build_number = 1
                jr.save()

            # 3차 폴링: SUCCESS → COMPLETED, passed=1
            self._poll(suite_run)
            suite_run.refresh_from_db()

        self.assertEqual(suite_run.status, TestSuiteRun.Status.COMPLETED)
        self.assertEqual(suite_run.passed_jobs, 1)
        self.assertEqual(suite_run.failed_jobs, 0)
        jr.refresh_from_db()
        self.assertEqual(jr.attempt, 3)

    # -----------------------------------------------------------
    # (3) retry_limit=3: FAIL×3 → COMPLETED, failed=1, attempt=3
    # -----------------------------------------------------------
    def test_retry_limit_3_fail_three_times(self):
        suite_run = _make_suite_run(self.suite, retry_limit=3)
        fake = _StatefulFakeJenkins(["FAILURE", "FAILURE", "FAILURE"])
        with (
            mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake),
            mock.patch("apps.suites.views.send_suite_run_event_async"),
        ):
            # 1차 폴링: FAILURE → PENDING(attempt=2)
            self._poll(suite_run)
            jr = suite_run.job_runs.first()
            jr.refresh_from_db()
            if jr.status == TestSuiteJobRun.Status.PENDING:
                jr.status = TestSuiteJobRun.Status.QUEUED
                jr.jenkins_build_number = 1
                jr.save()

            # 2차 폴링: FAILURE → PENDING(attempt=3)
            self._poll(suite_run)
            jr.refresh_from_db()
            if jr.status == TestSuiteJobRun.Status.PENDING:
                jr.status = TestSuiteJobRun.Status.QUEUED
                jr.jenkins_build_number = 1
                jr.save()

            # 3차 폴링: FAILURE, attempt==retry_limit → COMPLETED, failed=1
            self._poll(suite_run)
            suite_run.refresh_from_db()

        self.assertEqual(suite_run.status, TestSuiteRun.Status.COMPLETED)
        self.assertEqual(suite_run.failed_jobs, 1)
        jr.refresh_from_db()
        self.assertEqual(jr.attempt, 3)
        self.assertEqual(jr.status, TestSuiteJobRun.Status.FAILURE)

    # -----------------------------------------------------------
    # (4) retry_limit=2: 첫판 SUCCESS → passed=1, attempt=1 (재시도 없음)
    # -----------------------------------------------------------
    def test_retry_limit_2_first_success_no_retry(self):
        suite_run = _make_suite_run(self.suite, retry_limit=2)
        with (
            self._patch(["SUCCESS"]),
            mock.patch("apps.suites.views.send_suite_run_event_async"),
        ):
            self._poll(suite_run)
        suite_run.refresh_from_db()
        self.assertEqual(suite_run.status, TestSuiteRun.Status.COMPLETED)
        self.assertEqual(suite_run.passed_jobs, 1)
        self.assertEqual(suite_run.failed_jobs, 0)
        jr = suite_run.job_runs.first()
        self.assertEqual(jr.attempt, 1)

    # -----------------------------------------------------------
    # (5) ABORTED 는 재시도 안 함 (retry_limit=3 이어도 즉시 집계)
    # -----------------------------------------------------------
    def test_aborted_does_not_retry(self):
        suite_run = _make_suite_run(self.suite, retry_limit=3)
        with (
            self._patch(["ABORTED"]),
            mock.patch("apps.suites.views.send_suite_run_event_async"),
        ):
            self._poll(suite_run)
        suite_run.refresh_from_db()
        self.assertEqual(suite_run.status, TestSuiteRun.Status.COMPLETED)
        # ABORTED 는 failed_jobs 에 집계
        self.assertEqual(suite_run.failed_jobs, 1)
        jr = suite_run.job_runs.first()
        # attempt 는 1 그대로
        self.assertEqual(jr.attempt, 1)
        self.assertEqual(jr.status, TestSuiteJobRun.Status.ABORTED)

    # -----------------------------------------------------------
    # (6) 결함#2 회귀: 재시도 reset 시 jenkins_build_url 이 "" 로 초기화
    # -----------------------------------------------------------
    def test_retry_resets_jenkins_build_url(self):
        """FAILURE 재시도 전환 시 jenkins_build_url 이 빈 문자열로 초기화된다 (결함#2 회귀).

        재시도 전 job_run 에 jenkins_build_url="http://old/build/1" 을 세팅해두고,
        폴링 후 PENDING 저장 → _try_trigger_next 가 QUEUED 로 전환하더라도
        jenkins_build_url 은 "" 그대로여야 한다.
        (_try_trigger_next trigger_build 성공 경로의 update_fields 에 jenkins_build_url 이 없으므로
        PENDING 단계에서 "" 로 저장된 값이 유지된다.)

        retry_limit=2 → FAILURE 1번째에서 재시도 전환이 일어난다.
        """
        suite_run = _make_suite_run(self.suite, retry_limit=2)
        jr = suite_run.job_runs.first()
        # 직전 실패 빌드 URL 을 의도적으로 채워둔다
        jr.jenkins_build_url = "http://old/build/1"
        jr.save()

        with (
            self._patch(["FAILURE"]),
            mock.patch("apps.suites.views.send_suite_run_event_async"),
        ):
            self._poll(suite_run)

        jr.refresh_from_db()
        # _try_trigger_next 가 QUEUED 로 바꿨을 수 있으므로 PENDING or QUEUED 허용
        self.assertIn(jr.status, [
            TestSuiteJobRun.Status.PENDING, TestSuiteJobRun.Status.QUEUED,
        ], f"재시도 후 PENDING 또는 QUEUED 여야 하지만 {jr.status}")
        self.assertEqual(jr.attempt, 2)
        # 핵심: 직전 실패 빌드 URL 이 "" 로 초기화돼 남지 않아야 한다.
        # _try_trigger_next 의 update_fields 에 jenkins_build_url 이 없으므로
        # PENDING 단계에서 "" 로 저장된 값이 DB에 그대로 유지된다.
        self.assertEqual(jr.jenkins_build_url, "",
            f"재시도 후 jenkins_build_url 은 '' 이어야 하지만 '{jr.jenkins_build_url}'")
        # suite_run 은 아직 RUNNING (재시도 진행 중)
        suite_run.refresh_from_db()
        self.assertEqual(suite_run.status, TestSuiteRun.Status.RUNNING)


class PollBackdatesCompletionTests(TestCase):
    """완료 시각을 폴링(감지) 시각이 아닌 Jenkins 실제 종료 시각으로 기록하는지 회귀.

    외부 폴러 중단으로 39초짜리 빌드가 하루 뒤에야 감지된 사건(2026-07-21,
    am-mapp-regression-api-dev seq 1284)에서 Slack '소요 시간' 이 24시간 43분으로
    표기되던 문제 — completed_at 은 build_info 의 timestamp+duration 으로 backdate.
    """

    def setUp(self):
        from .views import _poll_run_status
        self._poll = _poll_run_status
        self.suite = TestSuite.objects.create(name="BackdateSuite", jenkins_folder_path="bd/p")
        self.job = TestSuiteJob.objects.create(
            suite=self.suite, job_name="b1", job_full_path="bd/p/b1", order=0)

    def _fake(self, result, *, start, duration_ms):
        fake = _StatefulFakeJenkins([result])
        ts_ms = int(start.timestamp() * 1000)
        orig = fake.get_build_info
        def get_build_info(path, build_number):
            info = orig(path, build_number)
            info["timestamp"] = ts_ms
            info["duration"] = duration_ms
            return info
        fake.get_build_info = get_build_info
        return fake

    def test_late_poll_backdates_job_and_suite_completion(self):
        """하루 늦게 폴링해도 completed_at = 실제 빌드 종료(시작+39초), 소요 시간 정상."""
        started = timezone.now() - timezone.timedelta(days=1)
        suite_run = _make_suite_run(self.suite, retry_limit=1)
        suite_run.started_at = started
        suite_run.save(update_fields=["started_at"])
        fake = self._fake("FAILURE", start=started, duration_ms=39000)
        with mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake), \
             mock.patch("apps.suites.views.send_suite_run_event_async"):
            self._poll(suite_run)
        suite_run.refresh_from_db()
        jr = suite_run.job_runs.first()
        expected_end = started + timezone.timedelta(seconds=39)
        self.assertEqual(suite_run.status, TestSuiteRun.Status.COMPLETED)
        self.assertAlmostEqual(
            jr.completed_at.timestamp(), expected_end.timestamp(), delta=1)
        self.assertEqual(suite_run.completed_at, jr.completed_at)  # 마지막 잡 종료로 마감
        self.assertLess(
            (suite_run.completed_at - suite_run.started_at).total_seconds(), 60)

    def test_success_backdated_too(self):
        started = timezone.now() - timezone.timedelta(hours=3)
        suite_run = _make_suite_run(self.suite, retry_limit=1)
        fake = self._fake("SUCCESS", start=started, duration_ms=25000)
        with mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake), \
             mock.patch("apps.suites.views.send_suite_run_event_async"):
            self._poll(suite_run)
        jr = suite_run.job_runs.first()
        jr.refresh_from_db()
        expected_end = started + timezone.timedelta(seconds=25)
        self.assertEqual(jr.status, TestSuiteJobRun.Status.SUCCESS)
        self.assertAlmostEqual(
            jr.completed_at.timestamp(), expected_end.timestamp(), delta=1)

    def test_missing_timestamp_falls_back_to_now(self):
        """Jenkins 가 timestamp 를 안 주면 기존처럼 now() 폴백."""
        suite_run = _make_suite_run(self.suite, retry_limit=1)
        fake = _StatefulFakeJenkins(["FAILURE"])  # timestamp 없음
        before = timezone.now()
        with mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake), \
             mock.patch("apps.suites.views.send_suite_run_event_async"):
            self._poll(suite_run)
        jr = suite_run.job_runs.first()
        jr.refresh_from_db()
        self.assertGreaterEqual(jr.completed_at, before)


class RetryLimitSnapshotTests(TestCase):
    """trigger_suite_run 이 TestSuiteRun.retry_limit 에 suite.retry_count 를 스냅샷하는지."""

    def setUp(self):
        from . import services as _services
        self.services = _services
        User = get_user_model()
        self.user = User.objects.create_user(username="snap_ops", password="pw", role="qpe_ops")
        self.suite = TestSuite.objects.create(
            name="SnapSuite", jenkins_folder_path="s/p", retry_count=5)
        self.job = TestSuiteJob.objects.create(
            suite=self.suite, job_name="w1", job_full_path="s/p/w1", order=0)

    def test_trigger_suite_run_snapshots_retry_count(self):
        """trigger_suite_run 이 생성하는 TestSuiteRun.retry_limit == suite.retry_count."""
        with (
            mock.patch("apps.suites.views.pick_idle_job", return_value=self.job),
            mock.patch("apps.suites.views._try_trigger_next", return_value=False),
            mock.patch("apps.suites.services.send_suite_run_event_async"),
        ):
            run = self.services.trigger_suite_run(suite=self.suite, user=self.user)
        self.assertEqual(run.retry_limit, 5)

    def test_retry_count_1_becomes_retry_limit_1(self):
        """retry_count=1(기본) → retry_limit=1."""
        self.suite.retry_count = 1
        self.suite.save()
        with (
            mock.patch("apps.suites.views.pick_idle_job", return_value=self.job),
            mock.patch("apps.suites.views._try_trigger_next", return_value=False),
            mock.patch("apps.suites.services.send_suite_run_event_async"),
        ):
            run = self.services.trigger_suite_run(suite=self.suite, user=self.user)
        self.assertEqual(run.retry_limit, 1)


class ConsoleDiagnosticsTests(SimpleTestCase):
    def test_resume_browser_failure_is_summarized(self):
        log = """
[12:07:17] INFO [Step 14] tool: click args={"uid": "7_74", "includeSnapshot": false}
[12:07:22] INFO [Step 14] click 실패 (5.0초): Timed out while waiting for response to ClientRequest. Waited 5.0 seconds.
[12:08:40] INFO [Step 21] tool: click args={"uid": "7_74"}
[12:08:46] INFO [Step 21] click 실패 (5.0초): Timed out while waiting for response to ClientRequest. Waited 5.0 seconds.
[12:12:59] INFO [C17508] FAILED: 스텝 12: '고등학교 미만 졸업' 체크박스 클릭이 수행되지 않았음.; 스텝 13~15: 희망근무지 '추가하기' 클릭 및 팝업에서 '서울 > 서초구' 선택 후 닫기 동작이 수행되지 않음.; 스텝 16(기대결과): '이력서 작성 완료 페이지로 이동'하지 않음. 현재 페이지 URL이 여전히 https://jts.jobkorea.co.kr/User/Resume/Write 이며, 화면에 '저장 완료' 메시지는 보이지만 완료 페이지로 리다이렉트되지 않았음.
"""

        result = analyze_console_output(log)

        self.assertTrue(result["has_findings"])
        self.assertEqual(result["case_id"], "C17508")
        self.assertEqual(result["suspect_uids"][0]["uid"], "7_74")
        self.assertEqual(result["suspect_uids"][0]["count"], 2)
        self.assertEqual(result["stuck_url"], "https://jts.jobkorea.co.kr/User/Resume/Write")
        self.assertTrue(any("체크박스" in item for item in result["summary"]))
        self.assertTrue(any("희망근무지" in item for item in result["summary"]))
        self.assertTrue(any("저장 메시지" in item for item in result["summary"]))

    def test_no_console_output_returns_empty_diagnostics(self):
        result = analyze_console_output("")

        self.assertFalse(result["has_findings"])
        self.assertEqual(result["summary"], [])
        self.assertEqual(result["actions"], [])


# =============================================
# seq_no 회귀 테스트
# =============================================

class NextSeqNoTests(TestCase):
    """TestSuiteRun.next_seq_no — suite 별 1부터 순증가, 다른 suite 와 독립."""

    def setUp(self):
        self.suite_a = TestSuite.objects.create(name="SeqSuiteA", jenkins_folder_path="seq/a")
        self.suite_b = TestSuite.objects.create(name="SeqSuiteB", jenkins_folder_path="seq/b")

    def test_first_run_gets_seq_no_1(self):
        """Run 이 하나도 없으면 next_seq_no == 1."""
        self.assertEqual(TestSuiteRun.next_seq_no(self.suite_a), 1)

    def test_seq_no_increments_within_same_suite(self):
        """같은 suite 안에서 1, 2, 3 으로 순증가한다."""
        from django.utils import timezone
        r1 = TestSuiteRun.objects.create(
            suite=self.suite_a, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, started_at=timezone.now(),
            seq_no=TestSuiteRun.next_seq_no(self.suite_a),
        )
        self.assertEqual(r1.seq_no, 1)

        r2 = TestSuiteRun.objects.create(
            suite=self.suite_a, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, started_at=timezone.now(),
            seq_no=TestSuiteRun.next_seq_no(self.suite_a),
        )
        self.assertEqual(r2.seq_no, 2)

        r3 = TestSuiteRun.objects.create(
            suite=self.suite_a, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, started_at=timezone.now(),
            seq_no=TestSuiteRun.next_seq_no(self.suite_a),
        )
        self.assertEqual(r3.seq_no, 3)

    def test_seq_no_independent_across_suites(self):
        """suite_a 와 suite_b 의 seq_no 는 서로 독립적으로 카운트된다."""
        from django.utils import timezone
        # suite_a 에 2개 생성
        for _ in range(2):
            TestSuiteRun.objects.create(
                suite=self.suite_a, status=TestSuiteRun.Status.COMPLETED,
                total_jobs=1, started_at=timezone.now(),
                seq_no=TestSuiteRun.next_seq_no(self.suite_a),
            )
        # suite_b 에는 0개 → next_seq_no 는 1 이어야 함
        self.assertEqual(TestSuiteRun.next_seq_no(self.suite_b), 1)
        # suite_a 의 next_seq_no 는 3
        self.assertEqual(TestSuiteRun.next_seq_no(self.suite_a), 3)

    def test_seq_no_0_runs_do_not_affect_counter(self):
        """seq_no=0(기본값, 백필 전 레거시 행) 이 있어도 next_seq_no == 1."""
        from django.utils import timezone
        TestSuiteRun.objects.create(
            suite=self.suite_a, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, started_at=timezone.now(),
            seq_no=0,  # 레거시 — 0 이 max 에 반영되면 1+1=2 가 되어선 안 된다
        )
        # Max(seq_no)=0 인 suite 의 다음 번호는 1 이어야 한다.
        self.assertEqual(TestSuiteRun.next_seq_no(self.suite_a), 1)

    def test_seq_no_mixed_legacy_and_assigned(self):
        """seq_no=0 레거시 행과 양수 행이 혼재하면 Max(양수) 기준으로 +1."""
        from django.utils import timezone
        TestSuiteRun.objects.create(
            suite=self.suite_a, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, started_at=timezone.now(), seq_no=0,
        )
        TestSuiteRun.objects.create(
            suite=self.suite_a, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, started_at=timezone.now(), seq_no=1,
        )
        self.assertEqual(TestSuiteRun.next_seq_no(self.suite_a), 2)


class SuiteRunListResultFilterTests(TestCase):
    """suite_run_list — result 필터(pass/fail/무효값) 회귀 방지."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="rfops", password="pw", role="qpe_ops")
        self.client.force_login(self.user)
        self.suite = TestSuite.objects.create(
            name="FilterSuite", jenkins_folder_path="rf/p")
        # pass run — completed, failed_jobs=0
        self.pass_run = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, passed_jobs=1, failed_jobs=0,
            started_at=timezone.now(), completed_at=timezone.now())
        # fail run — completed, failed_jobs>0
        self.fail_run = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, passed_jobs=0, failed_jobs=1,
            started_at=timezone.now(), completed_at=timezone.now())
        # running run — not completed
        self.running_run = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.RUNNING,
            total_jobs=1, started_at=timezone.now())

    def test_result_pass_shows_only_pass_runs(self):
        resp = self.client.get("/suites/runs/?result=pass")
        self.assertEqual(resp.status_code, 200)
        runs = list(resp.context["runs"])
        self.assertIn(self.pass_run, runs)
        self.assertNotIn(self.fail_run, runs)
        self.assertNotIn(self.running_run, runs)

    def test_result_fail_shows_only_fail_runs(self):
        resp = self.client.get("/suites/runs/?result=fail")
        self.assertEqual(resp.status_code, 200)
        runs = list(resp.context["runs"])
        self.assertIn(self.fail_run, runs)
        self.assertNotIn(self.pass_run, runs)
        self.assertNotIn(self.running_run, runs)

    def test_invalid_result_value_shows_all(self):
        """result=xx 같은 whitelist 외 값은 무시 — 전체 노출."""
        resp = self.client.get("/suites/runs/?result=xx")
        self.assertEqual(resp.status_code, 200)
        runs = list(resp.context["runs"])
        self.assertIn(self.pass_run, runs)
        self.assertIn(self.fail_run, runs)
        self.assertIn(self.running_run, runs)
        # whitelist 외 값은 f_result 가 빈 문자열로 초기화돼야 함
        self.assertEqual(resp.context["f_result"], "")

    def test_result_pass_combined_with_suite_filter(self):
        """result=pass + suite 필터 조합 — 해당 suite 의 pass run 만 노출."""
        suite_b = TestSuite.objects.create(
            name="OtherSuite", jenkins_folder_path="other/p")
        other_pass = TestSuiteRun.objects.create(
            suite=suite_b, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, passed_jobs=1, failed_jobs=0,
            started_at=timezone.now(), completed_at=timezone.now())

        resp = self.client.get(
            f"/suites/runs/?result=pass&suite={self.suite.pk}")
        self.assertEqual(resp.status_code, 200)
        runs = list(resp.context["runs"])
        self.assertIn(self.pass_run, runs)
        self.assertNotIn(other_pass, runs)
        self.assertNotIn(self.fail_run, runs)

    def test_f_result_context_value_preserved(self):
        """context 의 f_result 값이 요청 파라미터 값과 일치한다."""
        resp = self.client.get("/suites/runs/?result=fail")
        self.assertEqual(resp.context["f_result"], "fail")

        resp = self.client.get("/suites/runs/?result=pass")
        self.assertEqual(resp.context["f_result"], "pass")

    def test_result_with_conflicting_status_ignores_status(self):
        """result=pass + status=running 처럼 모순되는 조합은 status 를 무시한다.

        result 는 completed 전제 — 그대로 AND 하면 항상 공집합("결과 없음")이
        되는 조용한 버그라 status 쪽을 버리고 f_status 도 비워 UI 와 일치시킨다.
        """
        resp = self.client.get("/suites/runs/?result=pass&status=running")
        self.assertEqual(resp.status_code, 200)
        runs = list(resp.context["runs"])
        self.assertIn(self.pass_run, runs)
        self.assertNotIn(self.running_run, runs)
        self.assertEqual(resp.context["f_status"], "")
        self.assertEqual(resp.context["f_result"], "pass")

    def test_result_with_completed_status_is_compatible(self):
        """result=fail + status=completed 는 모순이 아니므로 둘 다 유지."""
        resp = self.client.get("/suites/runs/?result=fail&status=completed")
        self.assertEqual(resp.status_code, 200)
        runs = list(resp.context["runs"])
        self.assertIn(self.fail_run, runs)
        self.assertNotIn(self.pass_run, runs)
        self.assertEqual(resp.context["f_status"], "completed")

        resp = self.client.get("/suites/runs/")
        self.assertEqual(resp.context["f_result"], "")


class SuiteRunListSeqNoRenderTests(TestCase):
    """suite_run_list 뷰에서 seq_no 가 #N 으로 렌더링되는지 확인."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username="seqops", password="pw", role="qpe_ops")
        self.client.force_login(self.user)
        self.suite = TestSuite.objects.create(name="SeqRenderSuite", jenkins_folder_path="sr/p")

    def test_seq_no_rendered_as_hash_n(self):
        """seq_no >= 1 인 Run 은 목록에서 '#7' 형태로 노출된다."""
        from django.utils import timezone
        TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, passed_jobs=1, started_at=timezone.now(),
            completed_at=timezone.now(), triggered_by=self.user,
            seq_no=7,
        )
        resp = self.client.get("/suites/runs/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "#7")

    def test_seq_no_zero_renders_dash(self):
        """seq_no=0 인 Run(레거시/백필 전)은 '-'로 표시된다."""
        from django.utils import timezone
        TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.RUNNING,
            total_jobs=1, started_at=timezone.now(),
            seq_no=0,
        )
        resp = self.client.get("/suites/runs/")
        self.assertEqual(resp.status_code, 200)
        # seq_no=0 행은 '-' 가 있어야 한다 (템플릿: run.seq_no|default:"-")
        self.assertContains(resp, "-")

    def test_multiple_seq_no_all_rendered(self):
        """여러 seq_no 가 한 뷰에서 모두 렌더링된다."""
        from django.utils import timezone
        for n in (3, 5, 11):
            TestSuiteRun.objects.create(
                suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
                total_jobs=1, started_at=timezone.now(),
                seq_no=n,
            )
        resp = self.client.get("/suites/runs/")
        self.assertEqual(resp.status_code, 200)
        for n in (3, 5, 11):
            self.assertContains(resp, f"#{n}")


class TriggerSeqNoAssignmentTests(TestCase):
    """trigger_suite_run 경로에서 생성된 Run 에 seq_no >= 1 이 부여되는지."""

    def setUp(self):
        from . import services as _services
        self.services = _services
        User = get_user_model()
        self.user = User.objects.create_user(
            username="seqtrig", password="pw", role="qpe_ops")
        self.suite = TestSuite.objects.create(
            name="SeqTrigSuite", jenkins_folder_path="st/p")
        self.job = TestSuiteJob.objects.create(
            suite=self.suite, job_name="w1", job_full_path="st/p/w1", order=0)

    def test_idle_run_gets_seq_no_1_on_first_trigger(self):
        """첫 번째 트리거(idle worker 경로) 에서 seq_no=1 이 부여된다."""
        with (
            mock.patch("apps.suites.views.pick_idle_job", return_value=self.job),
            mock.patch("apps.suites.views._try_trigger_next", return_value=False),
            mock.patch("apps.suites.services.send_suite_run_event_async"),
        ):
            run = self.services.trigger_suite_run(suite=self.suite, user=self.user)
        self.assertGreaterEqual(run.seq_no, 1)
        self.assertEqual(run.seq_no, 1)

    def test_second_trigger_gets_seq_no_2(self):
        """두 번째 트리거에서 seq_no=2 가 부여된다."""
        with (
            mock.patch("apps.suites.views.pick_idle_job", return_value=self.job),
            mock.patch("apps.suites.views._try_trigger_next", return_value=False),
            mock.patch("apps.suites.services.send_suite_run_event_async"),
        ):
            run1 = self.services.trigger_suite_run(suite=self.suite, user=self.user)
        self.assertEqual(run1.seq_no, 1)
        # 첫 run 이 RUNNING 상태로 남아 있으면 같은 worker 가 busy 로 잡혀
        # 두 번째 호출이 all_workers_busy 로 거절된다.
        # COMPLETED 로 만든 뒤 두 번째 트리거를 호출한다.
        run1.status = TestSuiteRun.Status.COMPLETED
        run1.save(update_fields=["status"])
        run1.job_runs.update(status=TestSuiteJobRun.Status.SUCCESS)

        with (
            mock.patch("apps.suites.views.pick_idle_job", return_value=self.job),
            mock.patch("apps.suites.views._try_trigger_next", return_value=False),
            mock.patch("apps.suites.services.send_suite_run_event_async"),
        ):
            run2 = self.services.trigger_suite_run(suite=self.suite, user=self.user)
        self.assertEqual(run2.seq_no, 2)

    def test_job_id_path_gets_seq_no(self):
        """job_id 지정 경로(_trigger_single_job_run)에서도 seq_no 가 부여된다."""
        with (
            mock.patch("apps.suites.views._try_trigger_next", return_value=False),
            mock.patch("apps.suites.services.send_suite_run_event_async"),
        ):
            run = self.services.trigger_suite_run(
                suite=self.suite, user=self.user, job_id=str(self.job.pk),
            )
        self.assertGreaterEqual(run.seq_no, 1)

    def test_run_all_path_gets_seq_no(self):
        """run_all=True 경로(_trigger_chain_run)에서도 seq_no 가 부여된다."""
        with (
            mock.patch("apps.suites.views._try_trigger_next", return_value=False),
            mock.patch("apps.suites.services.send_suite_run_event_async"),
        ):
            run = self.services.trigger_suite_run(
                suite=self.suite, user=self.user, run_all=True,
            )
        self.assertGreaterEqual(run.seq_no, 1)


# =====================================================================
# 잡 실행 지연 throttle (apps/suites/throttle.py) + WAITING 전이
# =====================================================================

from datetime import timedelta  # noqa: E402

from .throttle import claim_trigger_slot, seconds_until_slot  # noqa: E402


class ClaimTriggerSlotTests(TestCase):
    """suite 단위 마지막 트리거 시각 기준 delay 경과 여부를 원자적으로 판정/점유."""

    def setUp(self):
        self.suite = TestSuite.objects.create(name="ClaimSuite", jenkins_folder_path="c/p")

    def _last(self):
        return TestSuite.objects.values_list(
            "last_job_triggered_at", flat=True,
        ).get(pk=self.suite.pk)

    def _set_last(self, secs_ago):
        TestSuite.objects.filter(pk=self.suite.pk).update(
            last_job_triggered_at=timezone.now() - timedelta(seconds=secs_ago),
        )

    def test_first_claim_succeeds_and_records(self):
        """최초(마지막 트리거 없음) → True + last_job_triggered_at 기록."""
        self.assertTrue(claim_trigger_slot(self.suite, 30))
        self.assertIsNotNone(self._last())

    def test_second_claim_within_window_fails(self):
        """방금 점유했으면 delay 안에는 False (갱신 안 함)."""
        self.assertTrue(claim_trigger_slot(self.suite, 30))
        first = self._last()
        self.assertFalse(claim_trigger_slot(self.suite, 30))
        self.assertEqual(self._last(), first)

    def test_claim_after_delay_elapsed_succeeds(self):
        """delay 가 지난 뒤(마지막 트리거를 31초 전으로) → True."""
        self.assertTrue(claim_trigger_slot(self.suite, 30))
        self._set_last(31)
        self.assertTrue(claim_trigger_slot(self.suite, 30))

    def test_delay_zero_always_passes(self):
        """delay=0 = throttle 끔 — 연속 호출 모두 통과(타임스탬프는 갱신)."""
        self.assertTrue(claim_trigger_slot(self.suite, 0))
        self.assertTrue(claim_trigger_slot(self.suite, 0))
        self.assertIsNotNone(self._last())

    def test_per_job_delay_respected(self):
        """짧은 delay 잡은 먼저 통과 — 24초 전 기준, delay 10 통과 / 30 보류."""
        self._set_last(24)
        self.assertFalse(claim_trigger_slot(self.suite, 30))  # 24 < 30
        self.assertTrue(claim_trigger_slot(self.suite, 10))   # 24 >= 10

    def test_suites_are_isolated(self):
        """**핵심**: 서로 다른 suite 는 슬롯을 공유하지 않는다(병렬 starvation 방지).

        suite A 가 방금 트리거해 슬롯을 점유해도, suite B 의 잡은 영향 없이 즉시 트리거.
        """
        other = TestSuite.objects.create(name="OtherSuite", jenkins_folder_path="o/p")
        self.assertTrue(claim_trigger_slot(self.suite, 30))   # A 점유
        self.assertFalse(claim_trigger_slot(self.suite, 30))  # A 는 보류
        self.assertTrue(claim_trigger_slot(other, 30))        # B 는 무관하게 통과

    def test_seconds_until_slot(self):
        self._set_last(10)
        remaining = seconds_until_slot(self.suite, 30)
        self.assertTrue(18 <= remaining <= 20, remaining)
        self.assertEqual(seconds_until_slot(self.suite, 0), 0)


class _IdleTriggerFakeJenkins:
    """get_last_build_info(=idle) + trigger_build 만 흉내내는 fake."""

    def __init__(self):
        self.triggered = []

    def get_last_build_info(self, path):
        return {"building": False}

    def trigger_build(self, path, parameters=None):
        self.triggered.append(path)
        return {"build_number": len(self.triggered)}

    def trigger_job(self, path, gwt_token=None):
        return self.trigger_build(path)


class TriggerDelayGateTests(TestCase):
    """`_try_trigger_next` 가 throttle 게이트로 WAITING / 트리거를 분기하는지."""

    def setUp(self):
        from .views import _try_trigger_next
        self._trigger = _try_trigger_next
        self.suite = TestSuite.objects.create(name="GateSuite", jenkins_folder_path="g/p")
        self.job = TestSuiteJob.objects.create(
            suite=self.suite, job_name="g1", job_full_path="g/p/g1",
            order=0, trigger_delay_seconds=30,
        )

    def _suite_run(self):
        sr = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.RUNNING,
            total_jobs=1, retry_limit=1, started_at=timezone.now(),
        )
        TestSuiteJobRun.objects.create(
            suite_run=sr, job=self.job, status=TestSuiteJobRun.Status.PENDING,
        )
        return sr

    def test_free_slot_triggers(self):
        """슬롯이 비어 있으면(최초) → 트리거되어 QUEUED."""
        sr = self._suite_run()
        fake = _IdleTriggerFakeJenkins()
        with mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake):
            self._trigger(sr)
        jr = sr.job_runs.first()
        self.assertEqual(jr.status, TestSuiteJobRun.Status.QUEUED)
        self.assertEqual(fake.triggered, ["g/p/g1"])

    def test_busy_slot_defers_to_waiting(self):
        """직전 트리거 직후(이 suite 슬롯 점유 중) → 트리거 없이 WAITING 보류."""
        # 방금 같은 suite 의 다른 잡이 트리거된 상태로 만든다.
        claim_trigger_slot(self.suite, 30)
        sr = self._suite_run()
        fake = _IdleTriggerFakeJenkins()
        with mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake):
            self._trigger(sr)
        jr = sr.job_runs.first()
        self.assertEqual(jr.status, TestSuiteJobRun.Status.WAITING)
        self.assertEqual(fake.triggered, [])  # 트리거 안 됨

    def test_waiting_job_triggers_after_delay(self):
        """WAITING 잡도 delay 가 지나면 다음 호출에서 트리거된다."""
        claim_trigger_slot(self.suite, 30)
        sr = self._suite_run()
        fake = _IdleTriggerFakeJenkins()
        with mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake):
            self._trigger(sr)  # → WAITING
            self.assertEqual(sr.job_runs.first().status, TestSuiteJobRun.Status.WAITING)
            # delay 경과 시뮬레이션 (이 suite 의 마지막 트리거를 31초 전으로)
            TestSuite.objects.filter(pk=self.suite.pk).update(
                last_job_triggered_at=timezone.now() - timedelta(seconds=31))
            self._trigger(sr)  # → QUEUED
        jr = sr.job_runs.first()
        self.assertEqual(jr.status, TestSuiteJobRun.Status.QUEUED)
        self.assertEqual(fake.triggered, ["g/p/g1"])


class SuiteEditTriggerDelayTests(TestCase):
    """suite_edit 화면 POST 로 잡별 trigger_delay_seconds 저장."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="admin", password="x", role="qpe_admin", is_active=True,
        )
        self.suite = TestSuite.objects.create(name="EditSuite", jenkins_folder_path="e/p")
        self.job = TestSuiteJob.objects.create(
            suite=self.suite, job_name="e1", job_full_path="e/p/e1",
            order=0, trigger_delay_seconds=30,
        )

    def test_post_updates_per_job_delay(self):
        self.client.force_login(self.user)
        with mock.patch.object(TestSuite, "get_jenkins_client") as gc:
            gc.return_value.get_job_info.side_effect = JenkinsError("skip")
            self.client.post(f"/suites/{self.suite.pk}/edit/", {
                "name": "EditSuite",
                "jenkins_folder_path": "e/p",
                "retry_count": "1",
                f"trigger_delay_{self.job.id}": "5",
            })
        self.job.refresh_from_db()
        self.assertEqual(self.job.trigger_delay_seconds, 5)

    def test_post_blank_keeps_existing(self):
        self.client.force_login(self.user)
        with mock.patch.object(TestSuite, "get_jenkins_client") as gc:
            gc.return_value.get_job_info.side_effect = JenkinsError("skip")
            self.client.post(f"/suites/{self.suite.pk}/edit/", {
                "name": "EditSuite",
                "jenkins_folder_path": "e/p",
                "retry_count": "1",
                f"trigger_delay_{self.job.id}": "",
            })
        self.job.refresh_from_db()
        self.assertEqual(self.job.trigger_delay_seconds, 30)

    def test_get_renders_per_job_delay_inputs(self):
        """편집 화면 GET 이 잡별 지연 입력(name=trigger_delay_<id>)을 렌더한다."""
        self.client.force_login(self.user)
        resp = self.client.get(f"/suites/{self.suite.pk}/edit/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn(f"trigger_delay_{self.job.id}", body)
        self.assertIn("잡별 실행 지연 시간", body)


class StageDotRenderTests(TestCase):
    """stage 동그라미(dot) 갯수 = stages_total(NOT_EXECUTED 제외)과 일치 — 회귀.

    버그: dot 루프가 raw stages_json(NOT_EXECUTED 포함)을 돌아 회색 빈 동그라미가
    카운트(Y)보다 많이 생겼다. display_stages_json 으로 통일해 일치시킴.
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="sd", password="x", role="qpe_admin", is_active=True)
        self.client.force_login(self.user)
        self.suite = TestSuite.objects.create(name="DotSuite", jenkins_folder_path="d/p")
        self.job = TestSuiteJob.objects.create(
            suite=self.suite, job_name="j1", job_full_path="d/p/j1", order=0)
        self.sr = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, passed_jobs=1, retry_limit=1, started_at=timezone.now())
        self.jr = TestSuiteJobRun.objects.create(
            suite_run=self.sr, job=self.job, status=TestSuiteJobRun.Status.SUCCESS,
            jenkins_build_number=1,
            stages_json=[
                {"name": "Build", "status": "SUCCESS"},
                {"name": "Test", "status": "SUCCESS"},
                {"name": "Deploy", "status": "NOT_EXECUTED"},  # when{} skip → dot 에서 제외돼야
            ])

    def test_dot_count_matches_displayed_total(self):
        # COMPLETED 라 _poll_run_status(Jenkins) 안 탐 — 저장된 stages_json 그대로 렌더
        resp = self.client.get(f"/suites/runs/{self.sr.pk}/status/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertEqual(body.count("stage-dot"), 2, "NOT_EXECUTED 제외 후 dot 은 2개여야 함")
        self.assertNotIn("stage-not_executed", body, "NOT_EXECUTED dot 이 렌더되면 안 됨")
        self.assertIn("2/2", body, "카운트 라벨도 2/2 (dot 갯수와 일치)")


class SuiteShortLabelTests(TestCase):
    """목록 # 컬럼 앞 구분자용 short_label — 공통 토큰(regression/api) 제거."""

    def test_strips_generic_tokens(self):
        s = TestSuite.objects.create(
            name="am-dweb-regression-api-prd", jenkins_folder_path="sl/1")
        self.assertEqual(s.short_label, "am-dweb-prd")
        s2 = TestSuite.objects.create(
            name="jk-mapp-regression-api-stg_103", jenkins_folder_path="sl/2")
        self.assertEqual(s2.short_label, "jk-mapp-stg_103")

    def test_fallback_when_no_convention(self):
        s = TestSuite.objects.create(name="MySuite", jenkins_folder_path="sl/3")
        self.assertEqual(s.short_label, "MySuite")

    def test_run_list_shows_prefix(self):
        user = get_user_model().objects.create_user(
            username="rl", password="x", role="qpe_admin", is_active=True)
        self.client.force_login(user)
        s = TestSuite.objects.create(
            name="am-dweb-regression-api-prd", jenkins_folder_path="sl/4")
        TestSuiteRun.objects.create(
            suite=s, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, passed_jobs=1, seq_no=5, started_at=timezone.now())
        resp = self.client.get("/suites/runs/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "am-dweb-prd")   # 구분자
        self.assertContains(resp, "#5")            # seq_no


class GwtTokenTests(TestCase):
    """워커별 GWT 토큰 발급 — 모델 헬퍼 + 발급/재발급 뷰 + 권한."""

    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user(username="gwt_admin", password="pw", role="qpe_admin")
        self.ops = User.objects.create_user(username="gwt_ops", password="pw", role="qpe_ops")
        self.suite = TestSuite.objects.create(name="GwtSuite", jenkins_folder_path="g/p")
        self.j1 = TestSuiteJob.objects.create(suite=self.suite, job_name="w1", job_full_path="g/p/w1", order=0)
        self.j2 = TestSuiteJob.objects.create(suite=self.suite, job_name="w2", job_full_path="g/p/w2", order=1)

    def test_gen_gwt_token_unique_and_prefixed(self):
        a, b = TestSuiteJob.gen_gwt_token(), TestSuiteJob.gen_gwt_token()
        self.assertTrue(a.startswith("qgwt_"))
        self.assertNotEqual(a, b)

    def test_generate_all_assigns_to_empty_only(self):
        from django.urls import reverse
        self.j1.gwt_token = "existing"
        self.j1.save(update_fields=["gwt_token"])
        self.client.force_login(self.admin)
        self.client.post(reverse("suites:gwt_tokens_generate", args=[self.suite.pk]))
        self.j1.refresh_from_db(); self.j2.refresh_from_db()
        self.assertEqual(self.j1.gwt_token, "existing")           # 기존 토큰 보존
        self.assertTrue(self.j2.gwt_token.startswith("qgwt_"))    # 빈 워커만 발급

    def test_regen_sets_new_token(self):
        from django.urls import reverse
        self.j1.gwt_token = "old"
        self.j1.save(update_fields=["gwt_token"])
        self.client.force_login(self.admin)
        self.client.post(reverse("suites:gwt_token_regen", args=[self.j1.pk]))
        self.j1.refresh_from_db()
        self.assertNotEqual(self.j1.gwt_token, "old")
        self.assertTrue(self.j1.gwt_token.startswith("qgwt_"))

    def test_non_admin_cannot_generate(self):
        from django.urls import reverse
        self.client.force_login(self.ops)
        self.client.post(reverse("suites:gwt_tokens_generate", args=[self.suite.pk]))
        self.j2.refresh_from_db()
        self.assertEqual(self.j2.gwt_token, "")                   # ops 는 발급 불가


class TriageResultTests(TestCase):
    """verdict(Skip) 반영 결과 — triage_result 프로퍼티 + annotate + 대시보드/목록."""

    _n = 0

    def _run(self, failed=1, verdict=""):
        TriageResultTests._n += 1
        n = TriageResultTests._n
        suite = TestSuite.objects.create(name=f"tr-{n}", jenkins_folder_path=f"t/p{n}")
        run = TestSuiteRun.objects.create(
            suite=suite, status=TestSuiteRun.Status.COMPLETED, total_jobs=1, failed_jobs=failed,
            started_at=timezone.now(), completed_at=timezone.now())
        job = TestSuiteJob.objects.create(suite=suite, job_name="j1", job_full_path=f"t/j{n}")
        st = TestSuiteJobRun.Status.FAILURE if failed else TestSuiteJobRun.Status.SUCCESS
        TestSuiteJobRun.objects.create(suite_run=run, job=job, status=st, verdict=verdict)
        return run

    def test_property_skip_fail_pass(self):
        self.assertEqual(self._run(1, "skip").triage_result, "skip")
        self.assertEqual(self._run(1, "").triage_result, "fail")       # 미분류
        self.assertEqual(self._run(1, "failure").triage_result, "fail")
        self.assertEqual(self._run(0, "").triage_result, "pass")

    def test_annotate_matches_property(self):
        run = self._run(1, "skip")
        ann = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(pk=run.pk)).first()
        self.assertEqual(ann.real_failed, 0)
        self.assertEqual(ann.triage_result, "skip")
        run2 = self._run(1, "failure")
        ann2 = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(pk=run2.pk)).first()
        self.assertEqual(ann2.real_failed, 1)
        self.assertEqual(ann2.triage_result, "fail")

    def test_dashboard_metrics_exclude_skip(self):
        from apps.dashboard.views import _compute_metrics
        from django.utils import timezone
        self._run(1, "skip")      # 실패지만 Skip → 실패로 안 셈
        self._run(1, "failure")   # 실장애
        self._run(0, "")          # pass
        m = _compute_metrics(timezone.now())
        self.assertEqual(m["failed_count"], 1)   # skip 제외, 실장애 1건만
        self.assertEqual(m["passed_count"], 2)   # pass + skip

    def test_run_list_skip_filter(self):
        from django.contrib.auth import get_user_model
        u = get_user_model().objects.create_user(username="ops9", password="x", role="qpe_ops")
        self.client.force_login(u)
        skip_run = self._run(1, "skip")
        fail_run = self._run(1, "failure")
        # result=fail 은 skip 제외
        fail_ids = [r.pk for r in self.client.get("/suites/runs/?result=fail").context["runs"]]
        self.assertIn(fail_run.pk, fail_ids)
        self.assertNotIn(skip_run.pk, fail_ids)
        # result=skip 은 skip 만
        skip_ids = [r.pk for r in self.client.get("/suites/runs/?result=skip").context["runs"]]
        self.assertIn(skip_run.pk, skip_ids)
        self.assertNotIn(fail_run.pk, skip_ids)


from django.test import override_settings  # noqa: E402


@override_settings(UNTRIAGED_QUEUE_SINCE="2000-01-01T00:00:00+00:00")
class UntriagedQueueTests(TestCase):
    """'미 장애 판정' 대기 큐 — 컷오프 필터 + 포털 판정(job_run_triage) 회귀.

    apply_verdict 은 slack_message_ts 가 없으면 Slack 을 타지 않으므로 mock 불필요.
    """

    def setUp(self):
        User = get_user_model()
        self.ops = User.objects.create_user(username="uq_ops", password="pw", role="qpe_ops")
        self.viewer = User.objects.create_user(username="uq_view", password="pw", role="viewer")
        self.suite = TestSuite.objects.create(name="UQ", jenkins_folder_path="uq/p")
        now = timezone.now()
        self.run = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=2, passed_jobs=1, failed_jobs=1,
            started_at=now, completed_at=now)  # slack_message_ts 없음 → 네트워크 미발생
        self.job = TestSuiteJob.objects.create(
            suite=self.suite, job_name="uqj1", job_full_path="uq/j1")
        self.jr = TestSuiteJobRun.objects.create(
            suite_run=self.run, job=self.job, status=TestSuiteJobRun.Status.FAILURE,
            started_at=now, completed_at=now)

    def _other_job_run(self, *, status, verdict=""):
        n = TestSuiteJob.objects.count()
        job = TestSuiteJob.objects.create(
            suite=self.suite, job_name=f"uqj{n+9}", job_full_path=f"uq/j{n+9}")
        return TestSuiteJobRun.objects.create(
            suite_run=self.run, job=job, status=status, verdict=verdict,
            started_at=self.run.started_at, completed_at=self.run.completed_at)

    # ── untriaged_pending 쿼리 ──
    def test_pending_includes_untriaged_failure(self):
        self.assertIn(self.jr, list(TestSuiteJobRun.untriaged_pending()))

    def test_pending_excludes_triaged(self):
        self.jr.verdict = "skip"
        self.jr.save(update_fields=["verdict"])
        self.assertNotIn(self.jr, list(TestSuiteJobRun.untriaged_pending()))

    def test_pending_excludes_success(self):
        ok = self._other_job_run(status=TestSuiteJobRun.Status.SUCCESS)
        self.assertNotIn(ok, list(TestSuiteJobRun.untriaged_pending()))

    def test_pending_excludes_aborted(self):
        """ABORTED(중단)는 장애가 아니므로 미 장애 판정 큐에서 제외된다."""
        aborted = self._other_job_run(status=TestSuiteJobRun.Status.ABORTED)
        self.assertNotIn(aborted, list(TestSuiteJobRun.untriaged_pending()))
        # FAILURE 는 그대로 포함(회귀 방지 — ABORTED 제외가 FAILURE 까지 걸러내면 안 됨).
        self.assertIn(self.jr, list(TestSuiteJobRun.untriaged_pending()))

    @override_settings(UNTRIAGED_QUEUE_SINCE="2999-01-01T00:00:00+00:00")
    def test_cutoff_excludes_before(self):
        # 컷오프가 미래면 지금 발생한 실패는 큐에서 제외.
        self.assertEqual(TestSuiteJobRun.untriaged_pending().count(), 0)

    # ── 화면 ──
    def test_list_view_200_and_lists_pending(self):
        self.client.force_login(self.ops)
        resp = self.client.get("/suites/runs/untriaged/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(self.jr, [i["job_run"] for i in resp.context["api_steps"]])
        self.assertContains(resp, "uqj1")

    # ── 판정(job_run_triage) ──
    def test_triage_sets_verdict_and_removes_from_queue(self):
        self.client.force_login(self.ops)
        resp = self.client.post(f"/suites/job-runs/{self.jr.pk}/triage/", {"verdict": "skip"})
        self.assertEqual(resp.status_code, 302)
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "skip")
        self.assertEqual(self.jr.triaged_by, self.ops)
        self.assertNotIn(self.jr, list(TestSuiteJobRun.untriaged_pending()))

    def test_triage_failure_verdict(self):
        self.client.force_login(self.ops)
        self.client.post(f"/suites/job-runs/{self.jr.pk}/triage/", {"verdict": "failure", "reason": "장애 사유"})
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "failure")

    def test_triage_viewer_forbidden(self):
        self.client.force_login(self.viewer)
        self.client.post(f"/suites/job-runs/{self.jr.pk}/triage/", {"verdict": "skip"})
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "")  # 뷰어는 판정 불가

    def test_triage_invalid_verdict_ignored(self):
        self.client.force_login(self.ops)
        self.client.post(f"/suites/job-runs/{self.jr.pk}/triage/", {"verdict": "bogus"})
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "")

    def test_triage_get_does_not_mutate(self):
        self.client.force_login(self.ops)
        self.client.get(f"/suites/job-runs/{self.jr.pk}/triage/")
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "")


@override_settings(UNTRIAGED_QUEUE_SINCE="2000-01-01T00:00:00+00:00")
class UntriagedBulkTriageTests(TestCase):
    """미 장애 판정 큐 — 체크박스 일괄 판정(untriaged_bulk_triage) 회귀.

    apply_verdicts_bulk 는 slack_message_ts 가 없으면 백그라운드 스레드가 즉시
    반환하므로(Slack 미호출) mock 불필요 — DB/ActivityLog 반영은 응답 전에 동기 처리된다.
    """

    URL = "/suites/runs/untriaged/bulk-triage/"

    def setUp(self):
        User = get_user_model()
        self.ops = User.objects.create_user(username="ubt_ops", password="pw", role="qpe_ops")
        self.viewer = User.objects.create_user(username="ubt_view", password="pw", role="viewer")
        self.suite = TestSuite.objects.create(name="UBT", jenkins_folder_path="ubt/p")
        now = timezone.now()
        self.run = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=3, passed_jobs=0, failed_jobs=3,
            started_at=now, completed_at=now)  # slack_message_ts 없음 → 네트워크 미발생
        self.jrs = [
            self._job_run(f"ubtj{i}", status=TestSuiteJobRun.Status.FAILURE) for i in range(3)
        ]

    def _job_run(self, name, *, status, verdict=""):
        job = TestSuiteJob.objects.create(
            suite=self.suite, job_name=name, job_full_path=f"ubt/{name}")
        return TestSuiteJobRun.objects.create(
            suite_run=self.run, job=job, status=status, verdict=verdict,
            started_at=self.run.started_at, completed_at=self.run.completed_at)

    def _post(self, user, job_runs, verdict, extra=None):
        self.client.force_login(user)
        data = {"verdict": verdict, "step_keys": [f"{jr.pk}:0" for jr in job_runs]}
        if verdict == "failure":
            data["reason"] = "장애 사유"
        if verdict == "skip":
            data["reason"] = "테스트 사유"
            data["action"] = "테스트 조치"
        if extra:
            data.update(extra)
        return self.client.post(self.URL, data)

    def _refresh(self):
        for jr in self.jrs:
            jr.refresh_from_db()

    def test_bulk_failure_only_selected_updated(self):
        resp = self._post(self.ops, self.jrs[:2], "failure")
        self.assertEqual(resp.status_code, 302)
        self._refresh()
        self.assertEqual(self.jrs[0].verdict, "failure")
        self.assertEqual(self.jrs[0].triaged_by, self.ops)
        self.assertIsNotNone(self.jrs[0].triaged_at)
        self.assertEqual(self.jrs[1].verdict, "failure")
        self.assertEqual(self.jrs[1].triaged_by, self.ops)
        self.assertEqual(self.jrs[2].verdict, "")  # 미선택 → 미분류 유지
        self.assertIsNone(self.jrs[2].triaged_by)

        pending = list(TestSuiteJobRun.untriaged_pending())
        self.assertNotIn(self.jrs[0], pending)
        self.assertNotIn(self.jrs[1], pending)
        self.assertIn(self.jrs[2], pending)

        log = ActivityLog.objects.filter(action="job_triaged").latest("created_at")
        self.assertEqual(log.target_name, "일괄 판정 2건")
        self.assertIn("verdict=failure", log.detail)
        self.assertEqual(log.user, self.ops)

    def test_bulk_skip_verdict(self):
        resp = self._post(self.ops, self.jrs[:2], "skip")
        self.assertEqual(resp.status_code, 302)
        self._refresh()
        self.assertEqual(self.jrs[0].verdict, "skip")
        self.assertEqual(self.jrs[1].verdict, "skip")
        self.assertEqual(self.jrs[2].verdict, "")
        log = ActivityLog.objects.filter(action="job_triaged").latest("created_at")
        self.assertEqual(log.target_name, "일괄 판정 2건")
        self.assertIn("verdict=skip", log.detail)

    def test_bulk_viewer_forbidden(self):
        resp = self._post(self.viewer, self.jrs[:2], "failure")
        self.assertEqual(resp.status_code, 302)
        self._refresh()
        for jr in self.jrs:
            self.assertEqual(jr.verdict, "")
        self.assertFalse(ActivityLog.objects.filter(action="job_triaged").exists())

    def test_bulk_invalid_verdict_400(self):
        resp = self._post(self.ops, self.jrs[:2], "bogus")
        self.assertEqual(resp.status_code, 400)
        self._refresh()
        for jr in self.jrs:
            self.assertEqual(jr.verdict, "")
        self.assertFalse(ActivityLog.objects.filter(action="job_triaged").exists())

    def test_bulk_invalid_uuid_400(self):
        self.client.force_login(self.ops)
        resp = self.client.post(self.URL, {
            "verdict": "failure", "reason": "장애 사유", "step_keys": ["not-a-uuid:0"],
        })
        self.assertEqual(resp.status_code, 400)
        self._refresh()
        for jr in self.jrs:
            self.assertEqual(jr.verdict, "")

    def test_bulk_too_many_ids_400(self):
        self.client.force_login(self.ops)
        many_ids = [f"{uuid.uuid4()}:0" for _ in range(301)]
        resp = self.client.post(self.URL, {"verdict": "failure", "reason": "장애 사유", "step_keys": many_ids})
        self.assertEqual(resp.status_code, 400)
        self._refresh()
        for jr in self.jrs:
            self.assertEqual(jr.verdict, "")

    def test_bulk_empty_selection_redirect(self):
        resp = self._post(self.ops, [], "failure")
        self.assertEqual(resp.status_code, 302)
        self._refresh()
        for jr in self.jrs:
            self.assertEqual(jr.verdict, "")
        self.assertFalse(ActivityLog.objects.filter(action="job_triaged").exists())

    def test_bulk_mixed_status_only_failure_processed(self):
        aborted = self._job_run("ubt_ab", status=TestSuiteJobRun.Status.ABORTED)
        success = self._job_run("ubt_ok", status=TestSuiteJobRun.Status.SUCCESS)
        resp = self._post(self.ops, [self.jrs[0], aborted, success], "failure")
        self.assertEqual(resp.status_code, 302)
        self.jrs[0].refresh_from_db()
        aborted.refresh_from_db()
        success.refresh_from_db()
        self.assertEqual(self.jrs[0].verdict, "failure")  # FAILURE 만 처리
        self.assertEqual(aborted.verdict, "")
        self.assertEqual(success.verdict, "")
        log = ActivityLog.objects.filter(action="job_triaged").latest("created_at")
        self.assertEqual(log.target_name, "일괄 판정 1건")  # 걸러진 뒤 실제 처리 건수만 기록

    def test_bulk_get_does_not_mutate(self):
        self.client.force_login(self.ops)
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 302)
        self._refresh()
        for jr in self.jrs:
            self.assertEqual(jr.verdict, "")


@override_settings(UNTRIAGED_QUEUE_SINCE="2000-01-01T00:00:00+00:00")
class UntriagedSuiteFilterTests(TestCase):
    """미 장애 판정 큐 — Suite 필터(복수 선택, 즉시 적용) + 판정 후 필터 유지."""

    URL = "/suites/runs/untriaged/"

    def setUp(self):
        User = get_user_model()
        self.ops = User.objects.create_user(username="usf_ops", password="pw", role="qpe_ops")
        self.client.force_login(self.ops)
        now = timezone.now()
        self.suites, self.jrs = [], []
        for i, n_fails in enumerate([2, 1, 1]):
            suite = TestSuite.objects.create(name=f"USF{i}", jenkins_folder_path=f"usf/p{i}")
            run = TestSuiteRun.objects.create(
                suite=suite, status=TestSuiteRun.Status.COMPLETED,
                total_jobs=n_fails, failed_jobs=n_fails,
                started_at=now, completed_at=now)  # slack_message_ts 없음
            self.suites.append(suite)
            for j in range(n_fails):
                job = TestSuiteJob.objects.create(
                    suite=suite, job_name=f"usf{i}-{j}", job_full_path=f"usf/{i}/{j}")
                self.jrs.append(TestSuiteJobRun.objects.create(
                    suite_run=run, job=job, status=TestSuiteJobRun.Status.FAILURE,
                    started_at=now, completed_at=now))

    def test_no_filter_shows_all_and_counts(self):
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["total_count"], 4)
        self.assertFalse(resp.context["is_filtered"])
        counts = {c["name"]: c["n"] for c in resp.context["suite_counts"]}
        self.assertEqual(counts, {"USF0": 2, "USF1": 1, "USF2": 1})

    def test_single_suite_filter(self):
        resp = self.client.get(self.URL, {"suite": str(self.suites[0].pk)})
        self.assertEqual(resp.context["total_count"], 2)
        self.assertTrue(resp.context["is_filtered"])
        shown_suites = {i["job_run"].suite_run.suite_id for i in resp.context["api_steps"]}
        self.assertEqual(shown_suites, {self.suites[0].pk})

    def test_multi_suite_filter(self):
        resp = self.client.get(self.URL, {
            "suite": [str(self.suites[0].pk), str(self.suites[2].pk)],
        })
        self.assertEqual(resp.context["total_count"], 3)
        shown_suites = {i["job_run"].suite_run.suite_id for i in resp.context["api_steps"]}
        self.assertEqual(shown_suites, {self.suites[0].pk, self.suites[2].pk})
        # 칩 체크 상태 유지용 컨텍스트
        self.assertCountEqual(
            resp.context["selected_suite_ids"],
            [str(self.suites[0].pk), str(self.suites[2].pk)],
        )

    def test_invalid_suite_id_silently_ignored(self):
        resp = self.client.get(self.URL, {"suite": "not-a-uuid"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["total_count"], 4)  # 필터 미적용
        self.assertFalse(resp.context["is_filtered"])

    def test_suite_counts_ignore_filter(self):
        """칩 건수는 필터와 무관하게 전체 대기 기준 — 다른 Suite 로 갈아탈 수 있게."""
        resp = self.client.get(self.URL, {"suite": str(self.suites[1].pk)})
        counts = {c["name"]: c["n"] for c in resp.context["suite_counts"]}
        self.assertEqual(counts, {"USF0": 2, "USF1": 1, "USF2": 1})

    def test_bulk_triage_preserves_filter_on_redirect(self):
        sid = str(self.suites[0].pk)
        resp = self.client.post("/suites/runs/untriaged/bulk-triage/", {
            "verdict": "skip",
            "reason": "테스트 사유",
            "action": "테스트 조치",
            "step_keys": [f"{self.jrs[0].pk}:0"],
            "filter_suite": [sid],
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn(f"suite={sid}", resp["Location"])

    def test_single_triage_preserves_filter_on_redirect(self):
        sid = str(self.suites[0].pk)
        resp = self.client.post(f"/suites/job-runs/{self.jrs[0].pk}/triage/", {
            "verdict": "skip",
            "filter_suite": [sid],
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn(f"suite={sid}", resp["Location"])

    def test_redirect_drops_invalid_filter_values(self):
        resp = self.client.post("/suites/runs/untriaged/bulk-triage/", {
            "verdict": "skip",
            "reason": "테스트 사유",
            "action": "테스트 조치",
            "step_keys": [f"{self.jrs[0].pk}:0"],
            "filter_suite": ["not-a-uuid"],
        })
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn("suite=", resp["Location"])


class JobRunListTests(TestCase):
    """대시보드 결과 분포 도넛 드릴다운 — Job 단위 결과 목록(result 필터)."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="jrl", password="pw", role="qpe_ops")
        self.client.force_login(self.user)
        self.suite = TestSuite.objects.create(name="JRL", jenkins_folder_path="jrl/p")
        now = timezone.now()
        self.run = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=4, started_at=now, completed_at=now)
        self.ok = self._jr("success")
        self.fail_untriaged = self._jr("failure")            # verdict="" → 장애(미분류)
        self.fail_confirmed = self._jr("failure", "failure")  # 장애
        self.skip = self._jr("failure", "skip")               # skip

    def _jr(self, status, verdict="", run=None):
        run = run or self.run
        n = TestSuiteJob.objects.count()
        job = TestSuiteJob.objects.create(
            suite=self.suite, job_name=f"jrlj{n}", job_full_path=f"jrl/j{n}")
        st = {
            "success": TestSuiteJobRun.Status.SUCCESS,
            "aborted": TestSuiteJobRun.Status.ABORTED,
        }.get(status, TestSuiteJobRun.Status.FAILURE)
        return TestSuiteJobRun.objects.create(
            suite_run=run, job=job, status=st, verdict=verdict,
            started_at=run.started_at, completed_at=run.completed_at)

    def _get(self, **params):
        return list(self.client.get("/suites/job-runs/", params).context["job_runs"])

    def test_result_success(self):
        rows = self._get(result="success")
        self.assertIn(self.ok, rows)
        for x in (self.fail_untriaged, self.fail_confirmed, self.skip):
            self.assertNotIn(x, rows)

    def test_result_failure_includes_untriaged_and_confirmed_excludes_skip(self):
        rows = self._get(result="failure")
        self.assertIn(self.fail_untriaged, rows)
        self.assertIn(self.fail_confirmed, rows)
        self.assertNotIn(self.skip, rows)
        self.assertNotIn(self.ok, rows)

    def test_result_skip_only(self):
        rows = self._get(result="skip")
        self.assertEqual(rows, [self.skip])

    def test_no_result_returns_all(self):
        rows = self._get()
        self.assertEqual(len(rows), 4)

    def test_suite_filter(self):
        other = TestSuite.objects.create(name="Other", jenkins_folder_path="oth/p")
        orun = TestSuiteRun.objects.create(
            suite=other, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, started_at=self.run.started_at, completed_at=self.run.completed_at)
        ojob = TestSuiteJob.objects.create(suite=other, job_name="oj", job_full_path="oth/j")
        ojr = TestSuiteJobRun.objects.create(
            suite_run=orun, job=ojob, status=TestSuiteJobRun.Status.SUCCESS,
            started_at=orun.started_at, completed_at=orun.completed_at)
        rows = self._get(suite=str(self.suite.pk))
        self.assertIn(self.ok, rows)
        self.assertNotIn(ojr, rows)

    def test_older_than_14_days_excluded(self):
        from datetime import timedelta
        old = timezone.now() - timedelta(days=15)
        orun = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=1, started_at=old, completed_at=old)
        ojr = self._jr("success", run=orun)
        self.assertNotIn(ojr, self._get(result="success"))

    def test_result_failure_excludes_aborted(self):
        """ABORTED(중단)는 장애가 아니므로 result=failure 목록에서 제외된다."""
        aborted = self._jr("aborted")
        rows = self._get(result="failure")
        self.assertNotIn(aborted, rows)
        self.assertIn(self.fail_untriaged, rows)  # FAILURE 는 그대로 포함

    def test_result_skip_excludes_aborted(self):
        aborted = self._jr("aborted")
        rows = self._get(result="skip")
        self.assertNotIn(aborted, rows)
        self.assertIn(self.skip, rows)


# =====================================================================
# ABORTED(중단) 은 장애가 아니다 — triage_result / annotate_triage 회귀
# =====================================================================

class AbortedTriageResultTests(TestCase):
    """triage_result·annotate_triage — 실패 Job 전부 ABORTED(중단)는 장애로 안 본다.

    - 실패 Job 전부 ABORTED(미분류) → 'aborted' (장애 아님)
    - ABORTED + FAILURE(미분류/failure) 혼재 → 'fail' (실장애 있음)
    - ABORTED + Skip 분류 FAILURE → 'skip' (실장애 없고 Skip 만)
    property(비주석 fallback 경로)·annotate_triage(주석 경로) 양쪽 모두 검증.
    """

    _n = 0

    def _run(self, job_specs):
        """job_specs: [(status, verdict), ...] — failed_jobs 는 FAILURE/ABORTED 개수 합."""
        AbortedTriageResultTests._n += 1
        n = AbortedTriageResultTests._n
        suite = TestSuite.objects.create(name=f"atr-{n}", jenkins_folder_path=f"atr/p{n}")
        failed = sum(
            1 for st, _ in job_specs
            if st in (TestSuiteJobRun.Status.FAILURE, TestSuiteJobRun.Status.ABORTED)
        )
        run = TestSuiteRun.objects.create(
            suite=suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=len(job_specs), failed_jobs=failed,
            started_at=timezone.now(), completed_at=timezone.now())
        for i, (st, verdict) in enumerate(job_specs):
            job = TestSuiteJob.objects.create(
                suite=suite, job_name=f"j{i}", job_full_path=f"atr/j{n}-{i}")
            TestSuiteJobRun.objects.create(suite_run=run, job=job, status=st, verdict=verdict)
        return run

    # ── 전부 ABORTED(미분류) → 'aborted' ──
    def test_all_aborted_is_aborted_property(self):
        run = self._run([(TestSuiteJobRun.Status.ABORTED, "")])
        self.assertEqual(run.triage_result, "aborted")

    def test_all_aborted_is_aborted_annotated(self):
        run = self._run([(TestSuiteJobRun.Status.ABORTED, "")])
        ann = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(pk=run.pk)).first()
        self.assertEqual(ann.real_failed, 0)
        self.assertEqual(ann.triage_result, "aborted")

    # ── ABORTED + FAILURE 혼재 → 'fail' ──
    def test_aborted_plus_failure_is_fail_property(self):
        run = self._run([
            (TestSuiteJobRun.Status.ABORTED, ""),
            (TestSuiteJobRun.Status.FAILURE, ""),
        ])
        self.assertEqual(run.triage_result, "fail")

    def test_aborted_plus_failure_is_fail_annotated(self):
        run = self._run([
            (TestSuiteJobRun.Status.ABORTED, ""),
            (TestSuiteJobRun.Status.FAILURE, ""),
        ])
        ann = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(pk=run.pk)).first()
        self.assertEqual(ann.real_failed, 1)
        self.assertEqual(ann.triage_result, "fail")

    # ── ABORTED + Skip 분류 FAILURE → 'skip' ──
    def test_aborted_plus_skip_is_skip_property(self):
        run = self._run([
            (TestSuiteJobRun.Status.ABORTED, ""),
            (TestSuiteJobRun.Status.FAILURE, "skip"),
        ])
        self.assertEqual(run.triage_result, "skip")

    def test_aborted_plus_skip_is_skip_annotated(self):
        run = self._run([
            (TestSuiteJobRun.Status.ABORTED, ""),
            (TestSuiteJobRun.Status.FAILURE, "skip"),
        ])
        ann = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(pk=run.pk)).first()
        self.assertEqual(ann.real_failed, 0)
        self.assertEqual(ann.triage_result, "skip")

    # ── ABORTED 인데 사람이 Failure 로 명시 확정 → 장애('fail') ──
    # Run 상세의 '🔴 FAILURE — 실제 장애로 분류' 배지와 집계가 모순되지 않아야 한다.
    def test_aborted_with_failure_verdict_is_fail_property(self):
        run = self._run([(TestSuiteJobRun.Status.ABORTED, "failure")])
        self.assertEqual(run.triage_result, "fail")

    def test_aborted_with_failure_verdict_is_fail_annotated(self):
        run = self._run([(TestSuiteJobRun.Status.ABORTED, "failure")])
        ann = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(pk=run.pk)).first()
        self.assertEqual(ann.real_failed, 1)
        self.assertEqual(ann.triage_result, "fail")

    # ── 미분류 ABORTED 의 job 단위 라벨은 'Fail(판정 대기)' 가 아니라 'Aborted' ──
    def test_untriaged_aborted_result_label_is_aborted(self):
        run = self._run([(TestSuiteJobRun.Status.ABORTED, "")])
        self.assertEqual(run.job_runs.first().result_label, "Aborted")


class RunListAbortedExclusionTests(TestCase):
    """suite_run_list f_result=fail/skip — 전부-중단(aborted) run 은 어느 필터에도 안 걸린다."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="abt_ops", password="pw", role="qpe_ops")
        self.client.force_login(self.user)
        self.suite = TestSuite.objects.create(name="AbtSuite", jenkins_folder_path="abt/p")
        self._n = 0

    def _run(self, job_specs):
        self._n += 1
        n = self._n
        failed = sum(
            1 for st, _ in job_specs
            if st in (TestSuiteJobRun.Status.FAILURE, TestSuiteJobRun.Status.ABORTED)
        )
        run = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED,
            total_jobs=len(job_specs), failed_jobs=failed,
            started_at=timezone.now(), completed_at=timezone.now())
        for i, (st, verdict) in enumerate(job_specs):
            job = TestSuiteJob.objects.create(
                suite=self.suite, job_name=f"abtj{n}-{i}", job_full_path=f"abt/j{n}-{i}")
            TestSuiteJobRun.objects.create(suite_run=run, job=job, status=st, verdict=verdict)
        return run

    def test_all_aborted_run_excluded_from_fail_filter(self):
        aborted_run = self._run([(TestSuiteJobRun.Status.ABORTED, "")])
        ids = [r.pk for r in self.client.get("/suites/runs/?result=fail").context["runs"]]
        self.assertNotIn(aborted_run.pk, ids)

    def test_all_aborted_run_excluded_from_skip_filter(self):
        aborted_run = self._run([(TestSuiteJobRun.Status.ABORTED, "")])
        ids = [r.pk for r in self.client.get("/suites/runs/?result=skip").context["runs"]]
        self.assertNotIn(aborted_run.pk, ids)

    def test_mixed_aborted_and_failure_included_in_fail_filter(self):
        run = self._run([
            (TestSuiteJobRun.Status.ABORTED, ""),
            (TestSuiteJobRun.Status.FAILURE, ""),
        ])
        ids = [r.pk for r in self.client.get("/suites/runs/?result=fail").context["runs"]]
        self.assertIn(run.pk, ids)


# =====================================================================
# UI Test Automation (TAP 연동) — docs/prd_ui_test_automation.md
# 모든 TAP 호출은 mock. 실제 TAP(tapilot.jkintra.net) 호출 금지.
# =====================================================================

class SyncTapSuitesTests(TestCase):
    """services_tap.sync_tap_suites — upsert / 제거 감지 / 장애·미설정 격리."""

    @staticmethod
    def _client(items=None, configured=True, error=None):
        c = mock.Mock()
        c.configured = configured
        if error is not None:
            c.list_suites.side_effect = error
        else:
            c.list_suites.return_value = items or []
        return c

    def test_creates_new_suite(self):
        client = self._client(items=[{
            "id": 101, "name": "Suite A", "description": "d",
            "owner_display": "홍길동", "project_id": 5, "project_name": "JK",
            "milestone_name": "M1", "case_ids": [1, 2, 3],
        }])
        n = sync_tap_suites(client)
        self.assertEqual(n, 1)
        suite = TapSuite.objects.get(tap_id=101)
        self.assertEqual(suite.name, "Suite A")
        self.assertEqual(suite.case_count, 3)
        self.assertFalse(suite.is_removed)
        self.assertIsNotNone(suite.synced_at)

    def test_updates_existing_suite(self):
        TapSuite.objects.create(tap_id=101, name="Old", case_count=1)
        client = self._client(items=[{"id": 101, "name": "New", "case_ids": [1, 2]}])
        n = sync_tap_suites(client)
        self.assertEqual(n, 1)
        suite = TapSuite.objects.get(tap_id=101)
        self.assertEqual(suite.name, "New")
        self.assertEqual(suite.case_count, 2)

    def test_marks_missing_suite_as_removed_without_deleting(self):
        stays = TapSuite.objects.create(tap_id=101, name="Stays", case_count=1)
        gone = TapSuite.objects.create(tap_id=202, name="Gone", case_count=1)
        client = self._client(items=[{"id": 101, "name": "Stays", "case_ids": [1]}])
        sync_tap_suites(client)
        gone.refresh_from_db()
        stays.refresh_from_db()
        self.assertTrue(gone.is_removed)
        self.assertFalse(stays.is_removed)
        self.assertTrue(TapSuite.objects.filter(pk=gone.pk).exists())  # 삭제 아님 — 이력 보존

    def test_tap_error_returns_neg_one_and_keeps_existing_data(self):
        existing = TapSuite.objects.create(tap_id=101, name="Keep", case_count=5)
        client = self._client(error=TapError("boom"))
        n = sync_tap_suites(client)
        self.assertEqual(n, -1)
        existing.refresh_from_db()
        self.assertEqual(existing.name, "Keep")
        self.assertFalse(existing.is_removed)

    def test_not_configured_returns_neg_one_without_calling_tap(self):
        client = self._client(configured=False)
        n = sync_tap_suites(client)
        self.assertEqual(n, -1)
        client.list_suites.assert_not_called()


class TriggerTapSuiteTests(TestCase):
    """services_tap.trigger_tap_suite — TapRun 생성(session_id/status/excluded/total_cases)."""

    def setUp(self):
        self.tap_suite = TapSuite.objects.create(tap_id=1, name="S", case_count=19)
        self.user = get_user_model().objects.create_user(
            username="tapper", password="pw", role="qpe_ops")

    def _trigger(self, data):
        with mock.patch("apps.suites.services_tap.TapClient") as MockClient:
            MockClient.return_value.run_suite.return_value = data
            return trigger_tap_suite(self.tap_suite, user=self.user)

    def test_creates_run_queued(self):
        run = self._trigger({
            "session_id": 555, "queued": True, "run_env": "dev",
            "excluded_case_ids": [3], "tap_url": "https://tapilot.example/x",
        })
        self.assertEqual(run.session_id, 555)
        self.assertEqual(run.status, TapRun.Status.QUEUED)
        self.assertEqual(run.run_env, "dev")
        self.assertEqual(run.excluded_case_ids, [3])
        self.assertEqual(run.total_cases, 19)  # suite.case_count 스냅샷
        self.assertEqual(run.triggered_by, self.user)

    def test_not_queued_is_pending(self):
        run = self._trigger({"session_id": 556, "queued": False})
        self.assertEqual(run.status, TapRun.Status.PENDING)


class PollTapRunTests(TestCase):
    """services_tap.poll_tap_run / _apply_status — 진행 갱신·종결 저장·장애 격리."""

    def setUp(self):
        self.tap_suite = TapSuite.objects.create(tap_id=1, name="S", case_count=19)
        self.run = TapRun.objects.create(
            tap_suite=self.tap_suite, session_id=900, status=TapRun.Status.RUNNING,
            total_cases=19)

    @staticmethod
    def _client(status_payload=None, detail_payload=None, status_error=None, detail_error=None):
        c = mock.Mock()
        if status_error is not None:
            c.run_status.side_effect = status_error
        else:
            c.run_status.return_value = (status_payload, 5)
        if detail_error is not None:
            c.run_detail.side_effect = detail_error
        elif detail_payload is not None:
            c.run_detail.return_value = detail_payload
        return c

    def test_running_updates_progress_without_finishing(self):
        client = self._client({
            "status": "running", "terminal": False,
            "completed_cases": 5, "passed": 4, "failed": 1, "others": 0,
        })
        poll_tap_run(self.run, client)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "running")
        self.assertEqual(self.run.completed_cases, 5)
        self.assertEqual(self.run.passed, 4)
        self.assertIsNone(self.run.finished_at)
        client.run_detail.assert_not_called()

    def test_terminal_sets_finished_at_and_saves_cases(self):
        client = self._client(
            {"status": "completed", "terminal": True, "completed_cases": 19,
             "passed": 18, "failed": 1, "others": 0},
            detail_payload={"cases": [{"result_id": 1, "title": "t1", "status": "passed"}]},
        )
        poll_tap_run(self.run, client)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "completed")
        self.assertIsNotNone(self.run.finished_at)
        self.assertEqual(
            self.run.cases,
            [{"result_id": 1, "title": "t1", "status": "passed"}],
        )
        # 케이스 JSON 은 run 행이 아니라 별도 테이블(TapRunCases)에 저장된다.
        self.assertEqual(self.run.raw_cases_json, [])

    def test_status_tap_error_leaves_run_unchanged(self):
        client = self._client(status_error=TapError("down"))
        before_status = self.run.status
        poll_tap_run(self.run, client)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, before_status)
        self.assertIsNone(self.run.finished_at)

    def test_detail_tap_error_keeps_status_update_but_no_cases(self):
        client = self._client(
            {"status": "completed", "terminal": True, "completed_cases": 19},
            detail_error=TapError("down"),
        )
        poll_tap_run(self.run, client)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "completed")  # 상태 갱신은 반영됨
        self.assertEqual(self.run.cases, [])  # 상세 조회 실패 → 케이스는 비어있음


class PollActiveTapRunsTests(TestCase):
    """services_tap.poll_active_tap_runs — 진행 중 run 만 폴링, 개별 예외 격리."""

    def setUp(self):
        self.tap_suite = TapSuite.objects.create(tap_id=1, name="S", case_count=5)

    def test_not_configured_returns_zero(self):
        with mock.patch("apps.suites.services_tap.TapClient") as MockClient:
            MockClient.return_value.configured = False
            n = poll_active_tap_runs()
        self.assertEqual(n, 0)

    def test_polls_only_active_statuses(self):
        active = TapRun.objects.create(
            tap_suite=self.tap_suite, session_id=1, status=TapRun.Status.RUNNING)
        TapRun.objects.create(
            tap_suite=self.tap_suite, session_id=2, status=TapRun.Status.COMPLETED)
        with mock.patch("apps.suites.services_tap.TapClient") as MockClient, \
                mock.patch("apps.suites.services_tap.poll_tap_run") as mock_poll:
            MockClient.return_value.configured = True
            n = poll_active_tap_runs()
        self.assertEqual(n, 1)
        polled_pks = [c.args[0].pk for c in mock_poll.call_args_list]
        self.assertEqual(polled_pks, [active.pk])

    def test_one_run_exception_does_not_block_others(self):
        TapRun.objects.create(
            tap_suite=self.tap_suite, session_id=1, status=TapRun.Status.RUNNING)
        TapRun.objects.create(
            tap_suite=self.tap_suite, session_id=2, status=TapRun.Status.QUEUED)
        with mock.patch("apps.suites.services_tap.TapClient") as MockClient, \
                mock.patch(
                    "apps.suites.services_tap.poll_tap_run",
                    side_effect=[Exception("boom"), None],
                ) as mock_poll:
            MockClient.return_value.configured = True
            n = poll_active_tap_runs()
        self.assertEqual(n, 2)  # 하나가 예외여도 나머지는 계속 폴링
        self.assertEqual(mock_poll.call_count, 2)


class CancelTapRunTests(TestCase):
    """services_tap.cancel_tap_run — TAP 취소 호출 후 즉시 1회 폴링해 상태 반영."""

    def test_cancel_calls_client_and_polls(self):
        tap_suite = TapSuite.objects.create(tap_id=1, name="S", case_count=1)
        run = TapRun.objects.create(
            tap_suite=tap_suite, session_id=42, status=TapRun.Status.RUNNING)
        with mock.patch("apps.suites.services_tap.TapClient") as MockClient:
            instance = MockClient.return_value
            instance.cancel_run.return_value = {"status": "stopped"}
            instance.run_status.return_value = ({"status": "stopped", "terminal": True}, 5)
            instance.run_detail.return_value = {"cases": []}
            cancel_tap_run(run)
        instance.cancel_run.assert_called_once_with(42)
        run.refresh_from_db()
        self.assertEqual(run.status, "stopped")
        self.assertIsNotNone(run.finished_at)


class TapRunPropertiesTests(SimpleTestCase):
    """TapRun.result_label / progress_percent / is_active — 단위 케이스(미저장 인스턴스)."""

    @staticmethod
    def _run(status, total=0, completed=0, failed=0):
        return TapRun(status=status, total_cases=total, completed_cases=completed, failed=failed)

    def test_queued_label_is_waiting(self):
        self.assertEqual(self._run(TapRun.Status.QUEUED).result_label, "대기")

    def test_pending_label_is_waiting(self):
        self.assertEqual(self._run(TapRun.Status.PENDING).result_label, "대기")

    def test_running_label(self):
        self.assertEqual(self._run(TapRun.Status.RUNNING).result_label, "실행 중")

    def test_stopped_label_is_aborted(self):
        self.assertEqual(self._run(TapRun.Status.STOPPED).result_label, "Aborted")

    def test_error_label_is_fail(self):
        self.assertEqual(self._run(TapRun.Status.ERROR).result_label, "Fail")

    def test_completed_no_failure_is_pass(self):
        r = self._run(TapRun.Status.COMPLETED, total=10, completed=10, failed=0)
        self.assertEqual(r.result_label, "Pass")

    def test_completed_with_failure_is_fail(self):
        r = self._run(TapRun.Status.COMPLETED, total=10, completed=10, failed=1)
        self.assertEqual(r.result_label, "Fail")

    def test_progress_percent_zero_total(self):
        self.assertEqual(self._run(TapRun.Status.QUEUED, total=0, completed=0).progress_percent, 0)

    def test_progress_percent_partial(self):
        r = self._run(TapRun.Status.RUNNING, total=19, completed=5)
        self.assertEqual(r.progress_percent, round(5 / 19 * 100))

    def test_progress_percent_capped_at_100(self):
        r = self._run(TapRun.Status.RUNNING, total=10, completed=15)  # 방어적 케이스(초과 보고)
        self.assertEqual(r.progress_percent, 100)

    def test_is_active_true_for_queued_pending_running(self):
        for st in (TapRun.Status.QUEUED, TapRun.Status.PENDING, TapRun.Status.RUNNING):
            self.assertTrue(self._run(st).is_active, msg=st)

    def test_is_active_false_for_terminal_statuses(self):
        for st in (TapRun.Status.COMPLETED, TapRun.Status.STOPPED, TapRun.Status.ERROR):
            self.assertFalse(self._run(st).is_active, msg=st)


class SuiteListTapTabTests(TestCase):
    """suite_list — ?tab=ui 컨텍스트(active_tab/tap_suites/tap_any_active)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="tabviewer", password="pw", role="qpe_ops")
        self.client.force_login(self.user)
        self.tap_suite = TapSuite.objects.create(
            tap_id=1, name="[JK] Regression Test (PC)", case_count=19,
            synced_at=timezone.now())
        self.removed = TapSuite.objects.create(
            tap_id=2, name="Removed", case_count=1, is_removed=True)

    def test_default_tab_is_api(self):
        resp = self.client.get("/suites/")
        self.assertEqual(resp.context["active_tab"], "api")

    def test_tab_ui_sets_active_tab_and_context(self):
        resp = self.client.get("/suites/?tab=ui")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["active_tab"], "ui")
        tap_suites = list(resp.context["tap_suites"])
        self.assertIn(self.tap_suite, tap_suites)
        self.assertNotIn(self.removed, tap_suites)  # is_removed 는 숨김

    def test_tap_any_active_reflects_running_run(self):
        resp = self.client.get("/suites/?tab=ui")
        self.assertFalse(resp.context["tap_any_active"])
        TapRun.objects.create(
            tap_suite=self.tap_suite, session_id=1, status=TapRun.Status.RUNNING)
        resp = self.client.get("/suites/?tab=ui")
        self.assertTrue(resp.context["tap_any_active"])


class TapSuiteRunViewTests(TestCase):
    """tap_suite_run — POST 전용, can_write 필요, 성공 시 TapRun 생성+ActivityLog."""

    def setUp(self):
        self.tap_suite = TapSuite.objects.create(tap_id=1, name="S", case_count=19)
        self.viewer = get_user_model().objects.create_user(
            username="viewerx", password="pw", role="viewer")
        self.writer = get_user_model().objects.create_user(
            username="writerx", password="pw", role="qpe_ops")

    def test_viewer_cannot_trigger(self):
        self.client.force_login(self.viewer)
        resp = self.client.post(f"/suites/tap/{self.tap_suite.pk}/run/")
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(TapRun.objects.filter(tap_suite=self.tap_suite).exists())

    def test_writer_trigger_creates_run_and_activity_log(self):
        self.client.force_login(self.writer)
        with mock.patch("apps.suites.services_tap.TapClient") as MockClient:
            MockClient.return_value.run_suite.return_value = {
                "session_id": 777, "queued": True, "run_env": "dev",
                "excluded_case_ids": [], "tap_url": "https://x",
            }
            resp = self.client.post(f"/suites/tap/{self.tap_suite.pk}/run/")
        self.assertEqual(resp.status_code, 302)
        run = TapRun.objects.get(tap_suite=self.tap_suite)
        self.assertEqual(run.session_id, 777)
        self.assertTrue(
            ActivityLog.objects.filter(
                action=ActivityLog.Action.RUN,
                target_type=ActivityLog.TargetType.SUITE_RUN,
                target_id=str(run.pk),
            ).exists()
        )

    def test_tap_error_shows_message_and_no_run_created(self):
        self.client.force_login(self.writer)
        with mock.patch("apps.suites.services_tap.TapClient") as MockClient:
            MockClient.return_value.run_suite.side_effect = TapError("연결 실패")
            resp = self.client.post(f"/suites/tap/{self.tap_suite.pk}/run/", follow=True)
        self.assertFalse(TapRun.objects.filter(tap_suite=self.tap_suite).exists())
        msgs = [str(m) for m in resp.context["messages"]]
        self.assertTrue(any("TAP 실행 실패" in m for m in msgs))

    def test_get_is_not_allowed_and_does_not_trigger(self):
        self.client.force_login(self.writer)
        resp = self.client.get(f"/suites/tap/{self.tap_suite.pk}/run/")
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(TapRun.objects.filter(tap_suite=self.tap_suite).exists())


class TapRunCancelViewTests(TestCase):
    """tap_run_cancel — can_write 필요, 성공 시 상태 반영+ActivityLog."""

    def setUp(self):
        self.tap_suite = TapSuite.objects.create(tap_id=1, name="S", case_count=1)
        self.viewer = get_user_model().objects.create_user(
            username="viewerc", password="pw", role="viewer")
        self.writer = get_user_model().objects.create_user(
            username="writerc", password="pw", role="qpe_ops")
        self.run = TapRun.objects.create(
            tap_suite=self.tap_suite, session_id=10, status=TapRun.Status.RUNNING)

    def test_viewer_cannot_cancel(self):
        self.client.force_login(self.viewer)
        resp = self.client.post(f"/suites/tap-runs/{self.run.pk}/cancel/")
        self.assertEqual(resp.status_code, 302)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, TapRun.Status.RUNNING)

    def test_writer_cancel_updates_status_and_logs(self):
        self.client.force_login(self.writer)
        with mock.patch("apps.suites.services_tap.TapClient") as MockClient:
            instance = MockClient.return_value
            instance.cancel_run.return_value = {}
            instance.run_status.return_value = ({"status": "stopped", "terminal": True}, 5)
            instance.run_detail.return_value = {"cases": []}
            resp = self.client.post(f"/suites/tap-runs/{self.run.pk}/cancel/")
        self.assertEqual(resp.status_code, 302)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "stopped")
        self.assertTrue(
            ActivityLog.objects.filter(
                action=ActivityLog.Action.CANCEL,
                target_type=ActivityLog.TargetType.SUITE_RUN,
                target_id=str(self.run.pk),
            ).exists()
        )


class TapRunDetailViewTests(TestCase):
    """tap_run_detail — 활성 run 은 열람 시점에 1회 폴링, 응답 200 + cases 컨텍스트."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="detailv", password="pw", role="qpe_ops")
        self.client.force_login(self.user)
        self.tap_suite = TapSuite.objects.create(tap_id=1, name="S", case_count=1)

    def test_active_run_polls_before_render(self):
        run = TapRun.objects.create(
            tap_suite=self.tap_suite, session_id=1, status=TapRun.Status.RUNNING)
        with mock.patch("apps.suites.services_tap.poll_tap_run") as mock_poll:
            resp = self.client.get(f"/suites/tap-runs/{run.pk}/")
        mock_poll.assert_called_once()
        self.assertEqual(resp.status_code, 200)

    def test_inactive_run_skips_poll(self):
        run = TapRun.objects.create(
            tap_suite=self.tap_suite, session_id=2, status=TapRun.Status.COMPLETED,
            raw_cases_json=[{"result_id": 1, "title": "t"}])
        with mock.patch("apps.suites.services_tap.poll_tap_run") as mock_poll:
            resp = self.client.get(f"/suites/tap-runs/{run.pk}/")
        mock_poll.assert_not_called()
        self.assertEqual(resp.status_code, 200)
        # 상세 뷰가 케이스 dict 에 판정(triage) 키를 덧붙인다 — 통과/기타 케이스는 None.
        self.assertEqual(resp.context["cases"], [{"result_id": 1, "title": "t", "is_failed": False, "triage": None}])


class _FakeSyncJenkinsClient:
    """services_sync.sync_api_suites 용 fake — 폴더 트리(list_children)와 워커 목록
    (list_folder_jobs)을 딕셔너리로 흉내낸다. 실패를 흉내내려면 값 대신 예외 인스턴스를 둔다.
    """

    def __init__(self, children_by_folder=None, jobs_by_path=None):
        self.children_by_folder = children_by_folder or {}
        self.jobs_by_path = jobs_by_path or {}
        self.list_children_calls = []
        self.list_folder_jobs_calls = []

    def list_children(self, folder_full_name=""):
        self.list_children_calls.append(folder_full_name)
        result = self.children_by_folder.get(folder_full_name, [])
        if isinstance(result, Exception):
            raise result
        return result

    def list_folder_jobs(self, folder_full_name):
        self.list_folder_jobs_calls.append(folder_full_name)
        result = self.jobs_by_path.get(folder_full_name, [])
        if isinstance(result, Exception):
            raise result
        return result


def _job(name, path):
    return {"name": name, "full_path": path, "url": "", "color": "blue",
            "buildable": True, "last_build_number": 1, "last_build_result": "SUCCESS",
            "last_build_duration": 100, "total_stages": 3}


class SyncApiSuitesTests(TestCase):
    """services_sync.sync_api_suites — 'api' 폴더/잡 탐색 → 미등록 Suite 자동 생성."""

    def test_creates_new_suite_for_matching_root_folder(self):
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "": [{"name": "foo-api-dev", "full_path": "foo-api-dev", "url": "u", "is_folder": True}],
            },
            jobs_by_path={"foo-api-dev": [_job("worker1", "foo-api-dev/worker1")]},
        )
        result = sync_api_suites(client)
        self.assertEqual(result, {"created": 1, "synced": 1, "candidates": ["foo-api-dev"]})
        suite = TestSuite.objects.get(jenkins_folder_path="foo-api-dev")
        self.assertEqual(suite.jenkins_base_url, "")
        self.assertEqual(suite.jenkins_folder_url, "u")
        self.assertEqual(suite.jobs.count(), 1)
        self.assertEqual(suite.jobs.first().job_full_path, "foo-api-dev/worker1")

    def test_skips_already_registered_suite_without_calling_list_folder_jobs(self):
        TestSuite.objects.create(name="foo-api-dev", jenkins_folder_path="foo-api-dev")
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "": [{"name": "foo-api-dev", "full_path": "foo-api-dev", "url": "u", "is_folder": True}],
            },
        )
        result = sync_api_suites(client)
        self.assertEqual(result, {"created": 0, "synced": 0, "candidates": []})
        self.assertEqual(TestSuite.objects.filter(jenkins_folder_path="foo-api-dev").count(), 1)
        self.assertEqual(client.list_folder_jobs_calls, [])

    def test_ignores_non_matching_folder_names(self):
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "": [{"name": "foo-ui-dev", "full_path": "foo-ui-dev", "url": "", "is_folder": True}],
            },
        )
        result = sync_api_suites(client)
        self.assertEqual(result["created"], 0)
        self.assertFalse(TestSuite.objects.filter(jenkins_folder_path="foo-ui-dev").exists())

    def test_recurses_into_non_matching_folder_to_find_nested_match(self):
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "": [{"name": "group", "full_path": "group", "url": "", "is_folder": True}],
                "group": [{"name": "bar-api-dev", "full_path": "group/bar-api-dev", "url": "", "is_folder": True}],
            },
            jobs_by_path={"group/bar-api-dev": [_job("w", "group/bar-api-dev/w")]},
        )
        result = sync_api_suites(client)
        self.assertEqual(result["created"], 1)
        self.assertTrue(TestSuite.objects.filter(jenkins_folder_path="group/bar-api-dev").exists())

    def test_matching_folder_with_no_jobs_recurses_deeper_instead_of_creating(self):
        # 'api' 가 들어간 그룹 폴더인데 자체는 워커가 없고, 한 단계 더 안에 실제 Suite 가 있는 경우.
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "": [{"name": "api-group", "full_path": "api-group", "url": "", "is_folder": True}],
                "api-group": [{"name": "real-api-suite", "full_path": "api-group/real-api-suite",
                                "url": "", "is_folder": True}],
            },
            jobs_by_path={
                "api-group": [],  # 그룹 폴더 자체는 워커 없음
                "api-group/real-api-suite": [_job("w", "api-group/real-api-suite/w")],
            },
        )
        result = sync_api_suites(client)
        self.assertEqual(result["created"], 1)
        self.assertFalse(TestSuite.objects.filter(jenkins_folder_path="api-group").exists())
        self.assertTrue(TestSuite.objects.filter(jenkins_folder_path="api-group/real-api-suite").exists())

    def test_leaf_job_with_no_children_is_not_created_and_not_recursed(self):
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "": [{"name": "lone-api-job", "full_path": "lone-api-job", "url": "", "is_folder": False}],
            },
            jobs_by_path={"lone-api-job": []},
        )
        result = sync_api_suites(client)
        self.assertEqual(result["created"], 0)
        self.assertEqual(client.list_children_calls, [""])  # 재귀 안 함(폴더 아님)

    def test_dry_run_reports_candidates_without_writing(self):
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "": [{"name": "foo-api-dev", "full_path": "foo-api-dev", "url": "", "is_folder": True}],
            },
            jobs_by_path={"foo-api-dev": [_job("worker1", "foo-api-dev/worker1")]},
        )
        result = sync_api_suites(client, dry_run=True)
        self.assertEqual(result, {"created": 0, "synced": 0, "candidates": ["foo-api-dev"]})
        self.assertFalse(TestSuite.objects.filter(jenkins_folder_path="foo-api-dev").exists())

    def test_jenkins_error_on_one_branch_does_not_abort_whole_scan(self):
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "": [
                    {"name": "broken", "full_path": "broken", "url": "", "is_folder": True},
                    {"name": "foo-api-dev", "full_path": "foo-api-dev", "url": "", "is_folder": True},
                ],
                "broken": JenkinsError("connection failed"),
            },
            jobs_by_path={"foo-api-dev": [_job("w", "foo-api-dev/w")]},
        )
        result = sync_api_suites(client)
        self.assertEqual(result["created"], 1)
        self.assertTrue(TestSuite.objects.filter(jenkins_folder_path="foo-api-dev").exists())

    def test_env_roots_are_scanned_in_addition_to_registered_parents(self):
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "external_group": [
                    {"name": "ext-api-dev", "full_path": "external_group/ext-api-dev",
                     "url": "", "is_folder": True},
                ],
            },
            jobs_by_path={"external_group/ext-api-dev": [_job("w", "external_group/ext-api-dev/w")]},
        )
        with mock.patch.dict("os.environ", {"JENKINS_API_SYNC_ROOTS": "external_group"}):
            result = sync_api_suites(client)
        self.assertEqual(result["created"], 1)
        self.assertTrue(
            TestSuite.objects.filter(jenkins_folder_path="external_group/ext-api-dev").exists()
        )

    def test_second_run_is_idempotent(self):
        client = _FakeSyncJenkinsClient(
            children_by_folder={
                "": [{"name": "foo-api-dev", "full_path": "foo-api-dev", "url": "", "is_folder": True}],
            },
            jobs_by_path={"foo-api-dev": [_job("worker1", "foo-api-dev/worker1")]},
        )
        first = sync_api_suites(client)
        second = sync_api_suites(client)
        self.assertEqual(first["created"], 1)
        self.assertEqual(second["created"], 0)
        self.assertEqual(TestSuite.objects.filter(jenkins_folder_path="foo-api-dev").count(), 1)


class SuitesApiSyncViewTests(TestCase):
    """views.suites_api_sync — admin 전용 [Jenkins 싱크] 버튼. 결과 메시지 + ActivityLog."""

    def setUp(self):
        self.admin = get_user_model().objects.create_user(
            username="syncadmin", password="pw", role="qpe_admin")
        self.regular = get_user_model().objects.create_user(
            username="syncuser", password="pw", role="qpe_ops")

    def test_non_admin_is_rejected_without_calling_sync(self):
        self.client.force_login(self.regular)
        with mock.patch("apps.suites.views.sync_api_suites") as mock_sync:
            resp = self.client.post("/suites/api-sync/")
        mock_sync.assert_not_called()
        self.assertEqual(resp.status_code, 302)

    def test_admin_post_triggers_sync_and_logs_activity(self):
        self.client.force_login(self.admin)
        with mock.patch(
            "apps.suites.views.sync_api_suites",
            return_value={"created": 2, "synced": 2, "candidates": ["a", "b"]},
        ) as mock_sync:
            resp = self.client.post("/suites/api-sync/", follow=True)
        mock_sync.assert_called_once()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            ActivityLog.objects.filter(
                action=ActivityLog.Action.UPDATE,
                target_type=ActivityLog.TargetType.SUITE,
                target_name="API 탭 Jenkins 자동 싱크",
            ).exists()
        )

    def test_admin_get_does_not_trigger_sync(self):
        self.client.force_login(self.admin)
        with mock.patch("apps.suites.views.sync_api_suites") as mock_sync:
            resp = self.client.get("/suites/api-sync/")
        mock_sync.assert_not_called()
        self.assertEqual(resp.status_code, 302)


class TapRunSlackNotifyTests(TestCase):
    """TAP Run Slack 알림 훅 — 시작/종결 전이 시에만 발송, stopped 는 silent."""

    def setUp(self):
        self.suite = TapSuite.objects.create(
            tap_id=901, name="notify-ui-suite", case_count=3)
        self.run = TapRun.objects.create(
            tap_suite=self.suite, session_id=9001,
            status=TapRun.Status.RUNNING, total_cases=3)

    def _poll_with(self, status_payload):
        fake = mock.MagicMock()
        fake.configured = True
        fake.run_status.return_value = (status_payload, 0)
        fake.run_detail.return_value = {"cases": []}
        from .services_tap import poll_tap_run
        with mock.patch("apps.notifications.services.send_tap_run_event_async") as sent:
            poll_tap_run(self.run, fake)
        return sent

    def test_completed_all_pass_sends_passed(self):
        sent = self._poll_with({"status": "completed", "terminal": True,
                                "total_cases": 3, "completed_cases": 3,
                                "passed": 3, "failed": 0, "others": 0})
        from apps.notifications import events as nev
        sent.assert_called_once()
        self.assertEqual(sent.call_args.args[0], nev.TAP_RUN_PASSED)

    def test_completed_with_fail_sends_failed(self):
        sent = self._poll_with({"status": "completed", "terminal": True,
                                "total_cases": 3, "completed_cases": 3,
                                "passed": 2, "failed": 1, "others": 0})
        from apps.notifications import events as nev
        self.assertEqual(sent.call_args.args[0], nev.TAP_RUN_FAILED)

    def test_error_sends_failed(self):
        sent = self._poll_with({"status": "error", "terminal": True,
                                "total_cases": 3, "completed_cases": 1,
                                "passed": 1, "failed": 0, "others": 0})
        from apps.notifications import events as nev
        self.assertEqual(sent.call_args.args[0], nev.TAP_RUN_FAILED)

    def test_stopped_is_silent(self):
        sent = self._poll_with({"status": "stopped", "terminal": True,
                                "total_cases": 3, "completed_cases": 1,
                                "passed": 1, "failed": 0, "others": 0})
        sent.assert_not_called()

    def test_already_terminal_no_resend(self):
        """이미 terminal 인 run 재폴링 시 알림 재발송 없음 (전이 1회 원칙)."""
        self.run.status = TapRun.Status.COMPLETED
        self.run.save(update_fields=["status"])
        sent = self._poll_with({"status": "completed", "terminal": True,
                                "total_cases": 3, "completed_cases": 3,
                                "passed": 3, "failed": 0, "others": 0})
        sent.assert_not_called()

    def test_trigger_sends_started(self):
        fake_client = mock.MagicMock()
        fake_client.run_suite.return_value = {
            "session_id": 9002, "queued": False, "run_env": "DEV",
            "excluded_case_ids": [], "tap_url": "https://tap/x"}
        from .services_tap import trigger_tap_suite
        with mock.patch("apps.suites.services_tap.TapClient", return_value=fake_client), \
             mock.patch("apps.notifications.services.send_tap_run_event_async") as sent:
            trigger_tap_suite(self.suite)
        from apps.notifications import events as nev
        sent.assert_called_once()
        self.assertEqual(sent.call_args.args[0], nev.TAP_RUN_STARTED)


class TapRetryTests(TestCase):
    """TAP Suite 재시도 — completed+실패만 재시도, 중간 실패 미발송, 최종만 집계/알림."""

    def setUp(self):
        self.suite = TapSuite.objects.create(
            tap_id=902, name="retry-ui-suite", case_count=3, retry_count=2)
        self.run = TapRun.objects.create(
            tap_suite=self.suite, session_id=9101,
            status=TapRun.Status.RUNNING, total_cases=3, attempt=1)

    def _poll_terminal(self, status, passed, failed, retrigger_ok=True):
        fake = mock.MagicMock()
        fake.configured = True
        fake.run_status.return_value = ({
            "status": status, "terminal": True, "total_cases": 3,
            "completed_cases": 3, "passed": passed, "failed": failed, "others": 0,
        }, 0)
        fake.run_detail.return_value = {"cases": []}
        trigger_client = mock.MagicMock()
        if retrigger_ok:
            trigger_client.run_suite.return_value = {
                "session_id": 9102, "queued": False, "run_env": "DEV",
                "excluded_case_ids": [], "tap_url": ""}
        else:
            from apps.integrations.tapilot import TapError
            trigger_client.run_suite.side_effect = TapError("down")
        from .services_tap import poll_tap_run
        with mock.patch("apps.suites.services_tap.TapClient", return_value=trigger_client), \
             mock.patch("apps.notifications.services.send_tap_run_event_async") as sent:
            poll_tap_run(self.run, fake)
        return sent

    def test_failed_run_retried_without_fail_notify(self):
        sent = self._poll_terminal("completed", passed=2, failed=1)
        retry = TapRun.objects.get(session_id=9102)
        self.assertEqual(retry.attempt, 2)
        self.assertEqual(retry.retry_origin_id, self.run.pk)
        sent.assert_not_called()  # 중간 실패 FAIL 미발송 + 재시도 STARTED 미발송
        self.assertTrue(ActivityLog.objects.filter(
            action=ActivityLog.Action.RETRY, target_name="[TAP] retry-ui-suite").exists())

    def test_final_attempt_failure_notifies(self):
        self.run.attempt = 2  # == retry_count → 더 재시도 없음
        self.run.save(update_fields=["attempt"])
        sent = self._poll_terminal("completed", passed=2, failed=1)
        self.assertFalse(TapRun.objects.filter(session_id=9102).exists())
        from apps.notifications import events as nev
        self.assertEqual(sent.call_args.args[0], nev.TAP_RUN_FAILED)

    def test_error_run_not_retried(self):
        sent = self._poll_terminal("error", passed=1, failed=0)
        self.assertFalse(TapRun.objects.filter(session_id=9102).exists())
        from apps.notifications import events as nev
        self.assertEqual(sent.call_args.args[0], nev.TAP_RUN_FAILED)

    def test_retry_trigger_failure_falls_back_to_notify(self):
        sent = self._poll_terminal("completed", passed=2, failed=1, retrigger_ok=False)
        from apps.notifications import events as nev
        self.assertEqual(sent.call_args.args[0], nev.TAP_RUN_FAILED)

    def test_schedule_stats_count_final_attempt_only(self):
        from apps.robustness.models import RobustnessSchedule, RobustnessTest
        rt = RobustnessTest.objects.create(name="RT-tapretry")
        sched = RobustnessSchedule.objects.create(
            robustness_test=rt, tap_suite=self.suite, interval_minutes=60,
            is_running=True, started_at=timezone.now() - timezone.timedelta(hours=1))
        first = TapRun.objects.create(
            tap_suite=self.suite, session_id=9201, status=TapRun.Status.COMPLETED,
            total_cases=3, completed_cases=3, passed=2, failed=1, attempt=1,
            robustness_schedule=sched)
        TapRun.objects.create(
            tap_suite=self.suite, session_id=9202, status=TapRun.Status.COMPLETED,
            total_cases=3, completed_cases=3, passed=3, failed=0, attempt=2,
            retry_origin=first, robustness_schedule=sched)
        s = RobustnessSchedule.objects.get(pk=sched.pk)
        self.assertEqual(s.success_count, 3)   # 최종 시도만
        self.assertEqual(s.failure_count, 0)   # 중간 시도 실패 미집계
        self.assertEqual(s.success_rate, 100.0)


class TapSuiteEditViewTests(TestCase):
    """TAP Suite Edit(재시도 횟수) — admin 전용, 클램프/검증."""

    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user(
            username="tapedit_admin", password="pw", role="qpe_admin", is_active=True)
        self.ops = User.objects.create_user(
            username="tapedit_ops", password="pw", role="qpe_ops", is_active=True)
        self.suite = TapSuite.objects.create(tap_id=903, name="edit-ui-suite", case_count=5)

    def test_admin_get_renders_form(self):
        self.client.force_login(self.admin)
        resp = self.client.get(f"/suites/tap/{self.suite.pk}/edit/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "재시도 횟수")

    def test_admin_post_saves(self):
        self.client.force_login(self.admin)
        resp = self.client.post(f"/suites/tap/{self.suite.pk}/edit/", {"retry_count": "3"})
        self.assertEqual(resp.status_code, 302)
        self.suite.refresh_from_db()
        self.assertEqual(self.suite.retry_count, 3)
        self.assertTrue(ActivityLog.objects.filter(
            action=ActivityLog.Action.UPDATE, detail="retry_count=3").exists())

    def test_zero_clamped_to_one(self):
        self.client.force_login(self.admin)
        self.client.post(f"/suites/tap/{self.suite.pk}/edit/", {"retry_count": "0"})
        self.suite.refresh_from_db()
        self.assertEqual(self.suite.retry_count, 1)

    def test_invalid_keeps_value_with_error(self):
        self.suite.retry_count = 2
        self.suite.save(update_fields=["retry_count"])
        self.client.force_login(self.admin)
        self.client.post(f"/suites/tap/{self.suite.pk}/edit/", {"retry_count": "abc"})
        self.suite.refresh_from_db()
        self.assertEqual(self.suite.retry_count, 2)

    def test_non_admin_blocked(self):
        self.client.force_login(self.ops)
        resp = self.client.post(f"/suites/tap/{self.suite.pk}/edit/", {"retry_count": "5"})
        self.assertEqual(resp.status_code, 302)
        self.suite.refresh_from_db()
        self.assertEqual(self.suite.retry_count, 1)


# =============================================
# UI(TAP) 미 장애 판정 — **실패 케이스 단위** (TapCaseTriage)
#   실패 케이스 1건 = 판정 1건. 대기 큐 / 단건·일괄 판정 / 목록 / 상세 / 마이그레이션 이관
# =============================================

from datetime import timedelta as _td_ui  # noqa: E402

_UI_CUTOFF_OPEN = "2000-01-01T00:00:00+00:00"
_ui_session = {"n": 500000}
_FAIL_BASE = 1000   # 실패 케이스 id = 1001..(1000+failed), 통과 케이스 id = 1..passed


def _ui_cases(passed, failed):
    """케이스 JSON — {case_id,title,status,section_name,raw_output_tail}. 실패 id 는 1001.. ."""
    cases = [{"case_id": i, "title": f"ok-{i}", "status": "passed",
              "section_name": "", "raw_output_tail": ""} for i in range(1, passed + 1)]
    cases += [{"case_id": _FAIL_BASE + i, "title": f"fail-{_FAIL_BASE + i}", "status": "failed",
               "section_name": "SecA", "raw_output_tail": f"boom-{_FAIL_BASE + i}",
               "tap_case_url": f"http://tap/h/?session=1&case={_FAIL_BASE + i}"}
              for i in range(1, failed + 1)]
    return cases


def _fail_ids(failed):
    return [_FAIL_BASE + i for i in range(1, failed + 1)]


def _ui_run(tap_suite, *, passed=0, failed=0, status=TapRun.Status.COMPLETED,
            offset_days=0, retry_origin=None, attempt=1, finished=True, with_cases=True):
    """TapRun 1건 생성 (started_at = now - offset_days, finished_at = +1분) + 케이스 JSON."""
    _ui_session["n"] += 1
    started = timezone.now() - _td_ui(days=offset_days)
    run = TapRun.objects.create(
        tap_suite=tap_suite, session_id=_ui_session["n"], status=status,
        total_cases=passed + failed, passed=passed, failed=failed,
        started_at=started, finished_at=(started + _td_ui(minutes=1)) if finished else None,
        retry_origin=retry_origin, attempt=attempt,
    )
    if with_cases and (passed + failed):
        run.set_cases(_ui_cases(passed, failed))
    return run


def _triage(run, case_ids, verdict, user=None):
    """TapCaseTriage 직접 생성(뷰 우회)."""
    from .models import TapCaseTriage
    TapCaseTriage.apply(run, [(cid, f"fail-{cid}") for cid in case_ids], verdict, user)


class _UiTriageBase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.ops = User.objects.create_user(username="uit_ops", password="pw", role="qpe_ops")
        self.admin = User.objects.create_user(username="uit_admin", password="pw", role="qpe_admin")
        self.viewer = User.objects.create_user(username="uit_view", password="pw", role="viewer")
        self.ts = TapSuite.objects.create(tap_id=8801, name="UiTriageSuite", case_count=10)
        self.ts2 = TapSuite.objects.create(tap_id=8802, name="UiOtherSuite", case_count=10)

    def _verdicts(self, run):
        from .models import TapCaseTriage
        return dict(TapCaseTriage.objects.filter(run=run).values_list("case_id", "verdict"))


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class TapRunUntriagedPendingTests(_UiTriageBase):
    """TapRun.untriaged_pending — completed & failed>0 & 판정 안 된 실패 케이스가 남음 & 최종 시도 & 컷오프 이후."""

    def _pending(self):
        return list(TapRun.untriaged_pending())

    def test_includes_completed_failed_unclassified(self):
        r = _ui_run(self.ts, passed=3, failed=2)
        self.assertIn(r, self._pending())

    def test_excludes_passed_only(self):
        r = _ui_run(self.ts, passed=5, failed=0)
        self.assertNotIn(r, self._pending())

    def test_excludes_non_completed_statuses(self):
        runs = [_ui_run(self.ts, passed=1, failed=2, status=st)
                for st in (TapRun.Status.STOPPED, TapRun.Status.ERROR, TapRun.Status.RUNNING,
                           TapRun.Status.QUEUED, TapRun.Status.PENDING)]
        pending = self._pending()
        for r in runs:
            self.assertNotIn(r, pending, r.status)

    def test_excludes_origin_with_retries_keeps_final_attempt(self):
        first = _ui_run(self.ts, passed=1, failed=2, attempt=1)
        final = _ui_run(self.ts, passed=1, failed=2, attempt=2, retry_origin=first)
        pending = self._pending()
        self.assertNotIn(first, pending)   # 재시도된 원본 제외
        self.assertIn(final, pending)      # 최종 시도만 대상

    def test_run_stays_until_every_failed_case_triaged(self):
        """실패 3건 run — 1건·2건 판정해도 큐에 남고(남은 건수 어노테이션), 3건 모두 판정해야 빠진다."""
        r = _ui_run(self.ts, passed=1, failed=3)
        ids = _fail_ids(3)
        _triage(r, ids[:1], "failure")
        got = TapRun.untriaged_pending().get(pk=r.pk)
        self.assertEqual(got.failed - got._triaged_n, 2)
        _triage(r, ids[1:2], "skip")
        got = TapRun.untriaged_pending().get(pk=r.pk)
        self.assertEqual(got.failed - got._triaged_n, 1)
        _triage(r, ids[2:], "failure")
        self.assertNotIn(r, self._pending())

    def test_retriage_does_not_double_count(self):
        """같은 케이스 재분류(덮어쓰기)는 판정 수를 늘리지 않는다 — unique(run, case_id)."""
        r = _ui_run(self.ts, passed=0, failed=2)
        ids = _fail_ids(2)
        _triage(r, ids[:1], "failure")
        _triage(r, ids[:1], "skip")
        self.assertEqual(TapRun.untriaged_case_count(), 1)
        self.assertIn(r, self._pending())

    def test_case_count_is_sum_of_failed_minus_triaged(self):
        a = _ui_run(self.ts, passed=1, failed=34)
        _ui_run(self.ts2, passed=1, failed=5)
        _ui_run(self.ts, passed=9, failed=0)       # 실패 0 → 제외
        self.assertEqual(TapRun.untriaged_case_count(), 39)
        _triage(a, _fail_ids(34)[:1], "failure")
        self.assertEqual(TapRun.untriaged_case_count(), 38)
        _triage(a, _fail_ids(34), "skip")           # 34건 전부(1건은 덮어쓰기)
        self.assertEqual(TapRun.untriaged_case_count(), 5)

    @override_settings(UNTRIAGED_QUEUE_SINCE_UI="2999-01-01T00:00:00+00:00")
    def test_cutoff_in_future_excludes_everything(self):
        _ui_run(self.ts, passed=1, failed=2)
        self.assertEqual(TapRun.untriaged_pending().count(), 0)
        self.assertEqual(TapRun.untriaged_case_count(), 0)

    def test_cutoff_excludes_events_before_but_keeps_after(self):
        old = _ui_run(self.ts, passed=1, failed=2, offset_days=10)
        new = _ui_run(self.ts, passed=1, failed=2, offset_days=0)
        cutoff = (timezone.now() - _td_ui(days=5)).isoformat()
        with override_settings(UNTRIAGED_QUEUE_SINCE_UI=cutoff):
            pending = self._pending()
        self.assertNotIn(old, pending)
        self.assertIn(new, pending)

    def test_cutoff_uses_started_at_when_finished_at_missing(self):
        r = _ui_run(self.ts, passed=1, failed=2, offset_days=10, finished=False)
        cutoff = (timezone.now() - _td_ui(days=5)).isoformat()
        with override_settings(UNTRIAGED_QUEUE_SINCE_UI=cutoff):
            self.assertNotIn(r, self._pending())

    def test_ordered_newest_first(self):
        older = _ui_run(self.ts, passed=1, failed=1, offset_days=3)
        newer = _ui_run(self.ts, passed=1, failed=1, offset_days=1)
        pending = self._pending()
        self.assertLess(pending.index(newer), pending.index(older))

    def test_legacy_run_verdict_is_ignored(self):
        """레거시 TapRun.verdict 는 큐 판단에 쓰지 않는다 — 케이스 판정이 없으면 여전히 대기."""
        r = _ui_run(self.ts, passed=1, failed=2)
        TapRun.objects.filter(pk=r.pk).update(verdict="skip")
        self.assertIn(r, self._pending())
        self.assertEqual(TapRun.untriaged_case_count(), 2)


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class TapRunUntriagedCasesTests(_UiTriageBase):
    """TapRun.untriaged_cases(limit) — 판정 대기 케이스 목록 (items, total)."""

    def test_item_fields(self):
        run = _ui_run(self.ts, passed=1, failed=1, with_cases=False)
        run.set_cases([{
            "case_id": 77, "title": "T77", "status": "failed", "section_name": "S",
            "raw_output_tail": "x" * 400,
            "failure_diagnosis": {"effective_label": "환경 이슈"},
            "tap_case_url": "http://tap/77", "testrail_url": "http://tr/77", "worker_node": "w1",
        }, {"case_id": 1, "title": "ok", "status": "passed"}])
        items, total = TapRun.untriaged_cases()
        self.assertEqual(total, 1)
        it = items[0]
        self.assertEqual(it["run"], run)
        self.assertEqual(it["case_id"], 77)
        self.assertEqual(it["title"], "T77")
        self.assertEqual(it["section_name"], "S")
        self.assertEqual(it["tail"], "x" * 300)          # 끝 300자
        self.assertEqual(it["diagnosis"], "환경 이슈")
        self.assertEqual(it["tap_case_url"], "http://tap/77")
        self.assertEqual(it["testrail_url"], "http://tr/77")
        self.assertEqual(it["worker_node"], "w1")
        self.assertEqual(it["key"], f"{run.pk}:77")

    def test_34_failed_cases_listed_then_shrink(self):
        run = _ui_run(self.ts, passed=3, failed=34)
        items, total = TapRun.untriaged_cases()
        self.assertEqual((len(items), total), (34, 34))
        self.assertEqual({i["case_id"] for i in items}, set(_fail_ids(34)))
        _triage(run, _fail_ids(34)[:1], "failure")
        items, total = TapRun.untriaged_cases()
        self.assertEqual((len(items), total), (33, 33))
        self.assertNotIn(_fail_ids(34)[0], {i["case_id"] for i in items})
        _triage(run, _fail_ids(34), "skip")
        self.assertEqual(TapRun.untriaged_cases(), ([], 0))

    def test_passed_cases_excluded(self):
        _ui_run(self.ts, passed=5, failed=2)
        items, _ = TapRun.untriaged_cases()
        self.assertTrue(all(i["title"].startswith("fail-") for i in items))
        self.assertEqual(len(items), 2)

    def test_runs_newest_first_cases_in_order(self):
        older = _ui_run(self.ts, passed=0, failed=2, offset_days=2)
        newer = _ui_run(self.ts, passed=0, failed=2, offset_days=1)
        items, _ = TapRun.untriaged_cases()
        self.assertEqual([i["run"] for i in items], [newer, newer, older, older])
        self.assertEqual([i["case_id"] for i in items[:2]], _fail_ids(2))

    def test_run_without_case_json_yields_no_items(self):
        _ui_run(self.ts, passed=0, failed=3, with_cases=False)
        items, total = TapRun.untriaged_cases()
        self.assertEqual(items, [])
        self.assertEqual(total, 3)        # total 은 SQL 집계(failed − 판정 수) — JSON 이 없어도 건수는 잡힌다

    def test_limit_truncates_with_sql_total(self):
        _ui_run(self.ts, passed=0, failed=5)
        _ui_run(self.ts, passed=0, failed=5, offset_days=1)
        items, total = TapRun.untriaged_cases(limit=5)
        self.assertEqual(len(items), 5)
        self.assertEqual(total, 10)       # 한도에서 멈춰도 total 은 전체 대기 건수

    def test_single_run_over_limit_is_cut(self):
        _ui_run(self.ts, passed=0, failed=7)
        items, total = TapRun.untriaged_cases(limit=3)
        self.assertEqual((len(items), total), (3, 7))


@override_settings(UNTRIAGED_QUEUE_SINCE="2000-01-01T00:00:00+00:00",
                   UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class UntriagedListKindTests(_UiTriageBase):
    """untriaged_list ?kind=api|ui — 기본 api, 잘못된 값 → api, 탭 컨텍스트(UI 는 케이스 단위)."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.ops)
        # API 대기 1건
        suite = TestSuite.objects.create(name="UKApi", jenkins_folder_path="uk/p")
        now = timezone.now()
        srun = TestSuiteRun.objects.create(
            suite=suite, status=TestSuiteRun.Status.COMPLETED, total_jobs=1,
            failed_jobs=1, started_at=now, completed_at=now)
        job = TestSuiteJob.objects.create(suite=suite, job_name="ukj", job_full_path="uk/j")
        self.jr = TestSuiteJobRun.objects.create(
            suite_run=srun, job=job, status=TestSuiteJobRun.Status.FAILURE,
            started_at=now, completed_at=now)
        # UI 대기: run 2건(실패 2 + 4 = 케이스 6건) (+ 제외 대상 1건)
        self.tr1 = _ui_run(self.ts, passed=1, failed=2)
        self.tr2 = _ui_run(self.ts2, passed=0, failed=4)
        _ui_run(self.ts, passed=3, failed=0)

    def test_default_kind_is_api(self):
        resp = self.client.get("/suites/runs/untriaged/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["kind"], "api")
        self.assertIn(self.jr, [i["job_run"] for i in resp.context["api_steps"]])
        self.assertNotIn("tap_cases", resp.context)

    def test_invalid_kind_falls_back_to_api(self):
        for bad in ("bogus", "UI", "", "ui;x"):
            resp = self.client.get("/suites/runs/untriaged/", {"kind": bad})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.context["kind"], "api", bad)

    def test_kind_ui_context_counts_cases(self):
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["kind"], "ui")
        cases = resp.context["tap_cases"]
        self.assertEqual(len(cases), 6)
        self.assertEqual({c["run"] for c in cases}, {self.tr1, self.tr2})
        self.assertEqual(resp.context["api_steps"], [])
        self.assertEqual(resp.context["api_count"], 1)
        self.assertEqual(resp.context["ui_count"], 6)       # run 수(2)가 아니라 케이스 수
        self.assertEqual(resp.context["total_count"], 6)
        self.assertEqual(resp.context["shown_count"], 6)
        self.assertFalse(resp.context["truncated"])
        self.assertContains(resp, "UiTriageSuite")
        self.assertContains(resp, "fail-1001")

    def test_ui_rows_have_tap_deeplink_next_to_failure_log(self):
        """실패 로그 보기 옆 «TAP 에서 확인하기» — 해당 케이스 딥링크(session+case)."""
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertContains(resp, "TAP 에서 확인하기", count=6)
        self.assertContains(resp, 'href="http://tap/h/?session=1&amp;case=1001"')

    def test_ui_row_without_log_still_has_tap_link(self):
        run = _ui_run(self.ts, passed=0, failed=1)
        cases = _ui_cases(0, 1)
        cases[0]["raw_output_tail"] = ""
        cases[0]["case_id"] = 9001
        cases[0]["tap_case_url"] = "http://tap/h/?session=9&case=9001"
        run.set_cases(cases)
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertContains(resp, "TAP 에서 확인하기", count=7)
        self.assertContains(resp, 'href="http://tap/h/?session=9&amp;case=9001"')

    def test_tap_run_detail_failed_case_has_tap_link(self):
        resp = self.client.get(f"/suites/tap-runs/{self.tr1.pk}/")
        self.assertContains(resp, "TAP 에서 확인하기", count=2)

    def test_ui_rows_have_case_checkbox_and_per_case_triage_url(self):
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertContains(resp, 'name="case_keys"', count=6)
        self.assertContains(resp, f'value="{self.tr1.pk}:1001"')
        self.assertContains(resp, f"/suites/tap-runs/{self.tr1.pk}/cases/1001/triage/")
        self.assertNotContains(resp, 'name="tap_run_ids"')

    def test_tab_counts_present_on_both_tabs(self):
        for kind in ("api", "ui"):
            resp = self.client.get(f"/suites/runs/untriaged/?kind={kind}")
            self.assertEqual(resp.context["api_count"], 1, kind)
            self.assertEqual(resp.context["ui_count"], 6, kind)
            self.assertContains(resp, "?kind=api")
            self.assertContains(resp, "?kind=ui")

    def test_ui_count_drops_as_cases_triaged(self):
        _triage(self.tr2, _fail_ids(4)[:2], "failure")
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertEqual(resp.context["ui_count"], 4)
        self.assertEqual(len(resp.context["tap_cases"]), 4)

    def test_ui_empty_queue_renders(self):
        TapRun.objects.all().delete()
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["ui_count"], 0)
        self.assertEqual(resp.context["tap_cases"], [])

    def test_ui_queue_paginates_50_per_page(self):
        TapRun.objects.all().delete()
        for _ in range(203):
            _ui_run(self.ts, passed=0, failed=1)
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertEqual(resp.context["shown_count"], 50)
        self.assertEqual(resp.context["ui_count"], 203)
        self.assertEqual(resp.context["total_count"], 203)
        self.assertEqual(resp.context["pg"]["num_pages"], 5)
        self.assertContains(resp, "1~50")
        last = self.client.get("/suites/runs/untriaged/?kind=ui&page=5")
        self.assertEqual(last.context["shown_count"], 3)
        self.assertEqual((last.context["pg"]["start"], last.context["pg"]["end"]), (201, 203))

    def test_ui_single_run_with_over_200_cases_all_reachable(self):
        TapRun.objects.all().delete()
        _ui_run(self.ts, passed=0, failed=250)
        seen = []
        for page in range(1, 6):
            resp = self.client.get(f"/suites/runs/untriaged/?kind=ui&page={page}")
            seen += [c["key"] for c in resp.context["tap_cases"]]
        self.assertEqual(len(seen), 250)
        self.assertEqual(len(set(seen)), 250)      # 한 Run 안에서도 중복/누락 없이 이어짐

    def test_viewer_sees_ui_queue_without_triage_controls(self):
        """Viewer 는 판정 큐 화면(/suites/runs/ prefix 허용) 열람은 가능하되 판정 컨트롤은 비노출."""
        self.client.force_login(self.viewer)
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'name="case_keys"')   # 판정 체크박스 비노출
        self.assertNotContains(resp, "/triage/")


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class TapCaseTriageViewTests(_UiTriageBase):
    """tap_case_triage — 실패 케이스 1건 POST 판정, 재분류, 권한, 대상 제한, 리다이렉트."""

    def setUp(self):
        super().setUp()
        self.run = _ui_run(self.ts, passed=3, failed=2)
        self.c1, self.c2 = _fail_ids(2)

    def _url(self, case_id=None, run=None):
        return f"/suites/tap-runs/{(run or self.run).pk}/cases/{case_id or self.c1}/triage/"

    def test_ops_failure_saves_one_case_only(self):
        from .models import TapCaseTriage
        self.client.force_login(self.ops)
        resp = self.client.post(self._url(), {"verdict": "failure", "reason": "장애 사유"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("kind=ui", resp["Location"])
        t = TapCaseTriage.objects.get(run=self.run, case_id=self.c1)
        self.assertEqual(t.verdict, "failure")
        self.assertEqual(t.triaged_by, self.ops)
        self.assertIsNotNone(t.triaged_at)
        self.assertEqual(t.case_title, f"fail-{self.c1}")
        self.assertEqual(self._verdicts(self.run), {self.c1: "failure"})   # 다른 케이스는 미판정
        self.assertIn(self.run, list(TapRun.untriaged_pending()))          # 1건 남아 큐에 잔류
        self.assertEqual(TapRun.untriaged_case_count(), 1)

    def test_ops_skip_verdict(self):
        self.client.force_login(self.ops)
        self.client.post(self._url(), {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})
        self.assertEqual(self._verdicts(self.run), {self.c1: "skip"})

    def test_all_cases_triaged_removes_run_from_queue(self):
        self.client.force_login(self.ops)
        self.client.post(self._url(self.c1), {"verdict": "failure", "reason": "장애 사유"})
        self.client.post(self._url(self.c2), {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})
        self.assertNotIn(self.run, list(TapRun.untriaged_pending()))
        self.assertEqual(TapRun.untriaged_case_count(), 0)

    def test_legacy_run_verdict_not_written(self):
        self.client.force_login(self.ops)
        self.client.post(self._url(), {"verdict": "failure", "reason": "장애 사유"})
        self.run.refresh_from_db()
        self.assertEqual(self.run.verdict, "")
        self.assertIsNone(self.run.triaged_by)

    def test_activity_log_written(self):
        self.client.force_login(self.ops)
        self.client.post(self._url(), {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})
        log = ActivityLog.objects.filter(action="tap_run_triaged").latest("created_at")
        self.assertEqual(log.user, self.ops)
        self.assertIn("verdict=skip", log.detail)
        self.assertIn(f"case_id={self.c1}", log.detail)
        self.assertIn("UiTriageSuite", log.target_name)

    def test_reclassify_overwrites_without_duplicate(self):
        from .models import TapCaseTriage
        self.client.force_login(self.ops)
        self.client.post(self._url(), {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})
        self.client.force_login(self.admin)
        self.client.post(self._url(), {"verdict": "failure", "reason": "장애 사유"})
        self.assertEqual(TapCaseTriage.objects.filter(run=self.run, case_id=self.c1).count(), 1)
        t = TapCaseTriage.objects.get(run=self.run, case_id=self.c1)
        self.assertEqual(t.verdict, "failure")
        self.assertEqual(t.triaged_by, self.admin)

    def test_viewer_rejected(self):
        self.client.force_login(self.viewer)
        resp = self.client.post(self._url(), {"verdict": "failure", "reason": "장애 사유"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(self.run), {})
        self.assertFalse(ActivityLog.objects.filter(action="tap_run_triaged").exists())

    def test_viewer_view_level_rejection_message_and_nothing_saved(self):
        """미들웨어를 우회해 뷰를 직접 호출해도 can_write 가 한 번 더 막고 에러 메시지를 남긴다."""
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory
        from . import views
        req = RequestFactory().post(self._url(), {"verdict": "failure", "reason": "장애 사유"})
        req.user = self.viewer
        req.session = {}
        req._messages = FallbackStorage(req)
        resp = views.tap_case_triage(req, pk=self.run.pk, case_id=self.c1)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("판정 권한이 없습니다", [str(m) for m in req._messages][0])
        self.assertEqual(self._verdicts(self.run), {})

    def test_invalid_verdict_rejected(self):
        self.client.force_login(self.ops)
        for bad in ("bogus", "", "FAILURE"):
            self.client.post(self._url(), {"verdict": bad})
        self.assertEqual(self._verdicts(self.run), {})

    def test_passed_case_id_rejected(self):
        """통과 케이스(id=1)는 판정 대상이 아님."""
        self.client.force_login(self.ops)
        self.client.post(self._url(1), {"verdict": "failure", "reason": "장애 사유"})
        self.assertEqual(self._verdicts(self.run), {})

    def test_unknown_case_id_rejected(self):
        self.client.force_login(self.ops)
        self.client.post(self._url(999999), {"verdict": "failure", "reason": "장애 사유"})
        self.assertEqual(self._verdicts(self.run), {})

    def test_case_of_other_run_rejected(self):
        """다른 run 의 실패 케이스 id 로는 이 run 에 판정할 수 없다."""
        other = _ui_run(self.ts, passed=0, failed=5)   # 1001..1005
        self.client.force_login(self.ops)
        self.client.post(self._url(_fail_ids(5)[-1]), {"verdict": "failure", "reason": "장애 사유"})  # 1005 는 self.run 에 없음
        self.assertEqual(self._verdicts(self.run), {})
        self.assertEqual(self._verdicts(other), {})

    def test_non_completed_run_rejected(self):
        running = _ui_run(self.ts, passed=0, failed=3, status=TapRun.Status.RUNNING)
        self.client.force_login(self.ops)
        self.client.post(self._url(self.c1, running), {"verdict": "failure", "reason": "장애 사유"})
        self.assertEqual(self._verdicts(running), {})

    def test_get_does_not_mutate(self):
        self.client.force_login(self.ops)
        resp = self.client.get(self._url(), {"verdict": "failure"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(self.run), {})

    def test_next_run_detail_redirects_to_detail(self):
        self.client.force_login(self.ops)
        resp = self.client.post(self._url(), {"verdict": "failure", "reason": "장애 사유", "next": "run_detail"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], f"/suites/tap-runs/{self.run.pk}/")
        self.assertEqual(self._verdicts(self.run), {self.c1: "failure"})

    def test_unknown_run_404(self):
        self.client.force_login(self.ops)
        resp = self.client.post(f"/suites/tap-runs/{uuid.uuid4()}/cases/{self.c1}/triage/",
                                {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})
        self.assertEqual(resp.status_code, 404)

    def test_old_run_level_triage_url_removed(self):
        self.client.force_login(self.ops)
        resp = self.client.post(f"/suites/tap-runs/{self.run.pk}/triage/", {"verdict": "failure", "reason": "장애 사유"})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._verdicts(self.run), {})


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class UntriagedBulkTriageUiTests(_UiTriageBase):
    """untriaged_bulk_triage_ui — case_keys("<run uuid>:<case_id>") 일괄 판정."""

    URL = "/suites/runs/untriaged/ui/bulk-triage/"

    def setUp(self):
        super().setUp()
        # run0: 실패 3 / run1: 실패 2 (다른 suite) / run2: 실패 1
        self.runs = [_ui_run(self.ts, passed=1, failed=3),
                     _ui_run(self.ts2, passed=1, failed=2),
                     _ui_run(self.ts, passed=1, failed=1)]

    @staticmethod
    def _key(run, cid):
        return f"{run.pk}:{cid}"

    def _post(self, user, keys, verdict, extra=None):
        self.client.force_login(user)
        data = {"verdict": verdict, "case_keys": list(keys)}
        if verdict == "failure":
            data["reason"] = "장애 사유"
        if verdict == "skip":
            data["reason"] = "테스트 사유"
            data["action"] = "테스트 조치"
        if extra:
            data.update(extra)
        return self.client.post(self.URL, data)

    def _total_triaged(self):
        from .models import TapCaseTriage
        return TapCaseTriage.objects.count()

    def test_bulk_failure_across_runs(self):
        keys = [self._key(self.runs[0], 1001), self._key(self.runs[0], 1002),
                self._key(self.runs[1], 1001)]
        resp = self._post(self.ops, keys, "failure")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("kind=ui", resp["Location"])
        self.assertEqual(self._verdicts(self.runs[0]), {1001: "failure", 1002: "failure"})
        self.assertEqual(self._verdicts(self.runs[1]), {1001: "failure"})
        self.assertEqual(self._verdicts(self.runs[2]), {})
        from .models import TapCaseTriage
        t = TapCaseTriage.objects.get(run=self.runs[0], case_id=1001)
        self.assertEqual(t.triaged_by, self.ops)
        self.assertIsNotNone(t.triaged_at)
        self.assertEqual(t.case_title, "fail-1001")
        # 남은 대기: 6 - 3
        self.assertEqual(TapRun.untriaged_case_count(), 3)
        log = ActivityLog.objects.filter(action="tap_run_triaged").latest("created_at")
        self.assertIn("일괄 판정 3건", log.target_name)
        self.assertIn("verdict=failure", log.detail)

    def test_bulk_skip_all_removes_runs_from_queue(self):
        keys = [self._key(r, cid) for r in self.runs for cid in _fail_ids(r.failed)]
        self._post(self.ops, keys, "skip")
        self.assertEqual(self._total_triaged(), 6)
        self.assertEqual(TapRun.untriaged_pending().count(), 0)

    def test_bulk_overwrites_existing_verdict(self):
        _triage(self.runs[0], [1001], "skip")
        self._post(self.ops, [self._key(self.runs[0], 1001)], "failure")
        self.assertEqual(self._verdicts(self.runs[0]), {1001: "failure"})
        self.assertEqual(self._total_triaged(), 1)

    def test_invalid_verdict_400(self):
        for bad in ("bogus", ""):
            resp = self._post(self.ops, [self._key(self.runs[0], 1001)], bad)
            self.assertEqual(resp.status_code, 400, bad)
        self.assertEqual(self._total_triaged(), 0)

    def test_invalid_key_format_400(self):
        self.client.force_login(self.ops)
        for bad in ("not-a-key", "not-a-uuid:1001", f"{self.runs[0].pk}:abc", f"{self.runs[0].pk}"):
            resp = self.client.post(self.URL, {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치", "case_keys": [bad]})
            self.assertEqual(resp.status_code, 400, bad)
        self.assertEqual(self._total_triaged(), 0)

    def test_one_bad_key_among_good_rejects_whole_request(self):
        resp = self._post(self.ops, [self._key(self.runs[0], 1001), "garbage"], "failure")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._total_triaged(), 0)

    def test_old_tap_run_ids_param_is_not_accepted(self):
        self.client.force_login(self.ops)
        resp = self.client.post(self.URL, {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치",
                                           "tap_run_ids": [str(self.runs[0].pk)]})
        self.assertEqual(resp.status_code, 302)    # case_keys 없음 → 안내 후 복귀
        self.assertEqual(self._total_triaged(), 0)

    def test_more_than_300_keys_400(self):
        self.client.force_login(self.ops)
        keys = [f"{uuid.uuid4()}:{i}" for i in range(301)]
        resp = self.client.post(self.URL, {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치", "case_keys": keys})
        self.assertEqual(resp.status_code, 400)

    def test_exactly_300_keys_not_400(self):
        self.client.force_login(self.ops)
        keys = [f"{uuid.uuid4()}:{i}" for i in range(300)]
        resp = self.client.post(self.URL, {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치", "case_keys": keys})
        self.assertEqual(resp.status_code, 302)   # 대상 없음 → 안내 후 큐 복귀

    def test_viewer_rejected(self):
        resp = self._post(self.viewer, [self._key(self.runs[0], 1001)], "failure")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_triaged(), 0)
        self.assertFalse(ActivityLog.objects.filter(action="tap_run_triaged").exists())

    def test_no_keys_redirects_without_change(self):
        self.client.force_login(self.ops)
        resp = self.client.post(self.URL, {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_triaged(), 0)
        self.assertFalse(ActivityLog.objects.filter(action="tap_run_triaged").exists())

    def test_non_failed_keys_skipped_no_log(self):
        """통과 케이스 / 없는 케이스 / 미완료 run / 없는 run 키는 건너뛰고 아무것도 저장하지 않는다."""
        running = _ui_run(self.ts, passed=0, failed=2, status=TapRun.Status.RUNNING)
        keys = [self._key(self.runs[0], 1),            # 통과 케이스
                self._key(self.runs[0], 999999),       # 없는 케이스
                self._key(running, 1001),              # 미완료 run
                f"{uuid.uuid4()}:1001"]                # 없는 run
        resp = self._post(self.ops, keys, "failure")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_triaged(), 0)
        self.assertFalse(ActivityLog.objects.filter(action="tap_run_triaged").exists())

    def test_only_failed_keys_in_mixed_selection_processed(self):
        keys = [self._key(self.runs[0], 1001), self._key(self.runs[0], 1),
                self._key(self.runs[0], 999999)]
        self._post(self.ops, keys, "skip")
        self.assertEqual(self._verdicts(self.runs[0]), {1001: "skip"})
        log = ActivityLog.objects.filter(action="tap_run_triaged").latest("created_at")
        self.assertIn("일괄 판정 1건", log.target_name)

    def test_duplicate_keys_counted_once(self):
        k = self._key(self.runs[0], 1001)
        self._post(self.ops, [k, k], "failure")
        self.assertEqual(self._total_triaged(), 1)

    def test_legacy_run_verdict_not_written(self):
        self._post(self.ops, [self._key(self.runs[0], 1001)], "failure")
        self.runs[0].refresh_from_db()
        self.assertEqual(self.runs[0].verdict, "")

    def test_get_does_not_mutate(self):
        self.client.force_login(self.ops)
        resp = self.client.get(self.URL, {"verdict": "failure"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_triaged(), 0)


class TapRunListViewTests(_UiTriageBase):
    """tap_run_list — 대시보드 UI 도넛 드릴다운 (14일·최종 시도·완료만) + 케이스 판정 건수 배지."""

    URL = "/suites/tap-runs/"

    def setUp(self):
        super().setUp()
        self.client.force_login(self.ops)
        self.ok = _ui_run(self.ts, passed=5, failed=0)
        self.unclassified = _ui_run(self.ts, passed=2, failed=3)
        self.failure = _ui_run(self.ts, passed=0, failed=2)          # 전부 장애 판정
        _triage(self.failure, _fail_ids(2), "failure")
        self.skip = _ui_run(self.ts2, passed=0, failed=4)            # 전부 skip 판정
        _triage(self.skip, _fail_ids(4), "skip")
        self.mixed = _ui_run(self.ts, passed=1, failed=4)            # skip 1 · 장애 1 · 미분류 2
        _triage(self.mixed, _fail_ids(4)[:1], "skip")
        _triage(self.mixed, _fail_ids(4)[1:2], "failure")

    def _runs(self, **params):
        resp = self.client.get(self.URL, params)
        self.assertEqual(resp.status_code, 200)
        return resp, set(resp.context["tap_runs"])

    def test_no_filter_lists_all_completed(self):
        _, runs = self._runs()
        self.assertEqual(runs, {self.ok, self.unclassified, self.failure, self.skip, self.mixed})

    def test_result_success_filter(self):
        resp, runs = self._runs(result="success")
        self.assertEqual(resp.context["f_result"], "success")
        self.assertEqual(runs, {self.ok, self.unclassified, self.mixed})   # passed>0

    def test_result_failure_filter(self):
        """failure = Skip 판정 아닌 실패 케이스가 1건 이상(미분류 포함). 전부 skip 인 run 은 제외."""
        _, runs = self._runs(result="failure")
        self.assertEqual(runs, {self.unclassified, self.failure, self.mixed})

    def test_result_skip_filter(self):
        """skip = skip 판정 케이스가 1건 이상 — 일부만 skip 인 run 도 포함."""
        _, runs = self._runs(result="skip")
        self.assertEqual(runs, {self.skip, self.mixed})

    def test_invalid_result_ignored(self):
        resp, runs = self._runs(result="bogus")
        self.assertEqual(resp.context["f_result"], "")
        self.assertEqual(len(runs), 5)

    def test_suite_filter(self):
        resp, runs = self._runs(suite=str(self.ts2.pk))
        self.assertEqual(runs, {self.skip})
        self.assertEqual(resp.context["f_suite"], str(self.ts2.pk))

    def test_invalid_suite_uuid_ignored(self):
        resp, runs = self._runs(suite="not-a-uuid")
        self.assertEqual(resp.context["f_suite"], "")
        self.assertEqual(len(runs), 5)

    def test_unknown_suite_uuid_yields_empty(self):
        _, runs = self._runs(suite=str(uuid.uuid4()))
        self.assertEqual(runs, set())

    def test_suite_and_result_combined(self):
        _, runs = self._runs(suite=str(self.ts.pk), result="failure")
        self.assertEqual(runs, {self.unclassified, self.failure, self.mixed})

    def test_row_badge_counts(self):
        resp, _ = self._runs()
        by_pk = {r.pk: r for r in resp.context["tap_runs"]}
        m = by_pk[self.mixed.pk]
        self.assertEqual((m.skip_n, m.failure_n, m.untriaged_n), (1, 1, 2))
        u = by_pk[self.unclassified.pk]
        self.assertEqual((u.skip_n, u.failure_n, u.untriaged_n), (0, 0, 3))
        s = by_pk[self.skip.pk]
        self.assertEqual((s.skip_n, s.failure_n, s.untriaged_n), (4, 0, 0))
        f = by_pk[self.failure.pk]
        self.assertEqual((f.skip_n, f.failure_n, f.untriaged_n), (0, 2, 0))
        o = by_pk[self.ok.pk]
        self.assertEqual((o.skip_n, o.failure_n, o.untriaged_n), (0, 0, 0))

    def test_renders_case_count_badges(self):
        resp = self.client.get(self.URL)
        self.assertContains(resp, "PASS")
        self.assertContains(resp, "🔴 장애 2")      # failure run
        self.assertContains(resp, "⏭️ Skip 4")      # skip run
        self.assertContains(resp, "FAIL 3")         # unclassified run
        self.assertContains(resp, "FAIL 2")         # mixed run 미분류 2

    def test_excludes_older_than_14_days(self):
        old = _ui_run(self.ts, passed=1, failed=1, offset_days=15)
        _, runs = self._runs()
        self.assertNotIn(old, runs)

    def test_excludes_retried_origin_includes_final(self):
        first = _ui_run(self.ts, passed=1, failed=1, attempt=1)
        final = _ui_run(self.ts, passed=2, failed=0, attempt=2, retry_origin=first)
        _, runs = self._runs()
        self.assertNotIn(first, runs)
        self.assertIn(final, runs)

    def test_excludes_non_completed(self):
        others = [_ui_run(self.ts, passed=1, failed=1, status=st)
                  for st in (TapRun.Status.RUNNING, TapRun.Status.STOPPED, TapRun.Status.ERROR)]
        _, runs = self._runs()
        for r in others:
            self.assertNotIn(r, runs)

    def test_ordered_newest_first(self):
        older = _ui_run(self.ts, passed=1, failed=0, offset_days=3)
        resp, _ = self._runs()
        lst = list(resp.context["tap_runs"])
        self.assertLess(lst.index(self.ok), lst.index(older))

    def test_viewer_can_get(self):
        self.client.force_login(self.viewer)
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 200)

    def test_unauthenticated_redirects_to_login(self):
        self.client.logout()
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/accounts/login", resp["Location"])


class TapRunDetailTriageCardTests(_UiTriageBase):
    """tap_run_detail — 케이스별 판정 버튼/배지 + 요약 카드 (completed & failed>0) + can_write 버튼."""

    def _get(self, user, run):
        self.client.force_login(user)
        return self.client.get(f"/suites/tap-runs/{run.pk}/")

    def _case_url(self, run, cid):
        return f"/suites/tap-runs/{run.pk}/cases/{cid}/triage/"

    def test_card_shown_with_pending_counts(self):
        run = _ui_run(self.ts, passed=1, failed=2)
        resp = self._get(self.ops, run)
        self.assertContains(resp, "장애 판정 (실패 케이스 2건)")
        self.assertEqual(resp.context["triage_failure"], 0)
        self.assertEqual(resp.context["triage_skip"], 0)
        self.assertEqual(resp.context["triage_pending"], 2)
        self.assertTrue(resp.context["can_triage"])

    def test_card_hidden_for_passed_only(self):
        run = _ui_run(self.ts, passed=3, failed=0)
        resp = self._get(self.ops, run)
        self.assertNotContains(resp, "장애 판정")
        self.assertFalse(resp.context["can_triage"])

    def test_card_hidden_for_non_completed(self):
        run = _ui_run(self.ts, passed=0, failed=2, status=TapRun.Status.STOPPED)
        resp = self._get(self.ops, run)
        self.assertNotContains(resp, "장애 판정")
        self.assertFalse(resp.context["can_triage"])
        self.assertNotContains(resp, "/triage/")

    def test_buttons_per_failed_case_for_writer(self):
        run = _ui_run(self.ts, passed=2, failed=2)
        resp = self._get(self.ops, run)
        for cid in _fail_ids(2):
            self.assertContains(resp, self._case_url(run, cid), count=2)   # 장애/Skip 폼 2개
        self.assertNotContains(resp, self._case_url(run, 1))                # 통과 케이스엔 없음
        self.assertContains(resp, 'name="verdict" value="failure"', count=2)
        self.assertContains(resp, 'name="verdict" value="skip"', count=2)
        self.assertContains(resp, 'name="next" value="run_detail"', count=4)

    def test_buttons_hidden_for_viewer_but_card_and_badges_visible(self):
        run = _ui_run(self.ts, passed=1, failed=2)
        _triage(run, _fail_ids(2)[:1], "skip", self.ops)
        resp = self._get(self.viewer, run)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "장애 판정")
        self.assertContains(resp, "SKIP")
        self.assertNotContains(resp, "/triage/")
        self.assertNotContains(resp, 'name="verdict"')

    def test_summary_counts_track_per_case_verdicts(self):
        run = _ui_run(self.ts, passed=1, failed=5)
        ids = _fail_ids(5)
        _triage(run, ids[:2], "failure", self.ops)
        _triage(run, ids[2:3], "skip", self.ops)
        resp = self._get(self.ops, run)
        self.assertEqual(resp.context["triage_failure"], 2)
        self.assertEqual(resp.context["triage_skip"], 1)
        self.assertEqual(resp.context["triage_pending"], 2)
        by_id = {c["case_id"]: c for c in resp.context["cases"]}
        self.assertEqual(by_id[ids[0]]["triage"].verdict, "failure")
        self.assertEqual(by_id[ids[2]]["triage"].verdict, "skip")
        self.assertIsNone(by_id[ids[4]]["triage"])
        self.assertIsNone(by_id[1]["triage"])     # 통과 케이스는 항상 None

    def test_case_row_shows_verdict_and_triager(self):
        run = _ui_run(self.ts, passed=1, failed=2)
        self.client.force_login(self.ops)
        self.client.post(self._case_url(run, _fail_ids(2)[0]), {"verdict": "failure", "reason": "장애 사유"})
        resp = self.client.get(f"/suites/tap-runs/{run.pk}/")
        self.assertContains(resp, "🔴 장애")
        self.assertContains(resp, "uit_ops")
        self.assertEqual(resp.context["triage_failure"], 1)
        self.assertEqual(resp.context["triage_pending"], 1)

    def test_case_row_shows_skip_badge(self):
        run = _ui_run(self.ts, passed=1, failed=1)
        _triage(run, _fail_ids(1), "skip", self.ops)
        self.assertContains(self._get(self.ops, run), "⏭️ SKIP")

    def test_post_with_next_returns_to_detail_and_updates_counts(self):
        run = _ui_run(self.ts, passed=0, failed=1)
        self.client.force_login(self.ops)
        resp = self.client.post(self._case_url(run, _fail_ids(1)[0]),
                                {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치", "next": "run_detail"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["triage_skip"], 1)
        self.assertEqual(resp.context["triage_pending"], 0)


class ExpandRunVerdictsMigrationTests(_UiTriageBase):
    """0021_tapcasetriage.expand_run_verdicts — run 단위 verdict 를 실패 케이스 판정으로 이관."""

    @staticmethod
    def _expand():
        """이관 함수 실행 → 요약 출력(stdout) 문자열 반환 (테스트 로그 오염 방지로 캡처)."""
        import contextlib
        import importlib
        import io
        from django.apps import apps as real_apps
        mod = importlib.import_module("apps.suites.migrations.0021_tapcasetriage")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            mod.expand_run_verdicts(real_apps, None)
        return buf.getvalue()

    def _legacy(self, **kw):
        verdict = kw.pop("verdict", "")
        by = kw.pop("by", None)
        at = kw.pop("at", None)
        run = _ui_run(self.ts, **kw)
        TapRun.objects.filter(pk=run.pk).update(verdict=verdict, triaged_by=by, triaged_at=at)
        return run

    def test_copies_only_failed_cases_with_run_verdict_and_meta(self):
        from .models import TapCaseTriage
        at = timezone.now() - _td_ui(days=1)
        run = self._legacy(passed=3, failed=2, verdict="skip", by=self.ops, at=at)
        self._expand()
        rows = TapCaseTriage.objects.filter(run=run)
        self.assertEqual(sorted(rows.values_list("case_id", flat=True)), _fail_ids(2))  # 통과 제외
        for t in rows:
            self.assertEqual(t.verdict, "skip")
            self.assertEqual(t.triaged_by, self.ops)
            self.assertEqual(t.triaged_at, at)
            self.assertEqual(t.case_title, f"fail-{t.case_id}")

    def test_run_without_verdict_not_migrated(self):
        run = self._legacy(passed=1, failed=2, verdict="")
        self._expand()
        self.assertEqual(self._verdicts(run), {})

    def test_failure_verdict_copied(self):
        run = self._legacy(passed=1, failed=3, verdict="failure", by=self.admin)
        self._expand()
        self.assertEqual(self._verdicts(run), {cid: "failure" for cid in _fail_ids(3)})

    def test_run_with_zero_failed_skipped(self):
        run = self._legacy(passed=4, failed=0, verdict="skip")
        self._expand()
        self.assertEqual(self._verdicts(run), {})

    def test_run_without_case_json_skipped(self):
        run = self._legacy(passed=0, failed=3, verdict="failure", with_cases=False)
        self._expand()
        self.assertEqual(self._verdicts(run), {})

    def test_falls_back_to_legacy_raw_cases_column(self):
        run = self._legacy(passed=0, failed=2, verdict="skip", with_cases=False)
        TapRun.objects.filter(pk=run.pk).update(raw_cases_json=_ui_cases(0, 2))
        self._expand()
        self.assertEqual(self._verdicts(run), {cid: "skip" for cid in _fail_ids(2)})

    def test_summary_reports_converted_and_skipped_runs(self):
        ok = self._legacy(passed=0, failed=2, verdict="skip")
        nojson = self._legacy(passed=0, failed=3, verdict="failure", with_cases=False)
        out = self._expand()
        self.assertIn("케이스 판정 2건 변환", out)
        self.assertIn(str(nojson.session_id), out)
        self.assertNotIn(str(ok.session_id), out)

    def test_triaged_at_falls_back_to_started_at(self):
        from .models import TapCaseTriage
        run = self._legacy(passed=0, failed=1, verdict="skip", at=None)
        self._expand()
        self.assertEqual(TapCaseTriage.objects.get(run=run).triaged_at, run.started_at)

    def test_cases_without_case_id_skipped(self):
        run = self._legacy(passed=0, failed=0, with_cases=False, verdict="skip")
        TapRun.objects.filter(pk=run.pk).update(failed=2, total_cases=2)
        run.set_cases([{"title": "no-id", "status": "failed"},
                       {"case_id": 5, "title": "ok-id", "status": "failed"}])
        self._expand()
        self.assertEqual(self._verdicts(run), {5: "skip"})

    def test_ignore_conflicts_keeps_existing_and_is_idempotent(self):
        from .models import TapCaseTriage
        run = self._legacy(passed=0, failed=2, verdict="skip", by=self.ops)
        _triage(run, _fail_ids(2)[:1], "failure", self.admin)   # 이미 케이스 판정이 있는 경우
        self._expand()
        self._expand()                                           # 재실행해도 중복/에러 없음
        self.assertEqual(TapCaseTriage.objects.filter(run=run).count(), 2)
        self.assertEqual(self._verdicts(run), {_fail_ids(2)[0]: "failure", _fail_ids(2)[1]: "skip"})

    def test_migrated_cases_leave_the_queue(self):
        with override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN):
            run = self._legacy(passed=1, failed=3, verdict="failure")
            self.assertIn(run, list(TapRun.untriaged_pending()))   # 이관 전: 케이스 판정 없음 → 대기
            self._expand()
            self.assertNotIn(run, list(TapRun.untriaged_pending()))
            self.assertEqual(TapRun.untriaged_case_count(), 0)


class TapCaseTriageModelTests(_UiTriageBase):
    """TapCaseTriage.apply / count_subquery / unique 제약."""

    def test_apply_upserts_and_truncates_title(self):
        from .models import TapCaseTriage
        run = _ui_run(self.ts, passed=0, failed=2)
        n = TapCaseTriage.apply(run, [(1001, "a" * 600), (1002, None)], "skip", self.ops)
        self.assertEqual(n, 2)
        self.assertEqual(len(TapCaseTriage.objects.get(run=run, case_id=1001).case_title), 500)
        self.assertEqual(TapCaseTriage.objects.get(run=run, case_id=1002).case_title, "")
        TapCaseTriage.apply(run, [(1001, "t")], "failure", self.admin)
        self.assertEqual(TapCaseTriage.objects.filter(run=run).count(), 2)
        self.assertEqual(TapCaseTriage.objects.get(run=run, case_id=1001).verdict, "failure")

    def test_unique_run_case(self):
        from django.db import IntegrityError, transaction
        from .models import TapCaseTriage
        run = _ui_run(self.ts, passed=0, failed=1)
        TapCaseTriage.objects.create(run=run, case_id=1001, verdict="skip")
        with self.assertRaises(IntegrityError), transaction.atomic():
            TapCaseTriage.objects.create(run=run, case_id=1001, verdict="failure")

    def test_count_subquery_by_verdict(self):
        from .models import TapCaseTriage
        run = _ui_run(self.ts, passed=0, failed=4)
        empty = _ui_run(self.ts, passed=0, failed=1)
        _triage(run, _fail_ids(4)[:3], "skip")
        _triage(run, _fail_ids(4)[3:], "failure")
        qs = TapRun.objects.annotate(
            n_all=TapCaseTriage.count_subquery(),
            n_skip=TapCaseTriage.count_subquery("skip"),
            n_fail=TapCaseTriage.count_subquery("failure"))
        r = qs.get(pk=run.pk)
        self.assertEqual((r.n_all, r.n_skip, r.n_fail), (4, 3, 1))
        e = qs.get(pk=empty.pk)
        self.assertEqual((e.n_all, e.n_skip, e.n_fail), (0, 0, 0))

    def test_cascade_delete_with_run(self):
        from .models import TapCaseTriage
        run = _ui_run(self.ts, passed=0, failed=2)
        _triage(run, _fail_ids(2), "skip")
        run.delete()
        self.assertEqual(TapCaseTriage.objects.count(), 0)

    def test_failed_cases_helper(self):
        run = _ui_run(self.ts, passed=2, failed=3)
        self.assertEqual([c["case_id"] for c in run.failed_cases()], _fail_ids(3))


class TapRunCasesStorageTests(TestCase):
    """케이스 JSON 은 run 행이 아니라 TapRunCases 별도 테이블에 저장 (목록/집계 쿼리 성능)."""

    def setUp(self):
        self.suite = TapSuite.objects.create(tap_id=9901, name="cases-suite")

    def _run(self, **kw):
        return TapRun.objects.create(tap_suite=self.suite, session_id=kw.pop("sid", 99001),
                                     status=TapRun.Status.COMPLETED, **kw)

    def test_set_cases_goes_to_side_table_only(self):
        from .models import TapRunCases
        run = self._run()
        run.set_cases([{"title": "a", "status": "failed"}])
        self.assertEqual(TapRunCases.objects.get(run=run).cases_json,
                         [{"title": "a", "status": "failed"}])
        run.refresh_from_db()
        self.assertEqual(run.raw_cases_json, [])  # run 행은 작게 유지
        self.assertEqual(run.cases, [{"title": "a", "status": "failed"}])

    def test_set_cases_overwrites(self):
        run = self._run()
        run.set_cases([{"title": "a"}])
        run.set_cases([{"title": "b"}])
        self.assertEqual(run.cases, [{"title": "b"}])

    def test_cases_empty_when_nothing_saved(self):
        self.assertEqual(self._run().cases, [])

    def test_cases_falls_back_to_legacy_column(self):
        run = self._run(raw_cases_json=[{"title": "legacy"}])
        self.assertEqual(run.cases, [{"title": "legacy"}])

    def test_side_table_wins_over_legacy_column(self):
        run = self._run(raw_cases_json=[{"title": "legacy"}])
        run.set_cases([{"title": "new"}])
        self.assertEqual(run.cases, [{"title": "new"}])

    def test_suite_list_ui_tab_does_not_prefetch_runs(self):
        """UI 탭이 모든 TapRun(+JSON) 을 prefetch 하면 메모리/지연 폭증 — latest_run 만 조회."""
        User = get_user_model()
        u = User.objects.create_user(username="cases-admin", password="x", role="qpe_admin")
        self.client.force_login(u)
        r = self._run()
        r.set_cases([{"title": "big"}])
        resp = self.client.get("/suites/?tab=ui")
        self.assertEqual(resp.status_code, 200)
        for s in resp.context["tap_suites"]:
            self.assertFalse(
                hasattr(s, "_prefetched_objects_cache")
                and "runs" in s._prefetched_objects_cache)


class SuiteOverallStatsTests(TestCase):
    """overall_stats / overall_pass_rate — 완료 이력 DB 집계 (목록 화면 성능)."""

    def setUp(self):
        self.suite = TestSuite.objects.create(name="Agg", jenkins_folder_path="a/p")

    def _run(self, status, total, passed):
        return TestSuiteRun.objects.create(
            suite=self.suite, status=status, total_jobs=total, passed_jobs=passed,
            started_at=timezone.now())

    def test_sums_only_completed_runs(self):
        self._run(TestSuiteRun.Status.COMPLETED, 4, 3)
        self._run(TestSuiteRun.Status.COMPLETED, 6, 6)
        self._run(TestSuiteRun.Status.RUNNING, 10, 0)  # 진행 중은 제외
        self.assertEqual(self.suite.overall_stats, {"passed": 9, "total": 10})
        self.assertEqual(self.suite.overall_pass_rate, 90.0)

    def test_no_completed_runs(self):
        self.assertEqual(self.suite.overall_stats, {"passed": 0, "total": 0})
        self.assertEqual(self.suite.overall_pass_rate, 0)



# =====================================================================
# API(Jenkins) 실패 스텝 단위 미 장애 판정 — 콘솔 요약 파싱 / 기록 / 판정 / 큐 / 뷰 / 백필 / 마이그레이션
#   (TAP 쪽 TapCaseTriage* 테스트와 같은 구조: 실패 스텝 1건 = 판정 1건)
# =====================================================================
import io as _io_js  # noqa: E402
import re as _re_js  # noqa: E402
from datetime import timedelta as _td_js  # noqa: E402

from django.core.management import call_command  # noqa: E402
from django.core.management.base import CommandError  # noqa: E402

from .models import JobRunFailedStep, JobRunStepStat  # noqa: E402
from .step_parser import (  # noqa: E402
    SYNTHETIC_PREFIX,
    parse_step_summary,
    record_job_steps,
    record_job_steps_safe,
    synthetic_step_name,
)

_JS_OPEN = "2000-01-01T00:00:00+00:00"
_js_n = {"n": 0}


def _js_names(x, prefix):
    """int → [(prefix-0, url0), ...] / list → 그대로 (문자열이면 URL 자동 부여)."""
    if isinstance(x, int):
        return [(f"{prefix}-{i}", f"https://example.test/{prefix}/{i}") for i in range(x)]
    out = []
    for e in x:
        out.append((e, f"https://example.test/{e}") if isinstance(e, str) else e)
    return out


def _js_summary(passes=0, fails=0, blocked=0, header="테스트 결과 요약 (실패)"):
    """샘플 요약 블록. passes/fails/blocked 는 개수(int) 또는 이름 목록(fails 는 (name, url) 도 가능)."""
    lines = [header]
    for name, url in _js_names(passes, "ok"):
        lines.append(f"  ✓ PASS - {name}  → {url}")
    for name, url in _js_names(fails, "step"):
        lines.append(f"  ✗ FAIL - {name}" + (f"  → {url}" if url else ""))
    for name, _ in _js_names(blocked, "blk"):
        lines.append(f"  ⊘ BLOCKED(선행실패) - {name}")
    return "\n".join(lines) + "\n"


def _js_console(passes=0, fails=0, blocked=0):
    """Jenkins 콘솔 모양 — 앞쪽 로그 + 끝의 요약 블록."""
    return "Started by user\n[Pipeline] stage\nrunning tests...\n" + _js_summary(passes, fails, blocked) \
        + "Finished: FAILURE\n"


def _js_job_run(suite, *, status="failure", console="", verdict="", offset_days=0, run=None,
                current_stage="", record=False, user=None):
    """Job Run 1건(+ 완료 Suite Run) 생성. record=True 면 record_job_steps 까지."""
    _js_n["n"] += 1
    n = _js_n["n"]
    when = timezone.now() - _td_js(days=offset_days)
    if run is None:
        run = TestSuiteRun.objects.create(
            suite=suite, status=TestSuiteRun.Status.COMPLETED, total_jobs=1,
            started_at=when, completed_at=when)  # slack_message_ts 없음 → 네트워크 미발생
    job = TestSuiteJob.objects.create(
        suite=suite, job_name=f"jsj{n}", job_full_path=f"js/j{n}")
    jr = TestSuiteJobRun.objects.create(
        suite_run=run, job=job, status=status, console_output=console, verdict=verdict,
        triaged_by=user if verdict else None, triaged_at=when if verdict else None,
        started_at=when, completed_at=when, current_stage=current_stage,
        jenkins_build_url=f"http://jenkins.example.test/job/{n}/1/")
    if record:
        record_job_steps(jr, console)
    return jr


class _SyncThreadJs:
    """threading.Thread stand-in — target 을 start() 에서 즉시 동기 실행(스레드 flakiness 방지)."""

    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target

    def start(self):
        if self._target:
            self._target()


@override_settings(UNTRIAGED_QUEUE_SINCE=_JS_OPEN)
class _JobStepBase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.ops = User.objects.create_user(username="js_ops", password="pw", role="qpe_ops")
        self.ops2 = User.objects.create_user(username="js_ops2", password="pw", role="qpe_ops")
        self.viewer = User.objects.create_user(username="js_view", password="pw", role="viewer")
        self.suite = TestSuite.objects.create(name="JsSuite", jenkins_folder_path="js/p")
        self.suite2 = TestSuite.objects.create(name="JsOther", jenkins_folder_path="js/o")

    def _fail_jr(self, fails=3, passes=1, blocked=0, suite=None, **kw):
        """실패 스텝 `fails`건짜리 실패 Job (파싱·기록 완료)."""
        return _js_job_run(suite or self.suite, console=_js_console(passes, fails, blocked),
                           record=True, **kw)

    @staticmethod
    def _steps(jr):
        return list(JobRunFailedStep.objects.filter(job_run=jr).order_by("seq"))

    def _verdicts(self, jr):
        return {s.seq: s.verdict for s in self._steps(jr)}


# ---------------------------------------------------------------------
# (a) 파서 — 순수 함수
# ---------------------------------------------------------------------

class StepParserTests(SimpleTestCase):
    """parse_step_summary — 콘솔 끝 '테스트 결과 요약' 블록 파싱 (민감 문자열 없는 샘플만)."""

    def test_sample_block(self):
        text = (
            "Started by user\n[Pipeline] stage\n"
            "테스트 결과 요약 (실패)\n"
            "  ✓ PASS - 회원가입 페이지 방문 (로깅)  → https://example.test/member/sign-up\n"
            "  ✗ FAIL - 개인회원 회원가입  → https://bff.example.test/member/users/sign-up\n"
            "  ⊘ BLOCKED(선행실패) - 이력서 기본번호 조회 (신규 확인)\n"
            "Finished: FAILURE\n"
        )
        self.assertEqual(parse_step_summary(text), {
            "passed": 1, "failed": 1, "blocked": 1,
            "fails": [{"seq": 0, "name": "개인회원 회원가입",
                       "url": "https://bff.example.test/member/users/sign-up"}],
        })

    def test_blocked_is_not_counted_as_failed(self):
        r = parse_step_summary(_js_summary(passes=0, fails=0, blocked=3))
        self.assertEqual((r["passed"], r["failed"], r["blocked"], r["fails"]), (0, 0, 3, []))

    def test_noise_prefix_lines_are_parsed(self):
        """줄 앞에 로그 섞임 잡음(`21  ✓ PASS`, `f  ⊘ BLOCKED`, `123  ✓ PASS`)이 붙어도 인식."""
        text = (
            "테스트 결과 요약 (실패)\n"
            "21  ✓ PASS - a\n"
            "f  ⊘ BLOCKED(선행실패) - b\n"
            "123  ✓ PASS - c  → https://example.test/c\n"
            "7  ✗ FAIL - d  → https://example.test/d\n"
            "  ✗ FAIL - e\n"
        )
        r = parse_step_summary(text)
        self.assertEqual((r["passed"], r["failed"], r["blocked"]), (2, 2, 1))
        self.assertEqual([f["name"] for f in r["fails"]], ["d", "e"])
        self.assertEqual(r["fails"][0]["url"], "https://example.test/d")
        self.assertEqual(r["fails"][1]["url"], "")

    def test_variation_selector_symbols_and_dash_variants(self):
        """`✗️`(✗+U+FE0F) 같은 기호 변형, en/em-dash 구분자도 인식."""
        text = ("테스트 결과 요약 (실패)\n"
                "  ✗\ufe0f FAIL - 변형 기호  → http://e.test/a\n"
                "  ✓\ufe0f PASS \u2013 엔대시\n"
                "  ✗ FAIL \u2014 엠대시  → http://e.test/b\n"
                "  ⊘\ufe0f BLOCKED(선행실패) \u2013 막힘\n")
        r = parse_step_summary(text)
        self.assertEqual((r["passed"], r["failed"], r["blocked"]), (1, 2, 1))
        self.assertEqual([(f["seq"], f["name"], f["url"]) for f in r["fails"]],
                         [(0, "변형 기호", "http://e.test/a"), (1, "엠대시", "http://e.test/b")])

    def test_unrelated_lines_inside_block_are_ignored(self):
        text = ("테스트 결과 요약 (실패)\n[Pipeline] echo\n  ✗ FAIL - x  → http://e.test/x\n"
                "[Pipeline] End of Pipeline\nFinished: FAILURE\n")
        r = parse_step_summary(text)
        self.assertEqual((r["passed"], r["failed"], r["blocked"]), (0, 1, 0))

    def test_duplicate_step_names_get_distinct_seq(self):
        text = _js_summary(fails=[("동일 스텝", "http://e.test/1"), ("동일 스텝", "http://e.test/2"),
                                  ("동일 스텝", "")])
        r = parse_step_summary(text)
        self.assertEqual([f["seq"] for f in r["fails"]], [0, 1, 2])
        self.assertEqual({f["name"] for f in r["fails"]}, {"동일 스텝"})
        self.assertEqual([f["url"] for f in r["fails"]], ["http://e.test/1", "http://e.test/2", ""])

    def test_seq_counts_only_fail_lines(self):
        """PASS/BLOCKED 가 섞여도 seq 는 FAIL 등장 순번(0부터)."""
        text = ("테스트 결과 요약 (실패)\n  ✓ PASS - p1\n  ✗ FAIL - f1\n  ⊘ BLOCKED(선행실패) - b1\n"
                "  ✓ PASS - p2\n  ✗ FAIL - f2\n")
        r = parse_step_summary(text)
        self.assertEqual([(f["seq"], f["name"]) for f in r["fails"]], [(0, "f1"), (1, "f2")])

    def test_no_summary_block_returns_none(self):
        self.assertIsNone(parse_step_summary("그냥 콘솔 로그\n  ✗ FAIL - 마커 없음\n"))
        self.assertIsNone(parse_step_summary(""))
        self.assertIsNone(parse_step_summary(None))

    def test_marker_without_lines_returns_zeros(self):
        self.assertEqual(parse_step_summary("테스트 결과 요약 (성공)\n"),
                         {"passed": 0, "failed": 0, "blocked": 0, "fails": []})

    def test_last_summary_block_wins(self):
        first = _js_summary(passes=5, fails=3)
        second = _js_summary(passes=1, fails=["마지막 실패"], blocked=1)
        r = parse_step_summary("log\n" + first + "retry...\n" + second)
        self.assertEqual((r["passed"], r["failed"], r["blocked"]), (1, 1, 1))
        self.assertEqual([f["name"] for f in r["fails"]], ["마지막 실패"])

    def test_lines_before_marker_are_ignored(self):
        text = "  ✗ FAIL - 요약 전 줄\n  ✓ PASS - 요약 전\n" + _js_summary(passes=1, fails=0)
        r = parse_step_summary(text)
        self.assertEqual((r["passed"], r["failed"]), (1, 0))

    def test_ansi_and_carriage_return_stripped(self):
        text = "테스트 결과 요약 (실패)\r\n\x1b[31m  ✗ FAIL - 색상 스텝  → http://e.test/c\x1b[0m\r\n"
        r = parse_step_summary(text)
        self.assertEqual(r["fails"], [{"seq": 0, "name": "색상 스텝", "url": "http://e.test/c"}])

    def test_name_containing_dash_keeps_full_name(self):
        r = parse_step_summary("테스트 결과 요약\n  ✗ FAIL - A - B 단계\n")
        self.assertEqual(r["fails"][0]["name"], "A - B 단계")

    def test_long_name_and_url_truncated(self):
        r = parse_step_summary("테스트 결과 요약\n  ✗ FAIL - " + "n" * 700 + "  → " + "u" * 1500 + "\n")
        self.assertEqual(len(r["fails"][0]["name"]), 500)
        self.assertEqual(len(r["fails"][0]["url"]), 1000)

    def test_synthetic_step_name(self):
        self.assertEqual(synthetic_step_name("Deploy"), SYNTHETIC_PREFIX + "Deploy")
        self.assertEqual(synthetic_step_name("  "), SYNTHETIC_PREFIX + "알 수 없음")
        self.assertEqual(synthetic_step_name(None), SYNTHETIC_PREFIX + "알 수 없음")
        self.assertTrue(synthetic_step_name("Deploy").startswith("(Job 실행 실패) "))


# ---------------------------------------------------------------------
# (b) record_job_steps
# ---------------------------------------------------------------------

class RecordJobStepsTests(_JobStepBase):
    """record_job_steps — 멱등, 기존 verdict 보존, 합성 스텝, 줄어든 재파싱."""

    def test_failure_creates_stat_and_rows(self):
        jr = _js_job_run(self.suite, console=_js_console(passes=2, fails=3, blocked=1))
        stat = record_job_steps(jr)   # console 미지정 → DB 에서 읽음
        self.assertEqual((stat.passed, stat.failed, stat.blocked), (2, 3, 1))
        self.assertTrue(stat.had_summary)
        rows = self._steps(jr)
        self.assertEqual([r.seq for r in rows], [0, 1, 2])
        self.assertEqual([r.name for r in rows], ["step-0", "step-1", "step-2"])
        self.assertEqual(rows[1].url, "https://example.test/step/1")
        self.assertEqual({r.verdict for r in rows}, {""})
        self.assertEqual(JobRunStepStat.objects.get(job_run=jr).failed, 3)

    def test_explicit_console_argument_is_used(self):
        jr = _js_job_run(self.suite, console="")   # DB 콘솔은 비어 있음
        record_job_steps(jr, _js_console(fails=2))
        self.assertEqual(len(self._steps(jr)), 2)

    def test_idempotent(self):
        jr = self._fail_jr(fails=3, passes=2)
        ids = [r.pk for r in self._steps(jr)]
        for _ in range(3):
            record_job_steps(jr)
        self.assertEqual([r.pk for r in self._steps(jr)], ids)          # 같은 행 유지
        self.assertEqual(JobRunStepStat.objects.filter(job_run=jr).count(), 1)
        self.assertEqual(JobRunStepStat.objects.get(job_run=jr).passed, 2)

    def test_existing_verdict_preserved_on_reparse(self):
        jr = self._fail_jr(fails=3)
        JobRunFailedStep.apply(jr, [1], "skip", self.ops)
        record_job_steps(jr)
        self.assertEqual(self._verdicts(jr), {0: "", 1: "skip", 2: ""})
        self.assertEqual(self._steps(jr)[1].triaged_by, self.ops)

    def test_changed_name_url_updated_but_verdict_kept(self):
        jr = self._fail_jr(fails=1)
        JobRunFailedStep.apply(jr, [0], "failure", self.ops)
        record_job_steps(jr, _js_console(fails=[("바뀐 이름", "http://e.test/new")]))
        row = self._steps(jr)[0]
        self.assertEqual((row.name, row.url, row.verdict), ("바뀐 이름", "http://e.test/new", "failure"))

    def test_job_level_verdict_copied_to_new_rows(self):
        """Slack/포털에서 이미 Job 단위로 판정된 Job → 새로 만드는 행이 그 verdict/판정자/시각을 승계."""
        jr = _js_job_run(self.suite, console=_js_console(fails=3), verdict="skip", user=self.ops)
        record_job_steps(jr)
        rows = self._steps(jr)
        self.assertEqual({r.verdict for r in rows}, {"skip"})
        self.assertEqual({r.triaged_by_id for r in rows}, {self.ops.pk})
        self.assertTrue(all(r.triaged_at for r in rows))
        self.assertNotIn(jr, list(TestSuiteJobRun.untriaged_pending()))
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)

    def test_unclassified_job_rows_stay_unclassified(self):
        jr = self._fail_jr(fails=2)
        self.assertEqual({r.verdict for r in self._steps(jr)}, {""})
        self.assertIsNone(self._steps(jr)[0].triaged_by)

    def test_synthetic_step_when_no_summary(self):
        jr = _js_job_run(self.suite, console="Jenkins 앞단에서 죽음\nERROR", current_stage="Deploy")
        stat = record_job_steps(jr)
        self.assertFalse(stat.had_summary)
        self.assertEqual((stat.passed, stat.failed, stat.blocked), (0, 1, 0))
        rows = self._steps(jr)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].seq, rows[0].name, rows[0].url),
                         (0, "(Job 실행 실패) Deploy", ""))

    def test_synthetic_step_unknown_stage(self):
        jr = _js_job_run(self.suite, console="", current_stage="")
        record_job_steps(jr)
        self.assertEqual(self._steps(jr)[0].name, "(Job 실행 실패) 알 수 없음")

    def test_synthetic_step_when_summary_has_zero_fail_lines(self):
        """요약 블록은 있는데 FAIL 줄이 0개 + status=failure → 합성 1건, stat.failed=1(통과 수는 유지)."""
        jr = _js_job_run(self.suite, console=_js_console(passes=4, fails=0), current_stage="Test")
        stat = record_job_steps(jr)
        self.assertTrue(stat.had_summary)
        self.assertEqual((stat.passed, stat.failed), (4, 1))
        self.assertEqual([r.name for r in self._steps(jr)], ["(Job 실행 실패) Test"])

    def test_synthetic_uses_db_current_stage_when_instance_lacks_it(self):
        jr = _js_job_run(self.suite, console="", current_stage="Build")
        fresh = TestSuiteJobRun.objects.defer("current_stage").get(pk=jr.pk)
        record_job_steps(fresh)
        self.assertEqual(self._steps(jr)[0].name, "(Job 실행 실패) Build")

    def test_success_records_stat_only(self):
        jr = _js_job_run(self.suite, status="success",
                         console=_js_console(passes=3, fails=1))   # SUCCESS 인데 FAIL 줄 → 통계만
        stat = record_job_steps(jr)
        self.assertEqual((stat.passed, stat.failed), (3, 1))
        self.assertEqual(self._steps(jr), [])

    def test_success_without_summary_counts_one_pass(self):
        jr = _js_job_run(self.suite, status="success", console="console-log")
        stat = record_job_steps(jr)
        self.assertFalse(stat.had_summary)
        self.assertEqual((stat.passed, stat.failed, stat.blocked), (1, 0, 0))
        self.assertEqual(self._steps(jr), [])

    def test_aborted_records_stat_only(self):
        jr = _js_job_run(self.suite, status="aborted", console=_js_console(passes=1, fails=2))
        stat = record_job_steps(jr)
        self.assertEqual((stat.passed, stat.failed), (1, 2))
        self.assertEqual(self._steps(jr), [])
        jr2 = _js_job_run(self.suite, status="aborted", console="[aborted] 사용자 중지")
        stat2 = record_job_steps(jr2)
        self.assertEqual((stat2.passed, stat2.failed), (0, 0))
        self.assertEqual(self._steps(jr2), [])

    def test_non_terminal_status_is_noop(self):
        for st in ("pending", "waiting", "queued", "running"):
            jr = _js_job_run(self.suite, status=st, console=_js_console(fails=2))
            self.assertIsNone(record_job_steps(jr), st)
            self.assertFalse(JobRunStepStat.objects.filter(job_run=jr).exists(), st)
            self.assertEqual(self._steps(jr), [], st)

    def test_shrinking_reparse_deletes_only_unclassified_missing_rows(self):
        jr = self._fail_jr(fails=4)
        JobRunFailedStep.apply(jr, [3], "failure", self.ops)       # 사라질 seq 중 판정된 행
        record_job_steps(jr, _js_console(fails=2))                  # 4 → 2건
        self.assertEqual(self._verdicts(jr), {0: "", 1: "", 3: "failure"})  # 미판정 seq 2 만 삭제
        self.assertEqual(JobRunStepStat.objects.get(job_run=jr).failed, 2)

    def test_shrinking_reparse_syncs_job_verdict(self):
        """남은 행이 전부 판정돼 있으면(사라진 미판정 행 삭제 후) Job.verdict 가 채워진다."""
        jr = self._fail_jr(fails=3)
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "")
        record_job_steps(jr, _js_console(fails=1))
        jr.refresh_from_db()
        self.assertEqual(self._verdicts(jr), {0: "skip"})
        self.assertEqual(jr.verdict, "skip")

    def test_success_after_failure_cleans_unclassified_rows(self):
        jr = self._fail_jr(fails=2)
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        TestSuiteJobRun.objects.filter(pk=jr.pk).update(status="success")
        jr.refresh_from_db()
        record_job_steps(jr)
        self.assertEqual(self._verdicts(jr), {0: "skip"})           # 판정된 행은 남고 미판정만 정리

    def test_record_job_steps_safe_swallows_exceptions(self):
        jr = _js_job_run(self.suite, console=_js_console(fails=1))
        with mock.patch("apps.suites.step_parser.record_job_steps",
                        side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.suites.step_parser", level="ERROR"):
                self.assertIsNone(record_job_steps_safe(jr))
        self.assertEqual(self._steps(jr), [])
        # 정상 경로는 stat 반환
        self.assertIsNotNone(record_job_steps_safe(jr))
        self.assertEqual(len(self._steps(jr)), 1)

    def test_ensure_step_rows(self):
        jr = _js_job_run(self.suite, console=_js_console(fails=2))
        self.assertTrue(jr.ensure_step_rows())                       # 행 없음 → 파싱해 생성
        self.assertEqual(len(self._steps(jr)), 2)
        self.assertTrue(jr.ensure_step_rows())                       # 이미 있으면 그대로
        self.assertEqual(len(self._steps(jr)), 2)
        ok = _js_job_run(self.suite, status="success", console=_js_console(passes=1))
        self.assertFalse(ok.ensure_step_rows())                      # 실패 Job 이 아님 → False


class JobPollHookTests(TestCase):
    """_poll_run_status 가 terminal 로 확정된 Job 에서 record_job_steps 를 호출한다 (Slack 알림 전)."""

    class _Fake(_StatefulFakeJenkins):
        console = ""

        def get_console_output(self, path, build_number):
            return self.console

    def setUp(self):
        from .views import _poll_run_status
        self._poll = _poll_run_status
        self.suite = TestSuite.objects.create(name="JsHookSuite", jenkins_folder_path="jh/p")
        TestSuiteJob.objects.create(suite=self.suite, job_name="jh1", job_full_path="jh/p/jh1",
                                    order=0, trigger_delay_seconds=0)

    def _poll_with(self, results, console, retry_limit=1):
        suite_run = _make_suite_run(self.suite, retry_limit=retry_limit)
        fake = self._Fake(results)
        fake.console = console
        with mock.patch.object(TestSuite, "get_jenkins_client", return_value=fake), \
                mock.patch("apps.suites.views.send_suite_run_event_async"):
            self._poll(suite_run)
        return suite_run.job_runs.get()

    def test_failure_records_steps_from_console(self):
        jr = self._poll_with(["FAILURE"], _js_console(passes=1, fails=2))
        self.assertEqual(jr.status, TestSuiteJobRun.Status.FAILURE)
        self.assertEqual(JobRunFailedStep.objects.filter(job_run=jr).count(), 2)
        self.assertEqual(JobRunStepStat.objects.get(job_run=jr).passed, 1)

    def test_failure_without_summary_gets_synthetic_step(self):
        jr = self._poll_with(["FAILURE"], "console-log")
        steps = list(JobRunFailedStep.objects.filter(job_run=jr))
        self.assertEqual(len(steps), 1)
        self.assertTrue(steps[0].name.startswith(SYNTHETIC_PREFIX))

    def test_success_records_stat_only(self):
        jr = self._poll_with(["SUCCESS"], _js_console(passes=4, fails=0))
        self.assertEqual(JobRunStepStat.objects.get(job_run=jr).passed, 4)
        self.assertFalse(JobRunFailedStep.objects.filter(job_run=jr).exists())

    def test_retry_pending_job_is_not_recorded(self):
        """재시도로 PENDING 에 되돌아간 Job 은 terminal 이 아니므로 기록하지 않는다."""
        jr = self._poll_with(["FAILURE", "FAILURE"], _js_console(fails=2), retry_limit=3)
        self.assertNotEqual(jr.status, TestSuiteJobRun.Status.FAILURE)
        self.assertFalse(JobRunStepStat.objects.filter(job_run=jr).exists())
        self.assertFalse(JobRunFailedStep.objects.filter(job_run=jr).exists())

    def test_recording_error_does_not_break_polling(self):
        with mock.patch("apps.suites.step_parser.record_job_steps",
                        side_effect=RuntimeError("boom")), \
                self.assertLogs("apps.suites.step_parser", level="ERROR"):
            jr = self._poll_with(["FAILURE"], _js_console(fails=1))
        self.assertEqual(jr.status, TestSuiteJobRun.Status.FAILURE)
        jr.suite_run.refresh_from_db()
        self.assertEqual(jr.suite_run.status, TestSuiteRun.Status.COMPLETED)


# ---------------------------------------------------------------------
# (c) 판정 — JobRunFailedStep.apply / sync_verdict_from_steps / apply_job_verdict / triage.py
# ---------------------------------------------------------------------

class JobStepVerdictModelTests(_JobStepBase):

    def _job_verdict(self, jr):
        jr.refresh_from_db()
        return jr.verdict

    def test_apply_marks_rows_and_returns_count(self):
        jr = self._fail_jr(fails=3)
        n = JobRunFailedStep.apply(jr, [0, 2], "failure", self.ops)
        self.assertEqual(n, 2)
        self.assertEqual(self._verdicts(jr), {0: "failure", 1: "", 2: "failure"})
        row = self._steps(jr)[0]
        self.assertEqual(row.triaged_by, self.ops)
        self.assertIsNotNone(row.triaged_at)
        self.assertEqual(self._job_verdict(jr), "")                 # 일부만 → Job 은 큐 유지

    def test_all_steps_triaged_failure_wins(self):
        jr = self._fail_jr(fails=3)
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        JobRunFailedStep.apply(jr, [1], "failure", self.ops)
        self.assertEqual(self._job_verdict(jr), "")
        JobRunFailedStep.apply(jr, [2], "skip", self.ops)
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "failure")                      # 하나라도 failure → failure
        self.assertEqual(jr.triaged_by, self.ops)
        self.assertIsNotNone(jr.triaged_at)
        self.assertNotIn(jr, list(TestSuiteJobRun.untriaged_pending()))

    def test_all_skip_makes_job_skip(self):
        jr = self._fail_jr(fails=2)
        JobRunFailedStep.apply(jr, [0, 1], "skip", self.ops)
        self.assertEqual(self._job_verdict(jr), "skip")

    def test_partial_keeps_job_verdict_empty_and_in_queue(self):
        jr = self._fail_jr(fails=2)
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "")
        self.assertIsNone(jr.triaged_by)
        self.assertIn(jr, list(TestSuiteJobRun.untriaged_pending()))

    def test_reclassify_updates_rows_and_job_verdict(self):
        jr = self._fail_jr(fails=2)
        JobRunFailedStep.apply(jr, [0, 1], "failure", self.ops)
        self.assertEqual(self._job_verdict(jr), "failure")
        JobRunFailedStep.apply(jr, [0], "skip", self.ops2)           # 재분류(덮어쓰기)
        self.assertEqual(self._job_verdict(jr), "failure")           # 아직 1건 failure
        JobRunFailedStep.apply(jr, [1], "skip", self.ops2)
        self.assertEqual(self._job_verdict(jr), "skip")              # 전부 skip → skip
        self.assertEqual(self._verdicts(jr), {0: "skip", 1: "skip"})
        self.assertEqual(self._steps(jr)[0].triaged_by, self.ops2)

    def test_apply_unknown_seq_updates_nothing(self):
        jr = self._fail_jr(fails=2)
        self.assertEqual(JobRunFailedStep.apply(jr, [9], "failure", self.ops), 0)
        self.assertEqual(self._verdicts(jr), {0: "", 1: ""})

    def test_apply_creates_rows_for_rowless_job(self):
        jr = _js_job_run(self.suite, console=_js_console(fails=3))   # 백필 전 → 행 없음
        JobRunFailedStep.apply(jr, [1], "skip", self.ops)
        self.assertEqual(self._verdicts(jr), {0: "", 1: "skip", 2: ""})

    def test_apply_only_touches_given_job(self):
        a, b = self._fail_jr(fails=2), self._fail_jr(fails=2)
        JobRunFailedStep.apply(a, [0, 1], "failure", self.ops)
        self.assertEqual(self._verdicts(b), {0: "", 1: ""})

    def test_sync_without_steps_changes_nothing(self):
        jr = _js_job_run(self.suite, console="x", verdict="skip", user=self.ops)
        self.assertIsNone(jr.sync_verdict_from_steps())
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "skip")                         # Slack 로 판정된 행없는 Job 유지

    def test_sync_with_user_none_inherits_latest_step_triager(self):
        jr = self._fail_jr(fails=2)
        t1 = timezone.now() - _td_js(hours=2)
        t2 = timezone.now() - _td_js(hours=1)
        JobRunFailedStep.objects.filter(job_run=jr, seq=0).update(
            verdict="failure", triaged_by=self.ops, triaged_at=t1)
        JobRunFailedStep.objects.filter(job_run=jr, seq=1).update(
            verdict="skip", triaged_by=self.ops2, triaged_at=t2)
        self.assertEqual(jr.sync_verdict_from_steps(), "failure")
        jr.refresh_from_db()
        self.assertEqual((jr.verdict, jr.triaged_by_id, jr.triaged_at), ("failure", self.ops2.pk, t2))

    def test_sync_resets_job_verdict_when_a_step_is_unclassified(self):
        jr = self._fail_jr(fails=2)
        JobRunFailedStep.apply(jr, [0, 1], "skip", self.ops)
        self.assertEqual(self._job_verdict(jr), "skip")
        JobRunFailedStep.objects.filter(job_run=jr, seq=1).update(verdict="")
        self.assertEqual(jr.sync_verdict_from_steps(), "")
        jr.refresh_from_db()
        self.assertEqual((jr.verdict, jr.triaged_by, jr.triaged_at), ("", None, None))

    def test_sync_does_not_touch_console_output(self):
        jr = self._fail_jr(fails=1)
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        jr.refresh_from_db()
        self.assertIn("테스트 결과 요약", jr.console_output)

    # ── apply_job_verdict (Job 단위: Slack 버튼 / 포털 Job 판정 / 일괄) ──
    def test_apply_job_verdict_writes_job_and_every_step(self):
        jr = self._fail_jr(fails=3)
        JobRunFailedStep.apply(jr, [0], "failure", self.ops)         # 기존 스텝 판정은 덮어쓴다
        jr.apply_job_verdict("skip", self.ops2)
        jr.refresh_from_db()
        self.assertEqual((jr.verdict, jr.triaged_by), ("skip", self.ops2))
        self.assertEqual(self._verdicts(jr), {0: "skip", 1: "skip", 2: "skip"})
        self.assertEqual({r.triaged_by_id for r in self._steps(jr)}, {self.ops2.pk})
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)

    def test_apply_job_verdict_uses_given_timestamp(self):
        jr = self._fail_jr(fails=2)
        when = timezone.now() - _td_js(days=1)
        jr.apply_job_verdict("failure", self.ops, when)
        self.assertEqual({r.triaged_at for r in self._steps(jr)}, {when})

    def test_apply_job_verdict_without_rows_sets_job_only(self):
        jr = _js_job_run(self.suite, console=_js_console(fails=2))
        jr.apply_job_verdict("failure", self.ops)
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "failure")
        self.assertEqual(self._steps(jr), [])
        record_job_steps(jr)                                         # 이후 파싱 → 행이 승계
        self.assertEqual(self._verdicts(jr), {0: "failure", 1: "failure"})

    # ── apps/notifications/triage.py 경로 회귀 ──
    def test_triage_apply_verdict_propagates_to_all_steps(self):
        from apps.notifications import triage as ntriage
        jr = self._fail_jr(fails=3)
        with mock.patch.object(ntriage, "update_suite_fail_message") as upd, \
                mock.patch.object(ntriage, "post_triage_followup") as fu:
            res = ntriage.apply_verdict(jr, "skip", self.ops)
            res2 = ntriage.apply_verdict(jr, "skip", self.ops)       # 같은 값 재확정
        self.assertTrue(res["ok"])
        self.assertTrue(res["changed"])
        self.assertFalse(res2["changed"])
        self.assertEqual(upd.call_count, 2)
        self.assertEqual(fu.call_count, 1)                           # followup 은 변경 시에만
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "skip")
        self.assertEqual(self._verdicts(jr), {0: "skip", 1: "skip", 2: "skip"})
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)

    def test_triage_apply_verdict_overwrites_step_level_verdicts(self):
        from apps.notifications import triage as ntriage
        jr = self._fail_jr(fails=2)
        JobRunFailedStep.apply(jr, [0, 1], "failure", self.ops)
        with mock.patch.object(ntriage, "update_suite_fail_message"), \
                mock.patch.object(ntriage, "post_triage_followup"):
            ntriage.apply_verdict(jr, "skip", self.ops2)
        self.assertEqual(self._verdicts(jr), {0: "skip", 1: "skip"})

    def test_triage_apply_verdicts_bulk_propagates_to_steps(self):
        from apps.notifications import triage as ntriage
        a, b = self._fail_jr(fails=2), self._fail_jr(fails=3)
        with mock.patch("threading.Thread"):                        # Slack 스레드는 기동 안 함
            res = ntriage.apply_verdicts_bulk([a, b], "failure", self.ops)
        self.assertEqual(res, {"count": 2, "changed": 2})
        self.assertEqual(set(self._verdicts(a).values()), {"failure"})
        self.assertEqual(set(self._verdicts(b).values()), {"failure"})
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)

    def test_notify_job_verdict_synced(self):
        from apps.notifications import triage as ntriage
        jr = self._fail_jr(fails=1)
        with mock.patch.object(ntriage, "update_suite_fail_message") as upd, \
                mock.patch.object(ntriage, "post_triage_followup") as fu:
            ntriage.notify_job_verdict_synced(jr, "")                # verdict 비어있음 → 무동작
            upd.assert_not_called()
            JobRunFailedStep.apply(jr, [0], "skip", self.ops)         # Job.verdict = skip
            ntriage.notify_job_verdict_synced(jr, "skip")            # 안 바뀜 → 무동작
            upd.assert_not_called()
            fu.assert_not_called()
            ntriage.notify_job_verdict_synced(jr, "")                # ""→skip 변경 → 갱신+멘션
        upd.assert_called_once_with(jr.suite_run)
        fu.assert_called_once_with(jr.suite_run, jr, "skip")

    def test_notify_jobs_verdict_synced_async(self):
        from apps.notifications import triage as ntriage
        a = self._fail_jr(fails=1)
        b = _js_job_run(self.suite, run=a.suite_run, console=_js_console(fails=1), record=True)
        c = self._fail_jr(fails=1, suite=self.suite2)
        for jr in (a, b, c):
            JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        with mock.patch("threading.Thread", _SyncThreadJs), \
                mock.patch.object(ntriage, "update_suite_fail_message") as upd, \
                mock.patch.object(ntriage, "post_triage_followup") as fu:
            res = ntriage.notify_jobs_verdict_synced_async([(a, ""), (b, ""), (c, "skip")])
        self.assertEqual(res, {"changed": 2, "suite_runs": 1})          # c 는 무변경
        self.assertEqual(upd.call_count, 1)
        self.assertEqual({x.args[1].pk for x in fu.call_args_list}, {a.pk, b.pk})

    def test_notify_jobs_verdict_synced_async_noop_without_changes(self):
        from apps.notifications import triage as ntriage
        jr = self._fail_jr(fails=2)
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)                # 일부만 → verdict ""
        with mock.patch("threading.Thread") as thread_cls:
            self.assertEqual(ntriage.notify_jobs_verdict_synced_async([(jr, "")]),
                             {"changed": 0, "suite_runs": 0})
            self.assertEqual(ntriage.notify_jobs_verdict_synced_async([]),
                             {"changed": 0, "suite_runs": 0})
        thread_cls.assert_not_called()

    def test_notify_jobs_verdict_synced_async_swallows_errors(self):
        from apps.notifications import triage as ntriage
        jr = self._fail_jr(fails=1)
        JobRunFailedStep.apply(jr, [0], "failure", self.ops)
        with mock.patch("threading.Thread", _SyncThreadJs), \
                mock.patch.object(ntriage, "update_suite_fail_message", side_effect=RuntimeError("x")), \
                mock.patch.object(ntriage, "post_triage_followup", side_effect=RuntimeError("y")):
            res = ntriage.notify_jobs_verdict_synced_async([(jr, "")])
        self.assertEqual(res["changed"], 1)

    def test_notify_job_verdict_synced_swallows_slack_errors(self):
        from apps.notifications import triage as ntriage
        jr = self._fail_jr(fails=1)
        JobRunFailedStep.apply(jr, [0], "failure", self.ops)
        with mock.patch.object(ntriage, "update_suite_fail_message", side_effect=RuntimeError("x")), \
                mock.patch.object(ntriage, "post_triage_followup", side_effect=RuntimeError("y")):
            ntriage.notify_job_verdict_synced(jr, "")                # 예외 전파 없음
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "failure")


# ---------------------------------------------------------------------
# (d) 큐 — untriaged_steps / untriaged_step_count
# ---------------------------------------------------------------------

class UntriagedStepQueueTests(_JobStepBase):

    def test_job_with_four_steps_is_four_items(self):
        jr = self._fail_jr(fails=4, passes=2)
        items, total = TestSuiteJobRun.untriaged_steps()
        self.assertEqual(total, 4)
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 4)
        self.assertEqual([i["key"] for i in items], [f"{jr.pk}:{s}" for s in range(4)])
        self.assertEqual([i["seq"] for i in items], [0, 1, 2, 3])
        self.assertEqual(items[2]["name"], "step-2")
        self.assertEqual(items[2]["url"], "https://example.test/step/2")
        self.assertEqual({i["job_run"].pk for i in items}, {jr.pk})
        self.assertIsNotNone(items[0]["completed_at"])
        self.assertNotIn("_evt", items[0])

    def test_one_triaged_leaves_three_then_all_removes_job(self):
        jr = self._fail_jr(fails=4)
        JobRunFailedStep.apply(jr, [1], "skip", self.ops)
        items, total = TestSuiteJobRun.untriaged_steps()
        self.assertEqual((total, [i["seq"] for i in items]), (3, [0, 2, 3]))
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 3)
        self.assertIn(jr, list(TestSuiteJobRun.untriaged_pending()))   # Job 은 아직 큐 대상
        JobRunFailedStep.apply(jr, [0, 2, 3], "failure", self.ops)
        self.assertEqual(TestSuiteJobRun.untriaged_steps(), ([], 0))
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)
        self.assertNotIn(jr, list(TestSuiteJobRun.untriaged_pending()))

    def test_count_sums_across_jobs(self):
        self._fail_jr(fails=4)
        self._fail_jr(fails=2, suite=self.suite2)
        self._fail_jr(fails=0, passes=3)       # 요약에 FAIL 0 → 합성 1건
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 7)

    @override_settings(UNTRIAGED_QUEUE_SINCE="2999-01-01T00:00:00+00:00")
    def test_cutoff_in_future_excludes_everything(self):
        self._fail_jr(fails=3)
        _js_job_run(self.suite, console="boom")                        # 행 없는 대기 Job 도
        self.assertEqual(TestSuiteJobRun.untriaged_steps(), ([], 0))
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)

    def test_cutoff_excludes_before_keeps_after(self):
        old = self._fail_jr(fails=2, offset_days=10)
        new = self._fail_jr(fails=3, offset_days=0)
        old_rowless = _js_job_run(self.suite, console="boom", offset_days=10)
        cutoff = (timezone.now() - _td_js(days=5)).isoformat()
        with override_settings(UNTRIAGED_QUEUE_SINCE=cutoff):
            items, total = TestSuiteJobRun.untriaged_steps()
            count = TestSuiteJobRun.untriaged_step_count()
        self.assertEqual((total, count), (3, 3))
        self.assertEqual({i["job_run"].pk for i in items}, {new.pk})
        self.assertNotIn(old.pk, {i["job_run"].pk for i in items})
        self.assertNotIn(old_rowless.pk, {i["job_run"].pk for i in items})

    def test_suite_filter(self):
        a = self._fail_jr(fails=2)
        b = self._fail_jr(fails=3, suite=self.suite2)
        rowless2 = _js_job_run(self.suite2, console="boom")
        items, total = TestSuiteJobRun.untriaged_steps(suite_ids=[self.suite.pk])
        self.assertEqual(total, 2)
        self.assertEqual({i["job_run"].pk for i in items}, {a.pk})
        self.assertEqual(TestSuiteJobRun.untriaged_step_count([self.suite2.pk]), 4)   # 3 + 합성 1
        items2, total2 = TestSuiteJobRun.untriaged_steps(suite_ids=[self.suite.pk, self.suite2.pk])
        self.assertEqual(total2, 6)
        self.assertEqual({i["job_run"].pk for i in items2}, {a.pk, b.pk, rowless2.pk})
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 6)

    def test_rowless_pending_job_is_one_synthetic_item(self):
        jr = _js_job_run(self.suite, console=_js_console(fails=5), current_stage="Deploy")  # 백필 전
        items, total = TestSuiteJobRun.untriaged_steps()
        self.assertEqual(total, 1)
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 1)
        self.assertEqual(items[0]["key"], f"{jr.pk}:0")
        self.assertEqual(items[0]["seq"], 0)
        self.assertEqual(items[0]["name"], "(Job 실행 실패) Deploy")
        self.assertEqual(items[0]["url"], "")
        self.assertEqual(items[0]["job_run"].pk, jr.pk)

    def test_recorded_job_is_not_double_counted_with_rowless(self):
        jr = _js_job_run(self.suite, console="boom", current_stage="Deploy")
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 1)
        record_job_steps(jr)                                           # 합성 행이 실제로 생김
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 1)
        self.assertEqual(TestSuiteJobRun.untriaged_steps()[1], 1)

    def test_rowless_job_with_job_level_verdict_is_not_pending(self):
        _js_job_run(self.suite, console="boom", verdict="skip", user=self.ops)
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)

    def test_aborted_success_and_running_excluded(self):
        _js_job_run(self.suite, status="aborted", console=_js_console(fails=3), record=True)
        _js_job_run(self.suite, status="aborted", console="[aborted]")
        _js_job_run(self.suite, status="success", console=_js_console(passes=2), record=True)
        _js_job_run(self.suite, status="running", console="")
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)
        self.assertEqual(TestSuiteJobRun.untriaged_steps(), ([], 0))
        keep = self._fail_jr(fails=1)                                   # 대조군
        self.assertEqual(TestSuiteJobRun.untriaged_steps()[0][0]["job_run"].pk, keep.pk)

    def test_truncates_to_limit_but_total_is_full_count(self):
        self._fail_jr(fails=205, passes=0)
        items, total = TestSuiteJobRun.untriaged_steps()
        self.assertEqual((len(items), total), (200, 205))
        items5, total5 = TestSuiteJobRun.untriaged_steps(limit=5)
        self.assertEqual((len(items5), total5), (5, 205))
        self.assertEqual([i["seq"] for i in items5], [0, 1, 2, 3, 4])

    def test_newest_job_first_and_seq_order_within_job(self):
        older = self._fail_jr(fails=2, offset_days=2)
        newer = self._fail_jr(fails=2, offset_days=0)
        items, _ = TestSuiteJobRun.untriaged_steps()
        self.assertEqual([(i["job_run"].pk, i["seq"]) for i in items],
                         [(newer.pk, 0), (newer.pk, 1), (older.pk, 0), (older.pk, 1)])

    def test_rowless_and_rows_merge_newest_first_and_respect_limit(self):
        rows_old = self._fail_jr(fails=2, offset_days=3)
        rowless_new = _js_job_run(self.suite, console="boom", offset_days=0)
        items, total = TestSuiteJobRun.untriaged_steps()
        self.assertEqual(total, 3)
        self.assertEqual(items[0]["job_run"].pk, rowless_new.pk)
        self.assertEqual({i["job_run"].pk for i in items[1:]}, {rows_old.pk})
        items1, _ = TestSuiteJobRun.untriaged_steps(limit=1)
        self.assertEqual([i["job_run"].pk for i in items1], [rowless_new.pk])

    def test_total_argument_is_reused_without_recount(self):
        self._fail_jr(fails=2)
        with mock.patch.object(TestSuiteJobRun, "untriaged_step_count") as cnt:
            items, total = TestSuiteJobRun.untriaged_steps(total=42)
        cnt.assert_not_called()
        self.assertEqual((len(items), total), (2, 42))

    def test_untriaged_suite_counts_chips(self):
        """필터 칩용 Suite 별 스텝 건수 — 이름순, 행 없는 대기 Job 은 합성 1건, 전부 판정된 Suite 는 제외."""
        if not hasattr(TestSuiteJobRun, "untriaged_suite_counts"):
            self.skipTest("untriaged_suite_counts 없음")
        self._fail_jr(fails=3)
        done = self._fail_jr(fails=2, suite=self.suite2)
        _js_job_run(self.suite, console="boom")
        self.assertEqual(
            [(c["name"], c["n"]) for c in TestSuiteJobRun.untriaged_suite_counts()],
            [("JsOther", 2), ("JsSuite", 4)])
        JobRunFailedStep.apply(done, [0, 1], "skip", self.ops)
        chips = TestSuiteJobRun.untriaged_suite_counts()
        self.assertEqual([(c["id"], c["n"]) for c in chips], [(str(self.suite.pk), 4)])

    def test_items_do_not_load_console_and_are_select_related(self):
        self._fail_jr(fails=2)
        _js_job_run(self.suite, console="boom")
        items, _ = TestSuiteJobRun.untriaged_steps()
        with self.assertNumQueries(0):
            for i in items:
                jr = i["job_run"]
                self.assertIn("console_output", jr.get_deferred_fields())
                self.assertIn("stages_json", jr.get_deferred_fields())
                jr.job.job_name, jr.suite_run.suite.name  # noqa: B018 — select_related 확인


# ---------------------------------------------------------------------
# (e) 뷰 — job_step_triage
# ---------------------------------------------------------------------

class JobStepTriageViewTests(_JobStepBase):

    @staticmethod
    def _url(jr, seq=0):
        return f"/suites/job-runs/{jr.pk}/steps/{seq}/triage/"

    def _post(self, user, jr, seq, verdict, extra=None):
        self.client.force_login(user)
        data = {"verdict": verdict}
        if verdict == "failure":
            data["reason"] = "장애 사유"
        if verdict == "skip":
            data["reason"] = "테스트 사유"
            data["action"] = "테스트 조치"
        if extra:
            data.update(extra)
        return self.client.post(self._url(jr, seq), data)

    def test_failure_verdict_on_one_step(self):
        jr = self._fail_jr(fails=3)
        resp = self._post(self.ops, jr, 1, "failure")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(jr), {0: "", 1: "failure", 2: ""})
        step = self._steps(jr)[1]
        self.assertEqual(step.triaged_by, self.ops)
        self.assertIsNotNone(step.triaged_at)
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "")                              # 일부만 → Job.verdict 비어 있음
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 2)

    def test_default_redirect_is_queue(self):
        jr = self._fail_jr(fails=1)
        resp = self._post(self.ops, jr, 0, "skip")
        self.assertEqual(resp["Location"], "/suites/runs/untriaged/")

    def test_redirect_next_job_detail(self):
        jr = self._fail_jr(fails=1)
        resp = self._post(self.ops, jr, 0, "skip", {"next": "job_detail"})
        self.assertEqual(resp["Location"], f"/suites/job-runs/{jr.pk}/error-log/")

    def test_redirect_next_queue_keeps_suite_filter(self):
        jr = self._fail_jr(fails=2)
        resp = self._post(self.ops, jr, 0, "skip",
                          {"next": "queue", "filter_suite": [str(self.suite.pk)]})
        self.assertEqual(resp["Location"], f"/suites/runs/untriaged/?suite={self.suite.pk}")

    def test_redirect_next_run_detail(self):
        jr = self._fail_jr(fails=1)
        resp = self._post(self.ops, jr, 0, "skip", {"next": "run_detail"})
        self.assertEqual(resp["Location"], f"/suites/runs/{jr.suite_run_id}/")

    def test_last_step_sets_job_verdict(self):
        jr = self._fail_jr(fails=2)
        self._post(self.ops, jr, 0, "skip")
        self._post(self.ops, jr, 1, "skip")
        jr.refresh_from_db()
        self.assertEqual((jr.verdict, jr.triaged_by), ("skip", self.ops))
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)

    def test_reclassify_overwrites(self):
        jr = self._fail_jr(fails=1)
        self._post(self.ops, jr, 0, "skip")
        self._post(self.ops2, jr, 0, "failure")
        self.assertEqual(self._verdicts(jr), {0: "failure"})
        self.assertEqual(self._steps(jr)[0].triaged_by, self.ops2)
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "failure")

    def test_viewer_rejected(self):
        jr = self._fail_jr(fails=2)
        resp = self._post(self.viewer, jr, 0, "failure")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(jr), {0: "", 1: ""})
        self.assertFalse(ActivityLog.objects.filter(action="job_run_triaged").exists())

    def test_invalid_verdict_ignored(self):
        jr = self._fail_jr(fails=1)
        for bad in ("bogus", ""):
            resp = self._post(self.ops, jr, 0, bad)
            self.assertEqual(resp.status_code, 302, bad)
        self.assertEqual(self._verdicts(jr), {0: ""})
        self.assertFalse(ActivityLog.objects.filter(action="job_run_triaged").exists())

    def test_unknown_seq_ignored(self):
        jr = self._fail_jr(fails=2)
        resp = self._post(self.ops, jr, 7, "failure")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(jr), {0: "", 1: ""})
        self.assertFalse(ActivityLog.objects.filter(action="job_run_triaged").exists())

    def test_seq_out_of_range_400(self):
        jr = self._fail_jr(fails=1)
        self.client.force_login(self.ops)
        resp = self.client.post(self._url(jr, 100000), {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(self._url(jr, 99999), {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})   # 범위 내 + 없는 seq
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(jr), {0: ""})

    def test_unknown_job_404(self):
        self.client.force_login(self.ops)
        resp = self.client.post(f"/suites/job-runs/{uuid.uuid4()}/steps/0/triage/",
                                {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})
        self.assertEqual(resp.status_code, 404)

    def test_non_failure_status_rejected(self):
        for st in ("success", "aborted", "running"):
            jr = _js_job_run(self.suite, status=st, console=_js_console(passes=1, fails=1), record=True)
            resp = self._post(self.ops, jr, 0, "failure")
            self.assertEqual(resp.status_code, 302, st)
            self.assertEqual(self._steps(jr), [], st)                 # 행도 만들지 않는다
            jr.refresh_from_db()
            self.assertEqual(jr.verdict, "", st)
        self.assertFalse(ActivityLog.objects.filter(action="job_run_triaged").exists())

    def test_get_does_not_mutate(self):
        jr = self._fail_jr(fails=1)
        self.client.force_login(self.ops)
        resp = self.client.get(self._url(jr, 0), {"verdict": "failure"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(jr), {0: ""})

    def test_rowless_job_gets_rows_then_step_judged(self):
        jr = _js_job_run(self.suite, console=_js_console(fails=2))   # 행 없는 대기 Job
        self._post(self.ops, jr, 1, "failure")
        self.assertEqual(self._verdicts(jr), {0: "", 1: "failure"})

    def test_rowless_synthetic_step_seq0(self):
        jr = _js_job_run(self.suite, console="앞단 실패", current_stage="Deploy")
        self._post(self.ops, jr, 0, "skip")
        self.assertEqual([(s.seq, s.name, s.verdict) for s in self._steps(jr)],
                         [(0, "(Job 실행 실패) Deploy", "skip")])
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "skip")
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)

    def test_activity_log(self):
        jr = self._fail_jr(fails=2)
        self._post(self.ops, jr, 1, "failure")
        log = ActivityLog.objects.filter(action="job_run_triaged").latest("created_at")
        self.assertEqual(log.user, self.ops)
        self.assertIn("step 1/step-1", log.detail)
        self.assertIn("verdict=failure", log.detail)
        self.assertEqual(log.target_name, jr.job.job_name)

    def test_slack_notified_only_when_job_verdict_becomes_set(self):
        from apps.notifications import triage as ntriage
        jr = self._fail_jr(fails=2)
        with mock.patch.object(ntriage, "update_suite_fail_message") as upd, \
                mock.patch.object(ntriage, "post_triage_followup") as fu:
            self._post(self.ops, jr, 0, "failure")
            upd.assert_not_called()                                   # 아직 일부 미판정 → Slack 무동작
            self._post(self.ops, jr, 1, "skip")
            self.assertEqual(upd.call_count, 1)
            fu.assert_called_once()
            self.assertEqual(fu.call_args.args[2], "failure")
            self._post(self.ops, jr, 1, "skip")                       # 같은 값 재판정 → 중복 멘션 없음
            self.assertEqual(fu.call_count, 1)

    def test_other_steps_and_jobs_untouched(self):
        a, b = self._fail_jr(fails=2), self._fail_jr(fails=2)
        self._post(self.ops, a, 0, "skip")
        self.assertEqual(self._verdicts(a), {0: "skip", 1: ""})
        self.assertEqual(self._verdicts(b), {0: "", 1: ""})

    def test_job_level_triage_still_judges_every_step(self):
        """기존 Job 단위 job_run_triage 는 유지 — 모든 스텝에 일괄 반영."""
        jr = self._fail_jr(fails=3)
        self.client.force_login(self.ops)
        resp = self.client.post(f"/suites/job-runs/{jr.pk}/triage/", {"verdict": "skip"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(jr), {0: "skip", 1: "skip", 2: "skip"})
        jr.refresh_from_db()
        self.assertEqual(jr.verdict, "skip")
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)
        self.assertTrue(ActivityLog.objects.filter(action="job_triaged").exists())


class UntriagedBulkTriageStepsTests(_JobStepBase):
    """untriaged_bulk_triage — step_keys("<job_run uuid>:<seq>") 일괄 판정."""

    URL = "/suites/runs/untriaged/bulk-triage/"

    def setUp(self):
        super().setUp()
        self.a = self._fail_jr(fails=3)
        self.b = self._fail_jr(fails=2, suite=self.suite2)

    @staticmethod
    def _k(jr, seq):
        return f"{jr.pk}:{seq}"

    def _post(self, user, keys, verdict, extra=None):
        self.client.force_login(user)
        data = {"verdict": verdict, "step_keys": list(keys)}
        if verdict == "failure":
            data["reason"] = "장애 사유"
        if verdict == "skip":
            data["reason"] = "테스트 사유"
            data["action"] = "테스트 조치"
        if extra:
            data.update(extra)
        return self.client.post(self.URL, data)

    def _total_judged(self):
        return JobRunFailedStep.objects.exclude(verdict="").count()

    def test_bulk_across_jobs_only_selected_steps(self):
        resp = self._post(self.ops, [self._k(self.a, 0), self._k(self.a, 2), self._k(self.b, 1)],
                          "failure")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(self.a), {0: "failure", 1: "", 2: "failure"})
        self.assertEqual(self._verdicts(self.b), {0: "", 1: "failure"})
        self.assertEqual(self._steps(self.a)[0].triaged_by, self.ops)
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 2)
        for jr in (self.a, self.b):
            jr.refresh_from_db()
            self.assertEqual(jr.verdict, "")                          # 아직 미판정 스텝이 남은 Job
        log = ActivityLog.objects.filter(action="job_triaged").latest("created_at")
        self.assertIn("일괄 판정 3건", log.target_name)
        self.assertIn("verdict=failure", log.detail)

    def test_job_fully_triaged_gets_job_verdict_and_leaves_queue(self):
        self._post(self.ops, [self._k(self.b, 0), self._k(self.b, 1)], "skip")
        self.b.refresh_from_db()
        self.assertEqual((self.b.verdict, self.b.triaged_by), ("skip", self.ops))
        self.assertNotIn(self.b, list(TestSuiteJobRun.untriaged_pending()))
        self.assertIn(self.a, list(TestSuiteJobRun.untriaged_pending()))

    def test_overwrites_existing_verdict(self):
        JobRunFailedStep.apply(self.a, [0], "skip", self.ops2)
        self._post(self.ops, [self._k(self.a, 0)], "failure")
        self.assertEqual(self._verdicts(self.a)[0], "failure")
        self.assertEqual(self._steps(self.a)[0].triaged_by, self.ops)
        self.assertEqual(self._total_judged(), 1)

    def test_invalid_verdict_400(self):
        for bad in ("bogus", ""):
            resp = self._post(self.ops, [self._k(self.a, 0)], bad)
            self.assertEqual(resp.status_code, 400, bad)
        self.assertEqual(self._total_judged(), 0)

    def test_invalid_key_format_400(self):
        self.client.force_login(self.ops)
        for bad in ("garbage", "not-a-uuid:0", f"{self.a.pk}:abc", f"{self.a.pk}", f"{self.a.pk}:"):
            resp = self.client.post(self.URL, {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치", "step_keys": [bad]})
            self.assertEqual(resp.status_code, 400, bad)
        self.assertEqual(self._total_judged(), 0)

    def test_one_bad_key_rejects_whole_request(self):
        resp = self._post(self.ops, [self._k(self.a, 0), "garbage"], "failure")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._total_judged(), 0)

    def test_301_keys_400(self):
        keys = [f"{uuid.uuid4()}:{i}" for i in range(301)]
        resp = self._post(self.ops, keys, "failure")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._total_judged(), 0)

    def test_exactly_300_real_keys_processed(self):
        big = self._fail_jr(fails=300, passes=0)
        resp = self._post(self.ops, [self._k(big, i) for i in range(300)], "skip")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(JobRunFailedStep.objects.filter(job_run=big, verdict="skip").count(), 300)
        big.refresh_from_db()
        self.assertEqual(big.verdict, "skip")
        log = ActivityLog.objects.filter(action="job_triaged").latest("created_at")
        self.assertIn("일괄 판정 300건", log.target_name)

    def test_300_unknown_keys_not_400(self):
        resp = self._post(self.ops, [f"{uuid.uuid4()}:{i}" for i in range(300)], "skip")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_judged(), 0)

    def test_non_target_keys_are_skipped(self):
        ok = _js_job_run(self.suite, status="success", console=_js_console(passes=1, fails=1),
                         record=True)
        ab = _js_job_run(self.suite, status="aborted", console=_js_console(fails=1), record=True)
        keys = [self._k(self.a, 99),            # 없는 seq
                self._k(ok, 0),                 # 성공 Job
                self._k(ab, 0),                 # 중단 Job
                f"{uuid.uuid4()}:0"]            # 없는 Job
        resp = self._post(self.ops, keys, "failure")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_judged(), 0)
        self.assertFalse(ActivityLog.objects.filter(action="job_triaged").exists())

    def test_mixed_selection_processes_only_valid(self):
        self._post(self.ops, [self._k(self.a, 1), self._k(self.a, 99), f"{uuid.uuid4()}:0"], "skip")
        self.assertEqual(self._verdicts(self.a), {0: "", 1: "skip", 2: ""})
        log = ActivityLog.objects.filter(action="job_triaged").latest("created_at")
        self.assertIn("일괄 판정 1건", log.target_name)

    def test_duplicate_keys_counted_once(self):
        k = self._k(self.a, 0)
        self._post(self.ops, [k, k], "failure")
        self.assertEqual(self._total_judged(), 1)
        log = ActivityLog.objects.filter(action="job_triaged").latest("created_at")
        self.assertIn("일괄 판정 1건", log.target_name)

    def test_rowless_job_key_gets_rows_and_is_judged(self):
        rowless = _js_job_run(self.suite, console=_js_console(fails=2))
        self._post(self.ops, [self._k(rowless, 0), self._k(rowless, 1)], "failure")
        self.assertEqual(self._verdicts(rowless), {0: "failure", 1: "failure"})
        rowless.refresh_from_db()
        self.assertEqual(rowless.verdict, "failure")

    def test_viewer_rejected(self):
        resp = self._post(self.viewer, [self._k(self.a, 0)], "failure")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_judged(), 0)
        self.assertFalse(ActivityLog.objects.filter(action="job_triaged").exists())

    def test_no_keys_redirects_without_change(self):
        self.client.force_login(self.ops)
        resp = self.client.post(self.URL, {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_judged(), 0)

    def test_legacy_job_run_ids_param_not_accepted(self):
        self.client.force_login(self.ops)
        resp = self.client.post(self.URL, {"verdict": "skip", "reason": "테스트 사유", "action": "테스트 조치", "job_run_ids": [str(self.a.pk)]})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_judged(), 0)
        self.a.refresh_from_db()
        self.assertEqual(self.a.verdict, "")

    def test_get_does_not_mutate(self):
        self.client.force_login(self.ops)
        resp = self.client.get(self.URL, {"verdict": "failure"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total_judged(), 0)

    def test_redirect_keeps_suite_filter(self):
        resp = self._post(self.ops, [self._k(self.a, 0)], "skip",
                          {"filter_suite": [str(self.suite.pk)]})
        self.assertEqual(resp["Location"], f"/suites/runs/untriaged/?suite={self.suite.pk}")

    def test_slack_notified_for_jobs_whose_verdict_became_set(self):
        from apps.notifications import triage as ntriage
        with mock.patch("threading.Thread", _SyncThreadJs), \
                mock.patch.object(ntriage, "update_suite_fail_message") as upd, \
                mock.patch.object(ntriage, "post_triage_followup") as fu:
            self._post(self.ops, [self._k(self.a, 0), self._k(self.b, 0), self._k(self.b, 1)], "skip")
        self.assertEqual(upd.call_count, 1)                             # b 만 전부 확정
        self.assertEqual(fu.call_count, 1)
        self.assertEqual(fu.call_args.args[1].pk, self.b.pk)
        self.assertEqual(fu.call_args.args[2], "skip")

    def test_slack_dedupes_chat_update_per_suite_run_and_mentions_only_changed(self):
        from apps.notifications import triage as ntriage
        run = self.a.suite_run
        c = _js_job_run(self.suite, run=run, console=_js_console(fails=1), record=True)
        d = _js_job_run(self.suite, run=run, console=_js_console(fails=1), record=True)
        JobRunFailedStep.apply(d, [0], "skip", self.ops)                 # d 는 이미 skip 확정
        keys = [self._k(self.a, i) for i in range(3)] + [self._k(c, 0), self._k(d, 0)]
        with mock.patch("threading.Thread", _SyncThreadJs), \
                mock.patch.object(ntriage, "update_suite_fail_message") as upd, \
                mock.patch.object(ntriage, "post_triage_followup") as fu:
            self._post(self.ops, keys, "skip")
        self.assertEqual(upd.call_count, 1)                             # a·c 같은 suite_run → 1회 (d 는 무변경)
        self.assertEqual({call.args[1].pk for call in fu.call_args_list}, {self.a.pk, c.pk})

    def test_slack_runs_in_daemon_thread_and_db_saved_before_response(self):
        with mock.patch("threading.Thread") as thread_cls:
            self._post(self.ops, [self._k(self.b, 0), self._k(self.b, 1)], "failure")
        self.assertTrue(thread_cls.call_args.kwargs.get("daemon"))
        thread_cls.return_value.start.assert_called_once()
        self.b.refresh_from_db()
        self.assertEqual(self.b.verdict, "failure")                      # 스레드가 안 돌아도 저장 완료

    def test_no_thread_when_nothing_changed(self):
        with mock.patch("threading.Thread") as thread_cls:
            self._post(self.ops, [self._k(self.a, 0)], "skip")           # 일부만 → Job.verdict 안 채워짐
        thread_cls.assert_not_called()

    def test_seq_out_of_range_400(self):
        for bad in (f"{self.a.pk}:100000", f"{self.a.pk}:-1", f"{self.a.pk}:99999999999999999999"):
            resp = self._post(self.ops, [bad], "failure")
            self.assertEqual(resp.status_code, 400, bad)
        self.assertEqual(self._total_judged(), 0)
        resp = self._post(self.ops, [f"{self.a.pk}:99999"], "failure")    # 범위 내 + 없는 seq → 안내 후 복귀
        self.assertEqual(resp.status_code, 302)

    def test_one_failing_job_does_not_abort_the_rest(self):
        real = JobRunFailedStep.apply

        def _apply(job_run, seqs, verdict, user, reason="", action=""):
            if job_run.pk == self.a.pk:
                raise RuntimeError("boom")
            return real(job_run, seqs, verdict, user, reason=reason, action=action)

        with mock.patch.object(JobRunFailedStep, "apply", side_effect=_apply), \
                self.assertLogs("apps.suites.views", level="ERROR"):
            resp = self._post(self.ops, [self._k(self.a, 0), self._k(self.b, 0), self._k(self.b, 1)],
                              "skip")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(self.a), {0: "", 1: "", 2: ""})
        self.assertEqual(self._verdicts(self.b), {0: "skip", 1: "skip"})
        log = ActivityLog.objects.filter(action="job_triaged").latest("created_at")
        self.assertIn("일괄 판정 2건", log.target_name)

    def test_all_jobs_failing_reports_nothing_processed(self):
        with mock.patch.object(JobRunFailedStep, "apply", side_effect=RuntimeError("boom")), \
                self.assertLogs("apps.suites.views", level="ERROR"):
            resp = self._post(self.ops, [self._k(self.a, 0)], "skip")
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(ActivityLog.objects.filter(action="job_triaged").exists())


class UntriagedListApiStepsTests(_JobStepBase):
    """untriaged_list?kind=api — 스텝 단위 컨텍스트와 렌더."""

    URL = "/suites/runs/untriaged/"

    def setUp(self):
        super().setUp()
        self.a = self._fail_jr(fails=4, passes=2)
        self.b = self._fail_jr(fails=3, suite=self.suite2)

    def _get(self, user=None, **params):
        self.client.force_login(user or self.ops)
        return self.client.get(self.URL, params)

    def test_context_is_step_based(self):
        resp = self._get()
        self.assertEqual(resp.status_code, 200)
        ctx = resp.context
        self.assertEqual(ctx["kind"], "api")
        self.assertEqual(len(ctx["api_steps"]), 7)
        self.assertEqual((ctx["total_count"], ctx["shown_count"], ctx["truncated"]), (7, 7, False))
        self.assertEqual(ctx["api_count"], 7)                           # 탭 배지 = 스텝 총 건수
        self.assertFalse(ctx["is_filtered"])
        self.assertEqual(ctx["selected_suite_ids"], [])
        self.assertNotIn("job_runs", ctx)                                # 구 컨텍스트 제거
        counts = {c["id"]: (c["name"], c["n"]) for c in ctx["suite_counts"]}
        self.assertEqual(counts, {str(self.suite.pk): ("JsSuite", 4), str(self.suite2.pk): ("JsOther", 3)})
        self.assertEqual([c["name"] for c in ctx["suite_counts"]], ["JsOther", "JsSuite"])   # 이름순

    def test_one_judged_decrements_counts(self):
        JobRunFailedStep.apply(self.a, [0], "skip", self.ops)
        ctx = self._get().context
        self.assertEqual((ctx["total_count"], ctx["api_count"]), (6, 6))
        counts = {c["name"]: c["n"] for c in ctx["suite_counts"]}
        self.assertEqual(counts["JsSuite"], 3)

    def test_suite_filter(self):
        ctx = self._get(suite=str(self.suite.pk)).context
        self.assertEqual((ctx["total_count"], ctx["shown_count"]), (4, 4))
        self.assertTrue(ctx["is_filtered"])
        self.assertEqual({i["job_run"].suite_run.suite_id for i in ctx["api_steps"]}, {self.suite.pk})
        self.assertEqual(ctx["api_count"], 7)                           # 탭 배지는 필터 무관
        self.assertEqual(len(ctx["suite_counts"]), 2)                    # 칩은 필터와 무관하게 전체
        self.assertEqual(ctx["selected_suite_ids"], [str(self.suite.pk)])

    def test_invalid_suite_filter_ignored(self):
        ctx = self._get(suite="not-a-uuid").context
        self.assertFalse(ctx["is_filtered"])
        self.assertEqual(ctx["total_count"], 7)

    def test_rowless_job_counted_in_chip_and_list(self):
        _js_job_run(self.suite, console="boom", current_stage="Deploy")
        ctx = self._get().context
        self.assertEqual(ctx["total_count"], 8)
        chips = {c["name"]: c["n"] for c in ctx["suite_counts"]}
        self.assertEqual(chips["JsSuite"], 5)
        self.assertIn("(Job 실행 실패) Deploy", [i["name"] for i in ctx["api_steps"]])

    def test_paginates_50_per_page_without_cap(self):
        self._fail_jr(fails=205, passes=0)
        ctx = self._get().context
        self.assertEqual((ctx["shown_count"], ctx["total_count"]), (50, 212))
        self.assertEqual(ctx["api_count"], 212)
        self.assertEqual((ctx["pg"]["page"], ctx["pg"]["num_pages"]), (1, 5))
        seen = set()
        for page in range(1, 6):
            c = self._get(page=page).context
            keys = [i["key"] for i in c["api_steps"]]
            self.assertEqual(len(keys), 50 if page < 5 else 12)
            self.assertFalse(seen & set(keys))     # 페이지 간 중복 없음
            seen |= set(keys)
        self.assertEqual(len(seen), 212)           # 200 상한 없이 전부 도달
        self.assertEqual(self._get(page=99).context["pg"]["page"], 5)   # 범위 초과 → 마지막 페이지
        self.assertEqual(self._get(page="abc").context["pg"]["page"], 1)

    def test_ui_kind_keeps_api_count_and_empty_steps(self):
        ctx = self._get(kind="ui").context
        self.assertEqual(ctx["kind"], "ui")
        self.assertEqual(ctx["api_steps"], [])
        self.assertEqual(ctx["api_count"], 7)
        self.assertEqual(ctx["ui_count"], 0)

    def test_ops_sees_checkbox_and_step_triage_forms(self):
        resp = self._get()
        self.assertContains(resp, 'name="step_keys"')
        self.assertContains(resp, f'value="{self.a.pk}:0"')
        self.assertContains(resp, f"/suites/job-runs/{self.a.pk}/steps/3/triage/")
        self.assertContains(resp, "step-2")                              # 스텝명
        self.assertContains(resp, "https://example.test/step/2")         # 스텝 URL
        self.assertContains(resp, self.a.jenkins_build_url)              # Jenkins 빌드 링크
        self.assertContains(resp, "/suites/runs/untriaged/bulk-triage/")
        self.assertContains(resp, 'name="next" value="queue"')
        self.assertContains(resp, "실패 스텝 1건")                         # 설명 문구

    def test_viewer_sees_no_checkbox_or_buttons(self):
        resp = self._get(self.viewer)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "step-2")                              # 목록 자체는 보인다
        self.assertNotContains(resp, 'name="step_keys"')
        self.assertNotContains(resp, "/steps/0/triage/")
        self.assertNotContains(resp, "bulk-triage/")

    def test_empty_queue_message(self):
        JobRunFailedStep.apply(self.a, [0, 1, 2, 3], "skip", self.ops)
        JobRunFailedStep.apply(self.b, [0, 1, 2], "skip", self.ops)
        resp = self._get()
        self.assertEqual(resp.context["api_steps"], [])
        self.assertContains(resp, "판정 대기 중인 API(Jenkins) 실패 스텝이 없습니다")
        self.assertNotContains(resp, 'name="step_keys"')

    def test_filter_suite_hidden_inputs_in_row_forms(self):
        resp = self._get(suite=str(self.suite.pk))
        self.assertContains(resp, f'name="filter_suite" value="{self.suite.pk}"')


class JobErrorLogStepCardTests(_JobStepBase):
    """error_log(Job 상세) — 실패 스텝 카드."""

    def _get(self, user, jr):
        self.client.force_login(user)
        return self.client.get(f"/suites/job-runs/{jr.pk}/error-log/")

    def test_card_renders_steps_stats_and_forms(self):
        jr = self._fail_jr(fails=3, passes=2, blocked=1)
        JobRunFailedStep.apply(jr, [0], "failure", self.ops)
        JobRunFailedStep.apply(jr, [1], "skip", self.ops)
        resp = self._get(self.ops, jr)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "실패 스텝 판정")
        for n in range(3):
            self.assertContains(resp, f"step-{n}")
            self.assertContains(resp, f"/suites/job-runs/{jr.pk}/steps/{n}/triage/")
        self.assertContains(resp, 'name="next" value="job_detail"')
        # 스텝 통계 (통과/실패/BLOCKED)
        self.assertContains(resp, "통과 <strong>2</strong>")
        self.assertContains(resp, "BLOCKED(선행실패) <strong>1</strong>")
        # 스텝 판정 건수 배지: 장애 1 / Skip 1 / 미분류 1
        self.assertContains(resp, "장애로 판정된 실패 스텝 1건")
        self.assertContains(resp, "Skip(자동화 판정 오류 의심) 로 판정된 실패 스텝 1건")
        self.assertContains(resp, "판정 대기 중인 실패 스텝 1건")
        # 이미 확정된 값의 버튼은 비활성
        self.assertContains(resp, "미분류 — 판정 대기")

    def test_viewer_has_no_triage_forms(self):
        jr = self._fail_jr(fails=2)
        resp = self._get(self.viewer, jr)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "실패 스텝 판정")
        self.assertContains(resp, "권한 없음")
        self.assertNotContains(resp, "/steps/0/triage/")

    def test_job_without_step_rows_keeps_legacy_layout(self):
        jr = _js_job_run(self.suite, console="boom")                   # 행도 통계도 없음
        resp = self._get(self.ops, jr)
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "실패 스텝 판정")
        self.assertNotContains(resp, "/steps/0/triage/")

    def test_success_job_with_only_stat_shows_summary_line(self):
        jr = _js_job_run(self.suite, status="success", console=_js_console(passes=3), record=True)
        resp = self._get(self.ops, jr)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "스텝 요약")
        self.assertNotContains(resp, "실패 스텝 판정")


class JobRunListStepTests(_JobStepBase):
    """job_run_list — result 필터와 배지가 스텝 단위 도넛 정의와 일치."""

    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.run = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED, total_jobs=8,
            started_at=now, completed_at=now)
        mk = lambda **kw: _js_job_run(self.suite, run=self.run, **kw)  # noqa: E731
        self.A = mk(status="success", console=_js_console(passes=3), record=True)
        # B: 실패 스텝 4 (skip 1 / failure 1 / 미분류 2) + 통과 2 + BLOCKED 1
        self.B = mk(console=_js_console(passes=2, fails=4, blocked=1), record=True)
        JobRunFailedStep.apply(self.B, [0], "skip", self.ops)
        JobRunFailedStep.apply(self.B, [1], "failure", self.ops)
        # C: 실패 스텝 2 전부 skip, 통과 0
        self.C = mk(console=_js_console(passes=0, fails=2), record=True)
        JobRunFailedStep.apply(self.C, [0, 1], "skip", self.ops)
        # D: 스텝 통계 없는 구 Job (미분류 실패) / G: 통계 없는 구 Job (skip)
        self.D = mk(console="boom")
        self.G = mk(console="boom", verdict="skip", user=self.ops)
        # E: 미분류 중단 / F: failure 확정 실패 1건(통과 0)
        self.E = mk(status="aborted", console="[aborted]")
        self.F = mk(console=_js_console(passes=0, fails=1), record=True)
        JobRunFailedStep.apply(self.F, [0], "failure", self.ops)
        self.client.force_login(self.ops)

    def _rows(self, **params):
        return list(self.client.get("/suites/job-runs/", params).context["job_runs"])

    def test_no_filter_returns_all(self):
        self.assertEqual({jr.pk for jr in self._rows()},
                         {x.pk for x in (self.A, self.B, self.C, self.D, self.E, self.F, self.G)})

    def test_result_success_includes_failed_job_with_pass_steps(self):
        rows = {jr.pk for jr in self._rows(result="success")}
        self.assertEqual(rows, {self.A.pk, self.B.pk})                  # B 는 통과 스텝 2

    def test_result_failure(self):
        rows = {jr.pk for jr in self._rows(result="failure")}
        # B(실패 4 > skip 1), F(1 > 0), D(구 Job, 미분류). C(전부 skip)/G(skip)/E(중단) 제외
        self.assertEqual(rows, {self.B.pk, self.F.pk, self.D.pk})

    def test_result_skip(self):
        rows = {jr.pk for jr in self._rows(result="skip")}
        self.assertEqual(rows, {self.B.pk, self.C.pk, self.G.pk})

    def test_aborted_with_explicit_verdict_follows_verdict(self):
        ab_f = _js_job_run(self.suite, run=self.run, status="aborted", console="x", verdict="failure",
                           user=self.ops)
        ab_s = _js_job_run(self.suite, run=self.run, status="aborted", console="x", verdict="skip",
                           user=self.ops)
        self.assertIn(ab_f.pk, {jr.pk for jr in self._rows(result="failure")})
        self.assertNotIn(ab_s.pk, {jr.pk for jr in self._rows(result="failure")})
        self.assertIn(ab_s.pk, {jr.pk for jr in self._rows(result="skip")})
        self.assertNotIn(self.E.pk, {jr.pk for jr in self._rows(result="failure")})

    def test_row_annotations(self):
        rows = {jr.pk: jr for jr in self._rows()}
        b = rows[self.B.pk]
        self.assertTrue(b.has_steps)
        self.assertEqual((b.passed_n, b.failed_n, b.blocked_n), (2, 4, 1))
        self.assertEqual((b.failure_n, b.skip_n, b.untriaged_n), (1, 1, 2))
        # 스텝 행 없는 구 Job → Job 1건(합성)으로 환산
        d, g = rows[self.D.pk], rows[self.G.pk]
        self.assertFalse(d.has_steps)
        self.assertEqual((d.failed_n, d.untriaged_n, d.skip_n), (1, 1, 0))
        self.assertEqual((g.failed_n, g.skip_n, g.untriaged_n), (1, 1, 0))
        self.assertEqual(rows[self.A.pk].failed_n, 0)

    def test_badges_rendered(self):
        resp = self.client.get("/suites/job-runs/", {"result": "failure"})
        self.assertContains(resp, "장애로 판정된 실패 스텝 1건")
        self.assertContains(resp, "판정 대기 중인 실패 스텝 2건")
        self.assertContains(resp, "통과 2 · 실패 4 · BLOCKED 1")

    def test_suite_filter_still_works(self):
        other = _js_job_run(self.suite2, console=_js_console(fails=1), record=True)
        rows = {jr.pk for jr in self._rows(suite=str(self.suite2.pk))}
        self.assertEqual(rows, {other.pk})

    def test_bad_result_value_ignored(self):
        self.assertEqual(len(self._rows(result="bogus")), 7)

    def test_query_count_does_not_grow_with_rows(self):
        """행마다 failed_steps/step_stat 를 다시 쿼리하지 않는다 (prefetch/select_related)."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as before:
            self.client.get("/suites/job-runs/")
        for _ in range(5):
            _js_job_run(self.suite, run=self.run, console=_js_console(passes=1, fails=2), record=True)
        with CaptureQueriesContext(connection) as after:
            self.client.get("/suites/job-runs/")
        self.assertEqual(len(before), len(after))


# ---------------------------------------------------------------------
# (g) 백필 관리 명령 — 테스트 DB 에서만 (운영 DB 에는 절대 실행하지 않는다)
# ---------------------------------------------------------------------

class BackfillJobStepsCommandTests(_JobStepBase):
    SUMMARY_RE = _re_js.compile(
        r"완료: 처리 (\d+) / 건너뜀 (\d+) / 요약없음 (\d+) / 실패 스텝 (\d+) / 오류 (\d+) / 소요 [\d.]+s")

    def _run(self, *args):
        out, err = _io_js.StringIO(), _io_js.StringIO()
        call_command("backfill_job_steps", *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def _summary(self, out):
        m = self.SUMMARY_RE.search(out)
        self.assertIsNotNone(m, out)
        return tuple(int(x) for x in m.groups())

    def _has_stat(self, jr):
        return JobRunStepStat.objects.filter(job_run=jr).exists()

    def _make_default_set(self):
        self.fail3 = _js_job_run(self.suite, console=_js_console(passes=1, fails=3))
        self.ok = _js_job_run(self.suite, status="success", console=_js_console(passes=2),
                              offset_days=1)
        self.abort = _js_job_run(self.suite, status="aborted", console="[aborted] 중지",
                                 offset_days=2)
        # 윈도우 밖 + 이미 판정된 실패 → 대상 아님 (미판정이면 판정 큐 대상이라 포함됨 — 아래 별도 테스트)
        self.old = _js_job_run(self.suite, console=_js_console(fails=2), offset_days=30,
                               verdict="skip", user=self.ops)
        self.running = _js_job_run(self.suite, status="running", console="")

    def test_default_targets_recent_terminal_jobs_only(self):
        self._make_default_set()
        out, err = self._run()
        self.assertIn("대상 3건", out)
        for jr in (self.fail3, self.ok, self.abort):
            self.assertTrue(self._has_stat(jr), jr.status)
        self.assertFalse(self._has_stat(self.old))                      # 14일 윈도우 밖
        self.assertFalse(self._has_stat(self.running))                  # 비-terminal
        self.assertEqual(self._summary(out), (3, 0, 1, 3, 0))           # 요약없음 = 중단 1건, 실패 스텝 3
        self.assertEqual(err, "")
        self.assertEqual(len(self._steps(self.fail3)), 3)
        self.assertEqual(JobRunStepStat.objects.get(job_run=self.ok).passed, 2)

    def test_summary_is_last_line_and_single(self):
        self._make_default_set()
        out, _ = self._run()
        lines = [ln for ln in out.strip().splitlines() if ln]
        self.assertTrue(lines[-1].startswith("완료:"))
        self.assertEqual(sum(1 for ln in lines if ln.startswith("완료:")), 1)

    def test_dry_run_writes_nothing(self):
        self._make_default_set()
        out, _ = self._run("--dry-run")
        self.assertIn("대상 3건", out)
        self.assertNotIn("완료:", out)
        self.assertEqual(JobRunStepStat.objects.count(), 0)
        self.assertEqual(JobRunFailedStep.objects.count(), 0)

    def test_idempotent_rerun_has_no_targets(self):
        self._make_default_set()
        self._run()
        ids = list(JobRunFailedStep.objects.order_by("pk").values_list("pk", flat=True))
        out, _ = self._run()
        self.assertIn("대상 0건", out)
        self.assertEqual(self._summary(out), (0, 0, 0, 0, 0))
        self.assertEqual(list(JobRunFailedStep.objects.order_by("pk").values_list("pk", flat=True)), ids)

    def test_default_also_includes_whole_pending_queue_older_than_window(self):
        """기본 범위 = 윈도우 ∪ 컷오프 이후 판정 대기 큐 전부 — 큐가 합성 스텝으로 노출되지 않게."""
        pending_old = _js_job_run(self.suite, console=_js_console(fails=2), offset_days=30)
        judged_old = _js_job_run(self.suite, console=_js_console(fails=2), offset_days=30,
                                 verdict="skip", user=self.ops)
        success_old = _js_job_run(self.suite, status="success", console=_js_console(passes=1),
                                  offset_days=30)
        out, _ = self._run("--days", "3")
        self.assertIn("대상 1건", out)
        self.assertTrue(self._has_stat(pending_old))
        self.assertEqual(len(self._steps(pending_old)), 2)                 # 실제 스텝 행 (합성 아님)
        self.assertFalse(self._has_stat(judged_old))
        self.assertFalse(self._has_stat(success_old))

    def test_since_does_not_add_pending_queue(self):
        pending_old = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=30)
        out, _ = self._run("--since", (timezone.now() - _td_js(days=3)).isoformat())
        self.assertIn("대상 0건", out)
        self.assertFalse(self._has_stat(pending_old))

    @override_settings(UNTRIAGED_QUEUE_SINCE="2999-01-01T00:00:00+00:00")
    def test_pending_queue_extension_respects_cutoff(self):
        pending_old = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=30)
        self._run("--days", "3")
        self.assertFalse(self._has_stat(pending_old))

    def test_all_includes_old_jobs(self):
        self._make_default_set()
        _js_job_run(self.suite, console=_js_console(fails=1), offset_days=400)
        out, _ = self._run("--all")
        self.assertIn("대상 5건", out)
        self.assertEqual(self._summary(out)[0], 5)
        self.assertTrue(self._has_stat(self.old))
        self.assertFalse(self._has_stat(self.running))

    def test_since_iso(self):
        recent = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=1)
        mid = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=5)
        old = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=20)
        since = (timezone.now() - _td_js(days=10)).isoformat()
        out, _ = self._run("--since", since)
        self.assertIn("대상 2건", out)
        self.assertTrue(self._has_stat(recent) and self._has_stat(mid))
        self.assertFalse(self._has_stat(old))
        # naive ISO 도 받는다 (aware 로 변환)
        out2, _ = self._run("--since", "2000-01-01T00:00:00")
        self.assertIn("대상 1건", out2)
        self.assertTrue(self._has_stat(old))

    def test_since_invalid_raises(self):
        with self.assertRaises(CommandError):
            self._run("--since", "not-a-date")

    def test_days_option(self):
        near = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=2)
        far = _js_job_run(self.suite, status="success", console=_js_console(passes=1), offset_days=6)
        self._run("--days", "3")
        self.assertTrue(self._has_stat(near))
        self.assertFalse(self._has_stat(far))

    def test_queue_cutoff_narrows_default_window(self):
        """기본 범위 = max(윈도우, UNTRIAGED_QUEUE_SINCE) 이후."""
        new = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=1)
        mid = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=5)
        cutoff = (timezone.now() - _td_js(days=3)).isoformat()
        with override_settings(UNTRIAGED_QUEUE_SINCE=cutoff):
            out, _ = self._run()
        self.assertIn("대상 1건", out)
        self.assertTrue(self._has_stat(new))
        self.assertFalse(self._has_stat(mid))

    def test_limit_takes_newest_first(self):
        jrs = [_js_job_run(self.suite, console=_js_console(fails=1), offset_days=d) for d in (0, 1, 2)]
        out, _ = self._run("--limit", "2")
        self.assertIn("대상 2건", out)
        self.assertTrue(self._has_stat(jrs[0]) and self._has_stat(jrs[1]))
        self.assertFalse(self._has_stat(jrs[2]))

    def test_force_reparses_and_keeps_verdicts(self):
        jr = _js_job_run(self.suite, console=_js_console(fails=3))
        self._run()
        JobRunFailedStep.apply(jr, [0], "skip", self.ops)
        TestSuiteJobRun.objects.filter(pk=jr.pk).update(console_output=_js_console(passes=5, fails=2))
        out, _ = self._run()                                            # --force 없음 → 건너뜀(대상 아님)
        self.assertIn("대상 0건", out)
        self.assertEqual(JobRunStepStat.objects.get(job_run=jr).failed, 3)
        out, _ = self._run("--force")
        self.assertIn("force", out)
        self.assertEqual(self._summary(out)[0], 1)
        stat = JobRunStepStat.objects.get(job_run=jr)
        self.assertEqual((stat.passed, stat.failed), (5, 2))
        self.assertEqual(self._verdicts(jr), {0: "skip", 1: ""})        # 판정 보존, 미판정 seq 2 삭제

    def test_no_summary_jobs_counted(self):
        _js_job_run(self.suite, console="앞단 실패", current_stage="Deploy")
        _js_job_run(self.suite, console=_js_console(fails=2))
        out, _ = self._run()
        self.assertEqual(self._summary(out), (2, 0, 1, 3, 0))           # 처리 2 / 요약없음 1 / 실패 스텝 1+2

    def test_skips_job_that_got_stat_in_the_meantime(self):
        """대상 선정 후 폴링이 먼저 채운 Job 은 건너뜀(이중 기록 없음)."""
        first = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=0)
        second = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=1)
        real = record_job_steps

        def _wrapper(jr, console=None):
            if jr.pk == first.pk:
                JobRunStepStat.objects.create(job_run=second, passed=0, failed=1, blocked=0)
            return real(jr, console)

        with mock.patch("apps.suites.step_parser.record_job_steps", side_effect=_wrapper):
            out, _ = self._run()
        self.assertEqual(self._summary(out), (1, 1, 0, 1, 0))
        self.assertEqual(JobRunStepStat.objects.filter(job_run=second).count(), 1)

    def test_per_job_exception_is_isolated(self):
        bad = _js_job_run(self.suite, console=_js_console(fails=1), offset_days=0)
        good1 = _js_job_run(self.suite, console=_js_console(fails=2), offset_days=1)
        good2 = _js_job_run(self.suite, status="success", console=_js_console(passes=1), offset_days=2)
        real = record_job_steps

        def _wrapper(jr, console=None):
            if jr.pk == bad.pk:
                raise RuntimeError("boom-1")
            return real(jr, console)

        with mock.patch("apps.suites.step_parser.record_job_steps", side_effect=_wrapper):
            out, err = self._run()
        self.assertEqual(self._summary(out), (2, 0, 0, 2, 1))
        self.assertIn("boom-1", err)
        self.assertIn(str(bad.pk), err)
        self.assertFalse(self._has_stat(bad))
        self.assertTrue(self._has_stat(good1) and self._has_stat(good2))

    def test_database_locked_is_retried_then_succeeds(self):
        from django.db import OperationalError
        jr = _js_job_run(self.suite, console=_js_console(fails=2))
        real = record_job_steps
        calls = {"n": 0}

        def _flaky(job_run, console=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise OperationalError("database is locked")
            return real(job_run, console)

        with mock.patch("apps.suites.step_parser.record_job_steps", side_effect=_flaky), \
                mock.patch("time.sleep"):
            out, err = self._run()
        self.assertEqual(calls["n"], 3)
        self.assertEqual(self._summary(out), (1, 0, 0, 2, 0))
        self.assertTrue(self._has_stat(jr))

    def test_database_locked_exhausted_counts_error_and_hints_rerun(self):
        from django.db import OperationalError
        jr = _js_job_run(self.suite, console=_js_console(fails=1))
        with mock.patch("apps.suites.step_parser.record_job_steps",
                        side_effect=OperationalError("database is locked")), \
                mock.patch("time.sleep"):
            out, err = self._run()
        self.assertEqual(self._summary(out), (0, 0, 0, 0, 1))
        self.assertIn("재실행", out)
        self.assertFalse(self._has_stat(jr))

    def test_non_lock_operational_error_not_retried(self):
        from django.db import OperationalError
        _js_job_run(self.suite, console=_js_console(fails=1))
        mocked = mock.Mock(side_effect=OperationalError("no such table"))
        with mock.patch("apps.suites.step_parser.record_job_steps", mocked), \
                mock.patch("time.sleep") as slp:
            out, _ = self._run()
        self.assertEqual(mocked.call_count, 1)
        slp.assert_not_called()
        self.assertEqual(self._summary(out)[4], 1)

    def test_progress_log_every_chunk(self):
        for d in (0, 1, 2):
            _js_job_run(self.suite, console=_js_console(fails=1), offset_days=d)
        out, _ = self._run("--chunk", "2")
        self.assertIn("진행 2/3", out)
        self.assertNotIn("진행 1/3", out)
        self.assertEqual(self._summary(out)[0], 3)

    def test_job_level_verdict_inherited_by_backfilled_rows(self):
        jr = _js_job_run(self.suite, console=_js_console(fails=2), verdict="failure", user=self.ops)
        self._run()
        self.assertEqual(self._verdicts(jr), {0: "failure", 1: "failure"})
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 0)


# ---------------------------------------------------------------------
# (h) 마이그레이션 0022 — 큰 job_run 테이블을 건드리지 않는다
# ---------------------------------------------------------------------

class JobStepMigration0022Tests(TestCase):

    @staticmethod
    def _migration():
        import importlib
        return importlib.import_module("apps.suites.migrations.0022_job_step_triage").Migration

    def test_only_creates_two_new_tables(self):
        from django.db import migrations
        ops = self._migration().operations
        creates = [o for o in ops if isinstance(o, migrations.CreateModel)]
        self.assertEqual({o.name for o in creates}, {"JobRunStepStat", "JobRunFailedStep"})
        self.assertEqual({o.options["db_table"] for o in creates},
                         {"suites_job_run_step_stat", "suites_job_run_failed_step"})
        # CreateModel 외에는 새 모델에 대한 제약 추가뿐 — 기존 job_run 에 AddField/AlterField/인덱스 금지
        for o in ops:
            if isinstance(o, migrations.CreateModel):
                continue
            self.assertIsInstance(o, migrations.AddConstraint, type(o).__name__)
            self.assertEqual(o.model_name, "jobrunfailedstep")
        for o in ops:
            self.assertNotIn(type(o).__name__,
                             {"AddField", "AlterField", "RemoveField", "RenameField", "AddIndex",
                              "RemoveIndex", "AlterModelTable", "RunSQL", "RunPython"})
            self.assertNotEqual(getattr(o, "model_name", "").lower(), "testsuitejobrun")
            self.assertNotEqual(getattr(o, "name", "").lower(), "testsuitejobrun")

    def test_depends_on_0021(self):
        self.assertIn(("suites", "0021_tapcasetriage"), self._migration().dependencies)

    def test_models_match_migrations(self):
        """모델 정의와 마이그레이션이 어긋나 있지 않다 (suites 앱 makemigrations --check)."""
        call_command("makemigrations", "suites", "--check", "--dry-run", stdout=_io_js.StringIO())


class JobStepMigration0022SqlTests(TransactionTestCase):
    """sqlmigrate(SQLite 스키마 에디터는 트랜잭션 밖에서만 동작) — 0022 SQL 이 job_run 테이블을 건드리지 않는다."""

    def test_sql_does_not_alter_job_run_table(self):
        """sqlmigrate 결과에 suites_test_suite_job_run 에 대한 ALTER/DROP/INDEX 가 없어야 한다."""
        out = _io_js.StringIO()
        call_command("sqlmigrate", "suites", "0022", stdout=out)
        sql = out.getvalue()
        self.assertIn("suites_job_run_step_stat", sql)
        self.assertIn("suites_job_run_failed_step", sql)
        for line in sql.splitlines():
            up = line.strip().upper()
            self.assertNotRegex(up, r'^(ALTER|DROP) TABLE "SUITES_TEST_SUITE_JOB_RUN"')
            self.assertNotRegex(up, r'^CREATE (UNIQUE )?INDEX .* ON "SUITES_TEST_SUITE_JOB_RUN"')


# ---------------------------------------------------------------------
# Skip 판정 원인(reason)·조치사항(action) 필수화 — TAP 케이스 / API 스텝, 단건·일괄
# ---------------------------------------------------------------------

from django.contrib.messages import get_messages as _get_messages  # noqa: E402

_SKIP_REASON = "자동화 스크립트 오류"
_SKIP_ACTION = "스크립트 수정 후 재배포"
_LONG_REASON = "가" * 501


def _msgs(resp):
    """직전 non-follow POST 응답의 messages 문자열 목록."""
    return [str(m) for m in _get_messages(resp.wsgi_request)]


class _SkipReasonAssertMixin:
    """거부/저장 공통 단언 (messages 에 '사유' 포함, ActivityLog 미생성)."""

    def _assert_rejected(self, resp, log_action):
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(any("원인" in m or "조치사항" in m or "장애 사유" in m for m in _msgs(resp)), _msgs(resp))
        self.assertFalse(ActivityLog.objects.filter(action=log_action).exists())


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class TapCaseSkipReasonTests(_SkipReasonAssertMixin, _UiTriageBase):
    """tap_case_triage — Skip 은 사유 필수 (공백/501자 거부, Failure 는 불필요)."""

    def setUp(self):
        super().setUp()
        self.run = _ui_run(self.ts, passed=2, failed=2)
        self.c1, self.c2 = _fail_ids(2)

    def _url(self, cid=None):
        return f"/suites/tap-runs/{self.run.pk}/cases/{cid or self.c1}/triage/"

    def _post(self, data, user=None, cid=None):
        self.client.force_login(user or self.ops)
        return self.client.post(self._url(cid), data)

    def _row(self, cid=None):
        from .models import TapCaseTriage
        return TapCaseTriage.objects.get(run=self.run, case_id=cid or self.c1)

    def test_skip_without_reason_rejected(self):
        resp = self._post({"verdict": "skip"})
        self._assert_rejected(resp, "tap_run_triaged")
        self.assertIn("kind=ui", resp["Location"])           # 기존과 같은 곳(UI 큐)으로 복귀
        self.assertEqual(self._verdicts(self.run), {})        # DB 불변

    def test_skip_with_blank_reason_rejected(self):
        for blank in ("", "   ", "\t \n"):
            resp = self._post({"verdict": "skip", "reason": blank, "action": _SKIP_ACTION})
            self._assert_rejected(resp, "tap_run_triaged")
        self.assertEqual(self._verdicts(self.run), {})

    def test_skip_with_501_chars_rejected(self):
        resp = self._post({"verdict": "skip", "reason": _LONG_REASON, "action": _SKIP_ACTION})
        self._assert_rejected(resp, "tap_run_triaged")
        self.assertEqual(self._verdicts(self.run), {})

    def test_rejected_skip_next_run_detail_redirects_to_detail(self):
        resp = self._post({"verdict": "skip", "next": "run_detail"})
        self._assert_rejected(resp, "tap_run_triaged")
        self.assertEqual(resp["Location"], f"/suites/tap-runs/{self.run.pk}/")
        self.assertEqual(self._verdicts(self.run), {})

    def test_rejected_skip_does_not_overwrite_existing_verdict(self):
        _triage(self.run, [self.c1], "failure", self.ops)
        self._post({"verdict": "skip", "reason": " ", "action": _SKIP_ACTION})
        t = self._row()
        self.assertEqual((t.verdict, t.reason), ("failure", ""))

    def test_skip_with_reason_saved_and_logged(self):
        resp = self._post({"verdict": "skip", "reason": f"  {_SKIP_REASON}  ", "action": _SKIP_ACTION})
        self.assertEqual(resp.status_code, 302)
        t = self._row()
        self.assertEqual((t.verdict, t.reason), ("skip", _SKIP_REASON))   # strip 후 저장
        self.assertEqual(t.triaged_by, self.ops)
        log = ActivityLog.objects.filter(action="tap_run_triaged").latest("created_at")
        self.assertIn(_SKIP_REASON, log.detail)
        self.assertIn("verdict=skip", log.detail)

    def test_skip_with_exactly_500_chars_accepted(self):
        reason = "나" * 500
        self._post({"verdict": "skip", "reason": reason, "action": _SKIP_ACTION})
        self.assertEqual(self._row().reason, reason)

    def test_failure_requires_reason(self):
        resp = self._post({"verdict": "failure"})
        self._assert_rejected(resp, "tap_run_triaged")
        self.assertTrue(any("장애 사유를 입력해야 합니다." in m for m in _msgs(resp)), _msgs(resp))
        self.assertEqual(self._verdicts(self.run), {})

    def test_failure_stores_reason_and_ignores_action(self):
        resp = self._post({"verdict": "failure", "reason": " 서버 장애 ", "action": "무시되어야 함"})
        self.assertEqual(resp.status_code, 302)
        t = self._row()
        self.assertEqual((t.verdict, t.reason, t.action), ("failure", "서버 장애", ""))
        log = ActivityLog.objects.filter(action="tap_run_triaged").latest("created_at")
        self.assertIn("서버 장애", log.detail)
        self.assertNotIn("무시되어야 함", log.detail)

    def test_failure_with_overlong_reason_rejected(self):
        resp = self._post({"verdict": "failure", "reason": _LONG_REASON})
        self._assert_rejected(resp, "tap_run_triaged")
        self.assertEqual(self._verdicts(self.run), {})

    def test_reclassify_skip_to_failure_replaces_reason_and_clears_action(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        self.assertEqual(self._row().reason, _SKIP_REASON)
        self._post({"verdict": "failure", "reason": "장애 사유"}, user=self.admin)
        t = self._row()
        self.assertEqual((t.verdict, t.reason, t.action), ("failure", "장애 사유", ""))

    def test_reclassify_skip_to_skip_replaces_reason(self):
        self._post({"verdict": "skip", "reason": "이전 사유", "action": _SKIP_ACTION})
        self._post({"verdict": "skip", "reason": "새 사유", "action": _SKIP_ACTION})
        self.assertEqual(self._row().reason, "새 사유")

    def test_other_case_reason_untouched(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION}, cid=self.c1)
        self._post({"verdict": "failure", "reason": "장애 사유"}, cid=self.c2)
        self.assertEqual(self._row(self.c1).reason, _SKIP_REASON)
        self.assertEqual(self._row(self.c2).reason, "장애 사유")

    # ── 화면 표시 ──
    def test_run_detail_shows_reason_near_skip_badge(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION, "next": "run_detail"})
        resp = self.client.get(f"/suites/tap-runs/{self.run.pk}/")
        self.assertContains(resp, "SKIP")
        self.assertContains(resp, _SKIP_REASON)

    def test_run_detail_reason_visible_to_viewer(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        self.client.force_login(self.viewer)
        resp = self.client.get(f"/suites/tap-runs/{self.run.pk}/")
        self.assertContains(resp, _SKIP_REASON)

    def test_run_detail_escapes_reason_html(self):
        self._post({"verdict": "skip", "reason": "<script>alert(1)</script>", "action": _SKIP_ACTION})
        resp = self.client.get(f"/suites/tap-runs/{self.run.pk}/")
        self.assertNotContains(resp, "<script>alert(1)</script>")

    def test_run_detail_failure_row_has_no_reason_text(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        self._post({"verdict": "failure", "reason": "장애 사유"})
        resp = self.client.get(f"/suites/tap-runs/{self.run.pk}/")
        self.assertNotContains(resp, _SKIP_REASON)

    # ── 모델 ──
    def test_model_apply_default_reason_empty(self):
        _triage(self.run, [self.c1], "skip", self.ops)               # reason 인자 없이 호출 가능
        self.assertEqual(self._row().reason, "")

    def test_model_apply_failure_keeps_reason_drops_action_and_strips_skip(self):
        from .models import TapCaseTriage
        TapCaseTriage.apply(self.run, [(self.c1, "t")], "failure", self.ops, reason="x", action="y")
        self.assertEqual((self._row().reason, self._row().action), ("x", ""))   # 장애 사유는 저장, 조치사항은 Skip 만
        TapCaseTriage.apply(self.run, [(self.c1, "t")], "skip", self.ops, reason="  사유  ")
        self.assertEqual(self._row().reason, "사유")


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class UntriagedBulkSkipReasonUiTests(_SkipReasonAssertMixin, _UiTriageBase):
    """untriaged_bulk_triage_ui — 일괄 Skip 도 사유 필수, 모든 행에 같은 사유."""

    URL = "/suites/runs/untriaged/ui/bulk-triage/"

    def setUp(self):
        super().setUp()
        self.runs = [_ui_run(self.ts, passed=1, failed=3),
                     _ui_run(self.ts2, passed=1, failed=2)]
        self.keys = [f"{self.runs[0].pk}:1001", f"{self.runs[0].pk}:1002",
                     f"{self.runs[1].pk}:1001"]

    def _post(self, data, user=None, keys=None):
        self.client.force_login(user or self.ops)
        return self.client.post(self.URL, {"case_keys": list(keys or self.keys), **data})

    @staticmethod
    def _reasons():
        from .models import TapCaseTriage
        return list(TapCaseTriage.objects.values_list("reason", flat=True))

    def _total(self):
        from .models import TapCaseTriage
        return TapCaseTriage.objects.count()

    def test_skip_without_reason_rejected(self):
        resp = self._post({"verdict": "skip"})
        self._assert_rejected(resp, "tap_run_triaged")
        self.assertIn("kind=ui", resp["Location"])
        self.assertEqual(self._total(), 0)

    def test_skip_with_blank_reason_rejected(self):
        resp = self._post({"verdict": "skip", "reason": "   ", "action": _SKIP_ACTION})
        self._assert_rejected(resp, "tap_run_triaged")
        self.assertEqual(self._total(), 0)

    def test_skip_with_501_chars_rejected(self):
        resp = self._post({"verdict": "skip", "reason": _LONG_REASON, "action": _SKIP_ACTION})
        self._assert_rejected(resp, "tap_run_triaged")
        self.assertEqual(self._total(), 0)

    def test_rejected_skip_does_not_overwrite_existing(self):
        _triage(self.runs[0], [1001], "failure", self.ops)
        self._post({"verdict": "skip", "reason": "", "action": _SKIP_ACTION})
        self.assertEqual(self._verdicts(self.runs[0]), {1001: "failure"})

    def test_skip_saves_same_reason_on_every_selected_row(self):
        resp = self._post({"verdict": "skip", "reason": f" {_SKIP_REASON} ", "action": _SKIP_ACTION})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total(), 3)
        self.assertEqual(self._reasons(), [_SKIP_REASON] * 3)
        log = ActivityLog.objects.filter(action="tap_run_triaged").latest("created_at")
        self.assertIn(_SKIP_REASON, log.detail)
        self.assertIn("verdict=skip", log.detail)

    def test_failure_requires_reason(self):
        resp = self._post({"verdict": "failure"})
        self._assert_rejected(resp, "tap_run_triaged")
        self.assertEqual(self._total(), 0)

    def test_failure_saves_same_reason_on_every_row(self):
        resp = self._post({"verdict": "failure", "reason": "장애 사유", "action": "무시"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._total(), 3)
        self.assertEqual(self._reasons(), ["장애 사유"] * 3)

    def test_reclassify_skip_to_failure_replaces_reasons(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        self._post({"verdict": "failure", "reason": "장애 사유"}, keys=self.keys[:2])
        by = {(t.run_id, t.case_id): (t.verdict, t.reason)
              for t in __import__("apps.suites.models", fromlist=["TapCaseTriage"]).TapCaseTriage.objects.all()}
        self.assertEqual(by[(self.runs[0].pk, 1001)], ("failure", "장애 사유"))
        self.assertEqual(by[(self.runs[0].pk, 1002)], ("failure", "장애 사유"))
        self.assertEqual(by[(self.runs[1].pk, 1001)], ("skip", _SKIP_REASON))   # 선택 안 한 행은 유지

    def test_reason_shown_on_run_detail(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        self.client.force_login(self.ops)
        resp = self.client.get(f"/suites/tap-runs/{self.runs[0].pk}/")
        self.assertContains(resp, _SKIP_REASON)


class JobStepSkipReasonTests(_SkipReasonAssertMixin, _JobStepBase):
    """job_step_triage — API 스텝 Skip 사유 필수."""

    def setUp(self):
        super().setUp()
        self.jr = self._fail_jr(fails=2)

    def _url(self, seq=0):
        return f"/suites/job-runs/{self.jr.pk}/steps/{seq}/triage/"

    def _post(self, data, user=None, seq=0):
        self.client.force_login(user or self.ops)
        return self.client.post(self._url(seq), data)

    def _step(self, seq=0):
        return JobRunFailedStep.objects.get(job_run=self.jr, seq=seq)

    def test_skip_without_reason_rejected(self):
        resp = self._post({"verdict": "skip"})
        self._assert_rejected(resp, "job_run_triaged")
        self.assertEqual(resp["Location"], "/suites/runs/untriaged/")     # 기존과 같은 곳
        self.assertEqual(self._verdicts(self.jr), {0: "", 1: ""})
        self.assertEqual(self._step().reason, "")
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "")

    def test_skip_with_blank_reason_rejected(self):
        for blank in ("", "  ", "\n"):
            resp = self._post({"verdict": "skip", "reason": blank, "action": _SKIP_ACTION})
            self._assert_rejected(resp, "job_run_triaged")
        self.assertEqual(self._verdicts(self.jr), {0: "", 1: ""})

    def test_skip_with_501_chars_rejected(self):
        resp = self._post({"verdict": "skip", "reason": _LONG_REASON, "action": _SKIP_ACTION})
        self._assert_rejected(resp, "job_run_triaged")
        self.assertEqual(self._verdicts(self.jr), {0: "", 1: ""})

    def test_rejected_skip_next_job_detail_redirects_to_detail(self):
        resp = self._post({"verdict": "skip", "next": "job_detail"})
        self._assert_rejected(resp, "job_run_triaged")
        self.assertEqual(resp["Location"], f"/suites/job-runs/{self.jr.pk}/error-log/")

    def test_rejected_skip_on_last_step_does_not_set_job_verdict(self):
        self._post({"verdict": "failure", "reason": "장애 사유"}, seq=0)
        self._post({"verdict": "skip", "reason": "", "action": _SKIP_ACTION}, seq=1)
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "")
        self.assertEqual(TestSuiteJobRun.untriaged_step_count(), 1)

    def test_skip_with_reason_saved_and_logged(self):
        resp = self._post({"verdict": "skip", "reason": f"  {_SKIP_REASON}  ", "action": _SKIP_ACTION})
        self.assertEqual(resp.status_code, 302)
        s = self._step()
        self.assertEqual((s.verdict, s.reason), ("skip", _SKIP_REASON))
        self.assertEqual(s.triaged_by, self.ops)
        log = ActivityLog.objects.filter(action="job_run_triaged").latest("created_at")
        self.assertIn(_SKIP_REASON, log.detail)
        self.assertIn("verdict=skip", log.detail)

    def test_skip_with_exactly_500_chars_accepted(self):
        reason = "나" * 500
        self._post({"verdict": "skip", "reason": reason, "action": _SKIP_ACTION})
        self.assertEqual(self._step().reason, reason)

    def test_failure_requires_reason(self):
        resp = self._post({"verdict": "failure"})
        self._assert_rejected(resp, "job_run_triaged")
        self.assertTrue(any("장애 사유를 입력해야 합니다." in m for m in _msgs(resp)), _msgs(resp))
        self.assertEqual(self._verdicts(self.jr), {0: "", 1: ""})

    def test_failure_stores_reason_and_ignores_action(self):
        resp = self._post({"verdict": "failure", "reason": " 서버 장애 ", "action": "무시되어야 함"})
        self.assertEqual(resp.status_code, 302)
        s = self._step()
        self.assertEqual((s.verdict, s.reason, s.action), ("failure", "서버 장애", ""))
        log = ActivityLog.objects.filter(action="job_run_triaged").latest("created_at")
        self.assertIn("서버 장애", log.detail)
        self.assertNotIn("무시되어야 함", log.detail)

    def test_reclassify_skip_to_failure_replaces_reason_and_clears_action(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        self.assertEqual(self._step().reason, _SKIP_REASON)
        self._post({"verdict": "failure", "reason": "장애 사유"}, user=self.ops2)
        s = self._step()
        self.assertEqual((s.verdict, s.reason, s.action), ("failure", "장애 사유", ""))

    def test_other_step_reason_untouched(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION}, seq=0)
        self._post({"verdict": "failure", "reason": "장애 사유"}, seq=1)
        self.assertEqual((self._step(0).reason, self._step(1).reason), (_SKIP_REASON, "장애 사유"))

    def test_all_steps_skipped_with_reasons_sets_job_skip(self):
        self._post({"verdict": "skip", "reason": "사유 A", "action": _SKIP_ACTION}, seq=0)
        self._post({"verdict": "skip", "reason": "사유 B", "action": _SKIP_ACTION}, seq=1)
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "skip")
        self.assertEqual((self._step(0).reason, self._step(1).reason), ("사유 A", "사유 B"))

    # ── 화면 표시 ──
    def test_job_detail_shows_reason_on_step_card(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        resp = self.client.get(f"/suites/job-runs/{self.jr.pk}/error-log/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, _SKIP_REASON)

    def test_job_detail_reason_visible_to_viewer(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        self.client.force_login(self.viewer)
        resp = self.client.get(f"/suites/job-runs/{self.jr.pk}/error-log/")
        self.assertContains(resp, _SKIP_REASON)

    def test_job_detail_escapes_reason_html(self):
        self._post({"verdict": "skip", "reason": "<script>alert(1)</script>", "action": _SKIP_ACTION})
        resp = self.client.get(f"/suites/job-runs/{self.jr.pk}/error-log/")
        self.assertNotContains(resp, "<script>alert(1)</script>")

    def test_job_detail_failure_step_has_no_reason_text(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        self._post({"verdict": "failure", "reason": "장애 사유"})
        resp = self.client.get(f"/suites/job-runs/{self.jr.pk}/error-log/")
        self.assertNotContains(resp, _SKIP_REASON)

    # ── 모델 / Job 단위 ──
    def test_model_apply_default_reason_empty(self):
        JobRunFailedStep.apply(self.jr, [0], "skip", self.ops)
        self.assertEqual(self._step().reason, "")

    def test_model_apply_failure_keeps_reason_drops_action_and_strips_skip(self):
        JobRunFailedStep.apply(self.jr, [0], "failure", self.ops, reason="x", action="y")
        self.assertEqual((self._step().reason, self._step().action), ("x", ""))   # 장애 사유는 저장, 조치사항은 Skip 만
        JobRunFailedStep.apply(self.jr, [0], "skip", self.ops, reason="  사유  ")
        self.assertEqual(self._step().reason, "사유")

    def test_apply_job_verdict_resets_step_reasons(self):
        JobRunFailedStep.apply(self.jr, [0, 1], "skip", self.ops, reason=_SKIP_REASON)
        self.assertEqual({s.reason for s in self._steps(self.jr)}, {_SKIP_REASON})
        self.jr.apply_job_verdict("skip", self.ops2)                  # reason 인자 없음 — 덮어쓰기
        self.assertEqual(self._verdicts(self.jr), {0: "skip", 1: "skip"})
        self.assertEqual({s.reason for s in self._steps(self.jr)}, {""})

    def test_apply_job_verdict_failure_resets_step_reasons(self):
        JobRunFailedStep.apply(self.jr, [0], "skip", self.ops, reason=_SKIP_REASON)
        self.jr.apply_job_verdict("failure", self.ops2)
        self.assertEqual({s.reason for s in self._steps(self.jr)}, {""})

    def test_job_level_triage_view_clears_step_reasons(self):
        """Job 단위 job_run_triage(Slack/포털) 는 사유 없이 동작하고 스텝 사유를 비운다."""
        JobRunFailedStep.apply(self.jr, [0], "skip", self.ops, reason=_SKIP_REASON)
        self.client.force_login(self.ops)
        resp = self.client.post(f"/suites/job-runs/{self.jr.pk}/triage/", {"verdict": "skip"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(self.jr), {0: "skip", 1: "skip"})
        self.assertEqual({s.reason for s in self._steps(self.jr)}, {""})


class UntriagedBulkSkipReasonStepsTests(_SkipReasonAssertMixin, _JobStepBase):
    """untriaged_bulk_triage — 일괄 Skip 사유 필수, 선택한 모든 스텝에 같은 사유."""

    URL = "/suites/runs/untriaged/bulk-triage/"

    def setUp(self):
        super().setUp()
        self.a = self._fail_jr(fails=3)
        self.b = self._fail_jr(fails=2, suite=self.suite2)
        self.keys = [f"{self.a.pk}:0", f"{self.a.pk}:2", f"{self.b.pk}:1"]

    def _post(self, data, user=None, keys=None):
        self.client.force_login(user or self.ops)
        return self.client.post(self.URL, {"step_keys": list(keys or self.keys), **data})

    def _judged(self):
        return JobRunFailedStep.objects.exclude(verdict="").count()

    def _reasons(self):
        return {(s.job_run_id, s.seq): s.reason for s in JobRunFailedStep.objects.all()}

    def test_skip_without_reason_rejected(self):
        resp = self._post({"verdict": "skip"})
        self._assert_rejected(resp, "job_triaged")
        self.assertEqual(resp["Location"], "/suites/runs/untriaged/")
        self.assertEqual(self._judged(), 0)

    def test_skip_with_blank_reason_rejected(self):
        resp = self._post({"verdict": "skip", "reason": "  \t", "action": _SKIP_ACTION})
        self._assert_rejected(resp, "job_triaged")
        self.assertEqual(self._judged(), 0)

    def test_skip_with_501_chars_rejected(self):
        resp = self._post({"verdict": "skip", "reason": _LONG_REASON, "action": _SKIP_ACTION})
        self._assert_rejected(resp, "job_triaged")
        self.assertEqual(self._judged(), 0)

    def test_rejected_skip_keeps_suite_filter_redirect(self):
        resp = self._post({"verdict": "skip", "filter_suite": [str(self.suite.pk)]})
        self._assert_rejected(resp, "job_triaged")
        self.assertEqual(resp["Location"], f"/suites/runs/untriaged/?suite={self.suite.pk}")

    def test_rejected_skip_does_not_set_job_verdict(self):
        self._post({"verdict": "skip", "reason": "", "action": _SKIP_ACTION}, keys=[f"{self.b.pk}:0", f"{self.b.pk}:1"])
        self.b.refresh_from_db()
        self.assertEqual(self.b.verdict, "")

    def test_skip_saves_same_reason_on_every_selected_step(self):
        resp = self._post({"verdict": "skip", "reason": f" {_SKIP_REASON} ", "action": _SKIP_ACTION})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._judged(), 3)
        r = self._reasons()
        self.assertEqual(r[(self.a.pk, 0)], _SKIP_REASON)
        self.assertEqual(r[(self.a.pk, 2)], _SKIP_REASON)
        self.assertEqual(r[(self.b.pk, 1)], _SKIP_REASON)
        self.assertEqual(r[(self.a.pk, 1)], "")                       # 선택 안 한 스텝은 그대로
        log = ActivityLog.objects.filter(action="job_triaged").latest("created_at")
        self.assertIn(_SKIP_REASON, log.detail)
        self.assertIn("verdict=skip", log.detail)

    def test_failure_requires_reason(self):
        resp = self._post({"verdict": "failure"})
        self._assert_rejected(resp, "job_triaged")
        self.assertEqual(self._judged(), 0)

    def test_failure_saves_same_reason_on_every_selected_step(self):
        resp = self._post({"verdict": "failure", "reason": "장애 사유", "action": "무시"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._judged(), 3)
        self.assertEqual({v for k, v in self._reasons().items() if v}, {"장애 사유"})
        self.assertEqual(sum(1 for v in self._reasons().values() if v), 3)

    def test_reclassify_skip_to_failure_replaces_reasons(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        self._post({"verdict": "failure", "reason": "장애 사유"}, keys=[f"{self.a.pk}:0"])
        r = self._reasons()
        self.assertEqual(r[(self.a.pk, 0)], "장애 사유")
        self.assertEqual(r[(self.a.pk, 2)], _SKIP_REASON)             # 선택 안 한 행은 유지

    def test_bulk_skip_all_steps_with_reason_sets_job_skip(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION},
                   keys=[f"{self.b.pk}:0", f"{self.b.pk}:1"])
        self.b.refresh_from_db()
        self.assertEqual(self.b.verdict, "skip")
        self.assertEqual({s.reason for s in self._steps(self.b)}, {_SKIP_REASON})

    def test_reason_shown_on_job_detail(self):
        self._post({"verdict": "skip", "reason": _SKIP_REASON, "action": _SKIP_ACTION})
        resp = self.client.get(f"/suites/job-runs/{self.a.pk}/error-log/")
        self.assertContains(resp, _SKIP_REASON)


class TapRunDetailShowFilterTests(_UiTriageBase):
    """tap_run_detail ?show= — Run 목록 배지(🔴 장애 / ⏭️ Skip / FAIL) 링크의 필터 + 목록 링크."""

    def setUp(self):
        super().setUp()
        self.client.login(username="uit_ops", password="pw")
        self.run = _ui_run(self.ts, passed=2, failed=4)     # 실패 id 1001..1004
        _triage(self.run, [1001], "failure", self.ops)
        _triage(self.run, [1002, 1003], "skip", self.ops)    # 1004 = 미분류
        self.url = f"/suites/tap-runs/{self.run.pk}/"

    def _titles(self, resp):
        return {c["title"] for c in resp.context["cases"]}

    def test_no_filter_shows_all_cases(self):
        resp = self.client.get(self.url)
        self.assertEqual(len(resp.context["cases"]), 6)
        self.assertEqual(resp.context["show"], "")
        self.assertNotContains(resp, "전체 케이스 보기")

    def test_show_failed_only_failed(self):
        resp = self.client.get(self.url, {"show": "failed"})
        self.assertEqual(self._titles(resp), {"fail-1001", "fail-1002", "fail-1003", "fail-1004"})
        self.assertContains(resp, "전체 케이스 보기")

    def test_show_pending_only_untriaged(self):
        resp = self.client.get(self.url, {"show": "pending"})
        self.assertEqual(self._titles(resp), {"fail-1004"})

    def test_show_failure_and_skip(self):
        self.assertEqual(self._titles(self.client.get(self.url, {"show": "failure"})), {"fail-1001"})
        self.assertEqual(self._titles(self.client.get(self.url, {"show": "skip"})),
                         {"fail-1002", "fail-1003"})

    def test_unknown_show_value_ignored(self):
        resp = self.client.get(self.url, {"show": "bogus"})
        self.assertEqual(len(resp.context["cases"]), 6)
        self.assertEqual(resp.context["show"], "")

    def test_filter_keeps_summary_counts(self):
        resp = self.client.get(self.url, {"show": "pending"})
        self.assertEqual(resp.context["triage_failure"], 1)
        self.assertEqual(resp.context["triage_skip"], 2)
        self.assertEqual(resp.context["triage_pending"], 1)

    def test_empty_filter_message(self):
        run = _ui_run(self.ts, passed=1, failed=1)
        _triage(run, [1001], "failure", self.ops)
        resp = self.client.get(f"/suites/tap-runs/{run.pk}/", {"show": "skip"})
        self.assertContains(resp, "해당하는 케이스가 없습니다.")

    def test_run_list_badges_link_to_filtered_detail(self):
        resp = self.client.get("/suites/tap-runs/?result=failure")
        self.assertContains(resp, f'href="{self.url}?show=failure"')
        self.assertContains(resp, f'href="{self.url}?show=skip"')
        self.assertContains(resp, f'href="{self.url}?show=pending"')


class BrandOfTests(TestCase):
    def test_brand_of(self):
        from .brands import brand_of
        self.assertEqual(brand_of("jk-dweb-regression-ui-dev"), "jk")
        self.assertEqual(brand_of("am-dweb-regression-ui-prd"), "am")
        self.assertEqual(brand_of("GJ-game-ui"), "gj")           # 대소문자 무시
        self.assertEqual(brand_of("jk_dweb"), "jk")              # _ 구분자
        for other in ("jkdweb", "xx-foo", "", None, "-jk-a", "etc-foo"):
            self.assertEqual(brand_of(other), "etc", other)

    def test_valid_brand_and_tabs(self):
        from .brands import brand_tabs, valid_brand
        self.assertEqual(valid_brand("jk"), "jk")
        self.assertEqual(valid_brand("etc"), "etc")
        self.assertEqual(valid_brand("zz"), "")
        tabs = brand_tabs({"jk": 3, "am": 0}, "jk")
        self.assertEqual([t["key"] for t in tabs], ["", "jk", "am"])   # gj/etc 는 0건이면 숨김
        self.assertEqual(tabs[0]["count"], 3)
        self.assertTrue(tabs[1]["active"])
        tabs = brand_tabs({"gj": 2, "etc": 1})
        self.assertEqual([t["key"] for t in tabs], ["", "jk", "am", "gj", "etc"])


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class UntriagedBrandTabsTests(_UiTriageBase):
    """UI 판정 큐 — 잡코리아/알바몬(/게임잡) 브랜드 탭·건수·필터·redirect 보존."""

    def setUp(self):
        super().setUp()
        self.client.login(username="uit_ops", password="pw")
        self.jk = TapSuite.objects.create(tap_id=8811, name="jk-dweb-regression-ui-dev", case_count=10)
        self.am = TapSuite.objects.create(tap_id=8812, name="am-dweb-regression-ui-dev", case_count=10)
        self.gj = TapSuite.objects.create(tap_id=8813, name="gj-dweb-regression-ui-dev", case_count=10)
        self.jk_run = _ui_run(self.jk, passed=1, failed=3)
        self.am_run = _ui_run(self.am, passed=1, failed=2)

    def test_counts_by_brand(self):
        from .models import TapRun
        self.assertEqual(TapRun.untriaged_case_counts_by_brand(), {"jk": 3, "am": 2})
        _triage(self.jk_run, [1001], "failure", self.ops)
        self.assertEqual(TapRun.untriaged_case_counts_by_brand(), {"jk": 2, "am": 2})

    def test_tabs_show_label_and_count(self):
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertEqual([(t["key"], t["count"]) for t in resp.context["brand_tabs"]],
                         [("", 5), ("jk", 3), ("am", 2)])
        self.assertContains(resp, "잡코리아 (3건)")
        self.assertContains(resp, "알바몬 (2건)")
        self.assertContains(resp, "전체 (5건)")
        self.assertNotContains(resp, "게임잡")        # 대기 0건 + 상시 노출 아님
        self.assertEqual(len(resp.context["tap_cases"]), 5)
        self.assertEqual(resp.context["ui_count"], 5)

    def test_brand_filter_lists_only_that_brand(self):
        resp = self.client.get("/suites/runs/untriaged/?kind=ui&brand=am")
        cases = resp.context["tap_cases"]
        self.assertEqual(len(cases), 2)
        self.assertEqual({c["run"] for c in cases}, {self.am_run})
        self.assertEqual(resp.context["total_count"], 2)
        self.assertEqual(resp.context["brand"], "am")
        self.assertEqual(resp.context["ui_count"], 5)   # 탭 배지(UI 전체)는 필터 무관

    def test_gj_tab_appears_when_pending(self):
        _ui_run(self.gj, passed=0, failed=1)
        resp = self.client.get("/suites/runs/untriaged/?kind=ui")
        self.assertContains(resp, "게임잡 (1건)")

    def test_unknown_brand_param_shows_all(self):
        resp = self.client.get("/suites/runs/untriaged/?kind=ui&brand=zz")
        self.assertEqual(resp.context["brand"], "")
        self.assertEqual(len(resp.context["tap_cases"]), 5)

    def test_other_prefix_goes_to_etc_tab(self):
        _ui_run(self.ts, passed=0, failed=1)            # "UiTriageSuite" → etc
        resp = self.client.get("/suites/runs/untriaged/?kind=ui&brand=etc")
        self.assertEqual(len(resp.context["tap_cases"]), 1)
        self.assertContains(resp, "기타 (1건)")

    def test_single_triage_redirect_keeps_brand(self):
        resp = self.client.post(
            f"/suites/tap-runs/{self.am_run.pk}/cases/1001/triage/",
            {"verdict": "failure", "reason": "장애 사유", "brand": "am"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], "/suites/runs/untriaged/?kind=ui&brand=am")

    def test_bulk_triage_redirect_keeps_brand_and_ignores_bad_value(self):
        resp = self.client.post("/suites/runs/untriaged/ui/bulk-triage/", {
            "verdict": "failure", "reason": "장애 사유", "brand": "jk", "case_keys": [f"{self.jk_run.pk}:1001"]})
        self.assertEqual(resp["Location"], "/suites/runs/untriaged/?kind=ui&brand=jk")
        resp = self.client.post("/suites/runs/untriaged/ui/bulk-triage/", {
            "verdict": "failure", "reason": "장애 사유", "brand": "<x>", "case_keys": [f"{self.jk_run.pk}:1002"]})
        self.assertEqual(resp["Location"], "/suites/runs/untriaged/?kind=ui")

    def test_forms_carry_brand_hidden_input(self):
        resp = self.client.get("/suites/runs/untriaged/?kind=ui&brand=jk")
        self.assertContains(resp, '<input type="hidden" name="brand" value="jk">')

    def test_dashboard_card_shows_brand_breakdown(self):
        resp = self.client.get("/")
        self.assertContains(resp, "잡코리아")
        self.assertContains(resp, "kind=ui&brand=jk")
        self.assertEqual([b["key"] for b in resp.context["untriaged_ui_brands"]], ["jk", "am"])


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class UntriagedQueuePaginationTests(_UiTriageBase):
    """판정 큐 페이지네이션 — 1페이지 50건, 페이지 수 제한 없음, 링크/redirect 에 탭·페이지 보존."""

    def setUp(self):
        super().setUp()
        self.client.login(username="uit_ops", password="pw")
        self.jk = TapSuite.objects.create(tap_id=8821, name="jk-dweb-ui", case_count=10)
        self.am = TapSuite.objects.create(tap_id=8822, name="am-dweb-ui", case_count=10)

    def _keys(self, qs):
        resp = self.client.get("/suites/runs/untriaged/?" + qs)
        return [c["key"] for c in resp.context["tap_cases"]], resp

    def test_pages_across_runs_are_contiguous_without_overlap(self):
        # run 3개(30·30·30 = 90건) → 50 + 40, run 경계가 페이지 중간에 걸림
        for off in range(3):
            _ui_run(self.jk, passed=0, failed=30, offset_days=off)
        p1, _ = self._keys("kind=ui&page=1")
        p2, resp2 = self._keys("kind=ui&page=2")
        self.assertEqual((len(p1), len(p2)), (50, 40))
        self.assertFalse(set(p1) & set(p2))
        self.assertEqual(len(set(p1 + p2)), 90)
        self.assertEqual(resp2.context["pg"]["has_next"], False)

    def test_brand_pagination_counts_only_that_brand(self):
        _ui_run(self.jk, passed=0, failed=60)
        _ui_run(self.am, passed=0, failed=7)
        keys, resp = self._keys("kind=ui&brand=am")
        self.assertEqual(len(keys), 7)
        self.assertEqual(resp.context["pg"]["num_pages"], 1)
        keys, resp = self._keys("kind=ui&brand=jk&page=2")
        self.assertEqual(len(keys), 10)
        self.assertEqual(resp.context["total_count"], 60)

    def test_pager_links_keep_brand_and_shown_only_when_multiple_pages(self):
        _ui_run(self.jk, passed=0, failed=120)
        resp = self.client.get("/suites/runs/untriaged/?kind=ui&brand=jk&page=2")
        self.assertContains(resp, 'class="ut-pager"')
        self.assertContains(resp, "kind=ui&amp;brand=jk&page=3")
        self.assertContains(resp, "51~100")
        self.assertContains(resp, '<input type="hidden" name="page" value="2">')
        _ui_run(self.am, passed=0, failed=3)
        resp = self.client.get("/suites/runs/untriaged/?kind=ui&brand=am")
        self.assertNotContains(resp, 'class="ut-pager"')

    def test_many_pages_window_has_ellipsis(self):
        from .views import _page_window
        self.assertEqual(_page_window(1, 3), [1, 2, 3])
        self.assertEqual(_page_window(10, 20), [1, None, 8, 9, 10, 11, 12, None, 20])
        self.assertEqual(_page_window(1, 1), [1])

    def test_triage_redirect_keeps_page(self):
        run = _ui_run(self.jk, passed=0, failed=120)
        resp = self.client.post(f"/suites/tap-runs/{run.pk}/cases/1001/triage/",
                                {"verdict": "failure", "reason": "장애 사유", "brand": "jk", "page": "2"})
        self.assertEqual(resp["Location"], "/suites/runs/untriaged/?kind=ui&brand=jk&page=2")
        resp = self.client.post("/suites/runs/untriaged/ui/bulk-triage/", {
            "verdict": "failure", "reason": "장애 사유", "page": "x3", "case_keys": [f"{run.pk}:1002"]})
        self.assertEqual(resp["Location"], "/suites/runs/untriaged/?kind=ui&page=1")  # 비정상 page → 1

    def test_page_past_end_after_triage_clamps_to_last(self):
        run = _ui_run(self.jk, passed=0, failed=51)
        _, resp = self._keys("kind=ui&page=2")
        self.assertEqual(len(resp.context["tap_cases"]), 1)
        self.client.post("/suites/runs/untriaged/ui/bulk-triage/", {
            "verdict": "failure", "reason": "장애 사유", "page": "2", "case_keys": [f"{run.pk}:{1001 + 50}"]})
        keys, resp = self._keys("kind=ui&page=2")        # 이제 50건뿐 → 1페이지로 보정
        self.assertEqual(resp.context["pg"]["page"], 1)
        self.assertEqual(len(keys), 50)


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=_UI_CUTOFF_OPEN)
class TapErrorStatusCaseTests(_UiTriageBase):
    """TAP failed 집계는 error 케이스를 포함 — 큐/판정도 같은 기준, 문자열 case_id 는 int 로 정규화."""

    def setUp(self):
        super().setUp()
        self.client.login(username="uit_ops", password="pw")
        self.run = _ui_run(self.ts, passed=1, failed=2, with_cases=False)
        self.run.set_cases([
            {"case_id": 1, "title": "ok", "status": "passed"},
            {"case_id": "148080", "title": "err-case", "status": "error", "section_name": "S"},
            {"case_id": 1002, "title": "fail-case", "status": "failed", "section_name": "S"},
        ])

    def test_error_case_is_in_queue_and_case_id_is_int(self):
        items, total = TapRun.untriaged_cases()
        self.assertEqual(total, 2)
        self.assertEqual({i["case_id"] for i in items}, {148080, 1002})
        self.assertTrue(all(isinstance(i["case_id"], int) for i in items))

    def test_error_case_can_be_triaged_and_leaves_queue(self):
        resp = self.client.post(f"/suites/tap-runs/{self.run.pk}/cases/148080/triage/",
                                {"verdict": "failure", "reason": "장애 사유"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._verdicts(self.run), {148080: "failure"})
        items, total = TapRun.untriaged_cases()
        self.assertEqual([i["case_id"] for i in items], [1002])
        self.assertEqual(total, 1)

    def test_run_detail_shows_triage_for_error_case(self):
        _triage(self.run, [148080], "failure", self.ops)
        resp = self.client.get(f"/suites/tap-runs/{self.run.pk}/")
        self.assertContains(resp, "/cases/148080/triage/")
        self.assertEqual(resp.context["triage_failure"], 1)
        pending = self.client.get(f"/suites/tap-runs/{self.run.pk}/", {"show": "pending"})
        self.assertEqual({c["case_id"] for c in pending.context["cases"]}, {1002})
