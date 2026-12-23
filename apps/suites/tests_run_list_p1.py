"""Suite Runs 목록 P1/P2 — 적용 조건 칩·페이지 건수·초기화·정렬(sort)·소요시간·범례·빈 결과 분기·next 의 sort/page 보존·페이지네이션."""
import datetime
import re

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import TestSuite, TestSuiteRun
from .views import _format_run_duration, _safe_run_list_next

S = TestSuiteRun.Status
URL = "/suites/runs/"


class _Base(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="p1ops", password="pw", role="qpe_ops")
        self.client.force_login(self.user)
        self.suite = TestSuite.objects.create(name="P1Suite", jenkins_folder_path="p1/a")
        self.now = timezone.now()

    def mk(self, suite=None, status=S.COMPLETED, started=None, dur=None, failed=0, total=1, **kw):
        started = started or self.now
        completed = started + dur if (dur is not None and status == S.COMPLETED) else None
        return TestSuiteRun.objects.create(
            suite=suite or self.suite, status=status, total_jobs=total,
            passed_jobs=max(total - failed, 0), failed_jobs=failed,
            started_at=started, completed_at=completed, **kw)

    def ids(self, query=""):
        resp = self.client.get(URL + query)
        self.assertEqual(resp.status_code, 200)
        return [r.pk for r in resp.context["runs"]], resp


class ChipsAndCountTests(_Base):
    def test_no_filter_shows_all_chip_count_and_no_reset(self):
        self.mk(dur=datetime.timedelta(minutes=1))
        _, resp = self.ids()
        self.assertEqual(resp.context["chips"], [])
        self.assertFalse(resp.context["has_filters"])
        self.assertEqual(resp.context["total_count"], 1)
        html = resp.content.decode()
        self.assertIn("전체</span>", html)
        self.assertIn("이 페이지 1건", html)
        self.assertNotIn("총 1건", html)
        self.assertNotIn(">초기화<", html)

    def test_each_filter_produces_chip_and_reset_button(self):
        self.mk(dur=datetime.timedelta(minutes=1))
        for q in (f"?suite={self.suite.pk}", "?status=completed", "?source=scheduled",
                  "?result=pass", f"?date={self.now.astimezone().date()}"):
            _, resp = self.ids(q)
            self.assertEqual(len(resp.context["chips"]), 1, q)
            html = resp.content.decode()
            self.assertIn(">초기화<", html, q)
            self.assertIn("필터 제거", html, q)

    def test_chip_remove_url_keeps_other_filters_and_sort(self):
        _, resp = self.ids(f"?suite={self.suite.pk}&result=fail&sort=failed_desc")
        by_key = {c["key"]: c for c in resp.context["chips"]}
        self.assertEqual(by_key["suite"]["value"], "P1Suite")
        rm_suite = by_key["suite"]["remove_url"]
        self.assertIn("result=fail", rm_suite)
        self.assertIn("sort=failed_desc", rm_suite)
        self.assertNotIn("suite=", rm_suite)
        rm_result = by_key["result"]["remove_url"]
        self.assertIn(f"suite={self.suite.pk}", rm_result)
        self.assertNotIn("result=", rm_result)
        # aria-label 렌더
        self.assertIn('aria-label="Suite 필터 제거 (P1Suite)"', resp.content.decode())

    def test_invalid_filters_do_not_make_chips(self):
        _, resp = self.ids("?suite=not-a-uuid&result=xx&date=garbage&sort=bogus")
        self.assertEqual(resp.context["chips"], [])
        self.assertFalse(resp.context["has_filters"])

    def test_result_with_noncompleted_status_drops_status_chip(self):
        _, resp = self.ids("?result=fail&status=running")
        keys = [c["key"] for c in resp.context["chips"]]
        self.assertEqual(keys, ["result"])

    def test_invalid_source_and_status_ignored(self):
        self.mk(dur=datetime.timedelta(minutes=1))
        for q in ("?source=foo", "?status=bogus", "?source=foo&status=bogus&result=zzz"):
            ids, resp = self.ids(q)
            self.assertEqual(len(ids), 1, q)
            self.assertEqual(resp.context["chips"], [], q)
            self.assertFalse(resp.context["has_filters"], q)
            self.assertEqual(resp.context["f_source"], "", q)
            self.assertEqual(resp.context["f_status"], "", q)
            self.assertNotIn("트리거:", resp.content.decode())
        # 유효 값은 그대로 칩
        _, resp = self.ids("?source=manual&status=completed")
        self.assertEqual([c["key"] for c in resp.context["chips"]], ["status", "source"])
        # 무효 suite/date 도 칩 없음
        _, resp = self.ids("?suite=nope&date=2026-99-99")
        self.assertEqual(resp.context["chips"], [])
        self.assertFalse(resp.context["has_filters"])

    def test_count_only_queries_when_at_limit(self):
        self.mk(dur=datetime.timedelta(minutes=1))
        # 한도 미만이면 count 쿼리가 추가되지 않는다 — 쿼리 수가 행 수에 무관하고 COUNT 가 없다.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as c1:
            self.client.get(URL)
        for _ in range(3):
            self.mk(dur=datetime.timedelta(minutes=1))
        with CaptureQueriesContext(connection) as c2:
            self.client.get(URL)
        self.assertEqual(len(c1), len(c2))
        self.assertFalse(any(q["sql"].lstrip().upper().startswith("SELECT COUNT(") for q in c2.captured_queries
                             if "suites_test_suite_run" in q["sql"]))


