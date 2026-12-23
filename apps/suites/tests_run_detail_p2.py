"""Run 상세 P2 (Suite Run) — 폴링 상태줄·오류 핸들러·hx-sync/timeout·종료 시 폴링 중지·빈 상태·한글 상태어."""
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from .models import TestSuite, TestSuiteJob, TestSuiteJobRun, TestSuiteRun

JR = TestSuiteJobRun
JS = Path(settings.BASE_DIR, "static/js/run_poll_status.js").read_text(encoding="utf-8")


class SuiteRunDetailP2Tests(TestCase):
    _n = 0

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="p2ops", password="pw", role="qpe_ops")
        self.client.force_login(self.user)

    def make_run(self, specs, status=TestSuiteRun.Status.RUNNING):
        SuiteRunDetailP2Tests._n += 1
        n = SuiteRunDetailP2Tests._n
        suite = TestSuite.objects.create(name=f"p2-{n}", jenkins_folder_path=f"p2/p{n}")
        run = TestSuiteRun.objects.create(
            suite=suite, status=status, total_jobs=len(specs), started_at=timezone.now(), seq_no=n)
        for i, st in enumerate(specs):
            job = TestSuiteJob.objects.create(
                suite=suite, job_name=f"j{n}_{i}", job_full_path=f"p2/j{n}-{i}", order=i)
            JR.objects.create(suite_run=run, job=job, status=st)
        return run

    def get(self, run, fragment=False):
        url = f"/suites/runs/{run.pk}/" + ("status/" if fragment else "")
        with mock.patch("apps.suites.views._poll_run_status"):
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    # ── 폴링 상태줄 ─────────────────────────────────────────
    def test_running_statusline_and_polling_attrs(self):
        run = self.make_run([JR.Status.RUNNING])
        html = self.get(run)
        self.assertIn('id="run-pollbar"', html)
        self.assertRegex(html, r'id="run-poll-time"[^>]*aria-live="polite"')
        self.assertRegex(html, r"마지막 갱신 \d\d:\d\d:\d\d KST")
        self.assertIn("· 자동 갱신 중(5초)", html)
        self.assertNotIn("자동 갱신 중지", html.split('id="run-status"')[0])
        self.assertIn('hx-sync="this:drop"', html)
        self.assertIn('''hx-request='{"timeout":15000}\'''', html)
        self.assertIn('hx-trigger="every 5s"', html)
        self.assertIn('id="run-poll-loading"', html)
        self.assertIn("갱신 중…", html)
        self.assertIn('class="poll-error"', html)
        self.assertIn("js/run_poll_status.js", html)

    def test_only_time_is_live_region(self):
        html = self.get(self.make_run([JR.Status.RUNNING]))
        self.assertEqual(html.count('aria-live="polite"'), 1)  # 목록 전체 낭독 금지

    def test_completed_has_no_polling_attrs_and_stopped_text(self):
        run = self.make_run([JR.Status.SUCCESS], status=TestSuiteRun.Status.COMPLETED)
        html = self.get(run)
        head = html.split('id="run-status"')[1].split(">")[0]
        self.assertNotIn("hx-get", head)
        self.assertNotIn("hx-trigger", head)
        self.assertNotIn("hx-sync", head)
        self.assertIn("· 완료 — 자동 갱신 중지", html)

    def test_fragment_has_fetched_marker_and_polling_flag(self):
        run = self.make_run([JR.Status.RUNNING])
        frag = self.get(run, fragment=True)
        self.assertRegex(frag, r'id="run-meta"[^>]*data-fetched-at="\d\d:\d\d:\d\d"')
        self.assertIn('data-polling="1"', frag)
        done = self.make_run([JR.Status.SUCCESS], status=TestSuiteRun.Status.COMPLETED)
        self.assertIn('data-polling="0"', self.get(done, fragment=True))

    def test_js_error_handlers_present(self):
        for token in ("htmx:responseError", "htmx:sendError", "htmx:timeout", "htmx:beforeSwap",
                      "shouldSwap = false", 'id="run-meta"', "갱신 실패 — 마지막 성공", "완료 — 자동 갱신 중지"):
            self.assertIn(token, JS, token)

    def test_existing_fail_toggle_and_stop_logic_kept(self):
        html = self.get(self.make_run([JR.Status.FAILURE]))
        self.assertIn("data-fail-toggle", html)
        self.assertIn("syncFailOnly", html)
        self.assertIn("QGNotify.unwatch('suite-run-'", html)

    # ── 빈 상태 ─────────────────────────────────────────────
    def test_empty_job_row_uses_empty_state(self):
        html = self.get(self.make_run([]))
        self.assertIn('class="jr-empty"', html)
        self.assertIn('class="empty-state"', html)
        self.assertIn("empty-state-icon", html)
        self.assertIn("empty-state-title", html)
        self.assertIn("Job 이 없습니다", html)

    def test_nofail_row_uses_empty_state(self):
        html = self.get(self.make_run([JR.Status.SUCCESS]))
        self.assertRegex(html, r'jr-nofail-row">\s*<td[^>]*>\s*<div class="empty-state">')

    # ── 한글 상태어 ─────────────────────────────────────────
    def test_status_words_are_korean(self):
        run = self.make_run([JR.Status.RUNNING, JR.Status.QUEUED, JR.Status.PENDING, JR.Status.ABORTED])
        html = self.get(run)
        for ko in (">실행 중<", ">큐 대기<", ">대기<", ">중단<"):
            self.assertIn(ko, html, ko)
        for en in (">Running<", ">Queued<", ">Waiting<", ">Aborted<", "In progress", "Running..."):
            self.assertNotIn(en, html, en)

    def test_verdict_badges_stay_uppercase(self):
        run = self.make_run([JR.Status.SUCCESS, JR.Status.FAILURE])
        html = self.get(run)
        self.assertIn(">SUCCESS<", html)
        self.assertIn(">FAIL<", html)

    def test_icons_aria_hidden(self):
        html = self.get(self.make_run([JR.Status.FAILURE]), fragment=True)
        self.assertNotRegex(html, r'<i class="fas [^"]*"></i>')


class PollScriptBehaviorTests(TestCase):
    """run_poll_status.js 의 회귀 방지(정적 검사) — 실제 동작은 브라우저에서 확인."""

    def _js(self):
        import pathlib
        from django.conf import settings
        return (pathlib.Path(settings.BASE_DIR) / "static/js/run_poll_status.js").read_text(encoding="utf-8")

    def test_completed_stops_requests_not_just_text(self):
        """htmx every 5s 타이머는 속성을 지워도 멈추지 않는다 — 완료 후 beforeRequest 를 취소해 문구(자동 갱신 중지)와 실제를 일치."""
        js = self._js()
        self.assertIn("stopped = true", js)
        self.assertIn("evt.preventDefault()", js)

    def test_loading_indicator_shown_with_explicit_display(self):
        """show() 가 인라인 display 를 지우면 CSS .loading-indicator{display:none} 이 이겨 표시기가 영영 안 보인다."""
        self.assertIn("show(loadEl, true, 'inline-flex')", self._js())

    def test_focus_restored_after_swap(self):
        js = self._js()
        self.assertIn("focusKey", js)
        self.assertIn("data-fail-toggle", js)
