"""대시보드 «전기간 대비 증감» + «영향 큰 Suite(상위 실패)» 패널 테스트 (P1-4, 추가 표기 전용).

- 증감 계산: 상승/하락/동일/이전 없음, 화살표 + 단어(상승/하락/변동 없음) 동시 표기, 색(tone)은 보조.
- 윈도우: 현재 [now-14d, ∞) / 직전 [now-28d, now-14d) — 경계·완료 Run 만·Skip 은 Pass Rate 분모 제외(현재와 동일 정의).
- 상위 5: 실패 건수 정렬·링크·0건 분기·전기간 대비 실패 증감, API/UI 탭 렌더, 기존 카드 수치 불변.
"""
from django.test import TestCase
from django.utils import timezone

from apps.dashboard.tests import (
    TapRun, TestSuiteJobRun, _add_step_job, _completed_run, _make_suite, _make_user,
    _tap_run,
)
from apps.dashboard.views import (
    WINDOW_DAYS, _compare_cards, _compute_result_dist, _compute_ui_result_dist, _delta,
    _prev_window, _top_fail_suites,
)
from apps.suites.models import TapSuite


class DeltaTests(TestCase):
    def test_up_down_flat_have_arrow_and_word(self):
        up = _delta(80.0, 70.0, unit="%p", better="up", pct=False, ndigits=1)
        down = _delta(60.0, 70.0, unit="%p", better="up", pct=False, ndigits=1)
        flat = _delta(70.0, 70.0, unit="%p", better="up", pct=False, ndigits=1)
        self.assertEqual(up["text"], "▲ 상승 10.0%p")
        self.assertEqual(down["text"], "▼ 하락 10.0%p")
        self.assertEqual(flat["text"], "― 변동 없음")
        self.assertEqual((up["dir"], down["dir"], flat["dir"]), ("up", "down", "flat"))

    def test_count_delta_has_percent_and_handles_zero_prev(self):
        self.assertEqual(_delta(12, 10, unit="건")["text"], "▲ 상승 2건 (+20.0%)")
        self.assertEqual(_delta(7, 10, unit="건")["text"], "▼ 하락 3건 (-30.0%)")
        self.assertEqual(_delta(5, 0, unit="건")["text"], "▲ 상승 5건")   # 이전 0 → 증감률 생략
        self.assertEqual(_delta(1500, 500, unit="건")["text"], "▲ 상승 1,000건 (+200.0%)")

    def test_tone_is_supplementary_and_failure_up_is_bad(self):
        self.assertEqual(_delta(80, 70, unit="%p", better="up")["tone"], "good")    # Pass Rate 상승 = 좋음
        self.assertEqual(_delta(60, 70, unit="%p", better="up")["tone"], "bad")
        self.assertEqual(_delta(5, 3, unit="건", better="down")["tone"], "bad")     # 실패 증가 = 나쁨
        self.assertEqual(_delta(1, 3, unit="건", better="down")["tone"], "good")
        self.assertEqual(_delta(9, 3, unit="건")["tone"], "neutral")                # Cases 는 중립
        self.assertEqual(_delta(3, 3, unit="건", better="down")["tone"], "flat")

    def test_compare_cards_none_without_prev_data(self):
        cur = {"pass_rate": 90.0, "total_cases": 10, "failed_cases": 1, "judged_cases": 10}
        empty = {"pass_rate": 0.0, "total_cases": 0, "failed_cases": 0, "judged_cases": 0}
        self.assertEqual(_compare_cards(cur, empty), {"pass_rate": None, "cases": None, "failures": None})

    def test_compare_cards_skip_only_prev_counts_cases_but_not_pass_rate(self):
        """직전에 Skip 만 있었다면 판정 대상(Pass Rate 분모)이 없어 Pass Rate 는 «데이터 없음», Cases 는 비교 가능."""
        cur = {"pass_rate": 90.0, "total_cases": 10, "failed_cases": 1, "judged_cases": 10}
        prev = {"pass_rate": 0.0, "total_cases": 4, "failed_cases": 0, "judged_cases": 0}
        out = _compare_cards(cur, prev)
        self.assertIsNone(out["pass_rate"])
        self.assertEqual(out["cases"]["dir"], "up")

    def test_compare_cards_pass_rate_none_when_current_window_empty(self):
        """현재 구간에 판정 케이스가 없으면(0.0%) 직전 95% 와 비교한 «▼ 하락 95%p» 를 만들지 않는다."""
        cur = {"pass_rate": 0.0, "total_cases": 0, "failed_cases": 0, "judged_cases": 0}
        prev = {"pass_rate": 95.0, "total_cases": 20, "failed_cases": 1, "judged_cases": 20}
        out = _compare_cards(cur, prev)
        self.assertIsNone(out["pass_rate"])
        self.assertEqual(out["cases"]["dir"], "down")   # Cases 감소는 사실이므로 그대로 표기


