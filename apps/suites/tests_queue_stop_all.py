"""Execution Queue «Stop All» 안전성(P0-1) — 대상 조회 헬퍼·모달 미리보기·노출 조건."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.robustness.models import RobustnessRun, RobustnessSchedule, RobustnessTest

from .models import TestSuite, TestSuiteRun
from .views import _stop_all_preview, _stop_all_targets

QUEUE_URL = "suites:queue"


def _poll_noop(run):
    return None


class StopAllBase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.ops = User.objects.create_user(username="ops", password="pw", role="qpe_ops")
        self.viewer = User.objects.create_user(username="vw", password="pw", role="viewer")
        self.client.force_login(self.ops)
        self.suite = TestSuite.objects.create(name="Suite-Alpha", jenkins_folder_path="a/p")
        self.rt = RobustnessTest.objects.create(name="Reliab-1")
        patcher = mock.patch("apps.suites.views._poll_run_status", _poll_noop)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_schedule(self, name="Reliab-1", running=True, suite=None):
        rt = self.rt if name == "Reliab-1" else RobustnessTest.objects.create(name=name)
        return RobustnessSchedule.objects.create(
            robustness_test=rt, test_suite=suite or self.suite, is_running=running)

    def make_run(self, suite=None, status=TestSuiteRun.Status.RUNNING):
        return TestSuiteRun.objects.create(
            suite=suite or self.suite, status=status, started_at=timezone.now())


class StopAllTargetsTests(StopAllBase):
    def test_empty(self):
        p = _stop_all_preview(_stop_all_targets())
        self.assertEqual(p["total"], 0)
        self.assertEqual(p["schedules"]["count"], 0)

    def test_schedule_owned_run_not_double_counted(self):
        sched = self.make_schedule()
        owned = self.make_run()
        RobustnessRun.objects.create(
            schedule=sched, suite_run=owned, status=RobustnessRun.Status.RUNNING)
        free = self.make_run()
        p = _stop_all_preview(_stop_all_targets())
        self.assertEqual(p["schedules"]["count"], 1)
        self.assertEqual(p["suite_runs"]["count"], 1)  # free 만 (owned 는 스케줄과 함께)
        self.assertEqual(p["orphan_runs"]["count"], 0)
        # 스케줄 정지 후 재조회 = 남은 RUNNING 전부 (기존 동작)
        after = _stop_all_targets(after_schedule_stop=True)
        self.assertEqual(after["suite_runs"].count(), 2)
        self.assertIn(free.pk, [r.pk for r in after["suite_runs"]])

    def test_orphan_runs_counted(self):
        stopped = self.make_schedule(running=False)
        RobustnessRun.objects.create(schedule=stopped, status=RobustnessRun.Status.PENDING)
        RobustnessRun.objects.create(schedule=stopped, status=RobustnessRun.Status.RUNNING)
        RobustnessRun.objects.create(schedule=stopped, status=RobustnessRun.Status.SUCCESS)
        p = _stop_all_preview(_stop_all_targets())
        self.assertEqual(p["orphan_runs"]["count"], 2)

    def test_names_capped_at_10(self):
        for i in range(13):
            self.make_run(suite=TestSuite.objects.create(
                name=f"S{i:02d}", jenkins_folder_path=f"f/{i}"))
        sec = _stop_all_preview(_stop_all_targets())["suite_runs"]
        self.assertEqual(sec["count"], 13)
        self.assertEqual(len(sec["names"]), 10)
        self.assertEqual(sec["more"], 3)


class StopAllViewTests(StopAllBase):
    def _get(self):
        return self.client.get(reverse(QUEUE_URL))

    def test_button_shown_even_when_no_targets(self):
        # 변경(P1): «대상>0 일 때만 노출» 이면 대기열이 빈 채로 연 탭에서 대상이 생겨도 버튼이 영영
        # 안 뜬다(자동 갱신은 목록만 교체). can_write 면 항상 렌더하고 «대상 없음» 은 모달에서 안내한다.
        r = self._get()
        self.assertContains(r, 'id="stop-all-open"')
        self.assertContains(r, 'id="stop-all-dialog"')
        self.assertContains(r, "대상 없음")
        self.assertContains(r, 'data-total="0"')
        html = r.content.decode()
        submit = html[html.index('id="stop-all-submit"'):]
        self.assertIn("disabled", submit[:submit.index(">")])
        self.assertNotContains(r, "0건 강제 중단")

    def test_dialog_keeps_auto_margin_for_centering(self):
        """style.css 의 전역 `* {margin:0}` 리셋이 <dialog> UA margin:auto(가운데 정렬)를 지워 모달이
        화면 왼쪽 위에 붙었던 회귀(공통 CSS 가 로드된 실제 화면에서만 보인다) 방지."""
        html = self._get().content.decode()
        rule = html[html.index(".stop-all-dialog {"):]
        self.assertIn("margin: auto", rule[:rule.index("}")])

    def test_modal_always_has_open_time_notice(self):
        for setup in (lambda: None, self.make_schedule):
            setup()
            self.assertContains(self._get(), "열린 시점 기준 — 실제 중단은 제출 시점의 대상")

    def test_button_shown_with_schedule_only(self):
        self.make_schedule()
        r = self._get()
        self.assertContains(r, 'id="stop-all-open"')
        self.assertContains(r, "모든 실행을 강제 중단합니다")
        self.assertContains(r, "Reliability 스케줄 1")
        self.assertContains(r, "Suite Run 0")
        self.assertContains(r, "고아 Run 0")
        self.assertContains(r, "Reliab-1")
        self.assertContains(r, "1건 강제 중단")
        html = r.content.decode()
        submit = html[html.index('id="stop-all-submit"'):]
        self.assertNotIn("disabled", submit[:submit.index(">")])

    def test_modal_renders_counts_names_and_more(self):
        for i in range(12):
            self.make_run(suite=TestSuite.objects.create(
                name=f"Zeta{i:02d}", jenkins_folder_path=f"z/{i}"))
        r = self._get()
        self.assertContains(r, "Suite Run 12")
        self.assertContains(r, "외 2건")
        self.assertContains(r, "12건 강제 중단")

    def test_preview_returns_fresh_fragment(self):
        r = self.client.get(reverse(QUEUE_URL) + "?stop_all_preview=1")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'data-total="0"')
        self.assertContains(r, "대상 없음")
        # 페이지 로드 이후 대상이 생기면 재조회 응답에 반영된다
        self.make_schedule()
        self.make_run()
        r = self.client.get(reverse(QUEUE_URL) + "?stop_all_preview=1")
        self.assertContains(r, 'data-total="2"')
        self.assertContains(r, "Reliability 스케줄 1")
        self.assertContains(r, "Suite Run 1")
        self.assertContains(r, "Reliab-1")
        self.assertNotContains(r, "<html")
        self.assertNotContains(r, "stop-all-dialog")
        self.assertIn("no-store", r["Cache-Control"])

    def test_preview_does_not_poll_jenkins(self):
        self.make_run()
        with mock.patch("apps.suites.views._poll_run_status") as poll:
            self.client.get(reverse(QUEUE_URL) + "?stop_all_preview=1")
        poll.assert_not_called()

    def test_preview_requires_login(self):
        self.client.logout()
        r = self.client.get(reverse(QUEUE_URL) + "?stop_all_preview=1")
        self.assertEqual(r.status_code, 302)

    def test_preview_blocked_for_viewer(self):
        self.make_schedule()
        self.client.force_login(self.viewer)
        r = self.client.get(reverse(QUEUE_URL) + "?stop_all_preview=1")
        self.assertIn(r.status_code, (302, 403))
        self.assertNotContains(r, "Reliab-1", status_code=r.status_code)

    def test_preview_forbidden_for_non_writer_even_if_middleware_passes(self):
        # 미들웨어와 별개로 뷰 자체가 can_write 만 허용(방어적 이중 확인)
        self.make_schedule()
        with mock.patch.object(type(self.ops), "can_write", new_callable=mock.PropertyMock, return_value=False):
            r = self.client.get(reverse(QUEUE_URL) + "?stop_all_preview=1")
        self.assertEqual(r.status_code, 403)

    def test_viewer_has_no_button(self):
        self.make_schedule()
        self.client.force_login(self.viewer)
        r = self.client.get(reverse(QUEUE_URL))
        # Viewer 는 미들웨어가 큐 GET 을 막을 수 있음 — 200 이면 버튼 미노출, 아니면 redirect.
        if r.status_code == 200:
            self.assertNotContains(r, 'id="stop-all-open"')
            self.assertNotContains(r, 'id="stop-all-dialog"')
        else:
            self.assertIn(r.status_code, (302, 403))

    def test_viewer_post_blocked(self):
        sched = self.make_schedule()
        self.client.force_login(self.viewer)
        self.client.post(reverse("suites:queue_stop_all"))
        sched.refresh_from_db()
        self.assertTrue(sched.is_running)


class StopAllActionTests(StopAllBase):
    def _abort(self, run):
        run.status = TestSuiteRun.Status.COMPLETED
        run.save(update_fields=["status"])
        return True

    def test_preview_matches_actual_and_message_kept(self):
        sched = self.make_schedule()
        owned = self.make_run()
        RobustnessRun.objects.create(
            schedule=sched, suite_run=owned, status=RobustnessRun.Status.RUNNING)
        self.make_run()
        self.make_run(suite=TestSuite.objects.create(name="S2", jenkins_folder_path="b/p"))
        stopped = self.make_schedule(name="Other", running=False,
                                     suite=TestSuite.objects.create(name="S3", jenkins_folder_path="c/p"))
        orphan = RobustnessRun.objects.create(
            schedule=stopped, status=RobustnessRun.Status.PENDING)
        p = _stop_all_preview(_stop_all_targets())
        self.assertEqual(
            (p["schedules"]["count"], p["suite_runs"]["count"], p["orphan_runs"]["count"]),
            (1, 2, 1))

        with mock.patch("apps.suites.views._abort_suite_run", side_effect=self._abort) as ab:
            r = self.client.post(reverse("suites:queue_stop_all"))
        self.assertEqual(r.status_code, 302)
        # 헬퍼가 미리 센 Suite Run 건수 == 실제 abort 호출 건수
        self.assertEqual(ab.call_count, p["suite_runs"]["count"])
        msgs = [str(m) for m in get_messages(r.wsgi_request)]
        self.assertIn("실행을 중단했습니다. (스케줄 1개, Suite Run 2개)", msgs)
        sched.refresh_from_db()
        self.assertFalse(sched.is_running)
        orphan.refresh_from_db()
        self.assertEqual(orphan.status, RobustnessRun.Status.ABORTED)
        self.assertEqual(_stop_all_preview(_stop_all_targets())["total"], 0)