class PaginationTests(_Base):
    """page(1-base)·고정 page_size=50 — count() 없이 offset/limit+1 로 다음 페이지 유무만 판정."""

    def bulk(self, n, suite=None, **kw):
        base = self.now - datetime.timedelta(days=2)
        TestSuiteRun.objects.bulk_create([
            TestSuiteRun(suite=suite or self.suite, status=S.COMPLETED, total_jobs=1, passed_jobs=1,
                         started_at=base + datetime.timedelta(seconds=i),
                         completed_at=base + datetime.timedelta(seconds=i + 5), **kw)
            for i in range(n)])

    def test_page_size_and_has_next(self):
        self.bulk(120)
        ids1, r1 = self.ids()
        ids2, r2 = self.ids("?page=2")
        ids3, r3 = self.ids("?page=3")
        self.assertEqual((len(ids1), len(ids2), len(ids3)), (50, 50, 20))
        self.assertEqual(len(set(ids1) | set(ids2) | set(ids3)), 120)  # 중복·누락 없음
        self.assertEqual((r1.context["has_next"], r2.context["has_next"], r3.context["has_next"]),
                         (True, True, False))
        self.assertEqual((r1.context["has_prev"], r2.context["has_prev"], r3.context["has_prev"]),
                         (False, True, True))
        self.assertEqual(r3.context["total_count"], 20)

    def test_exactly_page_size_has_no_next(self):
        self.bulk(50)
        ids, resp = self.ids()
        self.assertEqual(len(ids), 50)
        self.assertFalse(resp.context["has_next"])
        html = resp.content.decode()
        self.assertNotIn('aria-label="페이지 이동"', html)  # 1페이지뿐이면 페이저 없음
        self.assertIn("이 페이지 50건", html)

    def test_honest_count_text_no_total_or_100_cap(self):
        self.bulk(105)
        _, resp = self.ids()
        html = resp.content.decode()
        self.assertIn("이 페이지 50건", html)
        self.assertIn("1 페이지", html)
        self.assertIn("다음 페이지에 더 있습니다", html)
        for gone in ("총 105건", "총 50건", "100건 이상", "최근 100건만 표시"):
            self.assertNotIn(gone, html)

    def test_nav_links_and_aria_current(self):
        self.bulk(120)
        _, resp = self.ids("?page=2")
        html = resp.content.decode()
        self.assertIn('<nav class="rl-pager" aria-label="페이지 이동">', html)
        self.assertIn('aria-current="page">2 페이지</span>', html)
        self.assertEqual(resp.context["prev_url"], "/suites/runs/")  # page=1 은 파라미터 생략
        self.assertEqual(resp.context["next_url"], "/suites/runs/?page=3")
        self.assertIn('href="/suites/runs/?page=3"', html)
        _, resp = self.ids("?page=3")
        html = resp.content.decode()
        self.assertEqual(resp.context["prev_url"], "/suites/runs/?page=2")
        self.assertEqual(resp.context["next_url"], "")
        self.assertIn("마지막 페이지", html)
        self.assertNotIn("다음 페이지 &rsaquo;", html)

    def test_invalid_page_is_first_page(self):
        self.bulk(60)
        first, _ = self.ids()
        for bad in ("0", "-3", "abc", "", "1.5", "%20", "9" * 40):
            ids, resp = self.ids(f"?page={bad}")
            if bad == "9" * 40:
                self.assertEqual(ids, [])  # 상한 clamp → 빈 페이지(500 아님)
                continue
            self.assertEqual(ids, first, bad)
            self.assertEqual(resp.context["page"], 1, bad)

    def test_page_beyond_last_shows_empty_state_with_first_page_link(self):
        self.bulk(10)
        ids, resp = self.ids("?page=9")
        self.assertEqual(ids, [])
        html = resp.content.decode()
        self.assertIn("이 페이지에 표시할 Run 이 없습니다", html)
        self.assertIn('class="empty-state"', html)
        self.assertIn("첫 페이지로", html)
        self.assertIn('aria-label="페이지 이동"', html)  # 이전 페이지 링크 제공

    def test_filters_and_sort_preserved_in_page_links(self):
        other = TestSuite.objects.create(name="Other", jenkins_folder_path="o/a")
        self.bulk(120)
        self.bulk(5, suite=other)
        q = f"?suite={self.suite.pk}&status=completed&result=pass&sort=started_asc"
        _, resp = self.ids(q)
        self.assertTrue(resp.context["has_next"])
        nxt = resp.context["next_url"]
        for part in (f"suite={self.suite.pk}", "status=completed", "result=pass", "sort=started_asc", "page=2"):
            self.assertIn(part, nxt)
        ids2, resp2 = self.ids(nxt.replace("/suites/runs/", ""))
        self.assertEqual(len(ids2), 50)
        self.assertTrue(all(r.suite_id == self.suite.pk for r in resp2.context["runs"]))
        self.assertIn("sort=started_asc", resp2.context["prev_url"])
        self.assertNotIn("page=", resp2.context["prev_url"])

    def test_filter_sort_chip_reset_links_drop_page(self):
        self.bulk(120)
        _, resp = self.ids(f"?suite={self.suite.pk}&sort=duration_desc&page=2")
        self.assertEqual(resp.context["page"], 2)
        for c in resp.context["chips"]:
            self.assertNotIn("page=", c["remove_url"])
        for link in resp.context["sort_links"].values():
            self.assertNotIn("page=", link["url"])
        self.assertEqual(resp.context["reset_url"], "/suites/runs/")
        # 폼 제출은 page 를 싣지 않는다(= 필터 변경 시 1 페이지) — hidden 은 sort 만
        html = resp.content.decode()
        self.assertIn('<input type="hidden" name="sort" value="duration_desc">', html)
        self.assertNotIn('name="page"', html)

    def test_detail_links_carry_page_for_return(self):
        self.bulk(60)
        ids, resp = self.ids("?page=2&sort=started_asc")
        html = resp.content.decode()
        self.assertRegex(html, r"\?next=[^\"]*page%3D2")
        # 상세에서 돌아오면 같은 페이지
        run = TestSuiteRun.objects.get(pk=ids[0])
        d = self.client.get(f"/suites/runs/{run.pk}/", {"next": "/suites/runs/?sort=started_asc&page=2"})
        self.assertEqual(d.context["back_to_list_url"], "/suites/runs/?sort=started_asc&page=2")

    def test_dashboard_drilldown_first_page_unchanged(self):
        self.bulk(60)
        ids_default, _ = self.ids()
        ids_p1, _ = self.ids("?page=1")
        self.assertEqual(ids_default, ids_p1)
        ids_d, resp = self.ids(f"?date={(self.now - datetime.timedelta(days=2)).astimezone().date()}&result=pass")
        self.assertEqual(resp.context["page"], 1)

    def test_query_uses_offset_limit_plus_one_without_count(self):
        self.bulk(120)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as c:
            self.client.get(URL + "?page=2")
        run_sql = [q["sql"] for q in c.captured_queries if "suites_test_suite_run" in q["sql"]]
        self.assertTrue(run_sql)  # 대상 테이블을 실제로 조회했는지(공허한 통과 방지)
        # annotate_triage 의 집계 COUNT(...) 는 있어도 되지만, 최상위 «SELECT COUNT(*)» 총건수 쿼리는 없다
        self.assertFalse(any(s.lstrip().upper().startswith("SELECT COUNT(") for s in run_sql))
        self.assertTrue(any("LIMIT 51" in s and "OFFSET 50" in s for s in run_sql), run_sql[-1][-200:])

    def test_query_count_independent_of_page(self):
        self.bulk(120)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        counts = []
        for q in ("", "?page=2", "?page=3"):
            with CaptureQueriesContext(connection) as c:
                self.client.get(URL + q)
            counts.append(len(c))
        self.assertEqual(len(set(counts)), 1, counts)


