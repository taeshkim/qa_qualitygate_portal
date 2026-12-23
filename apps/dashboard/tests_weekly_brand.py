"""Weekly 지표 — 환경 안 브랜드(JK / AM / GJ / 기타) 분리.

브랜드 판별은 ``apps.suites.brands.brand_of``(Suite 이름 접두) 를 그대로 쓴다. 규약·픽스처는
``tests_weekly_env_ai`` 의 ``_Base`` 를 재사용(현재 시각 mock = 2026-12-12 토, 현재 주 12/10~12/16).
"""
import re
from datetime import timedelta

from django.test import SimpleTestCase

from apps.dashboard import weekly as W
from apps.suites.brands import brand_label, brand_of, valid_brand

from .tests_weekly_env_ai import CUR, NEXT, PREV, SAT, THU, FRI, _Base, _qs_of


class BrandOfTests(SimpleTestCase):
    def test_known_prefixes_both_api_and_ui_names(self):
        cases = {
            "jk-dweb-regression-api-prd": "jk", "am-mapp-regression-api-stg": "am",
            "gj-dweb-regression-api-prd": "gj", "jk-dweb-regression-ui-dev": "jk",
            "am-dweb-regression-ui-stg": "am", "jk-mapp-regression-api-stg_104": "jk",
            "am_web_prd": "am",
        }
        for name, want in cases.items():
            self.assertEqual(brand_of(name), want, name)

    def test_case_insensitive(self):
        self.assertEqual(brand_of("JK-API-PRD"), "jk")
        self.assertEqual(brand_of("Am-Api-Stg"), "am")
        self.assertEqual(brand_of("GJ-x-dev"), "gj")

    def test_unknown_is_etc(self):
        for name in ("hc-dweb-regression-api-dev", "smoke", "", None, "jkx-api-dev", "x-jk-api"):
            self.assertEqual(brand_of(name), "etc", repr(name))

    def test_valid_brand_and_label(self):
        for k in ("jk", "am", "gj", "etc"):
            self.assertEqual(valid_brand(k), k)
        for k in ("", "JK", "xx", "all", " jk"):
            self.assertEqual(valid_brand(k), "", repr(k))
        self.assertEqual(brand_label("etc"), "기타")

    def test_weekly_order_is_jk_am_gj_etc(self):
        self.assertEqual(W.BRAND_ORDER, ["jk", "am", "gj", "etc"])


class _BrandFixture(_Base):
    """DEV: jk·am·기타(hc) / STG: jk / PRD: jk·gj (GJ 는 DEV·STG 에 없음)."""

    def setUp(self):
        super().setUp()
        # API
        self.api_job("jk-api-dev", THU, passed=5, failed=2,
                     steps=[("d-fail", "failure", ""), ("d-skip", "skip", "env down")])   # 장애1 Skip1 전체7
        self.api_job("am-api-dev", THU, passed=3, failed=1, steps=[("a-fail", "failure", "")])   # 장애1 전체4
        self.api_job("am-api-dev", FRI, status="success", passed=4, failed=0)                    # 전체4
        self.api_job("hc-api-dev", THU, passed=1, failed=1, steps=[("h-fail", "failure", "")])   # 기타 브랜드 장애1 전체2
        self.api_job("jk-api-stg_103", THU, status="success", passed=10, failed=0)               # STG: jk 만
        self.api_job("jk-api-prd", FRI, passed=3, failed=3,
                     steps=[("p1", "skip", "r"), ("p2", "skip", "r"), ("p3", "failure", "")])    # 장애1 Skip2 전체6
        self.api_job("gj-api-prd", FRI, passed=2, failed=1, steps=[("g-fail", "failure", "")])   # 장애1 전체3
        # UI
        self.ui_run("jk-ui-dev", THU, passed=4, failed=2, skip=1)       # 장애1 Skip1 전체6
        self.ui_run("am-ui-dev", THU, passed=2, failed=1)               # 장애1 전체3
        self.ui_run("gj-ui-prd", FRI, passed=5, failed=0)               # 통과만 → 전체5
        self.ui_run("jk-ui-prd", FRI, passed=1, failed=1)               # 장애1 전체2

    def tables(self, kind, **kw):
        resp = self.weekly(kind=kind, week=CUR.isoformat(), **kw)
        return resp, {t["env"]: t for t in resp.context["env_tables"]}

    @staticmethod
    def env_section(html, env):
        m = re.search(rf'<section class="wk-env" aria-labelledby="wk-env-{env}">(.*?)</section>', html, re.S)
        assert m, env
        return m.group(1)


