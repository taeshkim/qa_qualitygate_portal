"""Weekly 지표(주간 실패 집계) — apps/dashboard/weekly.py · views.weekly / weekly_items."""
from datetime import date, datetime, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.dashboard import weekly as W
from apps.suites.models import (
    JobRunFailedStep, JobRunStepStat, TapCaseTriage, TapRun, TapRunCases, TapSuite,
    TestSuite, TestSuiteJob, TestSuiteJobRun, TestSuiteRun,
)


def _dt(d, h=10):
    return timezone.make_aware(datetime(d.year, d.month, d.day, h, 0))


THU = date(2026, 12, 10)   # 목요일


class WeekMathTests(TestCase):
    def test_week_start_is_thursday(self):
        for off in range(7):
            self.assertEqual(W.week_start_of(THU + timedelta(days=off)), THU)
        self.assertEqual(W.week_start_of(THU - timedelta(days=1)), THU - timedelta(days=7))

    def test_labels(self):
        self.assertEqual(W.week_label(THU), "2026년 12월 2주차")
        self.assertEqual(W.week_label(date(2026, 12, 3)), "2026년 12월 1주차")
        self.assertEqual(W.week_label(date(2026, 12, 31)), "2026년 12월 5주차")
        self.assertEqual(W.day_text(THU), "12/10(목)")

    def test_bounds_are_local_midnight(self):
        lo, hi = W.week_bounds(THU)
        self.assertEqual(timezone.localtime(lo).strftime("%Y-%m-%d %H:%M"), "2026-12-10 00:00")
        self.assertEqual(timezone.localtime(hi).strftime("%Y-%m-%d %H:%M"), "2026-12-17 00:00")

    def test_resolve_week_invalid_falls_back_to_latest_finished(self):
        today = date(2026, 12, 16)   # 수요일 — 현재 주(집계 중) = 12/10 시작, 마감된 최근 주 = 12/3 시작
        prev = THU - timedelta(days=7)
        self.assertEqual(W.resolve_week("garbage", today), prev)
        self.assertEqual(W.resolve_week("", today), prev)
        self.assertEqual(W.resolve_week(None, today), prev)
        self.assertEqual(W.resolve_week("2026-12-13", today), THU)   # 명시한 주는 현재 주여도 그대로
        # 목요일 당일(새 주 시작): 직전 주가 막 마감됐으므로 그 주가 기본
        self.assertEqual(W.resolve_week("", date(2026, 12, 17)), THU)


class _Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        U = get_user_model()
        cls.ops = U.objects.create_user("wk_ops", password="pw", role="qpe_ops")
        cls.viewer = U.objects.create_user("wk_viewer", password="pw", role="viewer")


