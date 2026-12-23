"""대시보드 차트 접근성·키보드 드릴다운·단위 안내·빈/0% 구분(UI/UX P2) 테스트.

- canvas 4종 × 2패널 에 role="img" + 요약 aria-label.
- «표로 보기» 대체 표(caption·th scope) 와 행 링크(?result=/?date=/?suite=) 가 JS 드릴다운과 같은 목적지.
- 데이터 0 도넛은 «—»/«데이터 없음» (0.000% 아님), 데이터가 있으면 canvas 유지.
- 스텝(케이스) 단위 vs Run 단위 안내 문구·limit 안내.
- 안내 추가가 카드 수치·차트 데이터를 바꾸지 않는다.
"""
import re

from django.test import TestCase

from apps.dashboard.tests import (
    TapRun, _add_step_job, _completed_run, _make_suite, _make_user, _tap_run,
)
from apps.dashboard.views import _chart_alt
from apps.suites.models import TapSuite

UNIT_API = "스텝(케이스) 단위 수치 — 이동하는 목록은 Run 단위입니다"
UNIT_UI = "케이스 단위 수치 — 이동하는 목록은 Run 단위입니다"


def _panel(html, name):
    """패널(api/ui) HTML 조각 — 다음 패널/끝까지."""
    start = html.index(f'id="dash-panel-{name}"')
    end = html.find('id="dash-panel-', start + 10)
    return html[start:end if end != -1 else len(html)]


class ChartA11yBase(TestCase):
    def setUp(self):
        self.client.force_login(_make_user("a11yops"))
        self.suite = _make_suite("A11ySuite", "a/p")
        self.ts = TapSuite.objects.create(tap_id=9101, name="A11yUi", case_count=5)

    def seed(self):
        """API(스텝)·UI(케이스) 양쪽에 데이터 — 도넛 canvas 가 그려지는 상태."""
        run = _completed_run(self.suite, failed_jobs=1)
        _add_step_job(run, self.suite, passes=3, fails=1)
        _tap_run(self.ts, passed=3, failed=1)

    def get(self):
        resp = self.client.get("/")
        return resp, resp.content.decode()


class CanvasRoleAriaTests(ChartA11yBase):
    def test_all_canvases_have_role_img_and_label(self):
        self.seed()
        _, html = self.get()
        for name in ("api", "ui"):
            p = _panel(html, name)
            canvases = re.findall(r"<canvas\b[^>]*>", p)
            self.assertEqual(len(canvases), 4, name)
            for c in canvases:
                self.assertIn('role="img"', c)
                self.assertRegex(c, r'aria-label="[^"]{8,}"')

    def test_daily_label_summarises_data(self):
        _tap_run(self.ts, passed=4, failed=1)
        resp, html = self.get()
        alt = resp.context["alt_ui"]
        self.assertEqual(alt["pass"], sum(d["pass"] for d in resp.context["ui_daily"]))
        self.assertEqual(alt["fail"], sum(d["fail"] for d in resp.context["ui_daily"]))
        p = _panel(html, "ui")
        m = re.search(r'<canvas id="chart-daily-bar-ui"[^>]*aria-label="([^"]+)"', p)
        self.assertIn("일별 실행 추이", m.group(1))
        self.assertIn(f"Pass {alt['pass']}건", m.group(1))
        self.assertIn(f"Fail {alt['fail']}건", m.group(1))
        self.assertIn("최근 14일", m.group(1))

    def test_donut_label_has_counts_and_rate(self):
        _tap_run(self.ts, passed=3, failed=1)
        _, html = self.get()
        p = _panel(html, "ui")
        m = re.search(r'<canvas id="chart-dist-quality-ui-canvas"[^>]*aria-label="([^"]+)"', p)
        self.assertIn("Pass 3건", m.group(1))
        self.assertIn("Failure 1건", m.group(1))
        self.assertIn("Pass Rate 75.000%", m.group(1))

    def test_suite_label_when_empty_says_no_data(self):
        _, html = self.get()
        m = re.search(r'<canvas id="chart-suite-hbar"[^>]*aria-label="([^"]+)"', _panel(html, "api"))
        self.assertIn("데이터 없음", m.group(1))


