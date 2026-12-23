"""Run 상세 P2 (QG Run) — 폴링 상태줄·핸들러, 실패 요약(유/무·앵커·버튼), 빈 상태, 한글 상태어."""
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.qualitygates.models import (
    QualityGate, QualityGateFolder, QualityGateRun, QualityGateRunTest, QualityGateTestSuite,
)
from apps.qualitygates.views import _qg_failed_steps
from apps.suites.models import TestSuite, TestSuiteJob, TestSuiteJobRun

User = get_user_model()
S = QualityGateRun.Status
JS = Path(settings.BASE_DIR, "static/js/run_poll_status.js").read_text(encoding="utf-8")


class QGRunDetailP2Tests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="qgp2", password="pw", role="qpe_ops")
        self.client.force_login(self.user)
        folder = QualityGateFolder.objects.create(
            name="f-p2", dev_jenkins_url="https://j.example.com",
            dev_jenkins_user="u", dev_jenkins_token="t")
        self.gate = QualityGate.objects.create(
            folder=folder, name="gate-p2", gate_type=QualityGate.GateType.DEV_STG,
            deploy_job_path="f/deploy", prod_job_path="f/prod")
        self.suite = TestSuite.objects.create(name="suite-p2", jenkins_folder_path="p2/x")
        self.job = TestSuiteJob.objects.create(
            suite=self.suite, job_name="jobx", job_full_path="p2/x/jobx", order=0)
        self.gs = QualityGateTestSuite.objects.create(gate=self.gate, test_suite=self.suite, order=0)

    def make_run(self, status, test_status=None, with_test=True, console=True, **kw):
        self._seq = getattr(self, "_seq", 0) + 1
        run = QualityGateRun.objects.create(
            gate=self.gate, status=status, seq_no=self._seq, triggered_by=self.user, **kw)
        tr = None
        tr = None
        if with_test:
            tr = QualityGateRunTest.objects.create(
                gate_run=run, gate_suite=self.gs, order=0, status=test_status or "pending")
        return run, tr

    def make_jobrun(self, tr, console=True):
        from apps.suites.models import TestSuiteRun
        sr = TestSuiteRun.objects.create(
            suite=self.suite, status=TestSuiteRun.Status.COMPLETED, total_jobs=1,
            started_at=timezone.now(), seq_no=1)
        jr = TestSuiteJobRun.objects.create(
            suite_run=sr, job=self.job, status=TestSuiteJobRun.Status.FAILURE,
            console_output="boom" if console else "")
        tr.job_run = jr
        tr.save()
        return jr

    def get(self, run, fragment=False):
        url = f"/qualitygates/runs/{run.pk}/" + ("status/" if fragment else "")
        with mock.patch("apps.qualitygates.views._poll_gate_run"):
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    # ── 폴링 상태줄 ─────────────────────────────────────────
    def test_running_statusline_and_attrs(self):
        run, _ = self.make_run(S.TESTING, "testing")
        html = self.get(run)
        self.assertIn('id="run-pollbar"', html)
        self.assertRegex(html, r'id="run-poll-time"[^>]*aria-live="polite"')
        self.assertRegex(html, r"마지막 갱신 \d\d:\d\d:\d\d KST")
        self.assertIn("· 자동 갱신 중(5초)", html)
        self.assertIn('hx-sync="this:drop"', html)
        self.assertIn('''hx-request='{"timeout":15000}\'''', html)
        self.assertIn('hx-trigger="every 5s"', html)
        self.assertIn('id="run-poll-loading"', html)
        self.assertIn('class="poll-error"', html)
        self.assertIn("js/run_poll_status.js", html)
        self.assertEqual(html.count('aria-live="polite"'), 1)

    def test_terminal_has_no_polling_attrs(self):
        run, _ = self.make_run(S.COMPLETED, "passed")
        html = self.get(run)
        head = html.split('id="run-status"')[1].split(">")[0]
        for attr in ("hx-get", "hx-trigger", "hx-sync", "hx-request"):
            self.assertNotIn(attr, head)
        self.assertIn("· 완료 — 자동 갱신 중지", html)

    def test_fragment_marker(self):
        run, _ = self.make_run(S.TESTING, "testing")
        frag = self.get(run, fragment=True)
        self.assertRegex(frag, r'id="run-meta"[^>]*data-fetched-at="\d\d:\d\d:\d\d"')
        self.assertIn('data-polling="1"', frag)
        done, _ = self.make_run(S.FAILED, "failed")
        self.assertIn('data-polling="0"', self.get(done, fragment=True))

    def test_js_handlers(self):
        for token in ("htmx:responseError", "htmx:sendError", "htmx:timeout", "shouldSwap = false"):
            self.assertIn(token, JS)

    # ── 실패 요약 ───────────────────────────────────────────
    def test_no_summary_without_failure(self):
        run, _ = self.make_run(S.TESTING, "testing")
        self.assertNotIn('id="fail-summary"', self.get(run))
        run2, _ = self.make_run(S.COMPLETED, "passed")
        self.assertNotIn('id="fail-summary"', self.get(run2))

    def test_failed_test_step_summary_anchor_and_buttons(self):
        run, tr = self.make_run(S.FAILED, "failed")
        jr = self.make_jobrun(tr)
        html = self.get(run)
        self.assertIn('id="fail-summary"', html)
        self.assertIn("실패 단계 1개", html)
        self.assertIn(f'href="#step-test-{tr.pk}"', html)
        self.assertIn(f'id="step-test-{tr.pk}"', html)
        summary = html.split('id="fail-summary"')[1].split("<!-- Pipeline Steps -->")[0]
        self.assertIn("QG-suite-p2", summary)
        self.assertIn(f"/suites/job-runs/{jr.pk}/error-log/", html)
        self.assertIn(f"/suites/job-runs/{jr.pk}/console/", html)
        self.assertIn("Error Log", summary)

    def test_failed_test_without_console_has_no_buttons(self):
        run, tr = self.make_run(S.FAILED, "failed")
        steps = _qg_failed_steps(run, run.test_runs.all())
        self.assertEqual(len(steps), 1)
        self.assertIsNone(steps[0]["console_url"])
        self.assertIsNone(steps[0]["error_url"])

    def test_image_deploy_prod_failures_follow_card_criteria(self):
        # Image Build 실패
        run, _ = self.make_run(S.IMAGE_BUILD_FAILED, with_test=False,
                               image_started_at=timezone.now(), image_console_output="x")
        steps = _qg_failed_steps(run, run.test_runs.all())
        self.assertEqual([s["anchor"] for s in steps], ["step-image"])
        self.assertIn(f"/runs/{run.pk}/error-log/image/", steps[0]["error_url"])
        html = self.get(run)
        self.assertIn('id="step-image"', html)
        self.assertIn('href="#step-image"', html)
        # Deploy 실패 — deploy_completed_at 이 있으면 카드는 done → 요약 제외
        run2, _ = self.make_run(S.DEPLOY_FAILED, with_test=False, deploy_console_output="x")
        self.assertEqual([s["anchor"] for s in _qg_failed_steps(run2, run2.test_runs.all())], ["step-deploy"])
        run3, _ = self.make_run(S.DEPLOY_FAILED, with_test=False, deploy_completed_at=timezone.now())
        self.assertEqual(_qg_failed_steps(run3, run3.test_runs.all()), [])
        # Prod 실패
        run4, _ = self.make_run(S.PROD_DEPLOY_FAILED, with_test=False, prod_console_output="x")
        self.assertEqual([s["anchor"] for s in _qg_failed_steps(run4, run4.test_runs.all())], ["step-prod"])
        self.assertIn('id="step-prod"', self.get(run4))

    def test_card_has_failed_badge_text(self):
        run, _ = self.make_run(S.DEPLOY_FAILED, with_test=False)
        html = self.get(run, fragment=True)
        self.assertRegex(html, r'qg-step-fail')
        self.assertIn('status-fail">실패<', html)

    # ── 빈 상태 ─────────────────────────────────────────────
    def test_empty_test_section_uses_empty_state(self):
        run, _ = self.make_run(S.COMPLETED, with_test=False)
        html = self.get(run)
        self.assertIn('class="empty-state"', html)
        self.assertIn("empty-state-title", html)
        self.assertIn("등록된 테스트가 없습니다", html)

    # ── 한글 상태어 ─────────────────────────────────────────
    def test_step_badges_korean(self):
        run, _ = self.make_run(S.DEPLOYING, "waiting")
        html = self.get(run, fragment=True)
        self.assertIn(">실행 중<", html)   # deploy
        self.assertIn(">대기<", html)       # test waiting
        for en in (">Running<", ">Waiting<", ">Done<", ">Failed<", ">Testing<", ">Deploying<"):
            self.assertNotIn(en, html, en)
        done, _ = self.make_run(S.COMPLETED, "passed", deploy_completed_at=timezone.now())
        d = self.get(done, fragment=True)
        self.assertIn(">완료<", d)
        self.assertIn(">PASS<", d)

    def test_banner_korean(self):
        run, _ = self.make_run(S.TESTING, "testing")
        html = self.get(run, fragment=True)
        self.assertIn("테스트 실행 중", html)
        self.assertNotIn("Testing (", html)
        b, _ = self.make_run(S.BUILDING_IMAGE, with_test=False, image_started_at=timezone.now())
        self.assertIn("이미지 빌드 중...", self.get(b, fragment=True))

    def test_icons_aria_hidden(self):
        run, tr = self.make_run(S.FAILED, "failed")
        html = self.get(run, fragment=True)
        self.assertNotRegex(html, r'<i class="fas [^"]*"></i>')