class SafeNextPageTests(_Base):
    def _next(self, query):
        from django.test import RequestFactory
        return _safe_run_list_next(RequestFactory().get("/suites/runs/1/", {"next": "/suites/runs/" + query}))

    def test_positive_page_kept(self):
        self.assertEqual(self._next("?result=fail&page=3"), "/suites/runs/?result=fail&page=3")

    def test_bad_page_dropped(self):
        for bad in ("0", "-1", "abc", "1.5", "9999999", "%EF%BC%92"):  # 전각 숫자 포함
            self.assertEqual(self._next(f"?result=fail&page={bad}"), "/suites/runs/?result=fail", bad)

    def test_page_value_normalized(self):
        self.assertEqual(self._next("?page=007"), "/suites/runs/?page=7")


class SortTests(_Base):
    def setUp(self):
        super().setUp()
        t0 = self.now - datetime.timedelta(hours=10)
        # a: 가장 일찍 시작, 가장 늦게 완료(길다) / b: 중간 / c: 늦게 시작, 짧다 / run: 미완료
        self.a = self.mk(started=t0, dur=datetime.timedelta(hours=9), failed=0)
        self.b = self.mk(started=t0 + datetime.timedelta(hours=2), dur=datetime.timedelta(minutes=30), failed=3, total=5)
        self.c = self.mk(started=t0 + datetime.timedelta(hours=4), dur=datetime.timedelta(seconds=45), failed=1)
        self.r = self.mk(status=S.RUNNING, started=t0 + datetime.timedelta(hours=5))

    def default_order(self):
        # 기존 동작: -Coalesce(completed_at, started_at)
        return [r.pk for r in sorted(
            TestSuiteRun.objects.all(), key=lambda r: r.completed_at or r.started_at, reverse=True)]

    def test_no_sort_param_keeps_legacy_order(self):
        ids, resp = self.ids()
        self.assertEqual(ids, self.default_order())
        self.assertEqual(resp.context["sort_label"], "최근 완료순")
        self.assertIn("정렬: 최근 완료순", resp.content.decode())

    def test_invalid_sort_falls_back_to_default(self):
        for bad in ("bogus", "started", "-started_at", "failed_jobs", "duration_desc;drop"):
            ids, resp = self.ids(f"?sort={bad}")
            self.assertEqual(ids, self.default_order(), bad)
            self.assertEqual(resp.context["f_sort"], "", bad)

    def test_started_desc_asc(self):
        ids, _ = self.ids("?sort=started_desc")
        self.assertEqual(ids, [self.r.pk, self.c.pk, self.b.pk, self.a.pk])
        ids, resp = self.ids("?sort=started_asc")
        self.assertEqual(ids, [self.a.pk, self.b.pk, self.c.pk, self.r.pk])
        self.assertEqual(resp.context["sort_label"], "시작 오래된순")

    def test_duration_sort_incomplete_last(self):
        ids, _ = self.ids("?sort=duration_desc")
        self.assertEqual(ids, [self.a.pk, self.b.pk, self.c.pk, self.r.pk])
        ids, _ = self.ids("?sort=duration_asc")
        self.assertEqual(ids, [self.c.pk, self.b.pk, self.a.pk, self.r.pk])

    def test_failed_desc(self):
        ids, _ = self.ids("?sort=failed_desc")
        self.assertEqual(ids[0], self.b.pk)
        self.assertEqual(ids[1], self.c.pk)

    def test_sort_keeps_filters_applied(self):
        ids, _ = self.ids("?result=pass&sort=started_asc")
        self.assertEqual(ids, [self.a.pk])

    def test_header_links_toggle_and_aria_sort(self):
        _, resp = self.ids("?sort=started_desc&status=completed")
        links = resp.context["sort_links"]
        self.assertIn("sort=started_asc", links["started"]["url"])
        self.assertIn("status=completed", links["started"]["url"])
        self.assertEqual(links["started"]["aria"], "descending")
        self.assertEqual(links["duration"]["aria"], "none")
        html = resp.content.decode()
        self.assertIn('aria-sort="descending"', html)
        self.assertIn("▼ 최신순", html)
        # 복합 열(Pass/Fail/Total) th 에는 aria-sort 없이 정렬 링크에 문장형 aria-label
        self.assertIn('aria-label="실패 건수순 정렬 (현재: 정렬 안 함)"', html)
        _, resp = self.ids("?sort=failed_desc")
        html = resp.content.decode()
        self.assertIn('aria-label="실패 건수순 정렬 (현재: 내림차순)"', html)
        self.assertNotRegex(html, r"<th aria-sort=[^>]*>통과")
        _, resp = self.ids("?sort=duration_asc")
        self.assertEqual(resp.context["sort_links"]["duration"]["aria"], "ascending")
        self.assertIn("sort=duration_desc", resp.context["sort_links"]["duration"]["url"])
        # failed: 재클릭 = 기본 복귀
        _, resp = self.ids("?sort=failed_desc")
        self.assertNotIn("sort=", resp.context["sort_links"]["failed"]["url"])

    def test_filter_form_carries_sort(self):
        _, resp = self.ids("?sort=failed_desc")
        self.assertIn('<input type="hidden" name="sort" value="failed_desc">', resp.content.decode())
        _, resp = self.ids()
        self.assertNotIn('name="sort"', resp.content.decode())


