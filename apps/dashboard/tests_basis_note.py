"""대시보드 «집계 기준·조회 시각» 안내(표기 전용) 테스트.

- 기준(조회) 시각·최근 N일(WINDOW_DAYS)·Pass Rate 분모(Skip 제외) 문구가 API/UI 두 패널에 렌더된다.
- 진행 중(Running) Run 이 있을 때만 «진행 중 N건은 완료 후 반영» 배지가 노출된다.
- 안내를 추가해도 카드 수치(case_metrics/ui_case_metrics 의 집계 값)는 변하지 않는다.
"""
from django.test import TestCase
from django.utils import timezone

from apps.dashboard.tests import (
    TapRun, _completed_run, _make_suite, _make_user, _running_run, _tap_run,
)
from apps.dashboard.views import WINDOW_DAYS
from apps.suites.models import TapSuite


class DashboardBasisNoteTests(TestCase):
    def setUp(self):
        self.client.force_login(_make_user("basisops"))
        self.suite = _make_suite("BasisSuite", "b/p")
        self.ts = TapSuite.objects.create(tap_id=7201, name="BasisUi", case_count=5)

    def _get(self):
        return self.client.get("/")

    def test_basis_time_and_window_in_context(self):
        resp = self._get()
        self.assertEqual(resp.context["window_days"], WINDOW_DAYS)
        self.assertEqual(resp.context["basis_at"].tzinfo, timezone.localtime().tzinfo)
        self.assertLess(abs((timezone.now() - resp.context["basis_at"]).total_seconds()), 60)

    def test_basis_notes_rendered_in_both_panels(self):
        resp = self._get()
        html = resp.content.decode()
        self.assertEqual(html.count("</i> 조회 시각 <strong>"), 2)        # API + UI 패널
        self.assertEqual(html.count("KST</strong>"), 2)
        self.assertEqual(html.count(f"최근 {WINDOW_DAYS}일(롤링) · 완료된 Run 만 집계"), 2)
        self.assertEqual(html.count("진행 중 Run 은 Running Now 에 별도"), 2)
        self.assertEqual(html.count("Pass Rate = Pass ÷ (Pass + 장애), Skip 제외"), 2)
        self.assertIn("스텝(케이스) 단위", html)
        self.assertNotIn("마지막 갱신", html)

    def test_pass_rate_card_denominator_note(self):
        html = self._get().content.decode()
        self.assertEqual(html.count("Pass ÷ (Pass + 장애) · Skip 제외"), 2)
        self.assertIn('title="Pass Rate = Pass ÷ (Pass + 장애). Skip 판정은 분모에서 제외합니다."', html)

    def test_card_icons_aria_hidden(self):
        html = self._get().content.decode()
        self.assertEqual(html.count(' mc-icon"'), 8)                    # 카드 4개 × 2패널
        self.assertEqual(html.count(' mc-icon" aria-hidden="true"'), 8)

    def test_running_badge_hidden_without_running_runs(self):
        _completed_run(self.suite)
        _tap_run(self.ts, passed=3, failed=0)
        self.assertNotContains(self._get(), "완료 후 반영")

    def test_running_badge_shown_with_running_runs(self):
        _running_run(self.suite)
        _running_run(self.suite)
        _tap_run(self.ts, passed=1, failed=0, status=TapRun.Status.RUNNING)
        resp = self._get()
        html = resp.content.decode()
        self.assertContains(resp, "진행 중 2건은 완료 후 반영")   # API 패널
        self.assertContains(resp, "진행 중 1건은 완료 후 반영")   # UI 패널
        self.assertEqual(html.count("fa-hourglass-half"), 2)
        self.assertEqual(html.count('fa-hourglass-half" aria-hidden="true"'), 2)

    def test_card_numbers_unchanged_by_running_runs(self):
        _completed_run(self.suite)
        _tap_run(self.ts, passed=4, failed=1)
        before = self._get().context
        _running_run(self.suite)
        _tap_run(self.ts, passed=0, failed=0, status=TapRun.Status.RUNNING)
        after = self._get().context
        for key in ("case_metrics", "ui_case_metrics"):
            b = {k: v for k, v in before[key].items() if k != "running_count"}
            a = {k: v for k, v in after[key].items() if k != "running_count"}
            self.assertEqual(a, b, key)
        self.assertEqual(before["ui_case_metrics"]["pass_rate"], 80.0)
        self.assertEqual(after["case_metrics"]["running_count"], 1)
        self.assertEqual(after["ui_case_metrics"]["running_count"], 1)
