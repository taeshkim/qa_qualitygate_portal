"""접근성 P1 — 전역 :focus-visible(P1-6)·상태 배지 아이콘/신규 클래스(P1-7)·단계 점 aria/tabindex(P1-5)."""
import re
from pathlib import Path

from django.contrib.auth import get_user_model
from django.conf import settings
from django.template.loader import render_to_string
from django.test import TestCase
from django.utils import timezone

from .models import TestSuite, TestSuiteJob, TestSuiteJobRun, TestSuiteRun

CSS = Path(settings.BASE_DIR, "static/css/style.css").read_text(encoding="utf-8")
TEMPLATES = Path(settings.BASE_DIR, "templates")


class StageDotIncludeTests(TestCase):
    def render(self, stage, n=1):
        return render_to_string("_stage_dot.html", {"stage": stage, "n": n})

    def test_each_status_has_korean_text_in_aria_and_title(self):
        expect = {"SUCCESS": "성공", "FAILED": "실패", "IN_PROGRESS": "진행 중", "NOT_EXECUTED": "미실행"}
        for st, ko in expect.items():
            html = self.render({"name": "Build", "status": st}, 3)
            self.assertNotIn('tabindex', html)  # 점이 수백 개일 수 있어 Tab 정지점으로 만들지 않는다
            self.assertIn('role="img"', html)
            self.assertIn(f'aria-label="3. Build ({ko})"', html, st)
            self.assertIn(f'title="3. Build ({ko})"', html, st)
            self.assertIn(f"stage-dot stage-{st.lower()}", html)

    def test_unknown_status_and_missing_name_fall_back(self):
        html = self.render({"status": "ABORTED"}, 2)
        self.assertIn('aria-label="2. Stage (ABORTED)"', html)
        self.assertIn("알 수 없음", self.render({"name": "x", "status": ""}))

    def test_duration_kept_in_title_only(self):
        html = self.render({"name": "T", "status": "SUCCESS", "duration_ms": 1234.0})
        self.assertIn("(성공) - 1234ms", html)
        self.assertNotIn("tabindex", html)
        self.assertRegex(html, r'aria-label="1\. T \(성공\)"')

    def test_name_is_escaped(self):
        html = self.render({"name": '"><script>x</script>', "status": "SUCCESS"})
        self.assertNotIn("<script>", html)


class SuiteRunDotsRenderTests(TestCase):
    def test_suite_run_fragment_dots_have_aria_label(self):
        user = get_user_model().objects.create_user(username="a11y", password="pw", role="qpe_ops")
        self.client.force_login(user)
        suite = TestSuite.objects.create(name="a11y-s", jenkins_folder_path="a11y/p")
        run = TestSuiteRun.objects.create(
            suite=suite, status=TestSuiteRun.Status.RUNNING, total_jobs=1,
            started_at=timezone.now(), seq_no=1)
        job = TestSuiteJob.objects.create(suite=suite, job_name="j", job_full_path="a11y/j", order=0)
        TestSuiteJobRun.objects.create(
            suite_run=run, job=job, status=TestSuiteJobRun.Status.RUNNING,
            stages_json=[{"name": "Checkout", "status": "SUCCESS"},
                         {"name": "Test", "status": "IN_PROGRESS"},
                         {"name": "Deploy", "status": "FAILED"}])
        resp = self.client.get(f"/suites/runs/{run.pk}/status/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertEqual(len(re.findall(r'class="stage-dot stage-', html)), 3)
        self.assertIn('aria-label="1. Checkout (성공)"', html)
        self.assertIn('aria-label="2. Test (진행 중)"', html)
        self.assertIn('aria-label="3. Deploy (실패)"', html)
        self.assertEqual(html.count('role="img"'), 3)
        self.assertNotIn('tabindex="0" role="img"', html)


class QualityGateDotsTemplateTests(TestCase):
    def test_qg_partial_uses_shared_dot_include_with_status(self):
        src = (TEMPLATES / "qualitygates/_run_status.html").read_text(encoding="utf-8")
        self.assertEqual(src.count('{% include "_stage_dot.html"'), 4)  # image/deploy/test/prod
        self.assertNotIn('<span class="stage-dot', src)


class StyleSheetTests(TestCase):
    def test_global_focus_visible_rule(self):
        self.assertRegex(CSS, r"a:focus-visible,[\s\S]*?\[tabindex\][^{]*:focus-visible\s*\{[^}]*outline:\s*2px solid var\(--focus-ring\)")
        self.assertIn("outline-offset: 2px", CSS)
        self.assertRegex(CSS, r"--focus-ring:\s*#4f46e5")
        self.assertRegex(CSS, r'\[data-theme="dark"\]\s*\{[\s\S]*?--focus-ring:\s*#818cf8')

    def test_input_outline_not_suppressed_on_focus_visible(self):
        self.assertRegex(CSS, r"\.form-input:focus-visible,\s*\.triage-select:focus-visible\s*\{[^}]*outline:\s*2px")

    def test_new_status_classes_defined_for_both_themes(self):
        for cls in ("status-pending", "status-queued", "status-done"):
            self.assertRegex(CSS, rf"\.{cls}\s*\{{", cls)
            self.assertRegex(CSS, rf'\[data-theme="dark"\]\s+\.{cls}\s*\{{', cls)
            self.assertRegex(CSS, rf"\.status-badge\.{cls}::before\s*\{{\s*content:", cls)

    def test_badge_icons_for_existing_statuses(self):
        for cls in ("status-pass", "status-fail", "status-running", "status-na"):
            self.assertRegex(CSS, rf"\.status-badge\.{cls}::before\s*\{{\s*content:", cls)
        self.assertIn("Font Awesome 6 Free", CSS)
        self.assertIn(".status-badge.no-icon::before", CSS)

    def test_reduced_motion_stops_spinner_and_dot_pulse(self):
        m = re.search(r"@media \(prefers-reduced-motion: reduce\)\s*\{([^}]*\}[^}]*)\}", CSS)
        self.assertIsNotNone(m)
        self.assertIn(".status-badge.status-running::before", m.group(1))
        self.assertIn("stage-in_progress", m.group(1))

    def test_contrast_fixes_use_tokens(self):
        self.assertIn("background: var(--btn-danger-bg)", CSS)
        self.assertRegex(CSS, r"\[data-theme=\"dark\"\]\s*\{[\s\S]*?--btn-danger-bg:\s*#e11d48")
        self.assertRegex(CSS, r"\.status-na\s*\{[^}]*color:\s*var\(--gray-600\)")