class BrandSplitTests(_BrandFixture):
    def test_api_brands_per_env_order_and_absent_brands_hidden(self):
        _, t = self.tables("api")
        self.assertEqual([b["brand"] for b in t["dev"]["brands"]], ["jk", "am", "etc"])
        self.assertEqual([b["brand"] for b in t["stg"]["brands"]], ["jk"])
        self.assertEqual([b["brand"] for b in t["prd"]["brands"]], ["jk", "gj"])
        self.assertEqual([b["label"] for b in t["dev"]["brands"]], ["잡코리아", "알바몬", "기타"])

    def test_ui_brands_per_env(self):
        _, t = self.tables("ui")
        self.assertEqual([b["brand"] for b in t["dev"]["brands"]], ["jk", "am"])
        self.assertEqual([b["brand"] for b in t["prd"]["brands"]], ["jk", "gj"])   # gj 는 통과만 있어도(전체 실행>0) 표시
        self.assertEqual(t["stg"]["brands"] if "stg" in t else [], [])

    def test_gj_not_rendered_in_dev_or_stg_html(self):
        resp, _ = self.tables("api")
        html = resp.content.decode()
        self.assertNotIn("wk-brand-gj", self.env_section(html, "dev"))
        self.assertNotIn("wk-brand-gj", self.env_section(html, "stg"))
        self.assertIn("wk-brand-gj", self.env_section(html, "prd"))
        self.assertIn("wk-brand-jk", self.env_section(html, "dev"))

    def test_brand_sum_equals_env_total_every_day(self):
        for kind in ("api", "ui"):
            _, t = self.tables(kind)
            for env, tbl in t.items():
                for key in ("failure", "skip", "total", "executed"):
                    for i, d in enumerate(tbl["days"]):
                        if d["failure"] is None:
                            self.assertTrue(all(b["days"][i][key] is None for b in tbl["brands"]))
                            continue
                        self.assertEqual(sum(b["days"][i][key] for b in tbl["brands"]), d[key], (kind, env, key, d["date"]))
                    self.assertEqual(sum(b["totals"][key] for b in tbl["brands"]), tbl["totals"][key], (kind, env, key))
                self.assertEqual(sum(b["pending"] for b in tbl["brands"]), tbl["pending"], (kind, env))

    def test_env_totals_unchanged_by_brand_split(self):
        """브랜드 분리는 추가일 뿐 — 환경 합계는 brand 없이 계산한 값과 같다."""
        resp, t = self.tables("api")
        for env, tbl in t.items():
            days, totals, pend = W.weekly_table("api", CUR, SAT, env)
            self.assertEqual(tbl["totals"], totals)
            self.assertEqual(tbl["pending"], pend)
        self.assertEqual(sum(tbl["totals"]["failure"] for tbl in t.values()), resp.context["totals"]["failure"])

    def test_brand_numbers(self):
        _, t = self.tables("api")
        jk = t["dev"]["brands"][0]
        self.assertEqual((jk["totals"]["failure"], jk["totals"]["skip"], jk["totals"]["executed"]), (1, 1, 7))
        am = t["dev"]["brands"][1]
        self.assertEqual((am["totals"]["failure"], am["totals"]["skip"], am["totals"]["executed"]), (1, 0, 8))
        self.assertEqual(am["days"][1]["executed"], 4)    # 금요일 성공 Job

    def test_brand_headings_are_text_with_scope_and_title(self):
        resp, _ = self.tables("api")
        html = resp.content.decode()
        dev = self.env_section(html, "dev")
        self.assertIn('<th scope="rowgroup"', dev)
        self.assertRegex(dev, r'<span class="wk-brand-chip wk-brand-jk" title="잡코리아">JK</span>')
        self.assertRegex(dev, r'title="알바몬">AM</span>')
        self.assertIn('scope="row" class="wk-sub"', dev)
        # 환경 합계 행(들여쓰기 없는 th)도 유지
        self.assertIn('<th scope="row" style=', dev)

    def test_no_data_week_has_no_brand_rows(self):
        resp = self.weekly(kind="api", week=(CUR - timedelta(days=28)).isoformat())
        self.assertNotContains(resp, 'class="wk-brand-chip')
        for t in resp.context["env_tables"]:
            self.assertEqual(t["brands"], [])

    def test_future_week_untouched(self):
        resp = self.weekly(kind="api", week=NEXT.isoformat())
        self.assertEqual(resp.context["env_tables"], [])
        self.assertNotContains(resp, 'class="wk-brand-chip')

    def test_past_week_and_current_week_in_progress(self):
        self.api_job("gj-api-stg", PREV, passed=1, failed=1, steps=[("z", "failure", "")])
        resp = self.weekly(kind="api", week=PREV.isoformat())
        t = {x["env"]: x for x in resp.context["env_tables"]}
        self.assertEqual([b["brand"] for b in t["stg"]["brands"]], ["gj"])
        self.assertEqual(t["dev"]["brands"], [])
        # 현재 주(오늘=토) — 일~수는 «–»
        _, cur = self.tables("api")
        self.assertIsNone(cur["dev"]["brands"][0]["days"][-1]["failure"])

    def test_pending_shown_per_brand(self):
        self.api_job("am-api-dev", THU, passed=0, failed=2, steps=[("a-p1", "", ""), ("a-p2", "", "")])   # 판정 전 → 대기 2
        resp, t = self.tables("api")
        pend = {b["brand"]: b["pending"] for b in t["dev"]["brands"]}
        self.assertEqual(pend["am"], 2)
        self.assertEqual(pend["jk"], 0)
        self.assertEqual(sum(pend.values()), t["dev"]["pending"])
        self.assertIn("판정 대기 2", self.env_section(resp.content.decode(), "dev"))


