"""Weekly 지표 — 환경별 표(DEV/STG/PRD/기타) + «장애/전체 실행» 분모 + (B) AI 분석 코멘트.

규약은 ``apps/dashboard/tests.py`` 의 Weekly 섹션을 따른다: 현재 시각은 ``django.utils.timezone.now`` mock 으로
고정하고(2026-12-12 토 14:00 KST → 현재 주 = 12/10(목)~12/16(수)), Run 시각은 UTC 로 저장해 KST 경계를 검증한다.
외부 호출(claude/Slack)은 하지 않는다 — AI 쪽은 ``subprocess.run``/``Popen`` 을 mock 한다.
"""
import re
from datetime import date, datetime, timedelta, timezone as _dt_utc
from unittest import mock
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.dashboard import weekly as W
from apps.suites.brands import ENV_ETC, env_label, env_of, valid_env
from apps.suites.models import (
    JobRunFailedStep, JobRunStepStat, TapCaseTriage, TapRun, TapSuite,
    TestSuite, TestSuiteJob, TestSuiteJobRun, TestSuiteRun,
)

_KST = ZoneInfo("Asia/Seoul")


def _kst(y, m, d, h=0, mi=0, s=0):
    """KST 벽시계 시각 → UTC aware datetime (DB 저장 형태)."""
    return datetime(y, m, d, h, mi, s, tzinfo=_KST).astimezone(_dt_utc.utc)


NOW_SAT = _kst(2026, 12, 12, 14)        # 현재 주 = 12/10(목) ~ 12/16(수), 오늘 = 12/12
CUR = date(2026, 12, 10)
PREV = date(2026, 12, 3)
NEXT = date(2026, 12, 17)
THU, FRI, SAT = date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 12)


def _at(d, h=10):
    return _kst(d.year, d.month, d.day, h)


# ===========================================================================
# A-1. brands.env_of / valid_env / env_label
# ===========================================================================

class EnvOfTests(SimpleTestCase):
    def test_env_token_from_suite_name(self):
        cases = {
            "jk-mapp-regression-api-dev": "dev",
            "jk-mapp-regression-api-stg": "stg",
            "jk-mapp-regression-api-prd": "prd",
            "am_web_prd_smoke": "prd",          # 구분자 _ 도 토큰 경계
            "dev-only": "dev",                  # 맨 앞 토큰
        }
        for name, want in cases.items():
            self.assertEqual(env_of(name), want, name)

    def test_trailing_number_suffix_does_not_hide_env(self):
        self.assertEqual(env_of("jk-mapp-regression-api-stg_103"), "stg")
        self.assertEqual(env_of("jk-mapp-regression-api-dev_7"), "dev")
        self.assertEqual(env_of("jk-mapp-regression-api-prd2"), "prd")

    def test_case_insensitive(self):
        self.assertEqual(env_of("JK-API-PRD"), "prd")
        self.assertEqual(env_of("Jk-Api-Stg_12"), "stg")
        self.assertEqual(env_of("JK-DEV-API"), "dev")

    def test_no_env_token_is_etc(self):
        for name in ("jk-smoke", "jk-mapp-regression-api", "", None, "device-check", "jk-develop", "jkdev",
                     "jk-api-prod", "adev-x"):
            self.assertEqual(env_of(name), ENV_ETC, repr(name))

    def test_valid_env_accepts_known_keys_including_etc(self):
        for key in ("dev", "stg", "prd", "etc"):
            self.assertEqual(valid_env(key), key)

    def test_valid_env_rejects_unknown_to_all(self):
        for key in ("", "DEV", "all", "prod", "xx", " dev"):
            self.assertEqual(valid_env(key), "", repr(key))

    def test_env_label(self):
        self.assertEqual(env_label("dev"), "DEV")
        self.assertEqual(env_label("stg"), "STG")
        self.assertEqual(env_label("prd"), "PRD")
        self.assertEqual(env_label("etc"), "기타")
        self.assertEqual(env_label(""), "")
        self.assertEqual(env_label("zzz"), "")


# ===========================================================================
# 공통 픽스처 — 모델 직접 생성(콘솔 파서 의존 없음)
# ===========================================================================

class _Base(TestCase):
    role = "qpe_ops"

    def setUp(self):
        U = get_user_model()
        self.user = U.objects.create_user(f"wkenv_{self.role}", password="pw", role=self.role)
        self.client.force_login(self.user)
        self.n = 0
        self.tap_n = 0
        self._sid = 7000
        self._suites = {}
        self._tsuites = {}

    # -- 요청 ---------------------------------------------------------------
    def get(self, name="dashboard:weekly", now=NOW_SAT, **params):
        with mock.patch("django.utils.timezone.now", return_value=now):
            return self.client.get(reverse(name), params)

    def weekly(self, now=NOW_SAT, **params):
        resp = self.get("dashboard:weekly", now=now, **params)
        self.assertEqual(resp.status_code, 200)
        return resp

    def items(self, now=NOW_SAT, **params):
        resp = self.get("dashboard:weekly_items", now=now, **params)
        self.assertEqual(resp.status_code, 200)
        return resp

    # -- API ----------------------------------------------------------------
    def suite(self, name):
        if name not in self._suites:
            self._suites[name] = TestSuite.objects.create(name=name, jenkins_folder_path=f"w/{name}")
        return self._suites[name]

    def api_job(self, suite_name, day, *, status="failure", passed=None, failed=None, steps=(),
                verdict="", hour=10, run_status="completed"):
        """steps = [(name, verdict, reason)]. passed/failed 가 주어지면 JobRunStepStat 생성(없으면 «통계 없음» Job)."""
        self.n += 1
        suite = self.suite(suite_name)
        when = _at(day, hour)
        run = TestSuiteRun.objects.create(
            suite=suite, status=run_status, started_at=when,
            completed_at=when if run_status == "completed" else None)
        job = TestSuiteJob.objects.create(suite=suite, job_name=f"j{self.n}", job_full_path=f"w/{suite_name}/j{self.n}")
        jr = TestSuiteJobRun.objects.create(suite_run=run, job=job, status=status, verdict=verdict)
        if passed is not None or failed is not None:
            JobRunStepStat.objects.create(job_run=jr, passed=passed or 0, failed=failed or 0)
        for i, (name, v, reason) in enumerate(steps):
            JobRunFailedStep.objects.create(job_run=jr, seq=i, name=name, verdict=v, reason=reason)
        return jr

    # -- UI -----------------------------------------------------------------
    def tsuite(self, name):
        if name not in self._tsuites:
            self.tap_n += 1
            self._tsuites[name] = TapSuite.objects.create(tap_id=9300 + self.tap_n, name=name, case_count=10)
        return self._tsuites[name]

    def ui_run(self, suite_name, day, *, passed=0, failed=0, skip=0, status="completed", hour=10, retry_of=None):
        """TapRun 1건. 실패 케이스 id 1001.. 중 앞에서 ``skip`` 건을 Skip 판정."""
        self._sid += 1
        when = _at(day, hour)
        run = TapRun.objects.create(
            tap_suite=self.tsuite(suite_name), session_id=self._sid, status=status,
            total_cases=passed + failed, passed=passed, failed=failed, started_at=when, finished_at=when)
        for i in range(skip):
            TapCaseTriage.objects.create(run=run, case_id=1001 + i, case_title=f"skip{i}", verdict="skip", reason="r")
        if retry_of is not None:
            TapRun.objects.filter(pk=run.pk).update(retry_origin=retry_of)
        return run


def _day_map(days):
    return {d["date"]: d for d in days}