class DurationDisplayTests(_Base):
    def test_format(self):
        self.assertEqual(_format_run_duration(45), "45s")
        self.assertEqual(_format_run_duration(185), "3m 05s")
        self.assertEqual(_format_run_duration(3720), "1h 02m")
        self.assertEqual(_format_run_duration(-5), "0s")

    def test_rows(self):
        done = self.mk(dur=datetime.timedelta(minutes=3, seconds=5))
        run = self.mk(status=S.RUNNING, started=self.now - datetime.timedelta(minutes=2))
        pend = TestSuiteRun.objects.create(suite=self.suite, status=S.PENDING)  # started_at 없음
        _, resp = self.ids()
        by = {r.pk: r for r in resp.context["runs"]}
        self.assertEqual(by[done.pk].duration_text, "3m 05s")
        self.assertTrue(by[run.pk].duration_text.startswith("2m"))
        self.assertTrue(by[run.pk].duration_running)
        self.assertEqual(by[pend.pk].duration_text, "-")
        html = resp.content.decode()
        self.assertIn("(진행 중)", html)
        self.assertIn("3m 05s", html)

    def test_started_shows_year(self):
        r = self.mk(started=timezone.make_aware(datetime.datetime(2026, 3, 4, 5, 6)),
                    dur=datetime.timedelta(seconds=1))
        _, resp = self.ids()
        self.assertIn("2026-03-04 05:06", resp.content.decode())
        self.assertIn("(KST)", resp.content.decode())
        self.assertTrue(r.pk)