class UiWindowCompareTests(TestCase):
    def setUp(self):
        self.ts = TapSuite.objects.create(tap_id=8101, name="CmpUi", case_count=5)

    def test_prev_window_is_adjacent_and_non_overlapping(self):
        now = timezone.now()
        since, until = _prev_window(now)
        self.assertEqual((now - until).days, WINDOW_DAYS)
        self.assertEqual((now - since).days, 2 * WINDOW_DAYS)

    def test_window_boundaries(self):
        _tap_run(self.ts, passed=10, failed=0, offset_days=13.99)   # 현재
        _tap_run(self.ts, passed=20, failed=0, offset_days=14.01)   # 직전
        _tap_run(self.ts, passed=40, failed=0, offset_days=27.99)   # 직전
        _tap_run(self.ts, passed=80, failed=0, offset_days=28.01)   # 어느 쪽도 아님
        now = timezone.now()
        since, until = _prev_window(now)
        cur_q, _ = _compute_ui_result_dist(now)
        prev_q, _ = _compute_ui_result_dist(now, since=since, until=until)
        self.assertEqual(cur_q["pass"], 10)
        self.assertEqual(prev_q["pass"], 60)

    def test_only_completed_final_attempts_in_prev(self):
        _tap_run(self.ts, passed=5, failed=0, offset_days=20, status=TapRun.Status.RUNNING)
        first = _tap_run(self.ts, passed=1, failed=9, offset_days=20)
        _tap_run(self.ts, passed=10, failed=0, offset_days=19.9, retry_origin=first, attempt=2)
        now = timezone.now()
        since, until = _prev_window(now)
        prev_q, _ = _compute_ui_result_dist(now, since=since, until=until)
        self.assertEqual(prev_q, {"pass": 10, "fail": 0})   # 진행 중·재시도 이전 시도 제외

    def test_skip_excluded_from_denominator_same_as_current(self):
        _tap_run(self.ts, passed=8, failed=4, skip=2, offset_days=1)      # 현재: 8 / (8+2)
        _tap_run(self.ts, passed=6, failed=4, skip=2, offset_days=20)     # 직전: 6 / (6+2)
        user = _make_user("cmpskip")
        self.client.force_login(user)
        ctx = self.client.get("/").context
        self.assertEqual(ctx["ui_case_metrics"]["pass_rate"], 80.0)
        self.assertEqual(ctx["ui_case_metrics"]["skip_cases"], 2)
        cmp = ctx["compare_ui"]
        self.assertEqual(cmp["pass_rate"]["text"], "▲ 상승 5.0%p")        # 80.0 - 75.0
        self.assertEqual(cmp["cases"]["text"], "▲ 상승 2건 (+20.0%)")      # 12 vs 10 (Skip 포함 전체)
        self.assertEqual(cmp["failures"]["text"], "― 변동 없음")           # 2 vs 2

    def test_no_prev_data_renders_no_comparison(self):
        _tap_run(self.ts, passed=8, failed=2, offset_days=1)
        self.client.force_login(_make_user("cmpnone"))
        resp = self.client.get("/")
        self.assertEqual(resp.context["compare_ui"],
                         {"pass_rate": None, "cases": None, "failures": None})
        self.assertContains(resp, "전기간 대비: 비교 데이터 없음")