class ApiWeeklyTests(_Base):
    def setUp(self):
        self.suite = TestSuite.objects.create(name="WkSuite", jenkins_folder_path="w/p")
        self.n = 0

    def _job(self, day, hour=10, *, status="failure", verdict="", stat_failed=None, steps=()):
        """steps = [(name, verdict, reason)]"""
        self.n += 1
        run = TestSuiteRun.objects.create(
            suite=self.suite, status="completed", started_at=_dt(day, hour), completed_at=_dt(day, hour))
        job = TestSuiteJob.objects.create(suite=self.suite, job_name=f"j{self.n}", job_full_path=f"w/j{self.n}")
        jr = TestSuiteJobRun.objects.create(suite_run=run, job=job, status=status, verdict=verdict)
        if stat_failed is not None:
            JobRunStepStat.objects.create(job_run=jr, passed=1, failed=stat_failed)
        for i, (name, v, reason) in enumerate(steps):
            JobRunFailedStep.objects.create(job_run=jr, seq=i, name=name, verdict=v, reason=reason)
        return jr

    def test_step_counts_skip_pending_and_no_detail_padding(self):
        # 스텝 통계 failed=4: 스텝 행 3건(failure/skip(사유)/미분류) → 장애 3(=4−1) = 확정 1 + 대기 1 + «상세 없음» 1
        self._job(THU, stat_failed=4, steps=[("s-fail", "failure", ""), ("s-skip", "skip", "환경 이슈"), ("s-pend", "", "")])
        rows = W.api_rows(*W.week_bounds(THU))
        by = {r["target"]: r for r in rows}
        self.assertEqual(len(rows), 4)
        self.assertEqual(by["s-skip"]["verdict"], "skip")
        self.assertEqual(by["s-skip"]["reason"], "환경 이슈")
        self.assertEqual(by["s-fail"]["verdict_label"], "장애")
        self.assertEqual(by["s-pend"]["verdict"], "pending")
        self.assertEqual(by[W.NO_DETAIL]["verdict"], "pending")
        counts = W.day_counts("api", THU)[THU]
        self.assertEqual(counts, {"failure": 3, "skip": 1, "pending": 2})

    def test_failure_rows_carry_failure_reason(self):
        """장애(Failure) 판정 행도 판정 사유(reason)를 담고, 조치사항(action)은 Skip 행에만 담는다. 미분류는 빈 값."""
        self._job(THU, stat_failed=3, steps=[("s-fail", "failure", "배포 장애"), ("s-skip", "skip", "환경 이슈"),
                                              ("s-pend", "", "")])
        JobRunFailedStep.objects.filter(name="s-skip").update(action="재배포")
        JobRunFailedStep.objects.filter(name="s-fail").update(action="무시되어야 함")   # 방어: 장애 행 action 은 노출 안 함
        by = {r["target"]: r for r in W.api_rows(*W.week_bounds(THU))}
        self.assertEqual((by["s-fail"]["verdict"], by["s-fail"]["reason"], by["s-fail"]["action"]),
                         ("failure", "배포 장애", ""))
        self.assertEqual((by["s-skip"]["reason"], by["s-skip"]["action"]), ("환경 이슈", "재배포"))
        self.assertEqual((by["s-pend"]["reason"], by["s-pend"]["action"]), ("", ""))

    def test_legacy_job_rules_match_dashboard(self):
        self._job(THU, status="failure")                       # 통계 없음 + 미분류 → 장애 1(판정 대기)
        self._job(THU, status="failure", verdict="skip")       # Skip 1
        self._job(THU, status="aborted", verdict="failure")    # 확정 장애 1
        self._job(THU, status="aborted", verdict="")           # 미분류 ABORTED → 집계 제외
        c = W.day_counts("api", THU)[THU]
        self.assertEqual(c, {"failure": 2, "skip": 1, "pending": 1})

    def test_week_boundary_thursday_midnight(self):
        self._job(THU, hour=0, stat_failed=1, steps=[("a", "failure", "")])                         # 포함(목 00:xx)
        self._job(THU - timedelta(days=1), hour=23, stat_failed=1, steps=[("b", "failure", "")])    # 전주 수요일
        self._job(THU + timedelta(days=7), hour=0, stat_failed=1, steps=[("c", "failure", "")])      # 다음 주 목요일
        rows = W.api_rows(*W.week_bounds(THU))
        self.assertEqual([r["target"] for r in rows], ["a"])

    def test_totals_match_rows_and_future_days_none(self):
        self._job(THU, stat_failed=1, steps=[("a", "failure", "")])
        today = THU + timedelta(days=2)
        days, totals, pending = W.weekly_table("api", THU, today)
        self.assertEqual([d["state"] for d in days], ["past", "past", "today", "future", "future", "future", "future"])
        self.assertEqual(days[0]["failure"], 1)
        self.assertTrue(days[0]["failure_url"])
        self.assertIsNone(days[0]["skip_url"])
        self.assertEqual(days[0]["skip"], 0)
        self.assertIsNone(days[3]["failure"])
        self.assertEqual(totals["failure"], 1)
        self.assertEqual(pending, 0)

    def test_future_week_not_aggregated(self):
        today = THU + timedelta(days=2)
        days, totals, _ = W.weekly_table("api", THU + timedelta(days=7), today)
        self.assertTrue(all(d["failure"] is None for d in days))
        self.assertIsNone(totals["total"])

    def test_views_viewer_can_get_and_paginate(self):
        for i in range(55):
            self._job(THU, stat_failed=1, steps=[(f"s{i}", "failure", "")])
        self.client.force_login(self.viewer)
        r = self.client.get("/weekly/", {"kind": "api", "week": THU.isoformat()})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["totals"]["failure"], 55)
        self.assertEqual(r.context["week"]["label"], "2026년 12월 2주차")
        r = self.client.get("/weekly/items/",
                            {"kind": "api", "week": THU.isoformat(), "type": "failure", "page": 2})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.context["rows"]), 5)
        self.assertEqual(r.context["counts"]["total"], 55)
        self.assertIn("kind=api", r.context["pg"]["qs"])
        self.assertIn("week=2026-12-10", r.context["pg"]["qs"])
        self.assertIn("type=failure", r.context["pg"]["qs"])
        # 주 밖의 day 는 무시
        r = self.client.get("/weekly/items/",
                            {"kind": "api", "week": THU.isoformat(), "day": "2026-01-01"})
        self.assertIsNone(r.context["day"])

    def test_viewer_middleware_allows_weekly_and_anonymous_redirects(self):
        self.client.force_login(self.viewer)
        for path in ("/weekly/", "/weekly/items/"):
            self.assertEqual(self.client.get(path).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get("/weekly/").status_code, 302)