class AltTableTests(ChartA11yBase):
    def test_alt_tables_present_with_caption_and_scope(self):
        self.seed()
        _, html = self.get()
        for name in ("api", "ui"):
            p = _panel(html, name)
            self.assertEqual(p.count('<details class="alt-data">'), 4, name)
            self.assertEqual(p.count("<summary>표로 보기"), 4, name)
            for tbl in re.findall(r'<table class="alt-table">.*?</table>', p, re.S):
                self.assertIn("<caption>", tbl)
                self.assertIn('<th scope="col">', tbl)
                self.assertIn('<th scope="row"', tbl)

    def test_ui_daily_links_match_drilldown(self):
        _tap_run(self.ts, passed=3, failed=1)
        resp, html = self.get()
        p = _panel(html, "ui")
        for d in resp.context["ui_daily"]:
            self.assertIn(f'/suites/tap-runs/?result=success&amp;date={d["date"]}"', p)
            self.assertIn(f'/suites/tap-runs/?result=failure&amp;date={d["date"]}"', p)
        self.assertEqual(len(resp.context["ui_daily"]), 14)

    def test_api_daily_links_use_run_list_params(self):
        resp, html = self.get()
        p = _panel(html, "api")
        d = resp.context["daily"][0]["date"]
        self.assertIn(f'/suites/runs/?result=pass&amp;date={d}"', p)
        self.assertIn(f'/suites/runs/?result=fail&amp;date={d}"', p)

    def test_suite_rows_link_to_suite_filter(self):
        _tap_run(self.ts, passed=3, failed=1)
        resp, html = self.get()
        p = _panel(html, "ui")
        s = resp.context["ui_suite_stats"][0]
        self.assertIn(f'/suites/tap-runs/?suite={s["suite_id"]}"', p)
        self.assertIn(f'{s["pass_rate"]}%', p)
        self.assertIn(f'<td class="num">{s["total"]}</td>', p)

    def test_api_suite_rows_link(self):
        _completed_run(self.suite)
        resp, html = self.get()
        for s in resp.context["suite_stats"]:
            self.assertIn(f'/suites/runs/?suite={s["suite_id"]}"', _panel(html, "api"))

    def test_donut_rows_link_and_ratio(self):
        _tap_run(self.ts, passed=3, failed=1)
        _, html = self.get()
        p = _panel(html, "ui")
        self.assertIn('/suites/tap-runs/?result=success"', p)
        self.assertIn('/suites/tap-runs/?result=failure"', p)
        self.assertIn("75.000%", p)
        self.assertIn("25.000%", p)
        a = _panel(html, "api")
        self.assertIn("/suites/job-runs/?result=success", a)
        self.assertIn("/suites/job-runs/?result=failure", a)
        self.assertIn("/suites/job-runs/?result=skip", a)

    def test_alt_tables_visible_even_if_chart_js_unavailable(self):
        """표는 서버 렌더 — JS/CDN 과 무관하게 HTML 에 있고, CDN 실패 안내는 표로 안내한다."""
        self.seed()
        _, html = self.get()
        self.assertIn("아래 «표로 보기» 에서 같은 데이터를 확인할 수 있습니다.", html)
        self.assertEqual(html.count('<table class="alt-table">'), 8)   # 2패널 × (일별·Suite·도넛 2)

    def test_empty_suite_table_uses_empty_state(self):
        _, html = self.get()
        self.assertIn('<p class="empty-state"><span class="empty-state-title">데이터가 없습니다.</span></p>', html)


