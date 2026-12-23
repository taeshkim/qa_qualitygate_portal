"""Execution Queue P1-3 — 요약 바·대기 이유/경과·10초 자동 갱신 프래그먼트·배지·N+1 상한."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .models import TestSuite, TestSuiteJob, TestSuiteJobRun, TestSuiteRun
from . import views as suite_views
from .views import _queue_fmt_duration

S = TestSuiteJobRun.Status
URL = reverse("suites:queue")


def _poll_noop(run):
    return None


class QueueP1Base(TestCase):
    def setUp(self):
        User = get_user_model()
        self.ops = User.objects.create_user(username="ops", password="pw", role="qpe_ops")
        self.viewer = User.objects.create_user(username="vw", password="pw", role="viewer")
        self.client.force_login(self.ops)
        p = mock.patch("apps.suites.views._poll_run_status", _poll_noop)
        p.start()
        self.addCleanup(p.stop)
        suite_views._queue_poll_last.clear()  # 모듈 전역 쿨다운 — 테스트 간 격리
        self.addCleanup(suite_views._queue_poll_last.clear)
        self.suite = TestSuite.objects.create(name="Suite-Alpha", jenkins_folder_path="a/p")

    def make_run(self, suite=None, started_ago=600):
        return TestSuiteRun.objects.create(
            suite=suite or self.suite, status=TestSuiteRun.Status.RUNNING,
            started_at=timezone.now() - timedelta(seconds=started_ago))

    def make_job(self, run, name, status, delay=30, **kw):
        job = TestSuiteJob.objects.create(
            suite=run.suite, job_name=name, job_full_path=f"x/{name}", trigger_delay_seconds=delay)
        return TestSuiteJobRun.objects.create(suite_run=run, job=job, status=status, **kw)


class SummaryTests(QueueP1Base):
    def test_summary_numbers_and_labels(self):
        r1 = self.make_run()
        self.make_job(r1, "a", S.RUNNING)
        self.make_job(r1, "b", S.PENDING)
        self.make_job(r1, "c", S.WAITING)
        self.make_job(r1, "d", S.QUEUED)
        self.make_job(r1, "e", S.FAILURE)
        self.make_job(r1, "f", S.SUCCESS)
        s2 = TestSuite.objects.create(name="Suite-Beta", jenkins_folder_path="b/p")
        r2 = self.make_run(s2)
        self.make_job(r2, "g", S.RUNNING)
        self.make_job(r2, "h", S.FAILURE)
        # 종료된 Run 의 실패는 세지 않는다
        done = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED, started_at=timezone.now())
        self.make_job(done, "z", S.FAILURE)

        resp = self.client.get(URL)
        summ = resp.context["queue_summary"]
        self.assertEqual(summ, {"runs": 2, "running": 2, "waiting": 3, "failed": 2})
        for label in ("실행 중 Run", "실행 중 Job", "대기 Job", "실패 Job (실행 중 Run 내)"):
            self.assertContains(resp, label)
        # 카드 배지에 라벨 텍스트
        self.assertContains(resp, "완료 2")
        self.assertContains(resp, "큐 대기 1")
        self.assertContains(resp, "대기 2")

    def test_zero_shown(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.context["queue_summary"],
                         {"runs": 0, "running": 0, "waiting": 0, "failed": 0})
        self.assertContains(resp, 'queue-sum-num">0<', count=4)
        self.assertContains(resp, "대기 중인 실행이 없습니다.")
        self.assertContains(resp, 'class="empty-state"')
        self.assertContains(resp, "empty-state-title")

    def test_badge_classes(self):
        r = self.make_run()
        self.make_job(r, "q", S.QUEUED)
        self.make_job(r, "p", S.PENDING)
        self.make_job(r, "w", S.WAITING)
        self.make_job(r, "r", S.RUNNING)
        resp = self.client.get(URL)
        for cls in ("status-queued", "status-pending", "status-running", "status-done"):
            self.assertContains(resp, f"status-badge {cls}")
        self.assertContains(resp, "지연 대기")

    def test_korean_status_terms(self):
        """본문 상태어는 한글 통일 — 영문 Pending/Queued/SUCCESS/FAILURE/ABORTED·Status/Stage 헤더 없음."""
        r = self.make_run()
        for n, st in (("a", S.SUCCESS), ("b", S.FAILURE), ("c", S.ABORTED), ("d", S.QUEUED),
                      ("e", S.PENDING), ("f", S.RUNNING)):
            self.make_job(r, n, st)
        resp = self.client.get(URL, HTTP_HX_REQUEST="true")
        for ko in ("성공</span>", "실패</span>", "중단</span>", "큐 대기</span>", "대기</span>", "실행 중</span>"):
            self.assertContains(resp, ko)
        for en in (">SUCCESS<", ">FAILURE<", ">ABORTED<", ">Queued<", ">Status<", ">Stage<", "Started "):
            self.assertNotContains(resp, en)
        self.assertContains(resp, "<th>상태</th>")
        self.assertContains(resp, "<th>단계</th>")
        self.assertContains(resp, "<th>Job</th>")

    def test_title_matches_heading(self):
        resp = self.client.get(URL)
        self.assertContains(resp, "<title>Execution Queue - Quality Gate Portal</title>", html=True)
        self.assertContains(resp, "<h1>Execution Queue</h1>", html=True)

class WaitInfoTests(QueueP1Base):
    def _wait(self, run, name):
        resp = self.client.get(URL)
        for item in resp.context["queue_data"]:
            for jr in item["job_runs"]:
                if jr.job.job_name == name:
                    return jr.wait, resp
        raise AssertionError(name)

    def test_pending_slot_wait_uses_run_start(self):
        r = self.make_run(started_ago=5 * 60 + 10)
        self.make_job(r, "p", S.PENDING)
        wait, resp = self._wait(r, "p")
        self.assertEqual(wait["kind"], "slot")
        self.assertEqual(wait["reason"], "슬롯 대기")
        self.assertEqual(wait["elapsed"], "Run 시작 후 5분 경과")
        self.assertContains(resp, "슬롯 대기 · Run 시작 후 5분 경과")

    def test_retry_pending_reason(self):
        r = self.make_run()
        self.make_job(r, "p", S.PENDING, attempt=2)
        wait, _ = self._wait(r, "p")
        self.assertIn("재시도", wait["reason"])

    def test_waiting_remaining_from_last_trigger(self):
        r = self.make_run()
        self.suite.last_job_triggered_at = timezone.now() - timedelta(seconds=30)
        self.suite.save(update_fields=["last_job_triggered_at"])
        self.make_job(r, "w", S.WAITING, delay=300)  # 남은 ≈ 270초 = 약 4분
        wait, resp = self._wait(r, "w")
        self.assertEqual(wait["kind"], "delay")
        self.assertIn("지연 대기", wait["reason"])
        self.assertRegex(wait["reason"], r"약 [34]분 후 자동 실행")
        self.assertContains(resp, "빠르면 약")

    def test_waiting_zero_remaining(self):
        r = self.make_run()
        self.suite.last_job_triggered_at = timezone.now() - timedelta(hours=1)
        self.suite.save(update_fields=["last_job_triggered_at"])
        self.make_job(r, "w", S.WAITING, delay=30)
        wait, _ = self._wait(r, "w")
        self.assertIn("곧 자동 실행", wait["reason"])

    def test_queued_elapsed_from_trigger_time(self):
        r = self.make_run()
        self.make_job(r, "q", S.QUEUED, started_at=timezone.now() - timedelta(minutes=3, seconds=5))
        wait, resp = self._wait(r, "q")
        self.assertEqual(wait["kind"], "queued")
        self.assertEqual(wait["elapsed"], "트리거 후 3분 경과")
        self.assertContains(resp, "Jenkins 큐 대기")

    def test_non_waiting_has_no_wait(self):
        r = self.make_run()
        self.make_job(r, "ok", S.SUCCESS)
        self.make_job(r, "run", S.RUNNING)
        for n in ("ok", "run"):
            wait, _ = self._wait(r, n)
            self.assertIsNone(wait)

    def test_fmt_duration(self):
        self.assertEqual(_queue_fmt_duration(-5), "0초")
        self.assertEqual(_queue_fmt_duration(45), "45초")
        self.assertEqual(_queue_fmt_duration(125), "2분")
        self.assertEqual(_queue_fmt_duration(3600 + 120), "1시간 2분")
        self.assertEqual(_queue_fmt_duration(7200), "2시간")


class FragmentTests(QueueP1Base):
    def test_full_page_structure(self):
        self.make_run()
        resp = self.client.get(URL)
        self.assertContains(resp, "Execution Queue")
        self.assertContains(resp, 'id="queue-live"')
        self.assertContains(resp, "every 10s")
        self.assertContains(resp, 'aria-live="polite"')
        self.assertContains(resp, "마지막 갱신")
        self.assertContains(resp, "KST")
        self.assertContains(resp, 'id="queue-refresh"')
        self.assertContains(resp, "갱신 실패 — 마지막 성공")
        self.assertEqual(resp["Vary"].count("HX-Request"), 1)

    def test_fragment_has_list_without_modal_or_chrome(self):
        r = self.make_run()
        self.make_job(r, "p", S.PENDING)
        resp = self.client.get(URL, HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="queue-snapshot"')
        self.assertContains(resp, 'data-fetched-at="')
        self.assertContains(resp, "queue-summary")
        self.assertContains(resp, "Suite-Alpha")
        self.assertNotContains(resp, "<html")
        self.assertNotContains(resp, "stop-all-dialog")
        self.assertNotContains(resp, "Execution Queue")
        self.assertIn("HX-Request", resp["Vary"])

    def test_fragment_skips_stop_all_queries(self):
        # 모달 미리보기(_stop_all_targets)는 전체 페이지에서만 — 프래그먼트는 더 적은 쿼리
        r = self.make_run()
        self.make_job(r, "p", S.PENDING)
        with CaptureQueriesContext(connection) as full:
            self.client.get(URL)
        with CaptureQueriesContext(connection) as frag:
            self.client.get(URL, HTTP_HX_REQUEST="true")
        self.assertLess(len(frag), len(full))

    def test_fetched_time_rendered_in_kst(self):
        resp = self.client.get(URL, HTTP_HX_REQUEST="true")
        stamp = resp.context["fetched_at"]
        self.assertContains(resp, 'data-fetched-at="%s"' % timezone.localtime(stamp).strftime("%H:%M:%S"))

    def test_login_required_for_fragment(self):
        self.client.logout()
        resp = self.client.get(URL, HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("login", resp["Location"])

    def test_viewer_policy_unchanged_for_fragment(self):
        self.client.force_login(self.viewer)
        for kw in ({}, {"HTTP_HX_REQUEST": "true"}):
            resp = self.client.get(URL, **kw)
            self.assertNotEqual(resp.status_code, 200)
            self.assertNotContains(resp, "stop-all-dialog", status_code=resp.status_code)

    def test_stop_all_modal_still_in_full_page(self):
        self.make_run()
        resp = self.client.get(URL)
        self.assertContains(resp, 'id="stop-all-dialog"')
        self.assertContains(resp, 'id="stop-all-open"')
        self.assertContains(resp, "모든 실행을 강제 중단합니다")
        # 모달은 갱신 영역(#queue-live) 밖에 있다
        html = resp.content.decode()
        live_start = html.index('id="queue-live"')
        self.assertGreater(html.index('id="stop-all-dialog"'), html.index('id="queue-snapshot"', live_start))
        self.assertNotIn('id="stop-all-dialog"', html[live_start:html.index('id="stop-all-dialog"')])


class QueryCountTests(QueueP1Base):
    def _build(self, n_runs, jobs_per_run=3, start=0):
        for i in range(start, start + n_runs):
            s = TestSuite.objects.create(name=f"S{i}", jenkins_folder_path=f"f/{i}")
            r = self.make_run(s)
            for j, st in enumerate([S.RUNNING, S.PENDING, S.WAITING, S.QUEUED, S.FAILURE][:jobs_per_run + 2]):
                self.make_job(r, f"j{i}_{j}", st)

    def _count(self):
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(URL, HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 200)
        return len(ctx)

    def test_queries_do_not_grow_with_runs(self):
        self._build(1)
        base = self._count()
        self._build(6, start=1)
        self.assertEqual(self._count(), base)
        self.assertLessEqual(base, 12)  # 세션/유저 + 폴링 대상 + Run + Job Run prefetch + 미들웨어


class LoadGuardAttrTests(QueueP1Base):
    def test_hx_sync_and_timeout_rendered(self):
        html = self.client.get(URL).content.decode()
        live = html[html.index('<div id="queue-live"'):]
        live = live[:live.index(">")]
        self.assertIn('hx-sync="this:drop"', live)
        self.assertIn("""hx-request='{"timeout":15000}'""", live)
        btn = html[html.index('id="queue-refresh"'):]
        btn = btn[:btn.index(">")]
        self.assertIn('hx-sync="#queue-live:drop"', btn)
        self.assertIn("""hx-request='{"timeout":15000}'""", btn)

    def test_timeout_event_shows_failure_banner(self):
        # htmx:timeout 도 «갱신 실패» 배너 핸들러에 연결돼 있다
        html = self.client.get(URL).content.decode()
        self.assertIn("'htmx:timeout'", html)
        self.assertIn("갱신 실패 — 마지막 성공", html)

    def test_danger_hover_uses_contrast_tokens(self):
        html = self.client.get(URL).content.decode()
        self.assertIn(".btn-outline-danger:hover { background: var(--btn-danger-bg)", html)
        self.assertNotIn(".btn-outline-danger:hover { background: var(--danger)", html)


class PollCooldownTests(QueueP1Base):
    def setUp(self):
        super().setUp()
        self.calls = []
        p = mock.patch("apps.suites.views._poll_run_status", lambda run: self.calls.append(run.pk))
        p.start()
        self.addCleanup(p.stop)

    def test_second_request_within_cooldown_skips_poll_but_renders_db_state(self):
        r = self.make_run()
        self.make_job(r, "p", S.PENDING)
        self.assertEqual(self.client.get(URL).status_code, 200)
        self.assertEqual(self.calls, [r.pk])
        # 쿨다운 중 DB 가 바뀌어도 화면은 DB 최신값으로 렌더(폴링만 생략)
        TestSuiteJobRun.objects.filter(suite_run=r).update(status=S.FAILURE)
        resp = self.client.get(URL, HTTP_HX_REQUEST="true")
        self.assertEqual(self.calls, [r.pk])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["queue_summary"]["failed"], 1)
        self.assertContains(resp, 'status-badge status-fail">실패</span>')

    def test_poll_again_after_cooldown(self):
        r = self.make_run()
        self.client.get(URL)
        suite_views._queue_poll_last[r.pk] -= suite_views._QUEUE_POLL_COOLDOWN + 0.5
        self.client.get(URL)
        self.assertEqual(self.calls, [r.pk, r.pk])

    def test_cooldown_is_per_run(self):
        r1 = self.make_run()
        self.client.get(URL)
        s2 = TestSuite.objects.create(name="Suite-Beta", jenkins_folder_path="b/p")
        r2 = self.make_run(s2)
        self.client.get(URL)
        self.assertEqual(sorted(self.calls, key=str), sorted([r1.pk, r2.pk], key=str))

    def test_stale_entries_pruned(self):
        suite_views._queue_poll_last["old"] = suite_views.time.monotonic() - 1000
        self.make_run()  # 폴링 대상이 있어야 가드가 호출된다
        self.client.get(URL)
        self.assertNotIn("old", suite_views._queue_poll_last)

    def test_manual_refresh_follows_same_guard(self):
        r = self.make_run()
        self.client.get(URL)
        resp = self.client.get(URL, HTTP_HX_REQUEST="true")  # «새로고침» = 같은 HX GET
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Suite-Alpha")
        self.assertEqual(self.calls, [r.pk])

    def test_run_detail_polling_not_guarded(self):
        r = self.make_run()
        self.client.get(URL)  # 쿨다운 기록
        url = reverse("suites:run_status_fragment", args=[r.pk])
        with mock.patch("apps.suites.views._poll_run_status") as poll:
            self.client.get(url)
            self.client.get(url)
        self.assertEqual(poll.call_count, 2)