class UiWeeklyTests(_Base):
    def setUp(self):
        self.ts = TapSuite.objects.create(tap_id=9901, name="WkUi", case_count=5)
        self.sid = 5000

    def _run(self, day, *, failed, cases=None, triage=(), hour=10):
        self.sid += 1
        run = TapRun.objects.create(
            tap_suite=self.ts, session_id=self.sid, status="completed", passed=3, failed=failed,
            started_at=_dt(day, hour), finished_at=_dt(day, hour))
        if cases is not None:
            TapRunCases.objects.create(run=run, cases_json=cases)
        for cid, title, verdict, reason in triage:
            TapCaseTriage.objects.create(run=run, case_id=cid, case_title=title, verdict=verdict, reason=reason)
        return run

    def test_counts_rows_and_no_detail_when_json_missing(self):
        cases = [{"case_id": 1, "title": "C1", "status": "failed", "tap_case_url": "http://tap/1"},
                 {"case_id": "2", "title": "C2", "status": "error"},
                 {"case_id": 3, "title": "ok", "status": "passed"}]
        self._run(THU, failed=2, cases=cases, triage=[(2, "C2", "skip", "flaky")])
        self._run(THU, failed=3, cases=None, triage=[(9, "T9", "skip", "env")], hour=11)    # 케이스 JSON 없음
        today = THU + timedelta(days=1)
        c = W.day_counts("ui", THU)[THU]
        self.assertEqual(c, {"failure": 3, "skip": 2, "pending": 3})
        counts, rows, pg = W.ui_items(THU, None, "all", lambda total: ({"total": total}, 0, 50))
        self.assertEqual(counts, {"failure": 3, "skip": 2, "total": 5})
        self.assertEqual(len(rows), 5)
        self.assertEqual(sum(1 for r in rows if r["target"] == W.NO_DETAIL), 2)   # JSON 없는 run: 장애 2건(3−1)
        c1 = next(r for r in rows if r["target"] == "C1")
        self.assertEqual(c1["tap_url"], "http://tap/1")
        self.assertEqual(c1["verdict"], "pending")
        sk = next(r for r in rows if r["target"] == "C2")
        self.assertEqual((sk["verdict"], sk["reason"]), ("skip", "flaky"))
        # 최신 Run 순 — 11시 run 이 먼저
        self.assertEqual(timezone.localtime(rows[0]["when"]).hour, 11)

    def test_failure_rows_carry_failure_reason_ui(self):
        cases = [{"case_id": 1, "title": "C1", "status": "failed"}, {"case_id": 2, "title": "C2", "status": "failed"},
                 {"case_id": 3, "title": "C3", "status": "failed"}]
        run = self._run(THU, failed=3, cases=cases,
                        triage=[(1, "C1", "failure", "서버 장애"), (2, "C2", "skip", "flaky")])
        TapCaseTriage.objects.filter(run=run, case_id=1).update(action="무시되어야 함")
        TapCaseTriage.objects.filter(run=run, case_id=2).update(action="스크립트 수정")
        _, rows, _pg = W.ui_items(THU, None, "all", lambda total: ({"total": total}, 0, 50))
        by = {r["target"]: r for r in rows}
        self.assertEqual((by["C1"]["verdict"], by["C1"]["reason"], by["C1"]["action"]), ("failure", "서버 장애", ""))
        self.assertEqual((by["C2"]["reason"], by["C2"]["action"]), ("flaky", "스크립트 수정"))
        self.assertEqual((by["C3"]["verdict"], by["C3"]["reason"]), ("pending", ""))

    def test_retried_runs_and_non_completed_excluded(self):
        first = self._run(THU, failed=5, cases=[])
        retry = self._run(THU, failed=1, cases=[], hour=11)
        TapRun.objects.filter(pk=retry.pk).update(retry_origin=first)       # first 는 재시도됨 → 제외
        self._run(THU, failed=7, cases=[]).__class__.objects.filter(session_id=self.sid).update(status="running")
        self.assertEqual(W.day_counts("ui", THU)[THU]["failure"], 1)

    def test_paging_reads_only_needed_runs(self):
        for i in range(3):
            self._run(THU, failed=30, cases=[{"case_id": 100 + j, "title": f"t{i}-{j}", "status": "failed"} for j in range(30)],
                      hour=10 + i)
        self.client.force_login(self.viewer)
        r = self.client.get("/weekly/items/", {"kind": "ui", "week": THU.isoformat(), "page": 2})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.context["rows"]), 40)
        self.assertEqual(r.context["counts"]["total"], 90)
        self.assertEqual(r.context["pg"]["num_pages"], 2)