def _qs_of(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


# ===========================================================================
# A-2. API — weekly_overview / weekly_table(env) / pass_counts / executed
# ===========================================================================

class ApiEnvTableTests(_Base):
    def setUp(self):
        super().setUp()
        # THU
        self.api_job("jk-api-dev", THU, passed=5, failed=2,
                     steps=[("d-fail", "failure", ""), ("d-skip", "skip", "env down")])          # 장애1 Skip1 통과5 → 전체 7
        self.api_job("jk-api-stg_103", THU, status="success", passed=10, failed=0)               # 전체 10
        self.api_job("jk-api-stg_103", THU, status="failure")                                    # 통계 없음 FAILURE → 장애1(대기)
        self.api_job("jk-api-stg_103", THU, status="success")                                    # 통계 없음 성공 → 전체 +1
        self.api_job("jk-api-stg_103", THU, status="aborted")                                    # 미분류 ABORTED → 어디에도 안 셈
        self.api_job("jk-smoke", THU, passed=0, failed=1, steps=[("e-fail", "failure", "")])     # 환경 토큰 없음 → 기타
        # FRI
        self.api_job("JK-API-PRD", FRI, passed=3, failed=3,
                     steps=[("p1", "skip", "r"), ("p2", "skip", "r"), ("p3", "failure", "")])    # 장애1 Skip2 통과3 → 전체 6
        # 집계 제외: 진행 중 Suite Run
        self.api_job("jk-api-dev", FRI, passed=1, failed=1, steps=[("x", "failure", "")], run_status="running")

    def overview(self, start=CUR, today=SAT):
        return W.weekly_overview("api", start, today)

    def test_three_env_tables_plus_etc_when_present(self):
        (_, _, _), tables = self.overview()
        self.assertEqual([t["env"] for t in tables], ["dev", "stg", "prd", "etc"])
        self.assertEqual([t["label"] for t in tables], ["DEV", "STG", "PRD", "기타"])

    def test_env_sums_equal_overall_for_each_day_and_totals(self):
        (days, totals, pending), tables = self.overview()
        for key in ("failure", "skip", "total", "executed"):
            for i, d in enumerate(days):
                if d["failure"] is None:     # 미래 일자
                    self.assertTrue(all(t["days"][i][key] is None for t in tables))
                    continue
                self.assertEqual(sum(t["days"][i][key] for t in tables), d[key], (key, d["date"]))
            self.assertEqual(sum(t["totals"][key] for t in tables), totals[key], key)
        self.assertEqual(sum(t["pending"] for t in tables), pending)

    def test_per_env_numbers(self):
        (days, totals, pending), tables = self.overview()
        by = {t["env"]: t for t in tables}
        dev, stg, prd, etc = by["dev"], by["stg"], by["prd"], by["etc"]
        self.assertEqual((dev["totals"]["failure"], dev["totals"]["skip"], dev["totals"]["executed"]), (1, 1, 7))
        self.assertEqual((stg["totals"]["failure"], stg["totals"]["skip"], stg["totals"]["executed"]), (1, 0, 12))
        self.assertEqual((prd["totals"]["failure"], prd["totals"]["skip"], prd["totals"]["executed"]), (1, 2, 6))
        self.assertEqual((etc["totals"]["failure"], etc["totals"]["skip"], etc["totals"]["executed"]), (1, 0, 1))
        self.assertEqual((stg["pending"], dev["pending"]), (1, 0))      # dev 장애는 확정(failure) 판정 → 대기 0
        self.assertEqual((totals["failure"], totals["skip"], totals["executed"]), (4, 3, 26))

    def test_executed_is_pass_plus_failure_plus_skip(self):
        (days, totals, _), _t = self.overview()
        dm = _day_map(days)
        # THU: 통과 5 + 10 + 1(통계 없음 성공 1건) + 0 = 16, 장애 3, Skip 1 → 20
        self.assertEqual(dm[THU]["executed"], 16 + dm[THU]["failure"] + dm[THU]["skip"])
        self.assertEqual(dm[THU]["executed"], 20)
        self.assertEqual(dm[FRI]["executed"], 6)
        self.assertEqual(dm[SAT]["executed"], 0)     # 오늘인데 데이터 없음 → 0 (None 아님)

    def test_pass_counts_api_definition(self):
        lo, hi = W.week_bounds(CUR)
        rows = W.pass_counts("api", lo, hi)
        total = sum(n for _d, _s, n in rows)
        self.assertEqual(total, 5 + 10 + 1 + 0 + 3)      # 통계 있음 성공/실패 통과 합 + 통계 없음 성공 1건. ABORTED·진행 중 제외
        stg = sum(n for _d, name, n in rows if name == "jk-api-stg_103")
        self.assertEqual(stg, 11)

    def test_aborted_with_stat_does_not_count_pass(self):
        self.api_job("jk-api-dev", THU, status="aborted", passed=9, failed=0)
        lo, hi = W.week_bounds(CUR)
        dev = sum(n for _d, name, n in W.pass_counts("api", lo, hi) if name == "jk-api-dev")
        self.assertEqual(dev, 5)      # ABORTED(통계 있어도)는 «통계 없음/ABORTED» 갈래 → SUCCESS 만 1건씩, 이 Job 은 0

    def test_running_suite_run_excluded(self):
        (days, _t, _p), tables = self.overview()
        dev = next(t for t in tables if t["env"] == "dev")
        self.assertEqual(_day_map(dev["days"])[FRI]["failure"], 0)
        self.assertEqual(_day_map(dev["days"])[FRI]["executed"], 0)

    def test_weekly_table_env_arg_matches_overview(self):
        _o, tables = self.overview()
        for t in tables:
            days, totals, pending = W.weekly_table("api", CUR, SAT, t["env"])
            self.assertEqual(totals, t["totals"], t["env"])
            self.assertEqual(pending, t["pending"], t["env"])
            self.assertEqual([d["executed"] for d in days], [d["executed"] for d in t["days"]], t["env"])

    def test_etc_table_hidden_without_unmatched_suite(self):
        TestSuiteJobRun.objects.filter(job__suite__name="jk-smoke").delete()
        (_d, _t, _p), tables = self.overview()
        self.assertEqual([t["env"] for t in tables], ["dev", "stg", "prd"])

    def test_etc_table_shown_when_unmatched_suite_has_only_passes(self):
        """기타 표는 장애·Skip·판정 대기가 0 이어도 전체 실행(executed)이 있으면 노출 — 환경 표 합 == 전체 executed."""
        TestSuiteJobRun.objects.filter(job__suite__name="jk-smoke").delete()
        self.api_job("jk-clean", THU, status="success", passed=4, failed=0)
        (_d, totals, _p), tables = self.overview()
        self.assertEqual([t["env"] for t in tables], ["dev", "stg", "prd", "etc"])
        etc = tables[-1]
        self.assertEqual((etc["totals"]["failure"], etc["totals"]["skip"], etc["totals"]["executed"], etc["pending"]),
                         (0, 0, 4, 0))
        self.assertEqual(totals["executed"], sum(t["totals"]["executed"] for t in tables))

    def test_future_week_has_none_everywhere(self):
        (days, totals, pending), tables = self.overview(start=NEXT)
        self.assertTrue(all(d["executed"] is None and d["failure"] is None for d in days))
        self.assertIsNone(totals["executed"])
        self.assertEqual(pending, 0)
        for t in tables:
            self.assertTrue(all(d["executed"] is None for d in t["days"]))
            self.assertIsNone(t["totals"]["executed"])
        self.assertNotIn("etc", [t["env"] for t in tables])

    def test_future_days_in_current_week_executed_none(self):
        (days, _t, _p), tables = self.overview()
        dm = _day_map(days)
        self.assertIsNone(dm[date(2026, 12, 13)]["executed"])
        self.assertEqual(dm[THU]["state"], "past")
        self.assertEqual(dm[SAT]["state"], "today")
        for t in tables:
            self.assertIsNone(_day_map(t["days"])[date(2026, 12, 16)]["executed"])

    def test_all_env_tables_have_seven_days_and_zero_not_none_for_past(self):
        _o, tables = self.overview()
        prd = next(t for t in tables if t["env"] == "prd")
        self.assertEqual(len(prd["days"]), 7)
        self.assertEqual(_day_map(prd["days"])[THU]["failure"], 0)
        self.assertEqual(_day_map(prd["days"])[THU]["executed"], 0)

    # -- 링크 ---------------------------------------------------------------
    def test_links_carry_env_and_overall_links_do_not(self):
        (days, totals, _p), tables = self.overview()
        for t in tables:
            for d in t["days"]:
                for key in ("failure_url", "skip_url"):
                    if d.get(key):
                        q = _qs_of(d[key])
                        self.assertEqual(q["env"], t["env"])
                        self.assertEqual(q["kind"], "api")
                        self.assertEqual(q["week"], CUR.isoformat())
                        self.assertEqual(q["day"], d["date"].isoformat())
            for key in ("failure_url", "skip_url", "total_url"):
                if t["totals"][key]:
                    self.assertEqual(_qs_of(t["totals"][key])["env"], t["env"])
        for d in days:
            for key in ("failure_url", "skip_url"):
                if d.get(key):
                    self.assertNotIn("env", _qs_of(d[key]))
        for key in ("failure_url", "skip_url", "total_url"):
            if totals[key]:
                self.assertNotIn("env", _qs_of(totals[key]))

    def test_no_link_for_zero_cells(self):
        _o, tables = self.overview()
        prd = next(t for t in tables if t["env"] == "prd")
        d = _day_map(prd["days"])[THU]
        self.assertEqual((d["failure"], d["skip"]), (0, 0))
        self.assertIsNone(d["failure_url"])
        self.assertIsNone(d["skip_url"])

    def test_items_url_env_param(self):
        self.assertEqual(_qs_of(W.items_url("api", CUR, "failure", THU, "stg")),
                         {"kind": "api", "week": "2026-12-10", "type": "failure", "day": "2026-12-10", "env": "stg"})
        self.assertNotIn("env", _qs_of(W.items_url("api", CUR, "skip")))
        self.assertNotIn("day", _qs_of(W.items_url("ui", CUR, "all", None, "etc")))

    def test_weekly_url_and_week_context_keep_env(self):
        self.assertEqual(_qs_of(W.weekly_url("api", CUR, "prd"))["env"], "prd")
        wk = W.week_context("api", CUR, SAT, "dev")
        for key in ("prev_url", "next_url", "current_url"):
            if wk[key]:
                self.assertEqual(_qs_of(wk[key])["env"], "dev")

    # -- api_rows(env) ------------------------------------------------------
    def test_api_rows_env_filter(self):
        lo, hi = W.week_bounds(CUR)
        all_rows = W.api_rows(lo, hi)
        for key in ("dev", "stg", "prd", "etc"):
            rows = W.api_rows(lo, hi, key)
            self.assertTrue(rows, key)
            self.assertTrue(all(env_of(r["suite_name"]) == key for r in rows), key)
        self.assertEqual(sum(len(W.api_rows(lo, hi, k)) for k in ("dev", "stg", "prd", "etc")), len(all_rows))


# ===========================================================================
# A-3. UI — _ui_run_values(env) / pass_counts(ui) / executed
# ===========================================================================

class UiEnvTableTests(_Base):
    def setUp(self):
        super().setUp()
        self.ui_run("jk-ui-dev", THU, passed=8, failed=3, skip=1)       # 장애2 Skip1 통과8 → 전체 11
        self.ui_run("jk-ui-dev", THU, passed=4, failed=0, hour=11)      # 실패 없는 run → 전체 +4
        first = self.ui_run("jk-ui-stg_5", FRI, passed=9, failed=9)      # 재시도됨 → 제외
        self.ui_run("jk-ui-stg_5", FRI, passed=2, failed=1, hour=11, retry_of=first)   # 최종 시도: 장애1 → 전체 3
        self.ui_run("jk-ui-stg_5", FRI, passed=50, failed=50, status="running", hour=12)  # 진행 중 → 제외
        self.ui_run("jk-ui-smoke", THU, passed=1, failed=1)            # 기타: 장애1 전체 2

    def overview(self, start=CUR):
        return W.weekly_overview("ui", start, SAT)

    def test_env_tables_and_sums(self):
        (days, totals, pending), tables = self.overview()
        self.assertEqual([t["env"] for t in tables], ["dev", "stg", "prd", "etc"])
        for key in ("failure", "skip", "total", "executed"):
            self.assertEqual(sum(t["totals"][key] for t in tables), totals[key], key)
        for i, d in enumerate(days):
            if d["failure"] is None:
                continue
            for key in ("failure", "skip", "executed"):
                self.assertEqual(sum(t["days"][i][key] for t in tables), d[key], (key, d["date"]))
        self.assertEqual(sum(t["pending"] for t in tables), pending)

    def test_numbers(self):
        (_d, totals, _p), tables = self.overview()
        by = {t["env"]: t["totals"] for t in tables}
        self.assertEqual((by["dev"]["failure"], by["dev"]["skip"], by["dev"]["executed"]), (2, 1, 15))
        self.assertEqual((by["stg"]["failure"], by["stg"]["skip"], by["stg"]["executed"]), (1, 0, 3))
        self.assertEqual((by["prd"]["failure"], by["prd"]["skip"], by["prd"]["executed"]), (0, 0, 0))
        self.assertEqual((by["etc"]["failure"], by["etc"]["executed"]), (1, 2))
        self.assertEqual((totals["failure"], totals["skip"], totals["executed"]), (4, 1, 15 + 3 + 2))

    def test_pass_counts_ui_sums_passed_of_completed_final_runs(self):
        lo, hi = W.week_bounds(CUR)
        rows = W.pass_counts("ui", lo, hi)
        self.assertEqual(sum(n for _d, _s, n in rows), 8 + 4 + 2 + 1)   # 재시도 이전·진행 중 제외, 실패 없는 run 포함
        self.assertEqual(sum(n for _d, s, n in rows if s == "jk-ui-dev"), 12)

    def test_ui_run_values_env_filter(self):
        lo, hi = W.week_bounds(CUR)
        every = W._ui_run_values(lo, hi)
        self.assertEqual({r["tap_suite__name"] for r in every}, {"jk-ui-dev", "jk-ui-stg_5", "jk-ui-smoke"})
        self.assertEqual([r["tap_suite__name"] for r in W._ui_run_values(lo, hi, "dev")], ["jk-ui-dev"])
        self.assertEqual([r["tap_suite__name"] for r in W._ui_run_values(lo, hi, "stg")], ["jk-ui-stg_5"])
        self.assertEqual(W._ui_run_values(lo, hi, "prd"), [])
        self.assertEqual([r["tap_suite__name"] for r in W._ui_run_values(lo, hi, "etc")], ["jk-ui-smoke"])

    def test_links_carry_env(self):
        _o, tables = self.overview()
        dev = next(t for t in tables if t["env"] == "dev")
        self.assertEqual(_qs_of(dev["totals"]["failure_url"]), {
            "kind": "ui", "week": "2026-12-10", "type": "failure", "env": "dev"})
        self.assertEqual(_qs_of(_day_map(dev["days"])[THU]["skip_url"])["env"], "dev")

    def test_future_week_none(self):
        _o, tables = self.overview(NEXT)
        self.assertTrue(all(t["totals"]["executed"] is None for t in tables))


# ===========================================================================
# A-4. 뷰 — weekly 컨텍스트/템플릿, weekly_items ?env=
# ===========================================================================

class WeeklyEnvViewTests(_Base):
    def setUp(self):
        super().setUp()
        self.api_job("jk-api-dev", THU, passed=5, failed=2,
                     steps=[("d-fail", "failure", ""), ("d-skip", "skip", "env down")])
        self.api_job("jk-api-stg_103", THU, status="success", passed=10, failed=0)
        self.api_job("jk-smoke", THU, passed=0, failed=1, steps=[("e-fail", "failure", "")])

    @staticmethod
    def section(html, env):
        m = re.search(rf'<section class="wk-env" aria-labelledby="wk-env-{env}">(.*?)</section>', html, re.S)
        assert m, f"{env} 섹션 없음"
        return m.group(1)

    def test_context_env_tables_match_totals(self):
        resp = self.weekly(kind="api", week=CUR.isoformat())
        tables = resp.context["env_tables"]
        self.assertEqual([t["env"] for t in tables], ["dev", "stg", "prd", "etc"])
        self.assertEqual(sum(t["totals"]["failure"] for t in tables), resp.context["totals"]["failure"])
        self.assertEqual(sum(t["totals"]["skip"] for t in tables), resp.context["totals"]["skip"])
        self.assertEqual(sum(t["totals"]["executed"] for t in tables), resp.context["totals"]["executed"])

    def test_etc_table_absent_without_unmatched_suite(self):
        TestSuiteJobRun.objects.filter(job__suite__name="jk-smoke").delete()
        resp = self.weekly(kind="api", week=CUR.isoformat())
        self.assertEqual([t["env"] for t in resp.context["env_tables"]], ["dev", "stg", "prd"])
        self.assertNotContains(resp, 'aria-labelledby="wk-env-etc"')

    def test_future_week_has_no_env_tables(self):
        resp = self.weekly(kind="api", week=NEXT.isoformat())
        self.assertEqual(resp.context["env_tables"], [])
        self.assertNotContains(resp, 'class="wk-env"')

    def test_viewer_can_open(self):
        viewer = get_user_model().objects.create_user("wkenv_viewer", password="pw", role="viewer")
        self.client.force_login(viewer)
        resp = self.weekly(kind="api", week=CUR.isoformat())
        self.assertEqual(len(resp.context["env_tables"]), 4)

    def test_template_renders_executed_denominator_and_fail_only_is_fail_class(self):
        html = self.weekly(kind="api", week=CUR.isoformat()).content.decode()
        dev = self.section(html, "dev")
        # 장애 1 / 전체 7 — 장애 링크는 is-fail
        self.assertRegex(dev, r'<a class="wk-num is-fail" href="[^"]*type=failure[^"]*env=dev[^"]*">1</a>'
                              r'<span class="wk-of">/7</span>')
        # Skip 링크는 is-fail 이 아니다 (type=skip 링크에 is-fail 없음)
        skip_links = re.findall(r'<a class="([^"]*)" href="([^"]*type=skip[^"]*)"', dev)
        self.assertTrue(skip_links)
        self.assertTrue(all("is-fail" not in cls for cls, _h in skip_links))
        fail_links = re.findall(r'<a class="([^"]*)" href="([^"]*)"', dev)
        for cls, href in fail_links:
            self.assertEqual("is-fail" in cls, "type=failure" in href, (cls, href))

    def test_template_zero_failure_with_executed_has_no_link_but_denominator(self):
        html = self.weekly(kind="api", week=CUR.isoformat()).content.decode()
        stg = self.section(html, "stg")
        self.assertNotIn("<a ", stg)             # STG 는 장애·Skip 0 → 링크 없음
        self.assertIn('<span class="wk-zero">0</span><span class="wk-of">/10</span>', stg)

    def test_template_zero_executed_hides_denominator(self):
        html = self.weekly(kind="api", week=CUR.isoformat()).content.decode()
        prd = self.section(html, "prd")
        self.assertNotIn("wk-of", prd)
        self.assertNotIn("<a ", prd)
        self.assertIn('<span class="wk-zero">0</span>', prd)

    def test_template_future_days_show_dash_not_denominator(self):
        html = self.weekly(kind="api", week=CUR.isoformat()).content.decode()
        dev = self.section(html, "dev")
        self.assertIn('<span class="wk-na">–</span>', dev)     # 오늘(토) 이후 칸

    def test_template_header_summary_per_env(self):
        html = self.weekly(kind="api", week=CUR.isoformat()).content.decode()
        self.assertRegex(html, r'wk-env-chip wk-env-dev">DEV</span>')
        self.assertRegex(self.section(html, "dev"), r"<table")
        self.assertIn("전체 합계", html)                      # 환경 표에 «기타» 가 있으면 «전체 합계»
        self.assertNotIn("전체(DEV+STG+PRD) 합계", html)

    # -- weekly_items -------------------------------------------------------
    def test_items_env_filters_api_rows_counts_and_title(self):
        resp = self.items(kind="api", week=CUR.isoformat(), env="dev")
        self.assertEqual(resp.context["env"], "dev")
        self.assertEqual(resp.context["env_label"], "DEV")
        self.assertEqual(resp.context["counts"], {"failure": 1, "skip": 1, "total": 2})
        self.assertTrue(all(env_of(r["suite_name"]) == "dev" for r in resp.context["rows"]))
        self.assertIn("DEV", resp.context["title"])
        self.assertEqual(self.items(kind="api", week=CUR.isoformat(), env="etc").context["counts"]["total"], 1)
        self.assertEqual(self.items(kind="api", week=CUR.isoformat(), env="prd").context["counts"]["total"], 0)

    def test_items_invalid_env_means_all(self):
        for bad in ("xx", "DEV", "prod", "<script>"):
            resp = self.items(kind="api", week=CUR.isoformat(), env=bad)
            self.assertEqual(resp.context["env"], "", bad)
            self.assertEqual(resp.context["counts"]["total"], 3, bad)

    def test_items_without_env_is_all(self):
        resp = self.items(kind="api", week=CUR.isoformat())
        self.assertEqual(resp.context["env"], "")
        self.assertEqual(resp.context["counts"], {"failure": 2, "skip": 1, "total": 3})

    def test_items_day_and_env_combined(self):
        resp = self.items(kind="api", week=CUR.isoformat(), env="dev", day=FRI.isoformat())
        self.assertEqual(resp.context["counts"]["total"], 0)

    def test_items_env_kept_in_filters_and_pagination(self):
        for i in range(55):
            self.api_job("jk-api-prd", THU, passed=0, failed=1, steps=[(f"s{i}", "failure", "")])
        self.api_job("jk-api-dev", THU, passed=0, failed=1, steps=[("other-env", "failure", "")])
        resp = self.items(kind="api", week=CUR.isoformat(), type="failure", env="prd", page=2)
        self.assertEqual(len(resp.context["rows"]), 5)
        self.assertEqual(resp.context["counts"]["total"], 55)
        self.assertIn("env=prd", resp.context["pg"]["qs"])
        self.assertTrue(all(env_of(r["suite_name"]) == "prd" for r in resp.context["rows"]))
        html = resp.content.decode()
        self.assertIn("&env=prd", html)        # 유형 필터/페이저 링크가 env 유지
        self.assertNotIn("&env=dev", html)

    def test_items_future_week_empty(self):
        resp = self.items(kind="api", week=NEXT.isoformat(), env="dev")
        self.assertEqual(resp.context["rows"], [])
        self.assertEqual(resp.context["counts"]["total"], 0)

    def test_items_ui_env_filter_and_pagination(self):
        self.ui_run("jk-ui-dev", THU, passed=1, failed=60)
        self.ui_run("jk-ui-stg", THU, passed=1, failed=3, hour=11)
        resp = self.items(kind="ui", week=CUR.isoformat(), env="dev", page=2)
        self.assertEqual(resp.context["counts"]["total"], 60)
        self.assertEqual(len(resp.context["rows"]), 10)
        self.assertTrue(all(r["suite_name"] == "jk-ui-dev" for r in resp.context["rows"]))
        self.assertIn("env=dev", resp.context["pg"]["qs"])
        resp = self.items(kind="ui", week=CUR.isoformat(), env="stg")
        self.assertEqual(resp.context["counts"]["total"], 3)
        self.assertEqual(self.items(kind="ui", week=CUR.isoformat(), env="bogus").context["counts"]["total"], 63)

    def test_items_functions_env_arg_direct(self):
        counts, rows, _pg = W.api_items(CUR, None, "all", lambda n: ({"total": n}, 0, 50), "stg")
        self.assertEqual((counts["total"], rows), (0, []))
        counts, rows, _pg = W.api_items(CUR, None, "all", lambda n: ({"total": n}, 0, 50), "dev")
        self.assertEqual(counts["total"], 2)
        self.assertEqual({r["suite_name"] for r in rows}, {"jk-api-dev"})


# ===========================================================================
# B. Weekly AI 분석 코멘트 — apps/dashboard/weekly_ai.py · models.WeeklyAiComment ·
#    management/commands/weekly_ai_comment.py · sweep_reliability 훅 · views.weekly(ai_comment)
#
# 실제 ``claude``/프로세스는 절대 띄우지 않는다 — ``subprocess.run``/``Popen`` 은 setUp 에서 «호출되면 실패» 로 mock 하고
# 필요한 테스트만 반환값을 지정한다. claude 작업 디렉터리는 WEEKLY_AI_WORKDIR(홈 아래 임시 폴더)로 돌린다.
# ===========================================================================

import io
import json
import os
import subprocess
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction

from apps.dashboard import weekly_ai as ai
from apps.dashboard.models import WeeklyAiComment

THU_FIRST = date(2026, 12, 10)               # WEEKLY_AI_FIRST_WEEK 기본값 — 첫 생성 대상 주차
DEC1 = date(2026, 12, 3)                     # 12월 1주차 — 소급 금지 대상
AFTER_FIRST = _kst(2026, 12, 17, 0, 30)      # 12/10 주차 마감 직후
XSS = "<script>alert(1)</script>"
XSS_ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"
FAKE_SLACK = "xoxb-FAKE-TEST-VALUE-0001"     # 테스트용 가짜 값(실제 비밀 아님)


def _clean_env():
    """AI 설정 환경변수를 비운 상태의 patch.dict (각 테스트가 필요한 값만 추가)."""
    return {k: "" for k in ("WEEKLY_AI_ENABLED", "WEEKLY_AI_MODEL", "WEEKLY_AI_EFFORT", "WEEKLY_AI_TIMEOUT",
                            "WEEKLY_AI_FIRST_WEEK", "WEEKLY_AI_CLAUDE_BIN")}


class _AiBase(_Base):
    """subprocess 차단 + 환경변수 격리 + 임시 작업 디렉터리."""

    env_extra = {}

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(dir=str(Path.home()), prefix="qg_weekly_ai_test_")
        self.addCleanup(self._tmp.cleanup)
        env = _clean_env()
        env["WEEKLY_AI_WORKDIR"] = self._tmp.name
        self.fake_bin = self.make_exe("claude")          # 실제 claude 를 찾지 않는다 — 선검사(resolve_claude_bin)를 통과시키는 가짜 실행 파일
        env["WEEKLY_AI_CLAUDE_BIN"] = self.fake_bin
        env.update(self.env_extra)
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        pr = mock.patch("apps.dashboard.weekly_ai.subprocess.run",
                        side_effect=AssertionError("실제 subprocess.run 호출 금지"))
        pp = mock.patch("apps.dashboard.weekly_ai.subprocess.Popen",
                        side_effect=AssertionError("실제 subprocess.Popen 호출 금지"))
        self.run_mock = pr.start()
        self.popen_mock = pp.start()
        self.addCleanup(pr.stop)
        self.addCleanup(pp.stop)
        # auto_now(updated_at)가 가짜 «지금»(주차 마감 직후)과 같은 시계를 쓰게 한다 — claim 의 stale/재시도 창 계산이 일관된다.
        pn = mock.patch("django.utils.timezone.now", return_value=AFTER_FIRST)
        pn.start()
        self.addCleanup(pn.stop)

    def make_exe(self, name):
        if not hasattr(self, "_bin_tmp"):                 # 작업 디렉터리(WEEKLY_AI_WORKDIR) 밖 — «빈 디렉터리» 검증에 섞이지 않게
            self._bin_tmp = tempfile.TemporaryDirectory(dir=str(Path.home()), prefix="qg_weekly_ai_bin_")
            self.addCleanup(self._bin_tmp.cleanup)
        path = Path(self._bin_tmp.name) / f"bin_{name}"
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return str(path)

    def claude_ok(self, text="- 총평 한 줄\n- 장애는 DEV 에 집중"):
        self.run_mock.side_effect = None
        self.run_mock.return_value = subprocess.CompletedProcess(["claude"], 0, stdout=text, stderr="")
        return self.run_mock

    def mk_row(self, kind="api", week=THU_FIRST, status="ok", body="본문", **kw):
        kw.setdefault("model", "claude-opus-5-5")
        kw.setdefault("effort", "max")
        kw.setdefault("started_at", AFTER_FIRST)
        if status == "ok":
            kw.setdefault("generated_at", _kst(2026, 12, 17, 0, 30))
        return WeeklyAiComment.objects.create(kind=kind, week_start=week, status=status, body=body, **kw)

    def set_updated(self, row, when):
        WeeklyAiComment.objects.filter(pk=row.pk).update(updated_at=when)


# ---------------------------------------------------------------------------
# B-1. 모델
# ---------------------------------------------------------------------------

class WeeklyAiModelTests(_AiBase):
    def test_unique_kind_week(self):
        self.mk_row("api", THU_FIRST)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.mk_row("api", THU_FIRST)
        self.mk_row("ui", THU_FIRST)                     # 다른 kind 는 OK
        self.mk_row("api", THU_FIRST + timedelta(days=7))

    def test_no_pending_migration(self):
        out = io.StringIO()
        try:
            call_command("makemigrations", "dashboard", "--check", "--dry-run", stdout=out)
        except SystemExit as e:
            self.fail(f"dashboard 모델과 마이그레이션이 어긋남: {out.getvalue()} ({e})")


# ---------------------------------------------------------------------------
# B-2. 설정 · eligible (소급 금지 / 마감 경계)
# ---------------------------------------------------------------------------

class WeeklyAiEligibleTests(_AiBase):
    def test_defaults(self):
        self.assertEqual(ai.get_model(), "claude-opus-5-5")
        self.assertEqual(ai.get_effort(), "max")
        self.assertEqual(ai.get_first_week(), THU_FIRST)
        self.assertEqual(ai.get_timeout(), 900)
        self.assertFalse(ai.is_enabled())

    def test_enabled_only_when_exactly_true(self):
        for val, want in (("true", True), (" true ", True), ("True", False), ("1", False), ("yes", False), ("", False)):
            with mock.patch.dict(os.environ, {"WEEKLY_AI_ENABLED": val}):
                self.assertIs(ai.is_enabled(), want, repr(val))

    def test_first_week_override_snaps_to_thursday_and_bad_value_falls_back(self):
        with mock.patch.dict(os.environ, {"WEEKLY_AI_FIRST_WEEK": "2026-12-16"}):   # 수요일 → 12/10 주
            self.assertEqual(ai.get_first_week(), THU_FIRST)
        with mock.patch.dict(os.environ, {"WEEKLY_AI_FIRST_WEEK": "garbage"}):
            self.assertEqual(ai.get_first_week(), THU_FIRST)
        with mock.patch.dict(os.environ, {"WEEKLY_AI_TIMEOUT": "abc"}):
            self.assertEqual(ai.get_timeout(), 900)

    def test_december_first_week_always_rejected(self):
        """12월 1주차(2026-12-03) — 한참 뒤 시각이어도 소급 생성 금지."""
        for now in (_kst(2026, 12, 10, 0, 0), _kst(2026, 12, 20), _kst(2027, 3, 1)):
            for kind in ("api", "ui"):
                self.assertFalse(ai.eligible(kind, DEC1, now), (kind, now))
        self.assertIn("소급", ai.ineligible_reason("api", DEC1, _kst(2026, 12, 20)))

    def test_any_week_before_first_week_rejected(self):
        self.assertFalse(ai.eligible("api", date(2026, 11, 26), _kst(2026, 12, 31)))
        self.assertFalse(ai.eligible("ui", date(2026, 1, 1), _kst(2026, 12, 31)))

    def test_deadline_boundary_wednesday_midnight_kst(self):
        end = _kst(2026, 12, 17, 0, 0, 0)       # 12/10 주 = 수요일 24:00 = 목 00:00 KST 마감
        self.assertFalse(ai.eligible("api", THU_FIRST, end - timedelta(seconds=1)))
        self.assertTrue(ai.eligible("api", THU_FIRST, end))
        self.assertTrue(ai.eligible("ui", THU_FIRST, end + timedelta(seconds=1)))
        self.assertTrue(ai.eligible("api", THU_FIRST, _kst(2026, 12, 30)))

    def test_in_progress_and_future_weeks_rejected(self):
        now = _kst(2026, 12, 12, 14)
        self.assertFalse(ai.eligible("api", THU_FIRST, now))                       # 진행 중
        self.assertFalse(ai.eligible("api", THU_FIRST + timedelta(days=7), now))   # 미래
        self.assertIn("마감 전", ai.ineligible_reason("api", THU_FIRST, now))
        self.assertEqual(ai.ineligible_reason("api", THU_FIRST, AFTER_FIRST), "")

    def test_invalid_kind_and_non_thursday_rejected(self):
        self.assertFalse(ai.eligible("both", THU_FIRST, AFTER_FIRST))
        self.assertFalse(ai.eligible("api", date(2026, 12, 11), _kst(2026, 12, 30)))

    def test_last_finished_week(self):
        self.assertEqual(ai.last_finished_week(_kst(2026, 12, 17, 0, 5)), THU_FIRST)
        self.assertEqual(ai.last_finished_week(_kst(2026, 12, 16, 23, 59)), DEC1)
        self.assertEqual(ai.last_finished_week(_kst(2026, 12, 23, 12)), THU_FIRST + timedelta(days=0))


# ---------------------------------------------------------------------------
# B-3. 다이제스트 가드레일
# ---------------------------------------------------------------------------

def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


class WeeklyAiDigestTests(_AiBase):
    TODAY = date(2026, 12, 20)       # 12/10 주 이후 — 모든 요일 «과거»

    def setUp(self):
        super().setUp()
        self.judge = get_user_model().objects.create_user(
            "judge_secret_acct", password="pw", role="qpe_ops", first_name="비밀", last_name="판정자",
            email="judge.secret@corp.example", slack_user_id="UJUDGE9999")

    def triaged_step(self, jr, seq, name, verdict, reason=""):
        JobRunFailedStep.objects.filter(job_run=jr, seq=seq).update(
            triaged_by=self.judge, triaged_at=_at(THU), verdict=verdict, reason=reason)

    def digest(self, kind="api"):
        return ai.build_digest(kind, THU_FIRST, self.TODAY)

    def test_structure_and_numbers_match_weekly_aggregation(self):
        self.api_job("jk-api-dev", THU, passed=5, failed=2,
                     steps=[("d-fail", "failure", ""), ("d-skip", "skip", "env down")])
        self.api_job("jk-api-stg_103", FRI, status="success", passed=10, failed=0)
        d = self.digest()
        self.assertEqual(d["kind"], "api")
        self.assertEqual(d["week"]["start"], "2026-12-10")
        self.assertEqual(d["week"]["label"], "2026년 12월 2주차")
        self.assertEqual((d["total"]["failure"], d["total"]["skip"], d["total"]["executed"]), (1, 1, 17))
        envs = {e["env"]: e for e in d["environments"]}
        self.assertEqual(set(envs), {"DEV", "STG", "PRD"})              # 기타는 건수 있을 때만
        self.assertEqual(envs["DEV"]["total"]["failure"], 1)
        self.assertEqual(envs["STG"]["total"]["executed"], 10)
        # 환경별 합 == 전체
        self.assertEqual(sum(e["total"]["failure"] for e in envs.values()), d["total"]["failure"])
        self.assertEqual(sum(e["total"]["executed"] for e in envs.values()), d["total"]["executed"])
        self.assertEqual(len(envs["DEV"]["days"]), 7)

    def test_etc_environment_only_when_it_has_failures(self):
        self.api_job("jk-smoke", THU, passed=0, failed=1, steps=[("e", "failure", "")])
        self.assertIn("기타", [e["env"] for e in self.digest()["environments"]])

    def test_forbidden_keys_and_personal_data_absent(self):
        jr = self.api_job("jk-api-dev", THU, passed=1, failed=2, steps=[("s-a", "", ""), ("s-b", "", "")])
        self.triaged_step(jr, 0, "s-a", "skip", "환경 이슈 https://jenkins.example/job/x?token=abc&user=me")
        self.triaged_step(jr, 1, "s-b", "failure")
        TestSuiteJobRun.objects.filter(pk=jr.pk).update(console_output="SECRET_CONSOLE_LINE password=hunter2")
        self.ui_run("jk-ui-dev", THU, passed=1, failed=1, skip=1)
        for kind in ("api", "ui"):
            d = self.digest(kind)
            raw = ai.digest_json(d)
            keys = {k.lower() for k in _walk_keys(d)}
            self.assertFalse(keys & set(ai.FORBIDDEN_DIGEST_KEYS), keys & set(ai.FORBIDDEN_DIGEST_KEYS))
            for needle in ("judge_secret_acct", "judge.secret", "corp.example", "UJUDGE9999", "비밀", "판정자",
                           "SECRET_CONSOLE_LINE", "hunter2", "token=abc", "http://", "https://", "jenkins.example"):
                self.assertNotIn(needle, raw, (kind, needle))

    def test_size_limit_with_large_input(self):
        for i in range(60):
            steps = [(f"긴-스텝-이름-{i}-{j}-" + "가" * 150, "failure" if j % 2 else "skip", f"사유 {i}-{j} " + "x" * 150)
                     for j in range(12)]
            self.api_job(f"jk-api-dev-suite{i}", THU, passed=1, failed=12, steps=steps)
        d = self.digest()
        raw = ai.digest_json(d)
        self.assertLessEqual(len(raw.encode("utf-8")), ai.DIGEST_MAX_BYTES)
        self.assertLessEqual(len(d["suites"]), ai.TOP_SUITES)
        self.assertLessEqual(len(d["skip_reasons"]), ai.TOP_REASONS)
        self.assertLessEqual(len(d["failure_targets"]), ai.TOP_TARGETS)
        self.assertEqual(d["total"]["failure"] + d["total"]["skip"], 60 * 12)    # 합계는 잘리지 않는다

    def test_skip_reasons_aggregated_normalized_top(self):
        jr = self.api_job("jk-api-dev", THU, passed=0, failed=4,
                          steps=[("a", "skip", "Env   DOWN"), ("b", "skip", "env down"), ("c", "skip", " ENV down "),
                                 ("d", "skip", "flaky 99")])
        d = self.digest()
        self.assertEqual(d["skip_reasons"][0]["reason"], "env down")
        self.assertEqual(d["skip_reasons"][0]["count"], 3)
        self.assertEqual(d["skip_reasons"][0]["envs"], {"DEV": 3})
        self.assertEqual(d["skip_reasons"][1], {"reason": "flaky 99", "count": 1, "envs": {"DEV": 1}})   # 숫자 마스킹 안 함

    def test_skip_reason_empty_gets_placeholder_and_reason_masking(self):
        self.api_job("jk-api-dev", THU, passed=0, failed=3,
                     steps=[("a", "skip", ""), ("b", "skip", "문의 qa.team@corp.example 010-1234-5678"),
                            ("c", "skip", "Bearer abcdef0123456789")])
        raw = ai.digest_json(self.digest())
        self.assertNotIn("qa.team@corp.example", raw)
        self.assertNotIn("010-1234-5678", raw)
        self.assertNotIn("abcdef0123456789", raw)
        self.assertIn("<email>", raw)
        self.assertIn("<phone>", raw)

    def test_failure_target_names_truncated_masked_and_counted_by_suite(self):
        long_name = "로그인 " + "가나 " * 200
        self.api_job("jk-api-dev", THU, passed=0, failed=1, steps=[(long_name, "failure", "")])
        self.api_job("jk-api-stg", THU, passed=0, failed=1, steps=[("공통 스텝 user kim@corp.example 01012345678", "failure", "")])
        self.api_job("jk-api-prd", THU, passed=0, failed=1, steps=[("공통 스텝 user kim@corp.example 01012345678", "failure", "")])
        d = self.digest()
        names = [t["name"] for t in d["failure_targets"]]
        self.assertTrue(all(len(n) <= ai.NAME_MAX for n in names), [len(n) for n in names])
        self.assertTrue(any(n.endswith("…") for n in names))
        common = next(t for t in d["failure_targets"] if t["name"].startswith("공통 스텝"))
        self.assertEqual((common["count"], common["suites"]), (2, 2))
        self.assertIn("<email>", common["name"])
        self.assertIn("<phone>", common["name"])
        self.assertNotIn("kim@corp.example", ai.digest_json(d))
        self.assertEqual(d["failure_targets"][0]["count"], 2)           # 건수 내림차순

    def test_rows_without_detail_counted_separately_not_listed_as_names(self):
        # 통계 failed=3 인데 스텝 행은 1건 → «상세 없음» 2건: 이름 목록엔 안 넣고 failure_without_name 으로만 센다
        self.api_job("jk-api-dev", THU, passed=0, failed=3, steps=[("real-step", "failure", "")])
        d = self.digest()
        self.assertEqual(d["total"]["failure"], 3)
        self.assertEqual(d["failure_without_name"], 2)
        self.assertEqual([t["name"] for t in d["failure_targets"]], ["real-step"])

    def test_mask_text_unit(self):
        self.assertEqual(ai.mask_text("  a \n b  "), "a b")
        self.assertEqual(len(ai.mask_text("가" * 500)), ai.NAME_MAX)
        self.assertNotIn("kim@x.co.kr", ai.mask_text("mail kim@x.co.kr"))
        self.assertNotIn("1234-5678", ai.mask_text("tel 010-1234-5678"))
        self.assertNotIn("123-4567", ai.mask_text("tel 02-123-4567"))
        self.assertNotIn("01012345678", ai.mask_text("tel 01012345678"))
        self.assertNotIn("secretvalue", ai.mask_text("password: secretvalue"))
        self.assertEqual(ai.mask_text(None), "")

    def test_trim_drops_tail_of_longest_list_first(self):
        digest = {"suites": [{"suite": f"s{i}", "pad": "p" * 200} for i in range(40)],
                  "skip_reasons": [{"reason": f"r{i}", "pad": "p" * 200} for i in range(10)],
                  "failure_targets": [{"name": f"t{i}", "pad": "p" * 200} for i in range(5)],
                  "environments": [{"env": "DEV", "days": [1, 2, 3]}], "total": {"failure": 3}}
        out = ai._trim_to_size(digest)
        self.assertLessEqual(len(ai.digest_json(out).encode("utf-8")), ai.DIGEST_MAX_BYTES)
        self.assertTrue(out["truncated"])
        self.assertEqual(out["suites"][0]["suite"], "s0")               # 앞(상위)은 남고
        self.assertLess(len(out["suites"]), 40)                         # 꼬리가 잘린다
        self.assertEqual(out["total"], {"failure": 3})                  # 합계는 유지

    def test_trim_noop_when_small(self):
        d = {"suites": [], "skip_reasons": [], "failure_targets": [], "environments": []}
        self.assertNotIn("truncated", ai._trim_to_size(dict(d)))

    def test_prev_week_delta_only_when_prior_data_exists(self):
        self.api_job("jk-api-dev", THU, passed=5, failed=2, steps=[("a", "failure", ""), ("b", "failure", "")])
        self.assertNotIn("prev_week", self.digest())
        prev = DEC1 + timedelta(days=1)
        self.api_job("jk-api-dev", prev, passed=9, failed=1, steps=[("p", "failure", "")])
        d = self.digest()
        self.assertEqual(d["prev_week"], {"failure": 1, "skip": 0, "failure_delta": 1, "skip_delta": 0})

    def test_ui_digest_uses_case_titles_and_skip_reasons(self):
        run = self.ui_run("jk-ui-dev", THU, passed=3, failed=3, skip=1)
        from apps.suites.models import TapRunCases
        TapRunCases.objects.create(run=run, cases_json=[
            {"case_id": 1001, "title": "skip-case", "status": "failed"},
            {"case_id": 1002, "title": "로그인 실패 케이스", "status": "failed"},
            {"case_id": 1003, "title": "로그인 실패 케이스", "status": "failed"}])
        d = self.digest("ui")
        self.assertEqual((d["total"]["failure"], d["total"]["skip"]), (2, 1))
        self.assertEqual(d["failure_targets"][0], {"name": "로그인 실패 케이스", "count": 2, "suites": 1})
        self.assertEqual(d["skip_reasons"][0]["reason"], "r")
        self.assertEqual(d["suites"][0]["suite"], "jk-ui-dev")
        self.assertEqual(d["suites"][0]["executed"], 6)

    def test_empty_week_is_valid_small_digest(self):
        d = self.digest()
        self.assertEqual((d["total"]["failure"], d["total"]["skip"], d["total"]["executed"]), (0, 0, 0))
        self.assertEqual((d["suites"], d["skip_reasons"], d["failure_targets"]), ([], [], []))
        json.loads(ai.digest_json(d))


# ---------------------------------------------------------------------------
# B-4. claude 호출 (subprocess.run mock)
# ---------------------------------------------------------------------------

class WeeklyAiCallClaudeTests(_AiBase):
    PAYLOAD = '{"digest":"only"}'

    def call(self, **kw):
        return ai.call_claude(self.PAYLOAD, **kw)

    def test_guard_flags_and_defaults(self):
        run = self.claude_ok("- 본문")
        self.assertEqual(self.call(), "- 본문")
        run.assert_called_once()
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], self.fake_bin)
        self.assertIn("-p", cmd)

        def val(flag):
            return cmd[cmd.index(flag) + 1]
        self.assertEqual(val("--model"), "claude-opus-5-5")
        self.assertEqual(val("--effort"), "max")
        self.assertEqual(val("--tools"), "")                     # 도구 전부 차단
        self.assertEqual(val("--output-format"), "text")
        self.assertEqual(val("--setting-sources"), "")
        for flag in ("--no-session-persistence", "--disable-slash-commands", "--strict-mcp-config", "--safe-mode"):
            self.assertIn(flag, cmd)
        self.assertEqual(val("--system-prompt"), ai.SYSTEM_PROMPT)

    def test_model_effort_overrides_from_env(self):
        run = self.claude_ok()
        with mock.patch.dict(os.environ, {"WEEKLY_AI_MODEL": "claude-test-1-0", "WEEKLY_AI_EFFORT": "high",
                                          "WEEKLY_AI_CLAUDE_BIN": self.make_exe("other")}):
            self.call()
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], self.make_exe("other"))
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-test-1-0")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")

    def test_stdin_is_digest_only_and_prompt_not_in_stdin(self):
        run = self.claude_ok()
        self.call()
        kw = run.call_args.kwargs
        self.assertEqual(kw["input"], self.PAYLOAD)
        self.assertTrue(kw["text"])
        self.assertTrue(kw["capture_output"])
        self.assertEqual(kw["timeout"], 900)
        # 사용자 입력(argv)에는 다이제스트가 새지 않는다
        self.assertNotIn(self.PAYLOAD, run.call_args.args[0])

    def test_env_has_no_secrets(self):
        run = self.claude_ok()
        with mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": FAKE_SLACK, "TAPILOT_API_KEY": "fake-tap",
                                          "DJANGO_SECRET_KEY": "fake-dj", "DATABASE_URL": "postgres://u:p@h/db"}):
            self.call()
        env = run.call_args.kwargs["env"]
        self.assertLessEqual(set(env), {"PATH", "HOME", "LANG", "CLAUDE_CODE_DISABLE_CLAUDE_MDS",
                                        "CLAUDE_CODE_DISABLE_AUTO_MEMORY"})
        blob = json.dumps(env) + json.dumps([str(a) for a in run.call_args.args[0]])
        for needle in (FAKE_SLACK, "fake-tap", "fake-dj", "postgres://"):
            self.assertNotIn(needle, blob)
        self.assertEqual(env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"], "1")

    def test_cwd_is_empty_temp_dir_under_workdir_not_root_tmp_and_removed(self):
        run = self.claude_ok()
        seen = {}

        def fake_run(cmd, **kw):
            seen["cwd"] = kw["cwd"]
            seen["entries"] = os.listdir(kw["cwd"])
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        run.side_effect = fake_run
        self.call()
        cwd = Path(seen["cwd"]).resolve()
        self.assertEqual(seen["entries"], [])
        self.assertEqual(cwd.parent, Path(self._tmp.name).resolve())
        self.assertFalse(str(cwd).startswith("/tmp"))
        self.assertFalse(str(cwd).startswith(tempfile.gettempdir()))
        self.assertFalse(cwd.exists())                              # 끝나면 삭제

    def test_cwd_removed_even_on_failure_and_default_workdir_not_tmp(self):
        self.run_mock.side_effect = subprocess.TimeoutExpired("claude", 1)
        with self.assertRaises(ai.WeeklyAiError):
            self.call()
        self.assertEqual(list(Path(self._tmp.name).iterdir()), [])
        with mock.patch.dict(os.environ, {"WEEKLY_AI_WORKDIR": ""}):
            base = ai.workdir_base()
        self.assertFalse(str(base).startswith("/tmp"))
        self.assertFalse(str(base).startswith(str(ai.settings.BASE_DIR)))   # 저장소 안이면 CLAUDE.md 가 읽힘

    def test_body_truncated_over_limit(self):
        self.claude_ok("가" * (ai.BODY_MAX + 500))
        out = self.call()
        self.assertEqual(len(out), ai.BODY_MAX)
        self.assertTrue(out.endswith("…"))
        self.claude_ok("나" * ai.BODY_MAX)
        self.assertEqual(self.call(), "나" * ai.BODY_MAX)           # 정확히 한도면 그대로

    def test_stdout_is_stripped(self):
        self.claude_ok("\n  - 줄\n\n")
        self.assertEqual(self.call(), "- 줄")

    def test_nonzero_exit_fails_with_short_redacted_error(self):
        stderr = "boom " + "x" * 2000 + " sk-ant-ABCDEF0123456789 xoxb-0123456789-abcdef Bearer zzz999"
        self.run_mock.side_effect = None
        self.run_mock.return_value = subprocess.CompletedProcess(["claude"], 2, stdout="", stderr=stderr)
        with self.assertRaises(ai.WeeklyAiError) as cm:
            self.call()
        msg = str(cm.exception)
        self.assertLessEqual(len(msg), ai.ERROR_MAX)
        self.assertIn("2", msg)
        stderr2 = "auth failed sk-ant-ABCDEF0123456789 xoxb-0123456789-abcdef Bearer zzz999"
        self.run_mock.return_value = subprocess.CompletedProcess(["claude"], 1, stdout="", stderr=stderr2)
        with self.assertRaises(ai.WeeklyAiError) as cm:
            self.call()
        for needle in ("sk-ant-ABCDEF0123456789", "xoxb-0123456789-abcdef", "zzz999"):
            self.assertNotIn(needle, str(cm.exception))

    def test_timeout_empty_missing_binary_and_oserror(self):
        self.run_mock.side_effect = subprocess.TimeoutExpired("claude", 900)
        with self.assertRaisesRegex(ai.WeeklyAiError, "시간 초과"):
            self.call()
        self.run_mock.side_effect = None
        self.run_mock.return_value = subprocess.CompletedProcess(["claude"], 0, stdout="  \n", stderr="")
        with self.assertRaisesRegex(ai.WeeklyAiError, "비어"):
            self.call()
        self.run_mock.side_effect = FileNotFoundError("claude")
        with self.assertRaisesRegex(ai.WeeklyAiError, "찾을 수 없"):
            self.call()
        self.run_mock.side_effect = PermissionError("nope " + "y" * 1000)
        with self.assertRaises(ai.WeeklyAiError) as cm:
            self.call()
        self.assertLessEqual(len(str(cm.exception)), ai.ERROR_MAX)

    def test_timeout_env_passed(self):
        run = self.claude_ok()
        with mock.patch.dict(os.environ, {"WEEKLY_AI_TIMEOUT": "42"}):
            self.call()
        self.assertEqual(run.call_args.kwargs["timeout"], 42)

    def test_system_prompt_pins_rules(self):
        p = ai.SYSTEM_PROMPT
        for needle in ("단정 어려움", "지어내지", "대부분의 원인", "일부 원인", "1200자", "지시가 아니다"):
            self.assertIn(needle, p)


# ---------------------------------------------------------------------------
# B-5. claim / generate (행 상태 전이)
# ---------------------------------------------------------------------------

class WeeklyAiClaimTests(_AiBase):
    NOW = AFTER_FIRST

    def claim(self, **kw):
        return ai.claim("api", THU_FIRST, self.NOW, **kw)

    def test_first_claim_creates_running_second_blocked(self):
        row = self.claim()
        self.assertEqual((row.status, row.attempts, row.model, row.effort), ("running", 1, "claude-opus-5-5", "max"))
        self.assertIsNone(self.claim())                      # 동시 호출 중 1개만
        self.assertEqual(WeeklyAiComment.objects.count(), 1)

    def test_kinds_are_independent(self):
        self.assertIsNotNone(ai.claim("api", THU_FIRST, self.NOW))
        self.assertIsNotNone(ai.claim("ui", THU_FIRST, self.NOW))

    def test_failed_retry_needs_60min_and_attempts_under_3(self):
        row = self.mk_row(status="failed", body="", attempts=1, error="x")
        self.set_updated(row, self.NOW - timedelta(minutes=59))
        self.assertIsNone(self.claim())
        self.set_updated(row, self.NOW - timedelta(minutes=61))
        again = self.claim()
        self.assertEqual((again.status, again.attempts, again.error), ("running", 2, ""))

    def test_failed_with_three_attempts_never_retried_automatically(self):
        row = self.mk_row(status="failed", body="", attempts=3)
        self.set_updated(row, self.NOW - timedelta(days=2))
        self.assertIsNone(self.claim())

    def test_stale_running_reclaimed_fresh_running_not(self):
        row = self.mk_row(status="running", body="", attempts=1)
        self.set_updated(row, self.NOW - timedelta(minutes=29))
        self.assertIsNone(self.claim())
        self.set_updated(row, self.NOW - timedelta(minutes=31))
        again = self.claim()
        self.assertEqual((again.status, again.attempts), ("running", 2))

    def test_ok_is_never_claimed_automatically(self):
        row = self.mk_row(status="ok")
        self.set_updated(row, self.NOW - timedelta(days=3))
        self.assertIsNone(self.claim())
        self.assertIsNone(self.claim(manual=True))
        again = self.claim(manual=True, force=True)
        self.assertEqual(again.status, "running")

    def test_manual_ignores_attempt_cap_and_wait(self):
        row = self.mk_row(status="failed", body="", attempts=3)
        self.set_updated(row, self.NOW - timedelta(minutes=1))
        self.assertIsNotNone(self.claim(manual=True))


class WeeklyAiGenerateTests(_AiBase):
    TODAY = date(2026, 12, 20)

    def start(self, kind="api"):
        return ai.claim(kind, THU_FIRST, AFTER_FIRST)

    def test_success_saves_ok_with_body_and_digest_bytes(self):
        self.api_job("jk-api-dev", THU, passed=1, failed=1, steps=[("a", "failure", "")])
        self.start()
        run = self.claude_ok("- 총평\n- DEV 에서 장애 1건")
        row = ai.generate("api", THU_FIRST, self.TODAY)
        self.assertEqual(row.status, "ok")
        self.assertEqual(row.body, "- 총평\n- DEV 에서 장애 1건")
        self.assertEqual(row.error, "")
        self.assertIsNotNone(row.generated_at)
        self.assertTrue(0 < row.digest_bytes <= ai.DIGEST_MAX_BYTES)
        sent = json.loads(run.call_args.kwargs["input"])               # stdin 은 다이제스트 JSON 하나
        self.assertEqual(sent["kind"], "api")
        self.assertEqual(sent["total"]["failure"], 1)
        db = WeeklyAiComment.objects.get(kind="api", week_start=THU_FIRST)
        self.assertEqual(db.status, "ok")

    def test_body_over_limit_saved_truncated(self):
        self.start()
        self.claude_ok("라" * 9000)
        row = ai.generate("api", THU_FIRST, self.TODAY)
        self.assertEqual(len(row.body), ai.BODY_MAX)

    def test_failure_paths_save_failed_without_body_or_token(self):
        for exc in (subprocess.TimeoutExpired("claude", 900), FileNotFoundError("claude")):
            WeeklyAiComment.objects.all().delete()
            self.start()
            self.run_mock.side_effect = exc
            row = ai.generate("api", THU_FIRST, self.TODAY)
            self.assertEqual((row.status, row.body), ("failed", ""), exc)
            self.assertTrue(row.error)
            self.assertLessEqual(len(row.error), 300)
            self.assertIsNone(row.generated_at)

    def test_nonzero_exit_and_empty_output_fail(self):
        for rc, out, err in ((1, "", "denied " + FAKE_SLACK + " " + "e" * 900), (0, "", "")):
            WeeklyAiComment.objects.all().delete()
            self.start()
            self.run_mock.side_effect = None
            self.run_mock.return_value = subprocess.CompletedProcess(["claude"], rc, stdout=out, stderr=err)
            row = ai.generate("api", THU_FIRST, self.TODAY)
            self.assertEqual((row.status, row.body), ("failed", ""))
            self.assertLessEqual(len(row.error), 300)
            self.assertNotIn(FAKE_SLACK, row.error)

    def test_unexpected_exception_does_not_leave_running_row(self):
        self.start()
        with mock.patch("apps.dashboard.weekly_ai.build_digest", side_effect=RuntimeError("db boom " + "z" * 900)):
            with self.assertLogs("apps.dashboard.weekly_ai", level="ERROR"):
                row = ai.generate("api", THU_FIRST, self.TODAY)
        self.assertEqual(row.status, "failed")
        self.assertLessEqual(len(row.error), 300)
        self.assertIn("RuntimeError", row.error)
        self.run_mock.assert_not_called()

    def test_failed_then_retry_succeeds(self):
        """failed → (60분 후) 재점유 → ok — 상태가 running 에 멈추지 않는다."""
        self.start()
        self.run_mock.side_effect = subprocess.TimeoutExpired("claude", 1)
        self.assertEqual(ai.generate("api", THU_FIRST, self.TODAY).status, "failed")
        row = WeeklyAiComment.objects.get()
        self.set_updated(row, AFTER_FIRST - timedelta(minutes=1))
        self.assertIsNotNone(ai.claim("api", THU_FIRST, AFTER_FIRST + timedelta(hours=1)))
        self.claude_ok("- 재시도 성공")
        out = ai.generate("api", THU_FIRST, self.TODAY)
        self.assertEqual((out.status, out.attempts, out.body), ("ok", 2, "- 재시도 성공"))


# ---------------------------------------------------------------------------
# B-6. maybe_run_due (sweep 이 매분 호출)
# ---------------------------------------------------------------------------

class WeeklyAiMaybeRunDueTests(_AiBase):
    env_extra = {"WEEKLY_AI_ENABLED": "true"}
    NOW = AFTER_FIRST

    def setUp(self):
        super().setUp()
        p = mock.patch("apps.dashboard.weekly_ai._spawn")
        self.spawn = p.start()
        self.addCleanup(p.stop)

    def test_disabled_is_noop(self):
        for val in ("", "false", "True", "1"):
            with mock.patch.dict(os.environ, {"WEEKLY_AI_ENABLED": val}):
                self.assertEqual(ai.maybe_run_due(self.NOW), [])
        self.assertEqual(WeeklyAiComment.objects.count(), 0)
        self.spawn.assert_not_called()

    def test_just_finished_week_claims_each_kind_once_and_spawns(self):
        started = ai.maybe_run_due(self.NOW)
        self.assertEqual(started, [("api", THU_FIRST), ("ui", THU_FIRST)])
        self.assertEqual([c.args for c in self.spawn.call_args_list], [("api", THU_FIRST), ("ui", THU_FIRST)])
        self.assertEqual(set(WeeklyAiComment.objects.values_list("kind", "status", "attempts")),
                         {("api", "running", 1), ("ui", "running", 1)})
        # 바로 다시 호출(다음 sweep/동시 호출) → 아무것도 안 띄움
        self.assertEqual(ai.maybe_run_due(self.NOW + timedelta(minutes=1)), [])
        self.assertEqual(self.spawn.call_count, 2)

    def test_only_one_of_two_concurrent_callers_spawns(self):
        a = ai.maybe_run_due(self.NOW)
        b = ai.maybe_run_due(self.NOW)
        self.assertEqual(len(a) + len(b), 2)
        self.assertEqual(self.spawn.call_count, 2)

    def test_not_before_deadline_and_not_december_first_week(self):
        # 12/16 23:59 → 방금 끝난 주 = 12/3(12월 1주차) → FIRST_WEEK 이전이라 거부
        self.assertEqual(ai.maybe_run_due(_kst(2026, 12, 16, 23, 59)), [])
        self.assertEqual(ai.maybe_run_due(_kst(2026, 12, 10, 5)), [])
        self.assertEqual(WeeklyAiComment.objects.count(), 0)
        # 마감 직후부터 시작
        self.assertEqual(len(ai.maybe_run_due(_kst(2026, 12, 17, 0, 0, 0))), 2)

    def test_only_the_week_that_just_ended(self):
        later = _kst(2026, 12, 29, 9)           # 방금 끝난 주 = 12/17 주. 12/10 주는 건드리지 않는다
        self.assertEqual(ai.maybe_run_due(later), [("api", date(2026, 12, 17)), ("ui", date(2026, 12, 17))])
        self.assertFalse(WeeklyAiComment.objects.filter(week_start=THU_FIRST).exists())

    def test_same_week_runs_any_time_during_following_week(self):
        self.assertEqual(len(ai.maybe_run_due(_kst(2026, 12, 20, 15))), 2)    # 마감 3일 뒤 sweep 이 늦게 돌아도

    def test_existing_ok_row_skipped_other_kind_runs(self):
        self.mk_row("api", status="ok")
        self.assertEqual(ai.maybe_run_due(self.NOW), [("ui", THU_FIRST)])

    def test_failed_retry_rules(self):
        row = self.mk_row("api", status="failed", body="", attempts=1)
        self.mk_row("ui", status="ok")
        self.set_updated(row, self.NOW - timedelta(minutes=59))
        self.assertEqual(ai.maybe_run_due(self.NOW), [])
        self.set_updated(row, self.NOW - timedelta(minutes=61))
        self.assertEqual(ai.maybe_run_due(self.NOW), [("api", THU_FIRST)])
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts), ("running", 2))
        # attempts=3 → 영구 중단
        WeeklyAiComment.objects.filter(pk=row.pk).update(status="failed", attempts=3, updated_at=self.NOW - timedelta(days=1))
        self.assertEqual(ai.maybe_run_due(self.NOW), [])

    def test_stale_running_reclaimed(self):
        row = self.mk_row("api", status="running", body="", attempts=1)
        self.mk_row("ui", status="ok")
        self.set_updated(row, self.NOW - timedelta(minutes=10))
        self.assertEqual(ai.maybe_run_due(self.NOW), [])
        self.set_updated(row, self.NOW - timedelta(minutes=31))
        self.assertEqual(ai.maybe_run_due(self.NOW), [("api", THU_FIRST)])

    def test_spawn_failure_marks_row_failed_and_does_not_raise(self):
        self.spawn.side_effect = OSError("fork failed " + "q" * 600)
        with self.assertLogs("apps.dashboard.weekly_ai", level="ERROR"):
            started = ai.maybe_run_due(self.NOW)
        self.assertEqual(started, [])
        rows = list(WeeklyAiComment.objects.order_by("kind"))
        self.assertEqual([r.status for r in rows], ["failed", "failed"])
        self.assertTrue(all(0 < len(r.error) <= 300 for r in rows))

    def test_exceptions_are_swallowed(self):
        with mock.patch("apps.dashboard.weekly_ai.eligible", side_effect=RuntimeError("x")):
            with self.assertLogs("apps.dashboard.weekly_ai", level="ERROR"):
                self.assertEqual(ai.maybe_run_due(self.NOW), [])
        with mock.patch("apps.dashboard.weekly_ai.claim", side_effect=RuntimeError("db")):
            with self.assertLogs("apps.dashboard.weekly_ai", level="ERROR"):
                self.assertEqual(ai.maybe_run_due(self.NOW), [])
        with mock.patch("apps.dashboard.weekly_ai.last_finished_week", side_effect=RuntimeError("t")):
            with self.assertLogs("apps.dashboard.weekly_ai", level="ERROR"):
                self.assertEqual(ai.maybe_run_due(self.NOW), [])

    def test_default_now_uses_timezone_now(self):
        with mock.patch("django.utils.timezone.now", return_value=self.NOW):
            self.assertEqual(len(ai.maybe_run_due()), 2)