class LegendBadgeEmptyTests(_Base):
    def test_legend_and_header_hints(self):
        _, resp = self.ids()
        html = resp.content.decode()
        self.assertIn("<summary>상태·결과란?</summary>", html)
        self.assertIn("Skip·중단을 포함한 원시 실패 Job 수 — 결과 배지는 실제 장애 기준", html)
        self.assertIn("실제 장애만 (Skip·중단 제외)", html)

    def test_status_badge_classes(self):
        self.mk(status=S.PENDING)
        self.mk(status=S.COMPLETED, dur=datetime.timedelta(seconds=3))
        self.mk(status=S.RUNNING)
        html = self.ids()[1].content.decode()
        self.assertIn("status-badge status-pending", html)
        self.assertIn("status-badge status-done", html)
        self.assertIn("status-badge status-running", html)
        # 상태어 한글 통일 (영문 Running/Pending/Completed 노출 없음)
        for ko in ("status-pending\">대기<", "status-done\">완료<", "status-running\">실행 중<"):
            self.assertIn(ko, html)
        for en in (">Running<", ">Pending<", ">Completed<", ">Detail<", "Pass / "):
            self.assertNotIn(en, html)

    def test_status_filter_labels_korean(self):
        _, resp = self.ids("?status=completed")
        html = resp.content.decode()
        self.assertEqual(resp.context["chips"][0]["value"], "완료")
        self.assertIn('<option value="pending" >대기</option>', html.replace('selected', ''))
        self.assertIn(">실행 중</option>", html)
        self.assertNotIn(">Completed</option>", html)

    def test_empty_with_filter_vs_without(self):
        _, resp = self.ids("?result=fail")
        html = resp.content.decode()
        self.assertIn("조건에 맞는 Run 이 없습니다", html)
        self.assertIn("필터 초기화", html)
        self.assertIn('class="empty-state"', html)
        self.assertIn("empty-state-title", html)
        self.assertRegex(html, r'<a href="/suites/runs/" class="btn btn-secondary">필터 초기화</a>')
        _, resp = self.ids()
        html = resp.content.decode()
        self.assertIn("표시할 Run 이 없습니다.", html)
        self.assertIn('class="empty-state"', html)
        self.assertNotIn("조건에 맞는 Run 이 없습니다", html)