class ZeroDonutTests(ChartA11yBase):
    def test_zero_data_shows_dash_and_no_data(self):
        resp, html = self.get()
        for name in ("api", "ui"):
            p = _panel(html, name)
            self.assertEqual(p.count('<span aria-hidden="true">—</span> 데이터 없음'), 2, name)
            self.assertIn('<span aria-hidden="true">—</span> 데이터 없음', p)
            self.assertNotIn("0.000%", p)
            self.assertNotIn('id="chart-dist-quality-%s-canvas"' % name, p)
        self.assertEqual(resp.context["alt_ui"]["dq"]["rate"], None)

    def test_zero_donut_rows_dash_not_percent(self):
        _, html = self.get()
        self.assertNotIn("0.000%", html)

    def test_data_donut_keeps_canvas_and_center_rate(self):
        _tap_run(self.ts, passed=1, failed=1)
        _, html = self.get()
        p = _panel(html, "ui")
        self.assertIn('id="chart-dist-quality-ui-canvas"', p)
        self.assertIn('id="doughnut-quality-ui-total">50.000%</div>', p)

    def test_zero_pass_rate_is_not_confused_with_empty(self):
        """Pass 0 / Failure 2 는 데이터가 있는 0% — canvas 가 있고 «데이터 없음» 아님."""
        _tap_run(self.ts, passed=0, failed=2)
        resp, html = self.get()
        p = _panel(html, "ui")
        self.assertIn('id="doughnut-quality-ui-total">0.000%</div>', p)
        self.assertEqual(resp.context["alt_ui"]["dq"]["rate"], "0.000")

    def test_chart_alt_helper_empty(self):
        a = _chart_alt([], [], {"pass": 0, "fail": 0}, {"pass": 0, "skip": 0})
        self.assertIsNone(a["peak"])
        self.assertIsNone(a["low"])
        self.assertIsNone(a["dq"]["rate"])
        self.assertEqual(a["dq"]["rows"][0]["pct"], "—")


class UnitNoteTests(ChartA11yBase):
    def test_unit_notice_rendered_per_panel(self):
        _, html = self.get()
        self.assertIn("카드·차트 수치는 <strong>스텝(케이스) 단위</strong>이고 링크가 여는 목록은 <strong>Run 단위</strong>", html)
        self.assertIn("카드·차트 수치는 <strong>케이스 단위</strong>이고 링크가 여는 목록은 <strong>Run 단위</strong>", html)
        self.assertEqual(html.count("목록은 최대 100건(UI·Job 목록 200건)까지 표시"), 2)

    def test_links_carry_unit_title(self):
        self.seed()
        _, html = self.get()
        api, ui = _panel(html, "api"), _panel(html, "ui")
        self.assertIn(UNIT_API, api)
        self.assertIn(UNIT_UI, ui)
        for p, u in ((api, UNIT_API), (ui, UNIT_UI)):
            # 14d Cases / Failures 카드 title
            self.assertRegex(p, r'class="metric-card card-total metric-link"[^>]*title="[^"]*' + re.escape(u))
            self.assertRegex(p, r'class="metric-card card-fail metric-link"[^>]*title="[^"]*' + re.escape(u))
        self.assertRegex(ui, r'class="tf-link"[^>]*title="' + re.escape(UNIT_UI))


class NumbersUnchangedTests(ChartA11yBase):
    def test_card_numbers_and_context_unchanged(self):
        _completed_run(self.suite)
        _tap_run(self.ts, passed=4, failed=1)
        resp, html = self.get()
        self.assertEqual(resp.context["ui_case_metrics"]["pass_rate"], 80.0)
        self.assertEqual(resp.context["ui_case_metrics"]["passed_cases"], 4)
        self.assertEqual(resp.context["ui_case_metrics"]["failed_cases"], 1)
        self.assertEqual(resp.context["alt_ui"]["dq"]["total"], 5)
        self.assertEqual(resp.context["dist_quality_ui"], {"pass": 4, "fail": 1})
        # 기존 th 접근성 — 최근 실행 표
        self.assertNotRegex(html, r"<th>")
        self.assertIn('<th scope="col">세션</th>', html)
        self.assertIn('<th scope="col">P / F / Others</th>', html)

    def test_existing_click_drilldown_js_kept(self):
        _, html = self.get()
        self.assertIn("window.location.href = cfg.dailyUrl", html)
        self.assertIn("window.location.href = cfg.suiteUrl", html)
        self.assertIn("window.location.href = url", html)