class WeeklyAiSpawnTests(_AiBase):
    """실제 ``_spawn`` — ``Popen`` 은 mock(프로세스 안 뜸)."""

    def test_spawn_is_detached_and_carries_no_secrets(self):
        self.popen_mock.side_effect = None
        with mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": FAKE_SLACK}):
            ai._spawn("ui", THU_FIRST)
        self.popen_mock.assert_called_once()
        cmd = self.popen_mock.call_args.args[0]
        kw = self.popen_mock.call_args.kwargs
        self.assertIn("weekly_ai_comment", " ".join(map(str, cmd)))
        self.assertEqual(cmd[cmd.index("--kind") + 1], "ui")
        self.assertEqual(cmd[cmd.index("--week") + 1], "2026-12-10")
        self.assertIn("--claimed", cmd)
        self.assertIs(kw["start_new_session"], True)
        self.assertIs(kw["close_fds"], True)
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)
        self.assertNotIn(FAKE_SLACK, " ".join(map(str, cmd)))
        self.run_mock.assert_not_called()
        self.assertTrue((Path(self._tmp.name) / "weekly_ai_ui_2026-12-10.log").exists())


# ---------------------------------------------------------------------------
# B-7. 관리 명령
# ---------------------------------------------------------------------------

class WeeklyAiCommandTests(_AiBase):
    def cmd(self, *args, now=AFTER_FIRST, expect_error=False):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("django.utils.timezone.now", return_value=now):
            if expect_error:
                with self.assertRaises(CommandError):
                    call_command("weekly_ai_comment", *args, stdout=out, stderr=err)
            else:
                call_command("weekly_ai_comment", *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_dry_run_prints_size_and_keys_without_calling_claude_or_writing(self):
        self.api_job("jk-api-dev", THU, passed=1, failed=1, steps=[("a", "failure", "")])
        out, _err = self.cmd("--dry-run", "--kind", "api", "--week", "2026-12-10")
        self.assertIn("[dry-run]", out)
        self.assertIn("bytes", out)
        self.assertIn("failure_targets", out)
        self.run_mock.assert_not_called()
        self.popen_mock.assert_not_called()
        self.assertEqual(WeeklyAiComment.objects.count(), 0)

    def test_dry_run_on_ineligible_week_is_allowed_but_flagged(self):
        out, _ = self.cmd("--dry-run", "--kind", "ui", "--week", "2026-12-03")
        self.assertIn("생성 불가", out)
        self.assertEqual(WeeklyAiComment.objects.count(), 0)
        self.run_mock.assert_not_called()

    def test_default_is_both_kinds_for_last_finished_week(self):
        run = self.claude_ok()
        out, _ = self.cmd()
        self.assertEqual(run.call_count, 2)
        rows = {r.kind: r for r in WeeklyAiComment.objects.all()}
        self.assertEqual({k: (r.status, r.week_start) for k, r in rows.items()},
                         {"api": ("ok", THU_FIRST), "ui": ("ok", THU_FIRST)})
        self.assertIn("ok", out)

    def test_single_kind_and_week_snaps_to_thursday(self):
        run = self.claude_ok()
        self.cmd("--kind", "api", "--week", "2026-12-12")        # 토요일 → 그 주 목요일
        self.assertEqual(run.call_count, 1)
        self.assertEqual(list(WeeklyAiComment.objects.values_list("kind", "week_start")), [("api", THU_FIRST)])

    def test_existing_ok_row_needs_force(self):
        self.mk_row("api", status="ok", body="기존 본문")
        run = self.claude_ok("- 새 본문")
        _o, err = self.cmd("--kind", "api", expect_error=True)
        run.assert_not_called()
        self.assertIn("--force", err)
        self.assertEqual(WeeklyAiComment.objects.get().body, "기존 본문")
        self.cmd("--kind", "api", "--force")
        run.assert_called_once()
        row = WeeklyAiComment.objects.get()
        self.assertEqual((row.status, row.body), ("ok", "- 새 본문"))

    def test_force_cannot_override_first_week_rule(self):
        run = self.claude_ok()
        _o, err = self.cmd("--kind", "api", "--week", "2026-12-03", "--force", expect_error=True)
        self.assertIn("거부", err)
        self.assertIn("소급", err)
        run.assert_not_called()
        self.assertEqual(WeeklyAiComment.objects.count(), 0)

    def test_force_cannot_override_in_progress_week(self):
        run = self.claude_ok()
        now = _kst(2026, 12, 12, 14)
        _o, err = self.cmd("--kind", "ui", "--week", "2026-12-10", "--force", now=now, expect_error=True)
        self.assertIn("마감 전", err)
        run.assert_not_called()
        self.assertEqual(WeeklyAiComment.objects.count(), 0)
        # 미래 주도 마찬가지
        self.cmd("--kind", "ui", "--week", "2026-12-24", "--force", now=now, expect_error=True)
        self.assertEqual(WeeklyAiComment.objects.count(), 0)

    def test_failed_generation_raises_and_stores_failed(self):
        self.run_mock.side_effect = subprocess.TimeoutExpired("claude", 5)
        _o, err = self.cmd("--kind", "api", expect_error=True)
        row = WeeklyAiComment.objects.get()
        self.assertEqual(row.status, "failed")
        self.assertIn("failed", err)

    def test_invalid_week_and_kind(self):
        with self.assertRaises(CommandError):
            call_command("weekly_ai_comment", "--week", "not-a-date", stdout=io.StringIO(), stderr=io.StringIO())
        with self.assertRaises(CommandError):
            call_command("weekly_ai_comment", "--kind", "xyz", stdout=io.StringIO(), stderr=io.StringIO())

    def test_claimed_mode_requires_running_row(self):
        self.claude_ok()
        _o, err = self.cmd("--kind", "api", "--week", "2026-12-10", "--claimed", expect_error=True)
        self.assertIn("running", err)
        ai.claim("api", THU_FIRST, AFTER_FIRST)
        self.cmd("--kind", "api", "--week", "2026-12-10", "--claimed")
        row = WeeklyAiComment.objects.get()
        self.assertEqual((row.status, row.attempts), ("ok", 1))        # --claimed 는 attempts 를 다시 올리지 않는다

    def test_failed_row_can_be_retried_manually(self):
        self.mk_row("api", status="failed", body="", attempts=3)
        self.claude_ok("- ok now")
        self.cmd("--kind", "api")
        self.assertEqual(WeeklyAiComment.objects.get().status, "ok")


# ---------------------------------------------------------------------------
# B-8. sweep_reliability 훅
# ---------------------------------------------------------------------------

class WeeklyAiSweepHookTests(TestCase):
    def _run_sweep(self, due_effect):
        from django.core.cache import cache
        cache.delete("suites:api_jenkins_sync_cooldown")
        out = io.StringIO()
        with mock.patch("apps.robustness.management.commands.sweep_reliability.sweep_active_schedules"), \
                mock.patch("apps.robustness.management.commands.sweep_reliability._poll_run_status"), \
                mock.patch("apps.suites.services_tap.sync_tap_suites", return_value=1), \
                mock.patch("apps.suites.services_tap.poll_active_tap_runs", return_value=0) as tap_poll, \
                mock.patch("apps.suites.services_sync.sync_api_suites",
                           return_value={"created": 0, "synced": 0, "candidates": []}), \
                mock.patch("apps.dashboard.weekly_ai.maybe_run_due", **due_effect) as due:
            call_command("sweep_reliability", stdout=out)
        return out.getvalue(), due, tap_poll

    def test_sweep_calls_maybe_run_due_and_reports(self):
        out, due, _ = self._run_sweep({"return_value": [("api", THU_FIRST), ("ui", THU_FIRST)]})
        due.assert_called_once_with()
        self.assertIn("weekly ai comment started: api 2026-12-10", out)
        self.assertIn("weekly ai comment started: ui 2026-12-10", out)
        self.assertIn("reliability sweep done", out)

    def test_sweep_survives_maybe_run_due_exception(self):
        with self.assertLogs("apps.robustness.management.commands.sweep_reliability", level="ERROR"):
            out, due, _ = self._run_sweep({"side_effect": RuntimeError("ai down")})
        due.assert_called_once_with()
        self.assertIn("reliability sweep done", out)

    def test_sweep_disabled_by_default_creates_no_rows_and_spawns_nothing(self):
        from django.core.cache import cache
        cache.delete("suites:api_jenkins_sync_cooldown")
        with mock.patch.dict(os.environ, {"WEEKLY_AI_ENABLED": ""}), \
                mock.patch("apps.robustness.management.commands.sweep_reliability.sweep_active_schedules"), \
                mock.patch("apps.robustness.management.commands.sweep_reliability._poll_run_status"), \
                mock.patch("apps.suites.services_tap.sync_tap_suites", return_value=1), \
                mock.patch("apps.suites.services_tap.poll_active_tap_runs", return_value=0), \
                mock.patch("apps.suites.services_sync.sync_api_suites",
                           return_value={"created": 0, "synced": 0, "candidates": []}), \
                mock.patch("apps.dashboard.weekly_ai.subprocess.Popen", side_effect=AssertionError("no spawn")):
            call_command("sweep_reliability", stdout=io.StringIO())
        self.assertEqual(WeeklyAiComment.objects.count(), 0)


# ---------------------------------------------------------------------------
# B-9. 화면 (views.weekly 의 ai_comment)
# ---------------------------------------------------------------------------

class WeeklyAiViewTests(_AiBase):
    NOW_AFTER = NOW_SAT                    # 현재 주 = 12/10 → 12/3 주(DEC1)는 «과거», 12/17 주는 «미래». (세션 시각보다 미래로 mock 하면 로그인이 풀린다)
    PAST = DEC1

    def page(self, kind="api", week=DEC1, now=None):
        resp = self.get("dashboard:weekly", now=now or self.NOW_AFTER, kind=kind, week=week.isoformat())
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_ok_row_in_context_and_rendered_above_tables(self):
        self.mk_row("api", DEC1, body="- 총평\n- DEV 장애 집중")
        resp = self.page()
        c = resp.context["ai_comment"]
        self.assertEqual(c["title"], "Claude Opus 5.5 분석 코멘트")
        self.assertEqual((c["model"], c["effort"], c["kind"]), ("claude-opus-5-5", "max", "api"))
        self.assertEqual(c["body"], "- 총평\n- DEV 장애 집중")
        self.assertEqual(timezone_local_str(c["generated_at"]), "2026-12-17 00:30")
        html = resp.content.decode()
        self.assertIn("Claude Opus 5.5 분석 코멘트", html)
        self.assertIn("AI 생성 · 참고용", html)
        self.assertIn("2026-12-17 00:30", html)
        self.assertIn("DEV 장애 집중", html)
        self.assertLess(html.index('id="wk-ai-title"'), html.index('aria-labelledby="wk-env-dev"'))

    def test_body_is_escaped_not_safe(self):
        self.mk_row("api", DEC1, body=f"- 시도 {XSS}\n- 두번째 <b>굵게</b> & 기호")
        html = self.page().content.decode()
        self.assertNotIn(XSS, html)
        self.assertIn(XSS_ESCAPED, html)
        self.assertNotIn("<b>굵게</b>", html)
        self.assertIn("&amp; 기호", html)
        self.assertIn("<br>", html)                    # linebreaks

    def test_title_not_overridable_by_body_and_unknown_model_shown_raw(self):
        self.mk_row("api", DEC1, model="custom-model")
        self.assertEqual(self.page().context["ai_comment"]["title"], "Claude custom-model 분석 코멘트")

    def test_not_ok_states_render_no_card(self):
        for status in ("running", "failed"):
            WeeklyAiComment.objects.all().delete()
            self.mk_row("api", DEC1, status=status, body="" if status != "ok" else "x", error="e")
            resp = self.page()
            self.assertIsNone(resp.context["ai_comment"], status)
            self.assertNotContains(resp, 'id="wk-ai-title"')
        # 실패 행에 body 가 남아 있더라도(비정상) 그리지 않는다
        WeeklyAiComment.objects.all().delete()
        self.mk_row("api", DEC1, status="failed", body="유출되면 안 되는 본문")
        self.assertNotContains(self.page(), "유출되면 안 되는 본문")

    def test_no_row_and_empty_body_render_no_card(self):
        resp = self.page()
        self.assertIsNone(resp.context["ai_comment"])
        self.mk_row("api", DEC1, status="ok", body="")
        resp = self.page()
        self.assertIsNone(resp.context["ai_comment"])
        self.assertNotContains(resp, 'id="wk-ai-title"')

    def test_other_week_and_other_kind_rows_not_shown(self):
        self.mk_row("ui", DEC1, body="UI 전용 코멘트")
        self.mk_row("api", THU_FIRST, body="현재 주 코멘트")
        resp = self.page("api", DEC1)
        self.assertIsNone(resp.context["ai_comment"])
        self.assertNotContains(resp, "UI 전용 코멘트")
        self.assertNotContains(resp, "현재 주 코멘트")
        self.assertEqual(self.page("ui", DEC1).context["ai_comment"]["kind"], "ui")

    def test_week_without_row_such_as_before_first_week_has_no_card(self):
        self.mk_row("api", DEC1, body="12월1주 코멘트")
        resp = self.page("api", date(2026, 11, 26))
        self.assertIsNone(resp.context["ai_comment"])
        self.assertNotContains(resp, 'id="wk-ai-title"')
        self.assertNotContains(resp, "12월1주 코멘트")

    def test_future_week_has_no_card_even_with_row(self):
        self.mk_row("api", NEXT + timedelta(days=7), body="미래 행")
        resp = self.page("api", NEXT + timedelta(days=7))
        self.assertTrue(resp.context["week"]["is_future"])
        self.assertIsNone(resp.context["ai_comment"])
        self.assertNotContains(resp, "미래 행")

    def test_viewer_can_see_card(self):
        self.mk_row("api", DEC1, body="뷰어도 보는 코멘트")
        viewer = get_user_model().objects.create_user("wkai_viewer", password="pw", role="viewer")
        self.client.force_login(viewer)
        resp = self.page()
        self.assertContains(resp, "뷰어도 보는 코멘트")

    def test_lookup_error_does_not_break_page(self):
        with mock.patch("apps.dashboard.weekly_ai.ai_comment_context", side_effect=RuntimeError("db")):
            resp = self.page()
        self.assertIsNone(resp.context["ai_comment"])
        self.assertTrue(resp.context["env_tables"] is not None)

    def test_page_render_never_calls_claude(self):
        self.mk_row("api", DEC1)
        self.page()
        self.run_mock.assert_not_called()
        self.popen_mock.assert_not_called()

    def test_model_display(self):
        self.assertEqual(ai.model_display("claude-opus-5-5"), "Opus 5.5")
        self.assertEqual(ai.model_display("claude-opus-5-5-20261201"), "Opus 5.5")
        self.assertEqual(ai.model_display("claude-sonnet-5-5"), "Sonnet 5.5")
        self.assertEqual(ai.model_display("weird"), "weird")
        self.assertEqual(ai.model_display(""), "")

    def test_ai_comment_context_unit(self):
        self.assertIsNone(ai.ai_comment_context("api", DEC1))
        self.mk_row("api", DEC1, generated_at=None)
        self.assertIsNone(ai.ai_comment_context("ui", DEC1))
        c = ai.ai_comment_context("api", DEC1)
        self.assertIsNone(c["generated_at"])


def timezone_local_str(dt):
    from django.utils import timezone as _tz
    return _tz.localtime(dt).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------
# B-10. 코드 리뷰 반영 (M1 · S1 · S2/S3 · S4 · S6 · nit)
# ---------------------------------------------------------------------------

class WeeklyAiClaudeBinTests(_AiBase):
    """M1 — claude 실행 파일 해석: 환경변수 → PATH(which) → ~/.local/bin/claude, 못 찾으면 안내와 함께 failed."""

    def setUp(self):
        super().setUp()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        os.environ["WEEKLY_AI_CLAUDE_BIN"] = ""          # 환경변수 미설정 상태로

    def patched(self, which=None):
        return (mock.patch("apps.dashboard.weekly_ai.shutil.which", return_value=which),
                mock.patch("apps.dashboard.weekly_ai.Path.home", return_value=self.home))

    def test_env_var_wins(self):
        exe = self.make_exe("explicit")
        with mock.patch.dict(os.environ, {"WEEKLY_AI_CLAUDE_BIN": exe}):
            self.assertEqual(ai.resolve_claude_bin(), exe)

    def test_explicit_missing_path_is_none(self):
        with mock.patch.dict(os.environ, {"WEEKLY_AI_CLAUDE_BIN": "/nonexistent/claude"}):
            self.assertIsNone(ai.resolve_claude_bin())

    def test_falls_back_to_path_lookup_then_local_bin(self):
        w, h = self.patched(which="/usr/bin/claude")
        with w, h:
            self.assertEqual(ai.resolve_claude_bin(), "/usr/bin/claude")
        local = self.home / ".local" / "bin"
        local.mkdir(parents=True)
        (local / "claude").write_text("#!/bin/sh\n")
        (local / "claude").chmod(0o755)
        w, h = self.patched(which=None)
        with w, h:
            self.assertEqual(ai.resolve_claude_bin(), str(local / "claude"))

    def test_not_found_is_none_and_call_claude_fails_with_guidance(self):
        w, h = self.patched(which=None)
        with w, h:
            self.assertIsNone(ai.resolve_claude_bin())
            with self.assertRaisesRegex(ai.WeeklyAiError, "WEEKLY_AI_CLAUDE_BIN 에 claude 절대경로를 설정하세요"):
                ai.call_claude('{"x":1}')
        self.run_mock.assert_not_called()                 # 선검사 — subprocess 를 띄우지 않는다

    def test_generate_stores_failed_with_guidance(self):
        ai.claim("api", THU_FIRST, AFTER_FIRST)
        w, h = self.patched(which=None)
        with w, h:
            row = ai.generate("api", THU_FIRST, date(2026, 12, 20))
        self.assertEqual((row.status, row.body), ("failed", ""))
        self.assertIn("WEEKLY_AI_CLAUDE_BIN", row.error)

    def test_resolved_path_is_used_in_command(self):
        run = self.claude_ok()
        os.environ["WEEKLY_AI_CLAUDE_BIN"] = ""
        w, h = self.patched(which="/opt/found/claude")
        with w, h:
            ai.call_claude('{"x":1}')
        self.assertEqual(run.call_args.args[0][0], "/opt/found/claude")


class WeeklyAiRegenerateTests(_AiBase):
    """S1 — --force 재생성이 실패해도 이전 ok 본문이 남는다 / 재생성 중에도 보인다."""
    TODAY = date(2026, 12, 20)

    def ok_row(self):
        return self.mk_row("api", THU_FIRST, body="- 이전 총평", model="claude-old-1-0", effort="high")

    def test_claim_force_preserves_previous_fields_and_runs(self):
        old = self.ok_row()
        row = ai.claim("api", THU_FIRST, AFTER_FIRST, manual=True, force=True)
        self.assertEqual(row.status, "running")
        self.assertEqual((row.body, row.model, row.effort, row.generated_at),
                         ("- 이전 총평", "claude-old-1-0", "high", old.generated_at))

    def test_failed_regeneration_restores_ok_and_keeps_body(self):
        old = self.ok_row()
        ai.claim("api", THU_FIRST, AFTER_FIRST, manual=True, force=True)
        self.run_mock.side_effect = subprocess.TimeoutExpired("claude", 1)
        row = ai.generate("api", THU_FIRST, self.TODAY)
        self.assertEqual(row.status, "ok")
        self.assertEqual((row.body, row.model, row.effort, row.generated_at),
                         ("- 이전 총평", "claude-old-1-0", "high", old.generated_at))
        self.assertIn("시간 초과", row.error)
        self.assertEqual(ai.ai_comment_context("api", THU_FIRST)["body"], "- 이전 총평")

    def test_output_violation_on_regeneration_also_keeps_body(self):
        self.ok_row()
        ai.claim("api", THU_FIRST, AFTER_FIRST, manual=True, force=True)
        self.claude_ok("- 자세한 건 https://example.com/x 참고")
        row = ai.generate("api", THU_FIRST, self.TODAY)
        self.assertEqual((row.status, row.body, row.error), ("ok", "- 이전 총평", "출력 형식 위반"))

    def test_successful_regeneration_replaces_body_model_and_clears_error(self):
        self.ok_row()
        WeeklyAiComment.objects.update(error="이전 오류")
        ai.claim("api", THU_FIRST, AFTER_FIRST, manual=True, force=True)
        self.claude_ok("- 새 총평")
        row = ai.generate("api", THU_FIRST, self.TODAY)
        self.assertEqual((row.status, row.body, row.error, row.model, row.effort),
                         ("ok", "- 새 총평", "", "claude-opus-5-5", "max"))
        self.assertEqual(row.generated_at, AFTER_FIRST)

    def test_running_row_with_previous_body_still_shown(self):
        self.ok_row()
        ai.claim("api", THU_FIRST, AFTER_FIRST, manual=True, force=True)
        self.assertEqual(WeeklyAiComment.objects.get().status, "running")
        c = ai.ai_comment_context("api", THU_FIRST)
        self.assertEqual(c["body"], "- 이전 총평")

    def test_first_generation_running_or_failed_stays_hidden_and_failed_keeps_no_body(self):
        ai.claim("api", THU_FIRST, AFTER_FIRST)
        self.assertIsNone(ai.ai_comment_context("api", THU_FIRST))        # 처음 생성 중 — body 없음
        self.run_mock.side_effect = subprocess.TimeoutExpired("claude", 1)
        row = ai.generate("api", THU_FIRST, self.TODAY)
        self.assertEqual((row.status, row.body), ("failed", ""))
        self.assertIsNone(ai.ai_comment_context("api", THU_FIRST))


class WeeklyAiMaskingTests(SimpleTestCase):
    """S2/S3 — 마스킹 보강 + 비밀 마스킹 과합 완화."""

    def test_jwt_masked(self):
        out = ai.mask_text("세션 eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnX3ZhbHVl 만료")
        self.assertNotIn("eyJ", out)
        self.assertIn("<jwt>", out)

    def test_landline_without_separator_masked(self):
        for raw in ("0212345678", "021234567", "0311234567", "05112345678"):
            self.assertNotIn(raw, ai.mask_text(f"문의 {raw}"), raw)

    def test_lowercase_account_and_underscore_identifiers_masked(self):
        for raw in ("qa_tester01", "tester01", "qa_tester", "user_kim"):
            out = ai.mask_text(f"계정 {raw} 로그인")
            self.assertNotIn(raw, out, raw)
            self.assertIn("<id>", out)

    def test_uppercase_digit_short_codes_kept(self):
        self.assertEqual(ai.mask_text("계정 AUMB316 이슈"), "계정 AUMB316 이슈")
        self.assertEqual(ai.mask_text("JIRA QA-1234 / PRD-12"), "JIRA QA-1234 / PRD-12")

    def test_suite_names_and_korean_titles_kept(self):
        for raw in ("jk-mapp-regression-api-dev", "am-dweb-regression-api-stg", "[공고뷰] 비로그인 원픽공고 지원"):
            self.assertEqual(ai.mask_text(raw), raw)

    def test_long_base64_and_hex_masked(self):
        for raw in ("A" * 20 + "b" * 20 + "/+=" + "c" * 5, "deadbeef" * 6, "Ab1" * 8):
            out = ai.mask_text(f"값 {raw} 끝")
            self.assertNotIn(raw, out)

    def test_secret_words_alone_are_kept(self):
        for raw in ("Token expired", "password reset 필요", "secret 관리 점검", "bearer 방식 변경"):
            self.assertEqual(ai.mask_text(raw), raw, raw)

    def test_secret_key_value_and_long_values_masked(self):
        for raw, leaked in (("token=abc123", "abc123"), ("Password: hunter2", "hunter2"),
                            ("api_key = zzz999", "zzz999"), ("Bearer abcdefghij0123456789", "abcdefghij0123456789"),
                            ("값 AbCd1234EfGh5678IjKl 사용", "AbCd1234EfGh5678IjKl")):
            self.assertNotIn(leaked, ai.mask_text(raw), raw)

    def test_skip_reason_normalization_masks_before_lowercasing(self):
        # 대문자 코드는 소문자화돼 남고(계정으로 오인해 가리지 않는다), 소문자 계정은 가려진다
        self.assertEqual(ai._norm_reason("계정  AUMB316  이슈"), "계정 aumb316 이슈")
        self.assertEqual(ai._norm_reason("qa_tester01 만료"), "<id> 만료")
        self.assertEqual(ai._norm_reason("   "), "(사유 없음)")


class WeeklyAiGuardrailTests(_AiBase):
    """S4(다이제스트 기준 시점) · S6(--safe-mode, 출력 후검증) · nit."""

    def test_safe_mode_flag_present(self):
        run = self.claude_ok()
        ai.call_claude('{"x":1}')
        self.assertIn("--safe-mode", run.call_args.args[0])

    def test_api_keys_not_forwarded(self):
        run = self.claude_ok()
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": "t"}):
            ai.call_claude('{"x":1}')
        env = run.call_args.kwargs["env"]
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)

    def test_output_with_url_or_code_fence_is_rejected(self):
        for text in ("- 참고 https://example.com/a", "- 링크 HTTP://X.CO", "- 코드\n```\nselect 1\n```"):
            self.claude_ok(text)
            with self.assertRaisesRegex(ai.WeeklyAiError, "출력 형식 위반"):
                ai.call_claude('{"x":1}')

    def test_generate_marks_failed_on_format_violation(self):
        ai.claim("api", THU_FIRST, AFTER_FIRST)
        self.claude_ok("- 자세히는 http://intra/qg 참고")
        row = ai.generate("api", THU_FIRST, date(2026, 12, 20))
        self.assertEqual((row.status, row.body, row.error), ("failed", "", "출력 형식 위반"))

    def test_plain_bullets_and_non_url_colons_pass(self):
        self.claude_ok("- 총평: DEV 장애 집중\n- 원인 http 오류 코드 500 다수")
        self.assertIn("총평", ai.call_claude('{"x":1}'))

    def test_digest_definition_says_pending_is_as_of_deadline(self):
        d = ai.build_digest("api", THU_FIRST, date(2026, 12, 20))
        self.assertIn("판정 대기는 주차 마감 시점 기준", d["definition"])

    def test_stale_after_is_max_of_30min_and_timeout_plus_10min(self):
        self.assertEqual(ai.stale_after(), timedelta(minutes=30))          # 기본 timeout 900s + 10분 = 25분 < 30분
        with mock.patch.dict(os.environ, {"WEEKLY_AI_TIMEOUT": "3600"}):
            self.assertEqual(ai.stale_after(), timedelta(minutes=70))
        with mock.patch.dict(os.environ, {"WEEKLY_AI_TIMEOUT": "60"}):
            self.assertEqual(ai.stale_after(), timedelta(minutes=30))

    def test_long_running_call_not_reclaimed_as_stale(self):
        with mock.patch.dict(os.environ, {"WEEKLY_AI_TIMEOUT": "3600"}):
            row = ai.claim("api", THU_FIRST, AFTER_FIRST)
            self.set_updated(row, AFTER_FIRST - timedelta(minutes=45))    # 30분 넘었지만 timeout+10분(70분) 이내
            self.assertIsNone(ai.claim("api", THU_FIRST, AFTER_FIRST))
            self.set_updated(row, AFTER_FIRST - timedelta(minutes=75))
            self.assertIsNotNone(ai.claim("api", THU_FIRST, AFTER_FIRST))

    def test_claim_preselects_ok_row_without_insert_attempt(self):
        self.mk_row("api", THU_FIRST)
        self.mk_row("ui", THU_FIRST)
        boom = mock.patch.object(WeeklyAiComment.objects, "create", side_effect=AssertionError("INSERT 시도 금지"))
        with boom:
            self.assertIsNone(ai.claim("api", THU_FIRST, AFTER_FIRST))
        with mock.patch.dict(os.environ, {"WEEKLY_AI_ENABLED": "true"}), boom, \
                mock.patch.object(ai, "_spawn") as spawn, self.assertNoLogs("apps.dashboard.weekly_ai", level="ERROR"):
            self.assertEqual(ai.maybe_run_due(AFTER_FIRST), [])
        spawn.assert_not_called()

    def test_model_field_allows_100_chars(self):
        self.assertEqual(WeeklyAiComment._meta.get_field("model").max_length, 100)
        long_model = "claude-" + "m" * 90
        row = self.mk_row("ui", THU_FIRST, model=long_model)
        row.refresh_from_db()
        self.assertEqual(row.model, long_model)


class WeeklyAiCardNoteViewTests(_AiBase):
    """S4 — 카드의 기준 시점 문구."""
    NOW_AFTER = NOW_SAT

    def page(self, kind="api", week=DEC1):
        resp = self.get("dashboard:weekly", now=self.NOW_AFTER, kind=kind, week=week.isoformat())
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_card_shows_basis_note(self):
        self.mk_row("api", DEC1, body="- 총평")
        html = self.page().content.decode()
        self.assertIn("주차 마감(수요일 24:00) 시점 데이터 기준 · 이후 판정/완료분은 표에만 반영", html)

    def test_no_card_no_note(self):
        self.assertNotContains(self.page(), "시점 데이터 기준")

    def test_running_with_previous_body_renders_card(self):
        self.mk_row("api", DEC1, status="running", body="- 이전 본문", generated_at=_kst(2026, 12, 11, 9))
        resp = self.page()
        self.assertIsNotNone(resp.context["ai_comment"])
        self.assertContains(resp, "이전 본문")
