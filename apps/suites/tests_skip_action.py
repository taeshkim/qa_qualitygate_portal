"""Skip 판정 «원인(reason)·조치사항(action)» 분리 필수화 + «조치 후 재발생» 판정/큐 분리 회귀 테스트.

범위
- 검증: 4개 판정 뷰(job_step_triage / untriaged_bulk_triage / tap_case_triage / untriaged_bulk_triage_ui)가
  Skip 에서 원인·조치사항을 **둘 다** 요구하는지, Failure 는 장애 사유(reason) 필수·action 미저장, 재분류 시 교체/초기화, Viewer 거부, Activity Log.
- 모델: ``JobRunFailedStep.apply`` / ``TapCaseTriage.apply`` / ``apply_job_verdict`` 의 저장·초기화.
- 재발생: ``apps/suites/recurrence.py`` (KST 날짜 경계, 구 Skip 제외, 이력 선택, 케이스 ID 정규화).
- 큐 분리: ``untriaged_list`` 의 ``api_steps``/``recur_steps``/``tap_cases``/``recur_cases``/건수/페이지네이션.

외부 호출 없음(Slack ts 없는 Run 사용) — 모킹 불필요. 현재 시각은 쓰지 않고 이력의 ``triaged_at``/발생 시각을
고정 KST 값으로 직접 심는다.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.activitylog.models import ActivityLog

from .models import (
    JobRunFailedStep, TapCaseTriage, TapRun, TapSuite, TestSuite, TestSuiteJob, TestSuiteJobRun, TestSuiteRun,
)
from .recurrence import (
    api_actioned_index, find_recurrence, norm_case_id, ui_actioned_index,
)

KST = ZoneInfo("Asia/Seoul")
UTC = ZoneInfo("UTC")
_OPEN = "2000-01-01T00:00:00+00:00"

REASON = "자동화 스크립트 오류"
FAIL_REASON = "배포 서버 장애로 실패"
ACTION = "스크립트 수정 후 재배포"


def kst(m, d, h=12, mi=0, y=2026):
    return datetime(y, m, d, h, mi, tzinfo=KST)


def msgs(resp):
    return [str(m) for m in get_messages(resp.wsgi_request)]


# ---------------------------------------------------------------------------
# 픽스처
# ---------------------------------------------------------------------------
_seq = {"n": 0, "sess": 910000}


def _n():
    _seq["n"] += 1
    return _seq["n"]


def api_job(suite, when, steps=("step-A",)):
    """판정 대기 API Job Run(FAILURE, 미판정) + 실패 스텝 행. 발생 시각 = ``when``."""
    n = _n()
    run = TestSuiteRun.objects.create(
        suite=suite, status=TestSuiteRun.Status.COMPLETED, total_jobs=1,
        started_at=when, completed_at=when)   # slack_message_ts 없음 → 네트워크 미발생
    job = TestSuiteJob.objects.create(suite=suite, job_name=f"sa{n}", job_full_path=f"sa/j{n}")
    jr = TestSuiteJobRun.objects.create(
        suite_run=run, job=job, status=TestSuiteJobRun.Status.FAILURE,
        started_at=when, completed_at=when)
    for i, name in enumerate(steps):
        JobRunFailedStep.objects.create(job_run=jr, seq=i, name=name)
    return jr


def api_skip_history(suite, name, when, *, reason=REASON, action=ACTION, verdict="skip", user=None):
    """과거 판정 이력 — 이미 판정된 Job 1건(대기 큐에는 안 나옴)의 스텝 ``name`` 을 ``when`` 에 판정한 행."""
    jr = api_job(suite, when - timedelta(hours=1), steps=(name,))
    JobRunFailedStep.objects.filter(job_run=jr).update(
        verdict=verdict, reason=reason, action=action, triaged_at=when, triaged_by=user)
    TestSuiteJobRun.objects.filter(pk=jr.pk).update(verdict=verdict, triaged_at=when, triaged_by=user)
    return jr


def tap_cases(ids, **extra):
    return [{"case_id": cid, "title": f"fail-{cid}", "status": "failed", "section_name": "S",
             "raw_output_tail": "boom", "tap_case_url": f"http://tap/?case={cid}", **extra} for cid in ids]


def tap_run(tap_suite, when, ids):
    """판정 대기 UI Run(COMPLETED, 실패 케이스 ``ids``). 발생 시각 = finished_at = ``when``."""
    _seq["sess"] += 1
    run = TapRun.objects.create(
        tap_suite=tap_suite, session_id=_seq["sess"], status=TapRun.Status.COMPLETED,
        total_cases=len(ids), passed=0, failed=len(ids),
        started_at=when - timedelta(minutes=1), finished_at=when)
    run.set_cases(tap_cases(ids))
    return run


def tap_skip_history(tap_suite, case_id, when, *, reason=REASON, action=ACTION, verdict="skip", user=None):
    """과거 UI 판정 이력 — 케이스가 전부 판정된 이전 Run(대기 큐에는 안 나옴) 에 TapCaseTriage 1행."""
    run = tap_run(tap_suite, when - timedelta(hours=1), [case_id])
    TapCaseTriage.objects.create(
        run=run, case_id=case_id, case_title=f"fail-{case_id}", verdict=verdict,
        reason=reason, action=action, triaged_by=user, triaged_at=when)
    return run


class _Base(TestCase):
    def setUp(self):
        User = get_user_model()
        self.ops = User.objects.create_user(username="sa_ops", password="pw", role="qpe_ops")
        self.ops2 = User.objects.create_user(username="sa_ops2", password="pw", role="qpe_ops")
        self.viewer = User.objects.create_user(username="sa_view", password="pw", role="viewer")
        self.client.force_login(self.ops)
        self.suite = TestSuite.objects.create(name="SA-Suite", jenkins_folder_path="sa/p")
        self.suite2 = TestSuite.objects.create(name="SA-Other", jenkins_folder_path="sa/o")
        self.ts = TapSuite.objects.create(tap_id=9101, name="jk-ui-skipaction", case_count=10)
        self.ts_am = TapSuite.objects.create(tap_id=9102, name="am-ui-skipaction", case_count=10)
        self.ts_etc = TapSuite.objects.create(tap_id=9103, name="zz-ui-skipaction", case_count=10)


# ===========================================================================
# 1. 검증 — 4개 판정 뷰 공통 시나리오
# ===========================================================================
class _ValidationMixin:
    """서브클래스가 ``post(data, user=None)`` / ``judged()``(판정된 행 [(verdict, reason, action)]) /
    ``LOG_ACTION`` / ``N``(한 번 판정으로 저장되는 행 수) 를 정의한다."""

    LOG_ACTION = ""
    N = 1

    def assertRejected(self, resp, needle):
        self.assertEqual(resp.status_code, 302)
        ms = msgs(resp)
        self.assertTrue(any(needle in m for m in ms), ms)
        self.assertEqual(self.judged(), [])                                   # 저장 안 됨
        self.assertFalse(ActivityLog.objects.filter(action=self.LOG_ACTION).exists())

    def test_reason_only_rejected(self):
        self.assertRejected(self.post({"verdict": "skip", "reason": REASON}), "Skip 조치사항을 입력해야 합니다.")

    def test_action_only_rejected(self):
        self.assertRejected(self.post({"verdict": "skip", "action": ACTION}), "Skip 원인을 입력해야 합니다.")

    def test_both_missing_rejected(self):
        self.assertRejected(self.post({"verdict": "skip"}), "Skip 원인을 입력해야 합니다.")

    def test_both_blank_rejected(self):
        for blank in ("", "   ", "\t \n"):
            with self.subTest(blank=blank):
                self.assertRejected(self.post({"verdict": "skip", "reason": blank, "action": blank}),
                                    "Skip 원인을 입력해야 합니다.")

    def test_blank_action_with_reason_rejected(self):
        for blank in ("", "  ", "\n"):
            with self.subTest(blank=blank):
                self.assertRejected(self.post({"verdict": "skip", "reason": REASON, "action": blank}),
                                    "Skip 조치사항을 입력해야 합니다.")

    def test_over_500_rejected(self):
        self.assertRejected(self.post({"verdict": "skip", "reason": "가" * 501, "action": ACTION}),
                            "Skip 원인은 500자 이내")
        self.assertRejected(self.post({"verdict": "skip", "reason": REASON, "action": "가" * 501}),
                            "Skip 조치사항은 500자 이내")

    def test_exactly_500_accepted(self):
        resp = self.post({"verdict": "skip", "reason": "나" * 500, "action": "다" * 500})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.judged(), [("skip", "나" * 500, "다" * 500)] * self.N)

    def test_whitespace_only_500_plus_text_is_stripped_before_length_check(self):
        """공백 포함 501자여도 strip 후 500자 이하면 통과."""
        self.post({"verdict": "skip", "reason": " " + "나" * 500, "action": ACTION + " "})
        self.assertEqual(self.judged(), [("skip", "나" * 500, ACTION)] * self.N)

    def test_valid_skip_saved_stripped_and_logged(self):
        resp = self.post({"verdict": "skip", "reason": f"  {REASON}  ", "action": f"\n{ACTION}\t"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.judged(), [("skip", REASON, ACTION)] * self.N)
        log = ActivityLog.objects.filter(action=self.LOG_ACTION).latest("created_at")
        self.assertIn("verdict=skip", log.detail)
        self.assertIn(f"reason={REASON}", log.detail)
        self.assertIn(f"action={ACTION}", log.detail)

    # ── Failure(장애) — 장애 사유(reason) 필수, action 은 저장하지 않는다 ──
    def test_failure_without_reason_rejected(self):
        self.assertRejected(self.post({"verdict": "failure"}), "장애 사유를 입력해야 합니다.")

    def test_failure_with_only_action_rejected(self):
        self.assertRejected(self.post({"verdict": "failure", "action": ACTION}), "장애 사유를 입력해야 합니다.")

    def test_failure_blank_reason_rejected(self):
        for blank in ("", "   ", "\t \n"):
            with self.subTest(blank=blank):
                self.assertRejected(self.post({"verdict": "failure", "reason": blank}),
                                    "장애 사유를 입력해야 합니다.")

    def test_failure_reason_over_500_rejected(self):
        self.assertRejected(self.post({"verdict": "failure", "reason": "가" * 501}),
                            "장애 사유는 500자 이내로 입력하세요 (현재 501자).")

    def test_failure_reason_exactly_500_accepted(self):
        self.post({"verdict": "failure", "reason": "나" * 500})
        self.assertEqual(self.judged(), [("failure", "나" * 500, "")] * self.N)

    def test_failure_reason_stripped_and_saved_and_logged(self):
        resp = self.post({"verdict": "failure", "reason": f"  {FAIL_REASON}\n"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.judged(), [("failure", FAIL_REASON, "")] * self.N)
        log = ActivityLog.objects.filter(action=self.LOG_ACTION).latest("created_at")
        self.assertIn("verdict=failure", log.detail)
        self.assertIn(FAIL_REASON, log.detail)

    def test_failure_action_never_stored_nor_logged(self):
        self.post({"verdict": "failure", "reason": FAIL_REASON, "action": "저장되면 안 되는 조치"})
        self.assertEqual(self.judged(), [("failure", FAIL_REASON, "")] * self.N)
        log = ActivityLog.objects.filter(action=self.LOG_ACTION).latest("created_at")
        self.assertNotIn("저장되면 안 되는 조치", log.detail)

    def test_failure_with_overlong_action_not_rejected(self):
        """action 은 Failure 에서 읽지 않으므로 길이 검증도 하지 않는다."""
        self.post({"verdict": "failure", "reason": FAIL_REASON, "action": "가" * 501})
        self.assertEqual(self.judged(), [("failure", FAIL_REASON, "")] * self.N)

    def test_reclassify_skip_to_failure_replaces_reason_and_clears_action(self):
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION})
        self.assertEqual(self.judged(), [("skip", REASON, ACTION)] * self.N)
        self.post({"verdict": "failure", "reason": FAIL_REASON}, user=self.ops2)
        self.assertEqual(self.judged(), [("failure", FAIL_REASON, "")] * self.N)

    def test_reclassify_failure_to_skip_sets_new_reason_and_action(self):
        self.post({"verdict": "failure", "reason": FAIL_REASON})
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION})
        self.assertEqual(self.judged(), [("skip", REASON, ACTION)] * self.N)

    def test_failure_to_failure_replaces_reason(self):
        self.post({"verdict": "failure", "reason": "이전 장애 사유"})
        self.post({"verdict": "failure", "reason": "새 장애 사유"})
        self.assertEqual(self.judged(), [("failure", "새 장애 사유", "")] * self.N)

    def test_rejected_failure_keeps_existing_skip(self):
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION})
        self.post({"verdict": "failure", "reason": "  "})                 # 거부 → 기존 Skip 유지
        self.assertEqual(self.judged(), [("skip", REASON, ACTION)] * self.N)

    def test_rejected_skip_keeps_existing_failure_verdict(self):
        self.post({"verdict": "failure", "reason": FAIL_REASON})
        self.post({"verdict": "skip", "reason": REASON})                     # 조치사항 누락 → 거부
        self.assertEqual(self.judged(), [("failure", FAIL_REASON, "")] * self.N)

    def test_invalid_verdict_rejected_before_reason_validation(self):
        """잘못된 verdict 는 사유 검증 메시지가 아니라 잘못된 값 처리로 끝난다(사유가 비어 있어도)."""
        resp = self.post({"verdict": "bogus"})
        self.assertEqual(self.judged(), [])
        self.assertFalse(any("입력해야" in m for m in msgs(resp)), msgs(resp))
        self.assertFalse(ActivityLog.objects.filter(action=self.LOG_ACTION).exists())

    def test_reclassify_skip_to_skip_replaces_both(self):
        self.post({"verdict": "skip", "reason": "이전 원인", "action": "이전 조치"})
        self.post({"verdict": "skip", "reason": "새 원인", "action": "새 조치"})
        self.assertEqual(self.judged(), [("skip", "새 원인", "새 조치")] * self.N)

    def test_viewer_rejected(self):
        resp = self.post({"verdict": "skip", "reason": REASON, "action": ACTION}, user=self.viewer)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.judged(), [])
        self.assertFalse(ActivityLog.objects.filter(action=self.LOG_ACTION).exists())

    def test_invalid_verdict_not_saved(self):
        self.post({"verdict": "bogus", "reason": REASON, "action": ACTION})
        self.assertEqual(self.judged(), [])


class JobStepTriageSkipActionTests(_ValidationMixin, _Base):
    """job_step_triage — API 스텝 1건."""

    LOG_ACTION = "job_run_triaged"
    N = 1

    def setUp(self):
        super().setUp()
        self.jr = api_job(self.suite, kst(12, 20), steps=("a", "b"))

    def post(self, data, user=None):
        self.client.force_login(user or self.ops)
        return self.client.post(reverse("suites:job_step_triage", args=[self.jr.pk, 0]), data)

    def judged(self):
        return [(s.verdict, s.reason, s.action) for s in
                JobRunFailedStep.objects.filter(job_run=self.jr, seq=0) if s.verdict]

    def test_other_step_untouched(self):
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION})
        other = JobRunFailedStep.objects.get(job_run=self.jr, seq=1)
        self.assertEqual((other.verdict, other.reason, other.action), ("", "", ""))

    def test_rejected_skip_on_last_step_leaves_job_verdict_empty(self):
        self.client.force_login(self.ops)
        self.client.post(reverse("suites:job_step_triage", args=[self.jr.pk, 1]), {"verdict": "failure", "reason": FAIL_REASON})
        self.post({"verdict": "skip", "reason": REASON})
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "")

    def test_all_steps_skipped_sets_job_skip(self):
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION})
        self.client.post(reverse("suites:job_step_triage", args=[self.jr.pk, 1]),
                         {"verdict": "skip", "reason": "R2", "action": "A2"})
        self.jr.refresh_from_db()
        self.assertEqual(self.jr.verdict, "skip")
        self.assertEqual([(s.reason, s.action) for s in JobRunFailedStep.objects.filter(job_run=self.jr)],
                         [(REASON, ACTION), ("R2", "A2")])


class UntriagedBulkSkipActionStepsTests(_ValidationMixin, _Base):
    """untriaged_bulk_triage — 일괄: 선택한 모든 스텝에 같은 원인·조치."""

    LOG_ACTION = "job_triaged"
    N = 3

    def setUp(self):
        super().setUp()
        self.a = api_job(self.suite, kst(12, 20), steps=("a0", "a1", "a2"))
        self.b = api_job(self.suite2, kst(12, 20, 13), steps=("b0", "b1"))
        self.keys = [f"{self.a.pk}:0", f"{self.a.pk}:2", f"{self.b.pk}:1"]

    def post(self, data, user=None):
        self.client.force_login(user or self.ops)
        return self.client.post(reverse("suites:untriaged_bulk_triage"), {"step_keys": self.keys, **data})

    def judged(self):
        return [(s.verdict, s.reason, s.action) for s in
                JobRunFailedStep.objects.exclude(verdict="").order_by("job_run__job__job_name", "seq")]

    def test_unselected_steps_untouched(self):
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION})
        for jr, seq in ((self.a, 1), (self.b, 0)):
            s = JobRunFailedStep.objects.get(job_run=jr, seq=seq)
            self.assertEqual((s.verdict, s.reason, s.action), ("", "", ""))

    def test_rejected_skip_keeps_suite_filter_redirect(self):
        resp = self.post({"verdict": "skip", "reason": REASON, "filter_suite": [str(self.suite.pk)]})
        self.assertEqual(resp["Location"], f"/suites/runs/untriaged/?suite={self.suite.pk}")
        self.assertEqual(self.judged(), [])

    def test_bulk_skip_all_steps_sets_job_skip(self):
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION}, )
        # b 는 1번 스텝만 선택 → Job 은 아직 미확정. 나머지 스텝까지 확정하면 Job skip.
        self.client.post(reverse("suites:untriaged_bulk_triage"),
                         {"verdict": "skip", "reason": "R", "action": "A", "step_keys": [f"{self.b.pk}:0"]})
        self.b.refresh_from_db()
        self.assertEqual(self.b.verdict, "skip")

    def test_rejected_bulk_does_not_set_job_verdict(self):
        self.client.post(reverse("suites:untriaged_bulk_triage"),
                         {"verdict": "skip", "reason": REASON,
                          "step_keys": [f"{self.b.pk}:0", f"{self.b.pk}:1"]})
        self.b.refresh_from_db()
        self.assertEqual(self.b.verdict, "")


class TapCaseTriageSkipActionTests(_ValidationMixin, _Base):
    """tap_case_triage — UI 케이스 1건."""

    LOG_ACTION = "tap_run_triaged"
    N = 1

    def setUp(self):
        super().setUp()
        self.run = tap_run(self.ts, kst(12, 20), [1001, 1002])

    def post(self, data, user=None, cid=1001):
        self.client.force_login(user or self.ops)
        return self.client.post(reverse("suites:tap_case_triage", args=[self.run.pk, cid]), data)

    def judged(self):
        return [(t.verdict, t.reason, t.action) for t in TapCaseTriage.objects.filter(run=self.run, case_id=1001)]

    def test_rejected_redirects_back_to_ui_queue(self):
        resp = self.post({"verdict": "skip", "reason": REASON})
        self.assertIn("kind=ui", resp["Location"])

    def test_rejected_with_next_run_detail_redirects_to_detail(self):
        resp = self.post({"verdict": "skip", "reason": REASON, "next": "run_detail"})
        self.assertEqual(resp["Location"], f"/suites/tap-runs/{self.run.pk}/")
        self.assertEqual(self.judged(), [])

    def test_other_case_untouched(self):
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION})
        self.assertFalse(TapCaseTriage.objects.filter(run=self.run, case_id=1002).exists())


class UntriagedBulkSkipActionUiTests(_ValidationMixin, _Base):
    """untriaged_bulk_triage_ui — 일괄: 선택한 모든 케이스에 같은 원인·조치."""

    LOG_ACTION = "tap_run_triaged"
    N = 3

    def setUp(self):
        super().setUp()
        self.r1 = tap_run(self.ts, kst(12, 20), [1001, 1002, 1003, 1004])
        self.r2 = tap_run(self.ts_am, kst(12, 20, 13), [1001, 1002])
        self.keys = [f"{self.r1.pk}:1001", f"{self.r1.pk}:1002", f"{self.r2.pk}:1001"]

    def post(self, data, user=None):
        self.client.force_login(user or self.ops)
        return self.client.post(reverse("suites:untriaged_bulk_triage_ui"), {"case_keys": self.keys, **data})

    def judged(self):
        return [(t.verdict, t.reason, t.action) for t in TapCaseTriage.objects.order_by("run__tap_suite__name", "case_id")]

    def test_rejected_redirects_to_ui_queue(self):
        resp = self.post({"verdict": "skip", "reason": REASON})
        self.assertIn("kind=ui", resp["Location"])

    def test_unselected_cases_untouched(self):
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION})
        self.assertEqual(TapCaseTriage.objects.count(), 3)
        self.assertFalse(TapCaseTriage.objects.filter(run=self.r1, case_id=1003).exists())

    def test_partial_reclassify_keeps_other_rows(self):
        self.post({"verdict": "skip", "reason": REASON, "action": ACTION})
        self.client.post(reverse("suites:untriaged_bulk_triage_ui"),
                         {"verdict": "failure", "reason": FAIL_REASON, "case_keys": [f"{self.r1.pk}:1001"]})
        by = {(t.run_id, t.case_id): (t.verdict, t.reason, t.action) for t in TapCaseTriage.objects.all()}
        self.assertEqual(by[(self.r1.pk, 1001)], ("failure", FAIL_REASON, ""))
        self.assertEqual(by[(self.r1.pk, 1002)], ("skip", REASON, ACTION))
        self.assertEqual(by[(self.r2.pk, 1001)], ("skip", REASON, ACTION))


# ===========================================================================
# 2. 모델 apply / Job 단위 판정
# ===========================================================================
class ApplyModelTests(_Base):
    def setUp(self):
        super().setUp()
        self.jr = api_job(self.suite, kst(12, 20), steps=("a", "b"))
        self.run = tap_run(self.ts, kst(12, 20), [1001, 1002])

    def step(self, seq=0):
        return JobRunFailedStep.objects.get(job_run=self.jr, seq=seq)

    def case(self, cid=1001):
        return TapCaseTriage.objects.get(run=self.run, case_id=cid)

    # ── 필드 ──
    def test_action_field_definition(self):
        for model in (JobRunFailedStep, TapCaseTriage):
            f = model._meta.get_field("action")
            self.assertEqual(f.max_length, 500, model)
            self.assertTrue(f.blank, model)
            self.assertEqual(f.default, "", model)

    def test_new_rows_default_action_empty(self):
        self.assertEqual(self.step().action, "")
        TapCaseTriage.apply(self.run, [(1001, "t")], "failure", self.ops)
        self.assertEqual(self.case().action, "")

    def test_migration_0024_registered_after_0023(self):
        from django.db.migrations.loader import MigrationLoader
        loader = MigrationLoader(connection)
        self.assertIn(("suites", "0024_triage_skip_action"), loader.graph.nodes)
        self.assertIn(("suites", "0023_triage_skip_reason"),
                      loader.graph.node_map[("suites", "0024_triage_skip_action")].parents)

    # ── JobRunFailedStep.apply ──
    def test_step_apply_skip_stores_stripped_reason_and_action(self):
        JobRunFailedStep.apply(self.jr, [0], "skip", self.ops, reason="  원인  ", action="  조치  ")
        s = self.step()
        self.assertEqual((s.verdict, s.reason, s.action), ("skip", "원인", "조치"))

    def test_step_apply_failure_keeps_reason_clears_action(self):
        JobRunFailedStep.apply(self.jr, [0], "skip", self.ops, reason=REASON, action=ACTION)
        JobRunFailedStep.apply(self.jr, [0], "failure", self.ops, reason="x", action="y")
        s = self.step()
        self.assertEqual((s.verdict, s.reason, s.action), ("failure", "x", ""))

    def test_step_apply_defaults_empty(self):
        JobRunFailedStep.apply(self.jr, [0], "skip", self.ops)
        s = self.step()
        self.assertEqual((s.reason, s.action), ("", ""))

    def test_step_apply_none_values_become_empty(self):
        JobRunFailedStep.apply(self.jr, [0], "skip", self.ops, reason=None, action=None)
        s = self.step()
        self.assertEqual((s.reason, s.action), ("", ""))

    def test_step_apply_multiple_seqs_same_values(self):
        n = JobRunFailedStep.apply(self.jr, [0, 1], "skip", self.ops, reason=REASON, action=ACTION)
        self.assertEqual(n, 2)
        self.assertEqual({(s.reason, s.action) for s in JobRunFailedStep.objects.filter(job_run=self.jr)},
                         {(REASON, ACTION)})

    # ── TapCaseTriage.apply ──
    def test_case_apply_skip_stores_stripped(self):
        TapCaseTriage.apply(self.run, [(1001, "t")], "skip", self.ops, reason="  원인  ", action="  조치  ")
        c = self.case()
        self.assertEqual((c.verdict, c.reason, c.action), ("skip", "원인", "조치"))

    def test_case_apply_failure_keeps_reason_clears_action(self):
        TapCaseTriage.apply(self.run, [(1001, "t")], "skip", self.ops, reason=REASON, action=ACTION)
        TapCaseTriage.apply(self.run, [(1001, "t")], "failure", self.ops, reason="x", action="y")
        c = self.case()
        self.assertEqual((c.verdict, c.reason, c.action), ("failure", "x", ""))

    def test_case_apply_skip_to_skip_replaces_action(self):
        TapCaseTriage.apply(self.run, [(1001, "t")], "skip", self.ops, reason="r1", action="a1")
        TapCaseTriage.apply(self.run, [(1001, "t")], "skip", self.ops, reason="r2", action="a2")
        c = self.case()
        self.assertEqual((c.reason, c.action), ("r2", "a2"))
        self.assertEqual(TapCaseTriage.objects.filter(run=self.run, case_id=1001).count(), 1)

    def test_case_apply_defaults_empty(self):
        TapCaseTriage.apply(self.run, [(1001, "t")], "skip", self.ops)
        self.assertEqual((self.case().reason, self.case().action), ("", ""))

    # ── Job 단위(Slack/포털 Job 판정) ──
    def test_apply_job_verdict_resets_reason_and_action(self):
        for verdict in ("skip", "failure"):
            with self.subTest(verdict=verdict):
                JobRunFailedStep.apply(self.jr, [0, 1], "skip", self.ops, reason=REASON, action=ACTION)
                self.assertEqual({(s.reason, s.action) for s in JobRunFailedStep.objects.filter(job_run=self.jr)},
                                 {(REASON, ACTION)})
                self.jr.apply_job_verdict(verdict, self.ops2)
                self.assertEqual({(s.verdict, s.reason, s.action)
                                  for s in JobRunFailedStep.objects.filter(job_run=self.jr)},
                                 {(verdict, "", "")})

    def test_job_level_triage_view_needs_no_reason_and_clears_both(self):
        JobRunFailedStep.apply(self.jr, [0], "skip", self.ops, reason=REASON, action=ACTION)
        resp = self.client.post(reverse("suites:job_run_triage", args=[self.jr.pk]), {"verdict": "skip"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual({(s.verdict, s.reason, s.action) for s in JobRunFailedStep.objects.filter(job_run=self.jr)},
                         {("skip", "", "")})


# ===========================================================================
# 3. 재발생 판정 (recurrence.py)
# ===========================================================================
class FindRecurrenceUnitTests(TestCase):
    """색인 dict 만으로 검증하는 순수 함수 테스트 (DB 불필요)."""

    @staticmethod
    def info(at, tag="x"):
        return {"reason": tag, "action": tag, "triaged_at": at, "triaged_by": "u"}

    def test_same_day_is_not_recurrence(self):
        idx = {"k": [self.info(kst(12, 20, 9))]}
        self.assertIsNone(find_recurrence(idx, "k", kst(12, 20, 23, 59)))

    def test_next_day_is_recurrence(self):
        i = self.info(kst(12, 20, 23, 59))
        idx = {"k": [i]}
        self.assertIs(find_recurrence(idx, "k", kst(12, 21, 0, 1)), i)
        self.assertIs(find_recurrence(idx, "k", kst(12, 30)), i)       # 며칠 뒤도 재발생

    def test_failure_before_the_actioned_triage_is_not_recurrence(self):
        idx = {"k": [self.info(kst(12, 20))]}
        self.assertIsNone(find_recurrence(idx, "k", kst(12, 15)))      # 조치보다 먼저 난 실패

    def test_kst_midnight_boundary_utc_same_day_but_kst_next_day(self):
        """KST 12-22 23:30 = UTC 12-22 14:30 / KST 12-23 00:30 = UTC 12-22 15:30 → UTC 날짜는 같지만 KST 는 다음 날."""
        triaged = kst(12, 22, 23, 30)
        occurred = kst(12, 23, 0, 30)
        self.assertEqual(triaged.astimezone(UTC).date(), occurred.astimezone(UTC).date())
        i = self.info(triaged)
        self.assertIs(find_recurrence({"k": [i]}, "k", occurred), i)

    def test_kst_midnight_boundary_utc_different_day_but_kst_same_day(self):
        """KST 12-22 00:10 = UTC 12-21 15:10 / KST 12-22 23:50 = UTC 12-22 14:50 → UTC 날짜는 다르지만 KST 는 같은 날."""
        triaged = kst(12, 22, 0, 10)
        occurred = kst(12, 22, 23, 50)
        self.assertNotEqual(triaged.astimezone(UTC).date(), occurred.astimezone(UTC).date())
        self.assertIsNone(find_recurrence({"k": [self.info(triaged)]}, "k", occurred))

    def test_utc_aware_inputs_converted_to_local_date(self):
        triaged = datetime(2026, 12, 22, 14, 30, tzinfo=UTC)           # KST 12-22 23:30
        occurred = datetime(2026, 12, 22, 15, 30, tzinfo=UTC)          # KST 12-23 00:30
        i = self.info(triaged)
        self.assertIs(find_recurrence({"k": [i]}, "k", occurred), i)

    def test_multiple_history_picks_latest_before_occurrence_day(self):
        a, b, c = self.info(kst(12, 10), "A"), self.info(kst(12, 15), "B"), self.info(kst(12, 25), "C")
        idx = {"k": [a, b, c]}                                         # triaged_at 오름차순
        self.assertIsNone(find_recurrence(idx, "k", kst(12, 10, 23)))  # 같은 날 → A 도 아님
        self.assertIs(find_recurrence(idx, "k", kst(12, 11)), a)
        self.assertIs(find_recurrence(idx, "k", kst(12, 20)), b)       # 발생일보다 앞선 것 중 최신
        self.assertIs(find_recurrence(idx, "k", kst(12, 25, 20)), b)   # C 는 같은 날 → 제외
        self.assertIs(find_recurrence(idx, "k", kst(12, 26)), c)

    def test_empty_inputs(self):
        self.assertIsNone(find_recurrence({}, "k", kst(12, 20)))
        self.assertIsNone(find_recurrence(None, "k", kst(12, 20)))
        self.assertIsNone(find_recurrence({"k": [self.info(kst(12, 1))]}, "k", None))
        self.assertIsNone(find_recurrence({"k": [self.info(kst(12, 1))]}, "other", kst(12, 20)))

    def test_norm_case_id(self):
        self.assertEqual(norm_case_id("1001"), 1001)
        self.assertEqual(norm_case_id(" 1001 "), 1001)
        self.assertEqual(norm_case_id(1001), 1001)
        self.assertEqual(norm_case_id("abc"), "abc")
        self.assertIsNone(norm_case_id(None))
        self.assertEqual(norm_case_id("-1"), "-1")                     # isdigit 아님 → 그대로


@override_settings(UNTRIAGED_QUEUE_SINCE=_OPEN, UNTRIAGED_QUEUE_SINCE_UI=_OPEN)
class ApiRecurrenceTests(_Base):
    """TestSuiteJobRun.untriaged_recurrence — 판정 대기 스텝 ↔ 조치 Skip 이력 매칭."""

    def keys(self, **kw):
        return TestSuiteJobRun.untriaged_recurrence(**kw)

    def test_next_day_recurrence_detected_with_info(self):
        api_skip_history(self.suite, "login", kst(12, 10), user=self.ops)
        jr = api_job(self.suite, kst(12, 11), steps=("login",))
        out = self.keys()
        self.assertEqual(set(out), {f"{jr.pk}:0"})
        info = out[f"{jr.pk}:0"]
        self.assertEqual((info["reason"], info["action"], info["triaged_by"]), (REASON, ACTION, "sa_ops"))
        self.assertEqual(info["triaged_at"], kst(12, 10))

    def test_same_day_not_recurrence(self):
        api_skip_history(self.suite, "login", kst(12, 10, 9))
        api_job(self.suite, kst(12, 10, 23), steps=("login",))
        self.assertEqual(self.keys(), {})

    def test_kst_midnight_boundary(self):
        """UTC 로는 같은 날(12-22)이지만 KST 로는 다음 날 → 재발생."""
        api_skip_history(self.suite, "login", kst(12, 22, 23, 30))
        jr = api_job(self.suite, kst(12, 23, 0, 30), steps=("login",))
        self.assertEqual(set(self.keys()), {f"{jr.pk}:0"})

    def test_kst_midnight_boundary_same_kst_day_not_recurrence(self):
        api_skip_history(self.suite, "login", kst(12, 22, 0, 10))
        api_job(self.suite, kst(12, 22, 23, 50), steps=("login",))
        self.assertEqual(self.keys(), {})

    def test_failure_that_occurred_before_action_triage_not_recurrence(self):
        api_skip_history(self.suite, "login", kst(12, 20))
        api_job(self.suite, kst(12, 15), steps=("login",))             # 판정보다 먼저 난 실패
        self.assertEqual(self.keys(), {})

    def test_old_skip_without_action_excluded(self):
        api_skip_history(self.suite, "login", kst(12, 10), action="")
        api_job(self.suite, kst(12, 15), steps=("login",))
        self.assertEqual(self.keys(), {})
        self.assertEqual(api_actioned_index(), {})

    def test_failure_verdict_with_action_text_excluded(self):
        api_skip_history(self.suite, "login", kst(12, 10), verdict="failure")
        api_job(self.suite, kst(12, 15), steps=("login",))
        self.assertEqual(self.keys(), {})

    def test_failure_row_with_reason_never_in_index(self):
        """장애(Failure) 판정은 이제 reason 이 있어도 색인(verdict=skip & action≠"")에 들어가지 않는다."""
        api_skip_history(self.suite, "login", kst(12, 10), verdict="failure", reason=FAIL_REASON, action="")
        api_job(self.suite, kst(12, 15), steps=("login",))
        self.assertEqual(api_actioned_index(), {})
        self.assertEqual(self.keys(), {})

    def test_skip_without_action_never_in_index_even_with_reason(self):
        api_skip_history(self.suite, "login", kst(12, 10), reason=REASON, action="")
        self.assertEqual(api_actioned_index(), {})

    def test_job_level_skip_without_triaged_at_excluded(self):
        jr = api_skip_history(self.suite, "login", kst(12, 10))
        JobRunFailedStep.objects.filter(job_run=jr).update(triaged_at=None)
        api_job(self.suite, kst(12, 15), steps=("login",))
        self.assertEqual(self.keys(), {})

    def test_other_suite_not_matched(self):
        api_skip_history(self.suite2, "login", kst(12, 10))
        api_job(self.suite, kst(12, 15), steps=("login",))
        self.assertEqual(self.keys(), {})

    def test_other_step_name_not_matched(self):
        api_skip_history(self.suite, "login", kst(12, 10))
        api_job(self.suite, kst(12, 15), steps=("logout",))
        self.assertEqual(self.keys(), {})

    def test_only_matching_step_of_multi_step_job(self):
        api_skip_history(self.suite, "login", kst(12, 10))
        jr = api_job(self.suite, kst(12, 15), steps=("a", "login", "b"))
        self.assertEqual(set(self.keys()), {f"{jr.pk}:1"})

    def test_multiple_history_selects_latest_before_occurrence(self):
        api_skip_history(self.suite, "login", kst(12, 10), reason="R-A", action="A-A")
        api_skip_history(self.suite, "login", kst(12, 15), reason="R-B", action="A-B")
        api_skip_history(self.suite, "login", kst(12, 25), reason="R-C", action="A-C")
        jr = api_job(self.suite, kst(12, 20), steps=("login",))
        info = self.keys()[f"{jr.pk}:0"]
        self.assertEqual((info["reason"], info["action"]), ("R-B", "A-B"))

    def test_already_triaged_step_not_in_pending_so_not_flagged(self):
        api_skip_history(self.suite, "login", kst(12, 10))
        jr = api_job(self.suite, kst(12, 15), steps=("login",))
        JobRunFailedStep.apply(jr, [0], "failure", self.ops)           # 판정 → 큐에서 빠짐
        self.assertEqual(self.keys(), {})

    def test_suite_filter_limits_result(self):
        api_skip_history(self.suite, "login", kst(12, 10))
        api_skip_history(self.suite2, "login", kst(12, 10))
        j1 = api_job(self.suite, kst(12, 15), steps=("login",))
        j2 = api_job(self.suite2, kst(12, 15), steps=("login",))
        self.assertEqual(set(self.keys()), {f"{j1.pk}:0", f"{j2.pk}:0"})
        self.assertEqual(set(self.keys(suite_ids=[self.suite2.pk])), {f"{j2.pk}:0"})

    def test_no_history_costs_single_index_query(self):
        api_job(self.suite, kst(12, 15), steps=("login",))
        with self.assertNumQueries(1):
            self.assertEqual(self.keys(), {})

    def test_cutoff_respected(self):
        """컷오프 이전 발생 Job 은 대기 큐 대상이 아니므로 재발생으로도 나오지 않는다."""
        api_skip_history(self.suite, "login", kst(12, 10))
        api_job(self.suite, kst(12, 15), steps=("login",))
        with override_settings(UNTRIAGED_QUEUE_SINCE="2026-12-16T00:00:00+09:00"):
            self.assertEqual(self.keys(), {})


@override_settings(UNTRIAGED_QUEUE_SINCE=_OPEN, UNTRIAGED_QUEUE_SINCE_UI=_OPEN)
class UiRecurrenceTests(_Base):
    """TapRun.untriaged_recurrence — 판정 대기 케이스 ↔ 조치 Skip 이력 매칭."""

    def test_next_day_recurrence_detected(self):
        tap_skip_history(self.ts, 1001, kst(12, 10), user=self.ops)
        run = tap_run(self.ts, kst(12, 11), [1001, 1002])
        out = TapRun.untriaged_recurrence()
        self.assertEqual(set(out), {run.pk})
        self.assertEqual(set(out[run.pk]), {1001})
        info = out[run.pk][1001]
        self.assertEqual((info["reason"], info["action"], info["triaged_by"]), (REASON, ACTION, "sa_ops"))

    def test_same_day_not_recurrence(self):
        tap_skip_history(self.ts, 1001, kst(12, 10, 9))
        tap_run(self.ts, kst(12, 10, 23), [1001])
        self.assertEqual(TapRun.untriaged_recurrence(), {})

    def test_kst_midnight_boundary(self):
        tap_skip_history(self.ts, 1001, kst(12, 22, 23, 30))
        run = tap_run(self.ts, kst(12, 23, 0, 30), [1001])
        self.assertEqual(set(TapRun.untriaged_recurrence()), {run.pk})

    def test_old_skip_without_action_excluded(self):
        tap_skip_history(self.ts, 1001, kst(12, 10), action="")
        tap_run(self.ts, kst(12, 15), [1001])
        self.assertEqual(TapRun.untriaged_recurrence(), {})
        self.assertEqual(ui_actioned_index(), {})

    def test_failure_verdict_excluded(self):
        tap_skip_history(self.ts, 1001, kst(12, 10), verdict="failure")
        tap_run(self.ts, kst(12, 15), [1001])
        self.assertEqual(TapRun.untriaged_recurrence(), {})

    def test_failure_row_with_reason_never_in_index(self):
        tap_skip_history(self.ts, 1001, kst(12, 10), verdict="failure", reason=FAIL_REASON, action="")
        tap_run(self.ts, kst(12, 15), [1001])
        self.assertEqual(ui_actioned_index(), {})
        self.assertEqual(TapRun.untriaged_recurrence(), {})

    def test_other_suite_and_other_case_not_matched(self):
        tap_skip_history(self.ts, 1001, kst(12, 10))
        tap_run(self.ts_am, kst(12, 15), [1001])                       # 다른 TAP Suite
        tap_run(self.ts, kst(12, 15), [1002])                          # 다른 케이스
        self.assertEqual(TapRun.untriaged_recurrence(), {})

    def test_multiple_history_selects_latest_before_occurrence(self):
        tap_skip_history(self.ts, 1001, kst(12, 10), reason="R-A", action="A-A")
        tap_skip_history(self.ts, 1001, kst(12, 15), reason="R-B", action="A-B")
        tap_skip_history(self.ts, 1001, kst(12, 25), reason="R-C", action="A-C")
        run = tap_run(self.ts, kst(12, 20), [1001])
        info = TapRun.untriaged_recurrence()[run.pk][1001]
        self.assertEqual((info["reason"], info["action"]), ("R-B", "A-B"))

    def test_string_numeric_case_id_in_json_normalized(self):
        """TAP JSON 의 케이스 ID 가 문자열 숫자(``"1001"``)여도 int 로 정규화해 매칭."""
        tap_skip_history(self.ts, 1001, kst(12, 10))
        run = tap_run(self.ts, kst(12, 15), [1001])
        run.set_cases(tap_cases(["1001"]))
        out = TapRun.untriaged_recurrence()
        self.assertEqual(set(out[run.pk]), {1001})                     # 키는 int
        items, _ = TapRun.untriaged_cases(recurrence=out, mode="recurred")
        self.assertEqual(len(items), 1)
        self.assertIsNotNone(items[0]["recur"])
        items, _ = TapRun.untriaged_cases(recurrence=out, mode="new")
        self.assertEqual(items, [])

    def test_already_triaged_case_not_flagged(self):
        tap_skip_history(self.ts, 1001, kst(12, 10))
        run = tap_run(self.ts, kst(12, 15), [1001, 1002])
        TapCaseTriage.apply(run, [(1001, "t")], "failure", self.ops)
        self.assertEqual(TapRun.untriaged_recurrence(), {})

    def test_brand_filter(self):
        tap_skip_history(self.ts, 1001, kst(12, 10))
        tap_skip_history(self.ts_am, 1001, kst(12, 10))
        r_jk = tap_run(self.ts, kst(12, 15), [1001])
        r_am = tap_run(self.ts_am, kst(12, 15), [1001])
        self.assertEqual(set(TapRun.untriaged_recurrence()), {r_jk.pk, r_am.pk})
        self.assertEqual(set(TapRun.untriaged_recurrence("jk")), {r_jk.pk})
        self.assertEqual(set(TapRun.untriaged_recurrence("am")), {r_am.pk})
        self.assertEqual(TapRun.untriaged_recurrence("gj"), {})

    def test_no_history_costs_single_index_query(self):
        tap_run(self.ts, kst(12, 15), [1001])
        with self.assertNumQueries(1):
            self.assertEqual(TapRun.untriaged_recurrence(), {})


# ===========================================================================
# 4. 큐 분리 — API
# ===========================================================================
@override_settings(UNTRIAGED_QUEUE_SINCE=_OPEN, UNTRIAGED_QUEUE_SINCE_UI=_OPEN)
class ApiQueueSplitTests(_Base):
    URL = reverse("suites:untriaged_list")

    def keyset(self, items):
        return {i["key"] for i in items}

    def test_recurred_step_moves_to_recur_section(self):
        api_skip_history(self.suite, "X", kst(12, 10), user=self.ops)
        j1 = api_job(self.suite, kst(12, 20), steps=("X", "Y"))
        j2 = api_job(self.suite, kst(12, 21), steps=("Z",))
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 200)
        c = resp.context
        self.assertEqual(self.keyset(c["api_steps"]), {f"{j1.pk}:1", f"{j2.pk}:0"})
        self.assertEqual(self.keyset(c["recur_steps"]), {f"{j1.pk}:0"})
        rec = c["recur_steps"][0]["recur"]
        self.assertEqual((rec["reason"], rec["action"], rec["triaged_by"]), (REASON, ACTION, "sa_ops"))
        self.assertEqual(c["recur_count"], 1)
        self.assertEqual(c["total_count"], 2)                          # 신규만(재발생 제외)
        self.assertEqual(c["api_count"], 3)                            # 탭 배지 = 재발생 포함 전체
        self.assertEqual(c["shown_count"], 2)

    def test_new_steps_have_no_recur_key_value(self):
        api_skip_history(self.suite, "X", kst(12, 10))
        api_job(self.suite, kst(12, 20), steps=("Y",))
        resp = self.client.get(self.URL)
        for it in resp.context["api_steps"]:
            self.assertNotIn("recur", it)

    def test_same_day_failure_stays_in_main_list(self):
        api_skip_history(self.suite, "X", kst(12, 20, 9))
        j = api_job(self.suite, kst(12, 20, 15), steps=("X",))
        c = self.client.get(self.URL).context
        self.assertEqual(self.keyset(c["api_steps"]), {f"{j.pk}:0"})
        self.assertEqual(c["recur_steps"], [])
        self.assertEqual(c["recur_count"], 0)

    def test_triaging_a_recurred_step_removes_it_from_recur_section(self):
        api_skip_history(self.suite, "X", kst(12, 10))
        j = api_job(self.suite, kst(12, 20), steps=("X",))
        self.client.post(reverse("suites:job_step_triage", args=[j.pk, 0]),
                         {"verdict": "skip", "reason": "다시 원인", "action": "다시 조치"})
        c = self.client.get(self.URL).context
        self.assertEqual((c["recur_steps"], c["api_steps"], c["api_count"]), ([], [], 0))

    def test_pagination_ignores_recurred_steps(self):
        """신규 50건 + 재발생 3건 → 본 목록 1페이지(50건), 페이지 수 1. 재발생은 페이지 계산에 안 들어간다."""
        api_skip_history(self.suite, "X", kst(12, 10))
        for _ in range(3):
            api_job(self.suite, kst(12, 20), steps=("X",))
        for i in range(50):
            api_job(self.suite, kst(12, 21), steps=(f"new-{i}",))
        c = self.client.get(self.URL).context
        self.assertEqual(c["api_count"], 53)
        self.assertEqual(c["recur_count"], 3)
        self.assertEqual(len(c["recur_steps"]), 3)
        self.assertEqual(c["total_count"], 50)
        self.assertEqual(c["pg"]["num_pages"], 1)
        self.assertEqual(len(c["api_steps"]), 50)
        # 존재하지 않는 2페이지 요청 → 마지막(1) 페이지로 보정
        c2 = self.client.get(self.URL, {"page": 2}).context
        self.assertEqual(c2["pg"]["page"], 1)
        self.assertEqual(len(c2["api_steps"]), 50)

    def test_pagination_second_page_only_new_steps(self):
        api_skip_history(self.suite, "X", kst(12, 10))
        for _ in range(2):
            api_job(self.suite, kst(12, 20), steps=("X",))
        news = [api_job(self.suite, kst(12, 21, 0, i), steps=(f"new-{i}",)) for i in range(52)]
        c1 = self.client.get(self.URL).context
        c2 = self.client.get(self.URL, {"page": 2}).context
        self.assertEqual(c1["pg"]["num_pages"], 2)
        self.assertEqual((len(c1["api_steps"]), len(c2["api_steps"])), (50, 2))
        got = self.keyset(c1["api_steps"]) | self.keyset(c2["api_steps"])
        self.assertEqual(got, {f"{j.pk}:0" for j in news})              # 재발생 키 섞이지 않음
        self.assertEqual(len(c1["api_steps"]) + len(c2["api_steps"]), c1["total_count"])
        self.assertEqual(len(c2["recur_steps"]), 2)                    # 재발생 섹션은 페이지와 무관하게 전부

    def test_suite_filter_applies_to_both_sections(self):
        api_skip_history(self.suite, "X", kst(12, 10))
        api_skip_history(self.suite2, "X", kst(12, 10))
        a_rec = api_job(self.suite, kst(12, 20), steps=("X",))
        a_new = api_job(self.suite, kst(12, 20, 13), steps=("N",))
        api_job(self.suite2, kst(12, 20), steps=("X",))
        api_job(self.suite2, kst(12, 20, 14), steps=("N",))
        c = self.client.get(self.URL, {"suite": str(self.suite.pk)}).context
        self.assertEqual(self.keyset(c["recur_steps"]), {f"{a_rec.pk}:0"})
        self.assertEqual(self.keyset(c["api_steps"]), {f"{a_new.pk}:0"})
        self.assertEqual((c["recur_count"], c["total_count"]), (1, 1))
        self.assertEqual(c["api_count"], 4)                            # 탭 배지는 필터 무관
        self.assertTrue(c["is_filtered"])
        self.assertIn(f"suite={self.suite.pk}", c["pg"]["qs"])

    def test_no_history_same_as_plain_listing(self):
        """재발생 이력이 없으면 기존과 동일한 결과."""
        for i in range(3):
            api_job(self.suite, kst(12, 20, i), steps=("a", "b"))
        c = self.client.get(self.URL).context
        base, base_total = TestSuiteJobRun.untriaged_steps(limit=200)
        self.assertEqual([i["key"] for i in c["api_steps"]], [i["key"] for i in base])
        self.assertEqual((c["recur_steps"], c["recur_count"], c["total_count"], c["api_count"]),
                         ([], 0, base_total, 6))

    def test_untriaged_steps_exclude_only_keys_sum_equals_all(self):
        api_skip_history(self.suite, "X", kst(12, 10))
        for i in range(4):
            api_job(self.suite, kst(12, 20, i), steps=("X", "Y"))
        rec = TestSuiteJobRun.untriaged_recurrence()
        all_items, _ = TestSuiteJobRun.untriaged_steps(limit=200)
        new_items, _ = TestSuiteJobRun.untriaged_steps(limit=200, exclude_keys=set(rec))
        rec_items, _ = TestSuiteJobRun.untriaged_steps(limit=200, only_keys=set(rec))
        self.assertEqual(len(rec), 4)
        self.assertEqual(self.keyset(new_items) | self.keyset(rec_items), self.keyset(all_items))
        self.assertFalse(self.keyset(new_items) & self.keyset(rec_items))
        # only_keys=빈 집합은 «아무것도 안 보임»(전체가 아님)
        none_items, _ = TestSuiteJobRun.untriaged_steps(limit=200, only_keys=set())
        self.assertEqual(none_items, [])

    def test_untriaged_steps_offset_with_exclude_keys(self):
        api_skip_history(self.suite, "X", kst(12, 10))
        api_job(self.suite, kst(12, 22), steps=("X",))                  # 가장 최신 = 재발생
        news = [api_job(self.suite, kst(12, 21, 0, i), steps=("N",)) for i in range(5)]
        rec = TestSuiteJobRun.untriaged_recurrence()
        items, _ = TestSuiteJobRun.untriaged_steps(limit=2, offset=2, exclude_keys=set(rec))
        want = [f"{j.pk}:0" for j in sorted(news, key=lambda j: j.completed_at, reverse=True)][2:4]
        self.assertEqual([i["key"] for i in items], want)

    def test_query_count_guard_without_history(self):
        for i in range(5):
            api_job(self.suite, kst(12, 20, i), steps=("a", "b"))
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(self.URL)
        n_with_none = len(ctx)
        # 이력이 없으면 재발생 판정은 색인 쿼리 1건만 추가한다 → 이력을 지운 같은 화면과 비교해 상한 가드.
        self.assertLessEqual(n_with_none, 40, [q["sql"][:80] for q in ctx.captured_queries])

    def test_query_count_with_history_close_to_without(self):
        for i in range(5):
            api_job(self.suite, kst(12, 20, i), steps=("a", "b"))
        with CaptureQueriesContext(connection) as base:
            self.client.get(self.URL)
        api_skip_history(self.suite, "a", kst(12, 10))                  # 재발생 4~5건 발생
        with CaptureQueriesContext(connection) as withh:
            c = self.client.get(self.URL).context
        self.assertEqual(c["recur_count"], 5)
        self.assertLessEqual(len(withh) - len(base), 8, (len(base), len(withh)))


# ===========================================================================
# 5. 큐 분리 — UI(TAP)
# ===========================================================================
@override_settings(UNTRIAGED_QUEUE_SINCE=_OPEN, UNTRIAGED_QUEUE_SINCE_UI=_OPEN)
class UiQueueSplitTests(_Base):
    URL = reverse("suites:untriaged_list")

    @staticmethod
    def keys(items):
        return {i["key"] for i in items}

    def setUp(self):
        super().setUp()
        tap_skip_history(self.ts, 1001, kst(12, 10), user=self.ops)
        self.r1 = tap_run(self.ts, kst(12, 20), [1001, 1002])          # 1001 재발생
        self.r2 = tap_run(self.ts_am, kst(12, 21), [1001])             # 다른 Suite → 신규
        self.r3 = tap_run(self.ts_etc, kst(12, 21, 13), [1001])        # 기타 브랜드 신규

    def get(self, **params):
        return self.client.get(self.URL, {"kind": "ui", **params}).context

    def test_split_all_brands(self):
        c = self.get()
        self.assertEqual(self.keys(c["tap_cases"]),
                         {f"{self.r1.pk}:1002", f"{self.r2.pk}:1001", f"{self.r3.pk}:1001"})
        self.assertEqual(self.keys(c["recur_cases"]), {f"{self.r1.pk}:1001"})
        rec = c["recur_cases"][0]["recur"]
        self.assertEqual((rec["reason"], rec["action"], rec["triaged_by"]), (REASON, ACTION, "sa_ops"))
        self.assertEqual((c["recur_count"], c["total_count"], c["shown_count"]), (1, 3, 3))
        self.assertEqual(c["ui_count"], 4)                              # 탭 배지 = 전체
        self.assertEqual(c["api_steps"], [])
        self.assertEqual(c["recur_steps"], [])
        for it in c["tap_cases"]:
            self.assertIsNone(it["recur"])

    def test_brand_filter_includes_recur_section(self):
        c = self.get(brand="jk")
        self.assertEqual(self.keys(c["tap_cases"]), {f"{self.r1.pk}:1002"})
        self.assertEqual(self.keys(c["recur_cases"]), {f"{self.r1.pk}:1001"})
        self.assertEqual((c["recur_count"], c["total_count"], c["brand"]), (1, 1, "jk"))
        self.assertEqual(c["ui_count"], 4)
        c = self.get(brand="am")
        self.assertEqual(self.keys(c["tap_cases"]), {f"{self.r2.pk}:1001"})
        self.assertEqual((c["recur_cases"], c["recur_count"], c["total_count"]), ([], 0, 1))
        c = self.get(brand="etc")
        self.assertEqual((len(c["tap_cases"]), c["recur_count"]), (1, 0))

    def test_brand_tab_counts_include_recurred(self):
        tabs = {t["key"]: t["count"] for t in self.get()["brand_tabs"]}
        self.assertEqual((tabs[""], tabs["jk"], tabs["am"], tabs["etc"]), (4, 2, 1, 1))

    def test_modes_sum_equals_all(self):
        rec = TapRun.untriaged_recurrence()
        all_items, all_total = TapRun.untriaged_cases(limit=500, recurrence=rec, mode="all")
        new_items, new_total = TapRun.untriaged_cases(limit=500, recurrence=rec, mode="new")
        rec_items, rec_total = TapRun.untriaged_cases(limit=500, recurrence=rec, mode="recurred")
        self.assertEqual((all_total, new_total, rec_total), (4, 3, 1))
        self.assertEqual(len(all_items), 4)
        self.assertEqual(self.keys(new_items) | self.keys(rec_items), self.keys(all_items))
        self.assertFalse(self.keys(new_items) & self.keys(rec_items))
        self.assertEqual(all_total, new_total + rec_total)
        self.assertEqual([bool(i["recur"]) for i in rec_items], [True])

    def test_modes_with_brand_filter(self):
        rec = TapRun.untriaged_recurrence("jk")
        _, new_total = TapRun.untriaged_cases(limit=500, brand="jk", recurrence=rec, mode="new")
        _, rec_total = TapRun.untriaged_cases(limit=500, brand="jk", recurrence=rec, mode="recurred")
        _, all_total = TapRun.untriaged_cases(limit=500, brand="jk", recurrence=rec, mode="all")
        self.assertEqual((new_total, rec_total, all_total), (1, 1, 2))

    def test_default_args_unchanged_without_recurrence(self):
        """recurrence/mode 기본값 호출은 기존과 같은 결과(재발생 표식만 None)."""
        items, total = TapRun.untriaged_cases(limit=200)
        self.assertEqual((len(items), total), (4, 4))
        self.assertTrue(all(i["recur"] is None for i in items))

    def test_paging_with_recur_does_not_shift_pages(self):
        """jk 브랜드: 신규 50건(한 Run) + 재발생 1건(r1:1001) + r1:1002(신규) = 신규 51건 → 2페이지, 재발생은 어느 쪽에도 안 섞임."""
        big = tap_run(self.ts, kst(12, 22), list(range(3001, 3051)))
        c1 = self.get(brand="jk")
        c2 = self.get(brand="jk", page=2)
        self.assertEqual(c1["pg"]["num_pages"], 2)
        self.assertEqual((len(c1["tap_cases"]), len(c2["tap_cases"])), (50, 1))
        got = self.keys(c1["tap_cases"]) | self.keys(c2["tap_cases"])
        self.assertNotIn(f"{self.r1.pk}:1001", got)
        self.assertEqual(len(got), 51)
        self.assertEqual(self.keys(c1["recur_cases"]), {f"{self.r1.pk}:1001"})
        self.assertEqual(c1["total_count"], 51)
        del big

    def test_paging_exactly_50_new_plus_recur_is_single_page(self):
        # r1:1002 + 49 신규 = 50 → 1페이지 (재발생 r1:1001 이 더해져도 2페이지가 되지 않는다)
        tap_run(self.ts, kst(12, 22), list(range(3001, 3050)))
        c = self.get(brand="jk")
        self.assertEqual(c["total_count"], 50)
        self.assertEqual(c["pg"]["num_pages"], 1)
        self.assertEqual(len(c["tap_cases"]), 50)
        self.assertEqual(c["recur_count"], 1)

    def test_no_history_same_as_before(self):
        TapCaseTriage.objects.all().delete()                           # 이력 제거 → 이전 Run 도 대기로 돌아옴
        c = self.get()
        self.assertEqual((c["recur_cases"], c["recur_count"]), ([], 0))
        base, base_total = TapRun.untriaged_cases(limit=200)
        self.assertEqual([i["key"] for i in c["tap_cases"]], [i["key"] for i in base])
        self.assertEqual(c["total_count"], base_total)
        self.assertEqual(c["ui_count"], base_total)

    def test_triaged_recurred_case_leaves_recur_section(self):
        self.client.post(reverse("suites:tap_case_triage", args=[self.r1.pk, 1001]),
                         {"verdict": "skip", "reason": "또 원인", "action": "또 조치"})
        c = self.get()
        self.assertEqual((c["recur_cases"], c["recur_count"], c["ui_count"]), ([], 0, 3))

    def test_query_count_guard(self):
        with CaptureQueriesContext(connection) as ctx:
            self.get()
        self.assertLessEqual(len(ctx), 45, len(ctx))


# ===========================================================================
# 6. 화면 렌더링 — 큐 재발생 섹션 / 상세 배지 / Skip 표시(원인·조치)
# ===========================================================================
@override_settings(UNTRIAGED_QUEUE_SINCE=_OPEN, UNTRIAGED_QUEUE_SINCE_UI=_OPEN)
class RenderTests(_Base):
    BADGE = "조치 후 재발생"
    QUEUE = reverse("suites:untriaged_list")

    # ── 큐 ──
    def test_queue_api_recur_section_rendered_with_previous_action(self):
        api_skip_history(self.suite, "X", kst(12, 10), reason="이전원인-XYZ", action="이전조치-XYZ")
        api_job(self.suite, kst(12, 20), steps=("X", "NEW"))
        resp = self.client.get(self.QUEUE)
        self.assertContains(resp, 'id="ut-recur"', count=1)
        self.assertContains(resp, "이전원인-XYZ")
        self.assertContains(resp, "이전조치-XYZ")
        self.assertContains(resp, self.BADGE)

    def test_queue_api_no_recur_section_without_history(self):
        api_job(self.suite, kst(12, 20), steps=("NEW",))
        resp = self.client.get(self.QUEUE)
        self.assertNotContains(resp, 'id="ut-recur"')

    def test_queue_api_only_recurred_shows_hint_in_main_list(self):
        api_skip_history(self.suite, "X", kst(12, 10))
        api_job(self.suite, kst(12, 20), steps=("X",))
        resp = self.client.get(self.QUEUE)
        self.assertEqual(resp.context["api_steps"], [])
        self.assertContains(resp, "신규 판정 대기 없음")
        self.assertContains(resp, 'id="ut-recur"')

    def test_queue_ui_recur_section_rendered(self):
        tap_skip_history(self.ts, 1001, kst(12, 10), reason="UI이전원인", action="UI이전조치")
        tap_run(self.ts, kst(12, 20), [1001, 1002])
        resp = self.client.get(self.QUEUE, {"kind": "ui"})
        self.assertContains(resp, 'id="ut-recur"', count=1)
        self.assertContains(resp, "UI이전원인")
        self.assertContains(resp, "UI이전조치")

    def test_queue_ui_no_recur_section_without_history(self):
        tap_run(self.ts, kst(12, 20), [1001])
        resp = self.client.get(self.QUEUE, {"kind": "ui"})
        self.assertNotContains(resp, 'id="ut-recur"')

    def test_queue_recur_section_visible_to_viewer(self):
        api_skip_history(self.suite, "X", kst(12, 10), action="뷰어도조치")
        api_job(self.suite, kst(12, 20), steps=("X",))
        self.client.force_login(self.viewer)
        resp = self.client.get(self.QUEUE)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "뷰어도조치")

    def test_queue_escapes_previous_action_html(self):
        api_skip_history(self.suite, "X", kst(12, 10), action="<script>alert(1)</script>")
        api_job(self.suite, kst(12, 20), steps=("X",))
        resp = self.client.get(self.QUEUE)
        self.assertNotContains(resp, "<script>alert(1)</script>")

    def test_queue_forms_carry_reason_and_action_fields(self):
        api_job(self.suite, kst(12, 20), steps=("N",))
        resp = self.client.get(self.QUEUE)
        self.assertContains(resp, 'name="reason"')
        self.assertContains(resp, 'name="action"')

    # ── 상세 화면 ──
    def test_tap_run_detail_badge_when_recurred(self):
        tap_skip_history(self.ts, 1001, kst(12, 10), reason="탭이전원인", action="탭이전조치")
        run = tap_run(self.ts, kst(12, 20), [1001, 1002])
        resp = self.client.get(reverse("suites:tap_run_detail", args=[run.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.BADGE, count=1)                 # 재발생한 1001 한 건만
        self.assertContains(resp, "탭이전원인")
        self.assertContains(resp, "탭이전조치")

    def test_tap_run_detail_no_badge_without_history_or_same_day(self):
        run = tap_run(self.ts, kst(12, 20), [1001])
        self.assertNotContains(self.client.get(reverse("suites:tap_run_detail", args=[run.pk])), self.BADGE)
        tap_skip_history(self.ts, 1001, kst(12, 20, 9))                # 같은 날 조치 → 재발생 아님
        self.assertNotContains(self.client.get(reverse("suites:tap_run_detail", args=[run.pk])), self.BADGE)

    def test_job_error_log_badge_when_recurred(self):
        api_skip_history(self.suite, "login", kst(12, 10), reason="잡이전원인", action="잡이전조치")
        jr = api_job(self.suite, kst(12, 20), steps=("login", "other"))
        resp = self.client.get(reverse("suites:job_run_error_log", args=[jr.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.BADGE, count=1)
        self.assertContains(resp, "잡이전원인")
        self.assertContains(resp, "잡이전조치")

    def test_job_error_log_no_badge_without_history(self):
        jr = api_job(self.suite, kst(12, 20), steps=("login",))
        resp = self.client.get(reverse("suites:job_run_error_log", args=[jr.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, self.BADGE)

    def test_job_error_log_skip_step_shows_reason_and_action(self):
        jr = api_job(self.suite, kst(12, 20), steps=("login",))
        JobRunFailedStep.apply(jr, [0], "skip", self.ops, reason="표시원인", action="표시조치")
        resp = self.client.get(reverse("suites:job_run_error_log", args=[jr.pk]))
        self.assertContains(resp, "표시원인")
        self.assertContains(resp, "표시조치")

    def test_job_error_log_old_skip_without_action_shows_placeholder(self):
        jr = api_job(self.suite, kst(12, 20), steps=("login",))
        JobRunFailedStep.apply(jr, [0], "skip", self.ops, reason="구원인")   # 조치사항 없음(구 Skip)
        resp = self.client.get(reverse("suites:job_run_error_log", args=[jr.pk]))
        self.assertContains(resp, "구원인")
        self.assertContains(resp, "조치 미기재")

    def test_tap_run_detail_skip_case_shows_reason_and_action(self):
        run = tap_run(self.ts, kst(12, 20), [1001])
        TapCaseTriage.apply(run, [(1001, "t")], "skip", self.ops, reason="탭표시원인", action="탭표시조치")
        resp = self.client.get(reverse("suites:tap_run_detail", args=[run.pk]))
        self.assertContains(resp, "탭표시원인")
        self.assertContains(resp, "탭표시조치")

    def test_tap_run_detail_old_skip_without_action_shows_placeholder(self):
        run = tap_run(self.ts, kst(12, 20), [1001])
        TapCaseTriage.apply(run, [(1001, "t")], "skip", self.ops, reason="구원인")
        resp = self.client.get(reverse("suites:tap_run_detail", args=[run.pk]))
        self.assertContains(resp, "조치 미기재")