class ApiWindowCompareTests(TestCase):
    def setUp(self):
        self.suite = _make_suite("CmpApi", "ca/p")

    def _job(self, offset_days, passes, fails, verdict_skip=0):
        run = _completed_run(self.suite, failed_jobs=1 if fails else 0, offset_days=offset_days)
        jr = _add_step_job(
            run, self.suite, passes=passes, fails=fails,
            status=TestSuiteJobRun.Status.FAILURE if fails else TestSuiteJobRun.Status.SUCCESS)
        if verdict_skip:
            from apps.suites.models import JobRunFailedStep
            JobRunFailedStep.apply(jr, list(range(verdict_skip)), "skip", _make_user("cmpapi_ops"))
        return jr

    def test_prev_window_dist_matches_current_definition(self):
        self._job(1, passes=9, fails=1)                      # 현재
        self._job(20, passes=6, fails=4, verdict_skip=2)     # 직전: pass 6, fail 2, skip 2
        now = timezone.now()
        since, until = _prev_window(now)
        cur_q, cur_s = _compute_result_dist(now)
        prev_q, prev_s = _compute_result_dist(now, since=since, until=until)
        self.assertEqual((cur_q, cur_s), ({"pass": 9, "fail": 1}, {"pass": 9, "skip": 0}))
        self.assertEqual((prev_q, prev_s), ({"pass": 6, "fail": 2}, {"pass": 6, "skip": 2}))

    def test_default_call_unchanged_by_until_param(self):
        """until 미지정(기존 호출)은 직전 구간 데이터를 포함하지 않는다."""
        self._job(1, passes=3, fails=0)
        self._job(20, passes=100, fails=50)
        cur_q, _ = _compute_result_dist(timezone.now())
        self.assertEqual(cur_q, {"pass": 3, "fail": 0})

    def test_boundary_split(self):
        self._job(13.99, passes=1, fails=0)
        self._job(14.01, passes=10, fails=0)
        self._job(28.01, passes=100, fails=0)
        now = timezone.now()
        since, until = _prev_window(now)
        self.assertEqual(_compute_result_dist(now)[0]["pass"], 1)
        self.assertEqual(_compute_result_dist(now, since=since, until=until)[0]["pass"], 10)

    def test_down_trend_rendered_with_text_in_api_panel(self):
        self._job(1, passes=7, fails=3)       # 70.0%, 실패 3
        self._job(20, passes=9, fails=1)      # 90.0%, 실패 1
        self.client.force_login(_make_user("cmpapi_view"))
        resp = self.client.get("/")
        cmp = resp.context["compare_api"]
        self.assertEqual(cmp["pass_rate"]["text"], "▼ 하락 20.0%p")
        self.assertEqual(cmp["pass_rate"]["tone"], "bad")
        self.assertEqual(cmp["failures"]["text"], "▲ 상승 2건 (+200.0%)")
        self.assertEqual(cmp["failures"]["tone"], "bad")
        self.assertContains(resp, "▼ 하락 20.0%p")
        self.assertContains(resp, "cmp-bad")


class TopFailSuitesTests(TestCase):
    def _rec(self, sid, name, p, f):
        return {"suite_id": sid, "name": name, "pass": p, "fail": f}

    def test_sorted_by_fail_desc_top5_zero_fail_excluded(self):
        cur = {str(i): self._rec(str(i), f"S{i}", 100, i) for i in range(0, 8)}   # S0 는 실패 0
        top = _top_fail_suites(cur, {})
        self.assertEqual([r["name"] for r in top], ["S7", "S6", "S5", "S4", "S3"])
        self.assertEqual([r["rank"] for r in top], [1, 2, 3, 4, 5])
        self.assertNotIn("S0", [r["name"] for r in top])

    def test_tie_break_lower_pass_rate_then_name(self):
        cur = {"a": self._rec("a", "Alpha", 90, 10), "b": self._rec("b", "Beta", 10, 10),
               "c": self._rec("c", "Aardvark", 90, 10)}
        self.assertEqual([r["name"] for r in _top_fail_suites(cur, {})], ["Beta", "Aardvark", "Alpha"])

    def test_pass_rate_excludes_skip_by_definition(self):
        top = _top_fail_suites({"a": self._rec("a", "A", 75, 25)}, {})
        self.assertEqual(top[0]["pass_rate"], 75.0)

    def test_delta_vs_prev_and_missing_prev(self):
        cur = {"a": self._rec("a", "A", 90, 10), "b": self._rec("b", "B", 90, 8)}
        prev = {"a": self._rec("a", "A", 90, 4)}     # b 는 직전 데이터 없음
        top = {r["name"]: r for r in _top_fail_suites(cur, prev)}
        self.assertEqual(top["A"]["delta"]["text"], "▲ 상승 6건 (+150.0%)")
        self.assertEqual(top["A"]["delta"]["tone"], "bad")
        self.assertIsNone(top["B"]["delta"])

    def test_empty_when_no_failures(self):
        self.assertEqual(_top_fail_suites({"a": self._rec("a", "A", 10, 0)}, {}), [])