class FilterSemanticsUnchangedTests(_Base):
    def test_fail_pass_semantics(self):
        passed = self.mk(failed=0, dur=datetime.timedelta(seconds=5))
        failed = self.mk(failed=1, dur=datetime.timedelta(seconds=5))
        running = self.mk(status=S.RUNNING)
        ids, _ = self.ids("?result=pass")
        self.assertEqual(ids, [passed.pk])
        ids, _ = self.ids("?result=fail")
        self.assertEqual(ids, [failed.pk])
        self.assertNotIn(running.pk, ids)

    def test_fail_filter_with_sort_still_excludes_aborted(self):
        from .models import TestSuiteJob, TestSuiteJobRun
        run = self.mk(failed=1, dur=datetime.timedelta(seconds=5))
        job = TestSuiteJob.objects.create(suite=self.suite, job_name="j", job_full_path="p1/j", order=0)
        TestSuiteJobRun.objects.create(suite_run=run, job=job, status=TestSuiteJobRun.Status.ABORTED)
        real = self.mk(failed=1, dur=datetime.timedelta(seconds=5))
        job2 = TestSuiteJob.objects.create(suite=self.suite, job_name="j2", job_full_path="p1/j2", order=1)
        TestSuiteJobRun.objects.create(suite_run=real, job=job2, status=TestSuiteJobRun.Status.FAILURE)
        ids, _ = self.ids("?result=fail&sort=duration_desc")
        self.assertEqual(ids, [real.pk])


class NextKeepsSortTests(_Base):
    def _back(self, nxt):
        run = self.mk(dur=datetime.timedelta(seconds=1))
        resp = self.client.get(f"/suites/runs/{run.pk}/", {"next": nxt})
        self.assertEqual(resp.status_code, 200)
        return resp.context["back_to_list_url"]

    def test_sort_preserved(self):
        self.assertEqual(self._back("/suites/runs/?result=fail&sort=duration_desc"),
                         "/suites/runs/?result=fail&sort=duration_desc")

    def test_invalid_sort_dropped(self):
        self.assertEqual(self._back("/suites/runs/?sort=evil&result=fail"), "/suites/runs/?result=fail")

    def test_list_links_carry_full_path_with_sort(self):
        run = self.mk(dur=datetime.timedelta(seconds=1))
        resp = self.client.get(URL + "?sort=started_asc")
        html = resp.content.decode()
        self.assertTrue(re.search(rf"/suites/runs/{run.pk}/\?next=[^\"]*sort%3Dstarted_asc", html), html[-1500:])


class OrderTieBreakerTests(_Base):
    """동률(같은 시각·같은 실패 수) 에서도 OFFSET 페이지 경계에서 행이 중복/누락되지 않게 -pk tie-breaker 로 순서가 확정된다."""

    def test_ties_have_deterministic_pk_desc_order_for_every_sort(self):
        runs = [self.mk(started=self.now, dur=datetime.timedelta(minutes=1), failed=1) for _ in range(5)]
        expected = sorted((r.pk for r in runs), reverse=True)
        for q in ("", "?sort=started_desc", "?sort=started_asc", "?sort=duration_desc",
                  "?sort=duration_asc", "?sort=failed_desc"):
            ids, _ = self.ids(q)
            self.assertEqual(ids, expected, q)

    def test_pages_do_not_overlap_or_skip_on_ties(self):
        for _ in range(60):
            self.mk(started=self.now, dur=datetime.timedelta(minutes=1))
        p1, _ = self.ids("?sort=failed_desc")
        p2, _ = self.ids("?sort=failed_desc&page=2")
        self.assertEqual(len(p1), 50)
        self.assertEqual(len(p2), 10)
        self.assertFalse(set(p1) & set(p2))
        self.assertEqual(len(set(p1) | set(p2)), 60)
