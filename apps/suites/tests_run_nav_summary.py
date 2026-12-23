"""Suite Run 상세 — 목록 복귀(next 검증)·실패 요약 배너·실패만 보기 토글 훅·빈 Job 행."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import set_script_prefix
from django.utils import timezone

from .models import TestSuite, TestSuiteJob, TestSuiteJobRun, TestSuiteRun
from .views import _run_status_context

JR = TestSuiteJobRun


class _Base(TestCase):
    _n = 0

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="navops", password="pw", role="qpe_ops")
        self.client.force_login(self.user)

    def make_run(self, specs, status=TestSuiteRun.Status.COMPLETED, stages=None):
        """specs: [(status, verdict), ...]. failed_jobs = failure+aborted 합(운영 저장 규칙)."""
        _Base._n += 1
        n = _Base._n
        suite = TestSuite.objects.create(name=f"nav-{n}", jenkins_folder_path=f"nav/p{n}")
        failed = sum(1 for st, _ in specs if st in (JR.Status.FAILURE, JR.Status.ABORTED))
        run = TestSuiteRun.objects.create(
            suite=suite, status=status, total_jobs=len(specs), failed_jobs=failed,
            passed_jobs=sum(1 for st, _ in specs if st == JR.Status.SUCCESS),
            started_at=timezone.now(), completed_at=timezone.now(), seq_no=n)
        jrs = []
        for i, (st, verdict) in enumerate(specs):
            job = TestSuiteJob.objects.create(
                suite=suite, job_name=f"job{n}_{i}", job_full_path=f"nav/j{n}-{i}", order=i)
            jrs.append(JR.objects.create(
                suite_run=run, job=job, status=st, verdict=verdict,
                console_output="boom" if st != JR.Status.SUCCESS else "",
                stages_json=(stages or {}).get(i, [])))
        return run, jrs


class NextValidationTests(_Base):
    def _back(self, nxt=None):
        run, _ = self.make_run([(JR.Status.SUCCESS, "")])
        url = f"/suites/runs/{run.pk}/"
        resp = self.client.get(url, {"next": nxt} if nxt is not None else {})
        self.assertEqual(resp.status_code, 200)
        return resp.context["back_to_list_url"]

    def test_internal_list_path_with_filters_kept(self):
        self.assertEqual(self._back("/suites/runs/?result=fail&status=completed"),
                         "/suites/runs/?result=fail&status=completed")

    def test_no_next_is_plain_list(self):
        self.assertEqual(self._back(), "/suites/runs/")

    def test_external_urls_ignored(self):
        for bad in ("https://evil.example/suites/runs/", "//evil.example/suites/runs/",
                    "javascript:alert(1)", "/\\evil.example", "/suites/runs/\r\nX: y"):
            self.assertEqual(self._back(bad), "/suites/runs/", bad)

    def test_other_internal_path_ignored(self):
        self.assertEqual(self._back("/suites/queue/?x=1"), "/suites/runs/")
        self.assertEqual(self._back("/suites/runs/../queue/"), "/suites/runs/")

    def test_unknown_query_keys_dropped(self):
        self.assertEqual(self._back("/suites/runs/?result=fail&evil=1&status="),
                         "/suites/runs/?result=fail")

    def test_detail_renders_back_button_next_to_back_to_suite(self):
        run, _ = self.make_run([(JR.Status.SUCCESS, "")])
        resp = self.client.get(f"/suites/runs/{run.pk}/", {"next": "/suites/runs/?result=fail"})
        self.assertContains(resp, 'href="/suites/runs/?result=fail"')
        self.assertContains(resp, "Suite Runs 목록으로")
        self.assertContains(resp, "Back to Suite")

    def test_fragment_has_no_header_back_button(self):
        run, _ = self.make_run([(JR.Status.SUCCESS, "")])
        resp = self.client.get(f"/suites/runs/{run.pk}/status/")
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Suite Runs 목록으로")

    def test_list_detail_link_carries_next(self):
        run, _ = self.make_run([(JR.Status.FAILURE, "")])
        resp = self.client.get("/suites/runs/", {"result": "fail", "status": "completed"})
        self.assertContains(
            resp, f"/suites/runs/{run.pk}/?next=%2Fsuites%2Fruns%2F%3Fresult%3Dfail%26status%3Dcompleted")


class NextWithScriptNameTests(_Base):
    """/qg 서브패스 배포 — reverse()·get_full_path() 모두 접두를 포함해 일치해야 한다."""

    def setUp(self):
        super().setUp()
        # 테스트 클라이언트는 핸들러의 set_script_prefix 를 거치지 않으므로 직접 지정(reverse() 접두).
        set_script_prefix("/qg")
        self.addCleanup(set_script_prefix, "/")

    @override_settings(FORCE_SCRIPT_NAME="/qg")
    def test_prefixed_next_accepted_and_unprefixed_rejected(self):
        run, _ = self.make_run([(JR.Status.SUCCESS, "")])
        ok = self.client.get(f"/suites/runs/{run.pk}/", {"next": "/qg/suites/runs/?result=fail"})
        self.assertEqual(ok.context["back_to_list_url"], "/qg/suites/runs/?result=fail")
        bad = self.client.get(f"/suites/runs/{run.pk}/", {"next": "/other/suites/runs/"})
        self.assertEqual(bad.context["back_to_list_url"], "/qg/suites/runs/")

    @override_settings(FORCE_SCRIPT_NAME="/qg")
    def test_list_link_uses_prefixed_next(self):
        self.make_run([(JR.Status.FAILURE, "")])
        resp = self.client.get("/suites/runs/", {"result": "fail"})
        self.assertContains(resp, "?next=%2Fqg%2Fsuites%2Fruns%2F%3Fresult%3Dfail")


class FailureSummaryTests(_Base):
    def _get(self, run):
        return self.client.get(f"/suites/runs/{run.pk}/")

    def test_banner_shown_with_failure(self):
        run, jrs = self.make_run(
            [(JR.Status.SUCCESS, ""), (JR.Status.FAILURE, "")],
            stages={1: [{"name": "Login", "status": "SUCCESS"}, {"name": "Checkout", "status": "FAILED"}]})
        resp = self._get(run)
        self.assertContains(resp, 'id="fail-summary"')
        self.assertContains(resp, "실패 Job 1개")
        self.assertContains(resp, f'href="#jr-{jrs[1].pk}"')
        self.assertContains(resp, f'id="jr-{jrs[1].pk}"')
        self.assertContains(resp, "실패 단계: Checkout")
        self.assertNotContains(resp, "실패 단계: Login")
        self.assertContains(resp, "실패 원인 보기")
        self.assertContains(resp, f"/suites/job-runs/{jrs[1].pk}/error-log/")
        self.assertContains(resp, f"/suites/job-runs/{jrs[1].pk}/console/")

    def test_no_banner_without_failure(self):
        run, _ = self.make_run([(JR.Status.SUCCESS, ""), (JR.Status.SUCCESS, "")])
        resp = self._get(run)
        self.assertNotContains(resp, 'id="fail-summary"')
        self.assertContains(resp, "실패한 Job 이 없습니다")  # 토글용 숨김 행

    def test_skip_and_aborted_separated(self):
        run, _ = self.make_run([
            (JR.Status.FAILURE, ""), (JR.Status.FAILURE, "skip"), (JR.Status.ABORTED, ""),
        ])
        resp = self._get(run)
        self.assertContains(resp, "실패 Job 1개")
        self.assertContains(resp, "Skip 1 · 중단 1")

    def test_count_matches_annotate_triage(self):
        """배너 숫자 == annotate_triage.real_failed (모든 조합)."""
        specs = [
            (JR.Status.FAILURE, ""), (JR.Status.FAILURE, "failure"), (JR.Status.FAILURE, "skip"),
            (JR.Status.ABORTED, ""), (JR.Status.ABORTED, "failure"), (JR.Status.ABORTED, "skip"),
            (JR.Status.SUCCESS, ""),
        ]
        run, _ = self.make_run(specs)
        ann = TestSuiteRun.annotate_triage(TestSuiteRun.objects.filter(pk=run.pk)).get()
        ctx = _run_status_context(TestSuiteRun.objects.get(pk=run.pk))
        self.assertEqual(ctx["fail_job_count"], ann.real_failed)
        self.assertEqual(ctx["skip_job_count"], ann._skipped_failed)
        self.assertEqual(ctx["aborted_job_count"], ann._aborted_untriaged)

    def test_only_skip_aborted_banner_is_soft_and_zero_fail(self):
        run, _ = self.make_run([(JR.Status.ABORTED, "")])
        resp = self._get(run)
        self.assertContains(resp, "실패 Job 0개")
        self.assertContains(resp, "fail-summary-soft")

    def test_rows_flagged_and_toggle_hooks(self):
        run, jrs = self.make_run([(JR.Status.SUCCESS, ""), (JR.Status.FAILURE, "")])
        resp = self._get(run)
        self.assertContains(resp, "data-fail-toggle")
        self.assertContains(resp, 'aria-pressed="false"')
        self.assertContains(resp, 'class="jr-row jr-bad jr-kind-fail"')
        self.assertContains(resp, 'class="jr-row"')
        self.assertContains(resp, 'aria-label="콘솔 로그 보기"')
        self.assertContains(resp, 'aria-label="실패 원인 보기"')

    def test_empty_job_row(self):
        run, _ = self.make_run([])
        resp = self._get(run)
        self.assertContains(resp, "Job 이 없습니다")
        self.assertNotContains(resp, 'id="fail-summary"')

    def test_fragment_includes_banner(self):
        run, _ = self.make_run([(JR.Status.FAILURE, "")])
        resp = self.client.get(f"/suites/runs/{run.pk}/status/")
        self.assertContains(resp, 'id="fail-summary"')

    def test_job_name_escaped(self):
        run, jrs = self.make_run([(JR.Status.FAILURE, "")])
        jrs[0].job.job_name = "<script>x</script>"
        jrs[0].job.save()
        resp = self._get(run)
        self.assertNotContains(resp, "<script>x</script>")