class TopFailPanelRenderTests(TestCase):
    def setUp(self):
        self.client.force_login(_make_user("topfail_view"))

    def test_empty_state_both_tabs(self):
        resp = self.client.get("/")
        self.assertEqual(resp.context["top_fail_api"], [])
        self.assertEqual(resp.context["top_fail_ui"], [])
        self.assertEqual(resp.content.decode().count(f"최근 {WINDOW_DAYS}일 실패 없음"), 2)

    def test_ui_panel_rows_links_and_prev_delta(self):
        names = {}
        for i in range(1, 7):                       # 실패 i*2건짜리 Suite 6개
            ts = TapSuite.objects.create(tap_id=8200 + i, name=f"UiSuite{i}", case_count=1)
            names[i] = ts
            _tap_run(ts, passed=50, failed=i * 2, offset_days=1)
        _tap_run(names[6], passed=50, failed=4, offset_days=20)     # UiSuite6 직전 실패 4
        resp = self.client.get("/")
        top = resp.context["top_fail_ui"]
        self.assertEqual([r["name"] for r in top],
                         ["UiSuite6", "UiSuite5", "UiSuite4", "UiSuite3", "UiSuite2"])
        self.assertEqual(top[0]["fail"], 12)
        self.assertEqual(top[0]["delta"]["text"], "▲ 상승 8건 (+200.0%)")
        self.assertIsNone(top[1]["delta"])
        html = resp.content.decode()
        self.assertIn("영향 큰 Suite", html)
        self.assertIn(f"/suites/tap-runs/?suite={names[6].pk}&amp;result=failure", html)
        self.assertIn('<th scope="col">순위</th>', html)
        self.assertIn('<th scope="row" class="rank">1위</th>', html)
        self.assertNotIn("UiSuite1<", html.split("영향 큰 Suite")[1].split("</table>")[0])   # 6번째는 제외

    def test_api_panel_rows_and_links(self):
        suite = _make_suite("TopApi", "ta/p")
        run = _completed_run(suite, failed_jobs=1, offset_days=1)
        _add_step_job(run, suite, passes=8, fails=2)
        prev = _completed_run(suite, failed_jobs=1, offset_days=20)
        _add_step_job(prev, suite, passes=9, fails=1)
        resp = self.client.get("/")
        top = resp.context["top_fail_api"]
        self.assertEqual(len(top), 1)
        self.assertEqual((top[0]["name"], top[0]["fail"], top[0]["pass_rate"]), ("TopApi", 2, 80.0))
        self.assertEqual(top[0]["delta"]["text"], "▲ 상승 1건 (+100.0%)")
        self.assertContains(resp, f"/suites/runs/?suite={suite.pk}&amp;result=fail")

    def test_basis_note_mentions_prev_comparison(self):
        html = self.client.get("/").content.decode()
        self.assertEqual(html.count(f"증감은 직전 {WINDOW_DAYS}일 대비"), 2)

    def test_chart_suite_stats_context_unchanged(self):
        """차트용 suite_stats(케이스 수 상위 10) 는 그대로 — 패널은 별도."""
        suite = _make_suite("ChartKeep", "ck/p")
        run = _completed_run(suite, failed_jobs=0, offset_days=1)
        _add_step_job(run, suite, status=TestSuiteJobRun.Status.SUCCESS, passes=5)
        ctx = self.client.get("/").context
        self.assertEqual([s["name"] for s in ctx["suite_stats"]], ["ChartKeep"])
        self.assertEqual(ctx["top_fail_api"], [])           # 실패 0 → 패널엔 없음, 차트엔 있음


class ExistingCardsUnchangedTests(TestCase):
    """직전 구간 데이터가 있어도 현재 카드 수치(case_metrics/ui_case_metrics)·도넛은 변하지 않는다."""

    def test_cards_same_with_and_without_prev_data(self):
        user = _make_user("cmp_unchanged")
        self.client.force_login(user)
        ts = TapSuite.objects.create(tap_id=8301, name="UnchUi", case_count=1)
        suite = _make_suite("UnchApi", "un/p")
        _tap_run(ts, passed=8, failed=2, skip=1, offset_days=1)
        run = _completed_run(suite, failed_jobs=1, offset_days=1)
        _add_step_job(run, suite, passes=7, fails=3)
        before = self.client.get("/").context
        _tap_run(ts, passed=100, failed=50, offset_days=20)
        prev = _completed_run(suite, failed_jobs=1, offset_days=20)
        _add_step_job(prev, suite, passes=100, fails=50)
        after = self.client.get("/").context
        for key in ("case_metrics", "ui_case_metrics", "dist_quality_api", "dist_skip_api",
                    "dist_quality_ui", "dist_skip_ui", "daily", "ui_daily", "suite_stats",
                    "ui_suite_stats", "metrics", "ui_metrics"):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after["ui_case_metrics"]["pass_rate"], 88.9)     # 8 / (8+1)
