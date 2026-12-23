"""Weekly «판정 대기» 표기 — 판정 큐 컷오프 이전 미판정(legacy)을 큐 대상 판정 대기와 구분.

대시보드·판정 큐는 컷오프(`UNTRIAGED_QUEUE_SINCE[_UI]`) 이후 발생분만 센다. Weekly 는 장애 집계에 컷오프 이전
미판정도 포함하므로(숫자 불변), 표기에서만 «판정 대기»(큐 기준)와 «미판정(컷오프 이전)» 을 나눈다.
픽스처·현재 시각 mock 은 ``tests_weekly_env_ai._Base``(현재 주 12/10~12/16) 재사용.
"""
from django.test import override_settings

from apps.dashboard import weekly as W
from apps.suites.models import TapRun, TestSuiteJobRun

from .tests_weekly_env_ai import CUR, FRI, THU, _Base

# 12/10(목) 실행분은 컷오프 이전, 12/11(금) 이후는 큐 대상
UI_CUT = "2026-12-11T00:00:00+09:00"
API_CUT = "2026-12-11T00:00:00+09:00"


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=UI_CUT, UNTRIAGED_QUEUE_SINCE=API_CUT)
class LegacyPendingUiTests(_Base):
    def setUp(self):
        super().setUp()
        self.ui_run("jk-ui-dev", THU, passed=3, failed=3, skip=1)   # 장애2 Skip1, 전부 미판정(2) → 컷오프 이전
        self.ui_run("jk-ui-dev", FRI, passed=1, failed=2)           # 장애2, 미판정 2 → 큐 대상
        self.ui_run("am-ui-prd", THU, passed=0, failed=1)           # 장애1, 미판정 1 → 컷오프 이전

    def tables(self):
        resp = self.weekly(kind="ui", week=CUR.isoformat())
        return resp, {t["env"]: t for t in resp.context["env_tables"]}

    def test_split_counts_and_total_unchanged(self):
        _, t = self.tables()
        self.assertEqual((t["dev"]["pending"], t["dev"]["legacy"], t["dev"]["queue_pending"]), (4, 2, 2))
        self.assertEqual((t["prd"]["pending"], t["prd"]["legacy"], t["prd"]["queue_pending"]), (1, 1, 0))
        # 장애 건수 자체는 구분과 무관 — 컷오프 이전 미판정도 그대로 장애에 포함
        self.assertEqual(t["dev"]["totals"]["failure"], 4)

    def test_queue_pending_equals_dashboard_queue_count(self):
        """Weekly 의 큐 대상 판정 대기 합 == 대시보드 카드(`TapRun.untriaged_case_count`) — 같은 컷오프·정의."""
        _, t = self.tables()
        self.assertEqual(sum(x["queue_pending"] for x in t.values()), TapRun.untriaged_case_count())

    def test_brand_blocks_carry_legacy_and_sum_to_env(self):
        _, t = self.tables()
        dev = t["dev"]
        self.assertEqual(sum(b["legacy"] for b in dev["brands"]), dev["legacy"])
        self.assertEqual(sum(b["queue_pending"] for b in dev["brands"]), dev["queue_pending"])
        for b in dev["brands"]:
            self.assertEqual(b["queue_pending"], b["pending"] - b["legacy"])

    def test_html_shows_both_labels_and_note(self):
        resp, _ = self.tables()
        html = resp.content.decode()
        self.assertIn("판정 대기 2", html)                    # dev 큐 대상
        self.assertIn("미판정(컷오프 이전) 2", html)
        ctx = resp.context
        self.assertEqual((ctx["pending_in_failure"], ctx["legacy_in_failure"]), (2, 3))
        self.assertEqual(ctx["queue_cutoff_label"], "2026-12-11")
        self.assertIn("이전 미판정 3건", html)
        self.assertIn("판정 큐에 올라오지 않습니다", html)

    def test_no_legacy_hides_label(self):
        with override_settings(UNTRIAGED_QUEUE_SINCE_UI="2026-01-01T00:00:00+09:00"):
            resp, t = self.tables()
        self.assertEqual(sum(x["legacy"] for x in t.values()), 0)
        self.assertNotIn("미판정(컷오프 이전)", resp.content.decode())
        self.assertEqual(resp.context["legacy_in_failure"], 0)

    def test_items_row_label(self):
        resp = self.items(kind="ui", week=CUR.isoformat(), type="failure", env="dev")
        html = resp.content.decode()
        self.assertIn(W.LEGACY_LABEL, html)     # 12/10 Run 행
        self.assertIn("판정 대기", html)         # 12/11 Run 행(큐 대상)


@override_settings(UNTRIAGED_QUEUE_SINCE_UI=UI_CUT, UNTRIAGED_QUEUE_SINCE=API_CUT)
class LegacyPendingApiTests(_Base):
    def setUp(self):
        super().setUp()
        self.api_job("jk-api-dev", THU, passed=2, failed=2, steps=[("old1", "", ""), ("old2", "failure", "")])
        self.api_job("jk-api-dev", FRI, passed=2, failed=1, steps=[("new1", "", "")])

    def test_api_rows_flag_and_split(self):
        resp = self.weekly(kind="api", week=CUR.isoformat())
        dev = {t["env"]: t for t in resp.context["env_tables"]}["dev"]
        self.assertEqual((dev["pending"], dev["legacy"], dev["queue_pending"]), (2, 1, 1))
        self.assertEqual(dev["pending"], TestSuiteJobRun.untriaged_step_count() + dev["legacy"])
        rows = W.api_rows(*W.week_bounds(CUR))
        by = {r["target"]: r for r in rows}
        self.assertTrue(by["old1"]["legacy"])
        self.assertEqual(by["old1"]["verdict_label"], W.LEGACY_LABEL)
        self.assertFalse(by["new1"]["legacy"])
        self.assertEqual(by["new1"]["verdict_label"], "판정 대기")
        self.assertFalse(by["old2"]["legacy"])         # 확정 장애는 legacy 아님

    def test_legacy_count_ignores_non_pending(self):
        data = W._fetch_all("api", *W.week_bounds(CUR))
        self.assertEqual(W.legacy_count("api", data), 1)