class BrandDrilldownTests(_BrandFixture):
    def test_links_carry_env_and_brand(self):
        _, t = self.tables("api")
        jk = t["dev"]["brands"][0]
        q = _qs_of(jk["totals"]["failure_url"])
        self.assertEqual((q["env"], q["brand"], q["type"]), ("dev", "jk", "failure"))
        day = _qs_of(jk["days"][0]["skip_url"])
        self.assertEqual((day["env"], day["brand"], day["day"]), ("dev", "jk", THU.isoformat()))
        # 환경 합계 링크에는 brand 없음
        self.assertNotIn("brand", _qs_of(t["dev"]["totals"]["failure_url"]))

    def _items(self, kind, **params):
        resp = self.items(kind=kind, week=CUR.isoformat(), **params)
        return resp, resp.context["counts"], resp.context["rows"]

    def test_items_filter_by_brand_api(self):
        _, counts, rows = self._items("api", env="dev", brand="am")
        self.assertEqual(counts, {"failure": 1, "skip": 0, "total": 1})
        self.assertTrue(rows and all(r["suite_name"].startswith("am-") for r in rows))
        _, counts, _ = self._items("api", env="dev", brand="etc")
        self.assertEqual(counts["total"], 1)
        _, counts, _ = self._items("api", env="dev")
        self.assertEqual(counts["total"], 1 + 1 + 1 + 1)   # jk 장애+skip, am, hc

    def test_items_filter_by_brand_ui(self):
        _, counts, rows = self._items("ui", env="dev", brand="jk")
        self.assertEqual(counts, {"failure": 1, "skip": 1, "total": 2})
        self.assertTrue(all(r["suite_name"].startswith("jk-") for r in rows))
        _, counts, _ = self._items("ui", env="prd", brand="gj")
        self.assertEqual(counts["total"], 0)

    def test_items_count_equals_table_cell(self):
        _, t = self.tables("api")
        for b in t["prd"]["brands"]:
            _, counts, _ = self._items("api", env="prd", brand=b["brand"])
            self.assertEqual(counts["failure"], b["totals"]["failure"])
            self.assertEqual(counts["skip"], b["totals"]["skip"])

    def test_invalid_brand_ignored(self):
        _, all_counts, _ = self._items("api", env="dev")
        for bad in ("zz", "JK", "../x", "jk,am", ""):
            resp, counts, _ = self._items("api", env="dev", brand=bad)
            self.assertEqual(counts, all_counts, bad)
            self.assertEqual(resp.context["brand"], "")

    def test_brand_without_env_and_title_and_links_keep_brand(self):
        resp, counts, _ = self._items("api", brand="gj")
        self.assertEqual(counts["total"], 1)
        self.assertIn("게임잡", resp.context["title"])
        html = resp.content.decode()
        self.assertIn("&brand=gj", html)   # 필터 링크가 brand 유지

    def test_pagination_keeps_brand(self):
        for i in range(55):
            self.api_job("jk-api-dev", THU, status="failure")   # 통계 없음 FAILURE → 장애 1건씩
        resp = self.items(kind="api", week=CUR.isoformat(), env="dev", brand="jk", page=1)
        self.assertEqual(resp.context["counts"]["total"], 57)
        self.assertRegex(resp.content.decode(), r"brand=jk[^\"]*&page=2")
