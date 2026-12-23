import datetime
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone

from apps.activitylog.models import ActivityLog
from apps.integrations.jenkins import JenkinsClient, JenkinsError
from apps.integrations.log_errors import extract_error_log
from apps.notifications import events as nev
from apps.notifications.services import send_suite_run_event_async
from . import services
from .diagnostics import analyze_console_output
from .models import (
    SuiteJenkinsCredential,
    TestSuite, TestSuiteJob, TestSuiteRun, TestSuiteJobRun,
)
from .services_sync import sync_api_suites, sync_suite_jobs
from .throttle import claim_trigger_slot

logger = logging.getLogger(__name__)


def _parse_jenkins_input(raw: str) -> str:
    """Jenkins URL 또는 폴더 경로를 정규화된 폴더 경로로 변환."""
    raw = raw.strip().rstrip("/")
    if "/job/" in raw:
        match = re.search(r"/job/(.+?)(?:\?|$)", raw)
        if match:
            job_part = match.group(1).rstrip("/")
            parts = [unquote(p) for p in job_part.split("/job/")]
            return "/".join(parts)
    return raw


# =============================================
# Suite CRUD
# =============================================

@login_required
def suite_list(request):
    """Test Suites 목록 — 2탭: API Test Automation(기존 Jenkins) / UI Test Automation(TAP).

    탭 상태는 ``?tab=ui`` 쿼리스트링(딥링크/새로고침 유지). 기존 URL/기본 탭은
    무변경(하위호환). UI 탭 데이터는 TapSuite 미러(매분 cron 싱크) — 화면 진입이
    TAP 호출로 막히지 않는다. (PRD: docs/prd_ui_test_automation.md)
    """
    from .models import TapRun, TapSuite

    tab = "ui" if request.GET.get("tab") == "ui" else "api"
    suites = TestSuite.objects.filter(is_active=True).prefetch_related("jobs")
    tap_suites = list(TapSuite.objects.filter(is_removed=False))
    tap_synced_at = max((s.synced_at for s in tap_suites if s.synced_at), default=None)
    return render(request, "suites/suite_list.html", {
        "suites": suites,
        "active_tab": tab,
        "tap_suites": tap_suites,
        "tap_synced_at": tap_synced_at,
        "tap_any_active": TapRun.objects.filter(status__in=TapRun.ACTIVE_STATUSES).exists(),
    })


@login_required
def tap_suite_table(request):
    """UI Test Automation 탭의 TAP Suite 테이블 fragment — HTMX 폴링(10초)용.

    진행 중 TapRun 이 있으면 이 fragment 요청 시점에 즉시 1회 폴링해 진행바를
    라이브 갱신(신뢰성은 매분 cron 이 보장 — 기존 Reliability fragment 패턴).
    """
    from .models import TapRun, TapSuite
    from .services_tap import poll_active_tap_runs

    poll_active_tap_runs()
    tap_suites = list(TapSuite.objects.filter(is_removed=False))
    tap_synced_at = max((s.synced_at for s in tap_suites if s.synced_at), default=None)
    return render(request, "suites/_tap_suite_table.html", {
        "tap_suites": tap_suites,
        "tap_synced_at": tap_synced_at,
        "tap_any_active": TapRun.objects.filter(status__in=TapRun.ACTIVE_STATUSES).exists(),
    })


@login_required
def tap_suite_run(request, pk):
    """TAP Suite 실행 (can_write) — POST 후 UI 탭으로 복귀."""
    from apps.integrations.tapilot import TapError

    from .models import TapSuite
    from .services_tap import trigger_tap_suite

    tap_suite = get_object_or_404(TapSuite, pk=pk)
    if request.method != "POST":
        return redirect(f"{reverse('suites:suite_list')}?tab=ui")
    if not request.user.can_write:
        messages.error(request, "실행 권한이 없습니다 (Viewer).")
        return redirect(f"{reverse('suites:suite_list')}?tab=ui")
    try:
        run = trigger_tap_suite(tap_suite, user=request.user)
    except TapError as e:
        messages.error(request, f"TAP 실행 실패: {e}")
        return redirect(f"{reverse('suites:suite_list')}?tab=ui")
    ActivityLog.log(
        request.user, ActivityLog.Action.RUN, ActivityLog.TargetType.SUITE_RUN,
        target=run, target_name=f"[TAP] {tap_suite.name}",
        detail=f"UI Test Automation 실행 / session={run.session_id} / env={run.run_env}",
    )
    excluded = len(run.excluded_case_ids or [])
    msg = f"'{tap_suite.name}' UI 테스트를 시작했습니다 (케이스 {run.total_cases}개"
    if excluded:
        msg += f", 자동화 스크립트 없는 {excluded}개 자동 제외"
    messages.success(request, msg + ").")
    return redirect(f"{reverse('suites:suite_list')}?tab=ui")


@login_required
def tap_suite_edit(request, pk):
    """TAP Suite 편집 — 재시도 횟수(retry_count)만 (API Suite Edit 와 동일 정책, admin 전용).

    이름/케이스 구성 등은 TAP 이 원본이라 여기서 수정하지 않는다(매분 싱크가
    덮어씀). retry_count 는 포털 로컬 설정이라 싱크의 영향을 받지 않는다.
    """
    from .models import TapSuite

    tap_suite = get_object_or_404(TapSuite, pk=pk)
    if not request.user.is_admin:
        messages.error(request, "관리자만 수정할 수 있습니다.")
        return redirect(f"{reverse('suites:suite_list')}?tab=ui")

    if request.method == "POST":
        retry_raw = request.POST.get("retry_count", "").strip()
        try:
            tap_suite.retry_count = max(1, int(retry_raw))
        except (TypeError, ValueError):
            messages.error(request, "재시도 횟수는 1 이상의 정수여야 합니다.")
            return redirect("suites:tap_suite_edit", pk=tap_suite.pk)
        tap_suite.save(update_fields=["retry_count"])
        ActivityLog.log(
            request.user, ActivityLog.Action.UPDATE, ActivityLog.TargetType.SUITE,
            target=tap_suite, target_name=f"[TAP] {tap_suite.name}",
            detail=f"retry_count={tap_suite.retry_count}",
        )
        messages.success(
            request,
            f"'{tap_suite.name}' 재시도 횟수를 {tap_suite.retry_count}회로 설정했습니다.",
        )
        return redirect(f"{reverse('suites:suite_list')}?tab=ui")

    return render(request, "suites/tap_suite_edit.html", {"tap_suite": tap_suite})


@login_required
def tap_run_cancel(request, pk):
    """진행 중 TAP Run 취소 (can_write)."""
    from apps.integrations.tapilot import TapError

    from .models import TapRun
    from .services_tap import cancel_tap_run

    run = get_object_or_404(TapRun.objects.select_related("tap_suite"), pk=pk)
    if request.method != "POST":
        return redirect(f"{reverse('suites:suite_list')}?tab=ui")
    if not request.user.can_write:
        messages.error(request, "취소 권한이 없습니다 (Viewer).")
        return redirect(f"{reverse('suites:suite_list')}?tab=ui")
    try:
        cancel_tap_run(run)
    except TapError as e:
        messages.error(request, f"TAP 취소 실패: {e}")
        return redirect(f"{reverse('suites:suite_list')}?tab=ui")
    ActivityLog.log(
        request.user, ActivityLog.Action.CANCEL, ActivityLog.TargetType.SUITE_RUN,
        target=run, target_name=f"[TAP] {run.tap_suite.name}",
        detail=f"UI Test Automation 취소 / session={run.session_id}",
    )
    messages.info(request, f"'{run.tap_suite.name}' 실행을 취소했습니다.")
    return redirect(f"{reverse('suites:suite_list')}?tab=ui")


def _tap_case_verdict(c):
    t = c.get("triage")
    return t.verdict if t else ""


_TAP_CASE_FILTERS = {
    "failed": lambda c: c.get("is_failed"),
    "failure": lambda c: c.get("is_failed") and _tap_case_verdict(c) == "failure",
    "skip": lambda c: c.get("is_failed") and _tap_case_verdict(c) == "skip",
    "pending": lambda c: c.get("is_failed") and not c.get("triage"),
}
_TAP_CASE_FILTER_LABELS = {
    "failed": "실패(FAIL) 케이스",
    "failure": "장애로 판정된 케이스",
    "skip": "Skip 으로 판정된 케이스",
    "pending": "미분류(판정 대기) 실패 케이스",
}


@login_required
def tap_run_detail(request, pk):
    """TAP Run 상세 — 케이스별 결과 + TestRail/TAP 딥링크 + 실패 케이스별 장애 판정."""
    from .models import TAP_FAILED_STATUSES, TapCaseTriage, TapRun
    from .services_tap import poll_tap_run

    run = get_object_or_404(TapRun.objects.select_related("tap_suite"), pk=pk)
    # 열람 시점 최신화는 쓰기 권한자만 — poll 은 TAP 호출·Slack 발송·재시도 트리거 같은
    # 부작용이 있어 읽기 전용(Viewer) GET 이 일으키면 안 된다.
    if run.is_active and request.user.can_write:
        poll_tap_run(run)  # 실패해도 저장본으로 렌더
        run.refresh_from_db()
    cases = run.cases
    # 실패 케이스별 판정(TapCaseTriage) 을 케이스 dict 에 붙인다 — 템플릿에서 버튼/배지 표시.
    triages = {t.case_id: t for t in TapCaseTriage.objects.filter(run=run)
               .select_related("triaged_by")}
    n_failure = n_skip = 0
    # «조치 후 재발생» — 같은 TAP Suite·같은 케이스가 조치(Skip+조치사항) 판정일 다음 날 이후 다시 실패.
    # 색인은 이 Suite 의 실패 케이스 ID 로 좁혀 1회 조회하고 파이썬에서 매칭(N+1 없음).
    from .recurrence import find_recurrence, norm_case_id, ui_actioned_index
    failed_ids = {norm_case_id(c.get("case_id")) for c in cases
                  if c.get("status") in TAP_FAILED_STATUSES and isinstance(norm_case_id(c.get("case_id")), int)}
    recur_index = (ui_actioned_index(suite_ids=[run.tap_suite_id], case_ids=failed_ids)
                   if failed_ids else {})
    occurred_at = run.finished_at or run.started_at
    for c in cases:
        c["is_failed"] = c.get("status") in TAP_FAILED_STATUSES   # failed + error (TAP failed 집계 기준)
        c["triage"] = triages.get(c.get("case_id")) if c["is_failed"] else None
        if c["is_failed"] and recur_index:   # 재발생일 때만 키를 붙인다(템플릿은 없으면 falsy)
            rec = find_recurrence(recur_index, (run.tap_suite_id, norm_case_id(c.get("case_id"))), occurred_at)
            if rec:
                c["recur"] = rec
        if c["triage"]:
            if c["triage"].verdict == TapCaseTriage.Verdict.SKIP:
                n_skip += 1
            else:
                n_failure += 1
    # ?show= 필터 — Run 목록의 장애/Skip/FAIL 배지 링크용. failed=실패 전체, failure=장애 판정,
    # skip=Skip 판정, pending=미분류. 그 외 값은 무시(전체 표시).
    show = request.GET.get("show", "")
    if show in _TAP_CASE_FILTERS:
        cases = [c for c in cases if _TAP_CASE_FILTERS[show](c)]
    else:
        show = ""
    return render(request, "suites/tap_run_detail.html", {
        "run": run,
        "cases": cases,
        "show": show,
        "show_label": _TAP_CASE_FILTER_LABELS.get(show, ""),
        "triage_failure": n_failure,
        "triage_skip": n_skip,
        "triage_pending": max(0, run.failed - n_failure - n_skip),
        # 재시도로 대체된 이전 시도는 큐/집계에서 빠지므로 판정 UI 도 숨긴다.
        "can_triage": (run.status == TapRun.Status.COMPLETED and run.failed > 0
                       and not run.retries.exists()),
    })


# =============================================
# Jenkins 자격증명 관리 (내부 / 외부 default)
# =============================================

@login_required
def credentials_manage(request):
    """Test Suite 용 Jenkins 자격증명(내부/외부) 중앙 관리. admin 전용.

    - 저장된 token 평문은 화면/응답 어디에도 노출하지 않는다 (마스킹만 표시).
    - 입력칸을 비운 채 저장하면 기존 token 유지. 새 값 입력 시에만 갱신.
    """
    if not request.user.is_admin:
        messages.error(request, "관리자만 접근할 수 있습니다.")
        return redirect("suites:suite_list")

    internal, _ = SuiteJenkinsCredential.objects.get_or_create(
        kind=SuiteJenkinsCredential.Kind.INTERNAL,
    )
    external, _ = SuiteJenkinsCredential.objects.get_or_create(
        kind=SuiteJenkinsCredential.Kind.EXTERNAL,
    )

    if request.method == "POST":
        kind = request.POST.get("kind", "")
        target = {"internal": internal, "external": external}.get(kind)
        if target is None:
            messages.error(request, "잘못된 요청입니다.")
            return redirect("suites:credentials")

        target.base_url = request.POST.get("base_url", "").strip().rstrip("/")
        target.user = request.POST.get("user", "").strip()
        new_token = request.POST.get("api_token", "").strip()
        if new_token:
            target.api_token = new_token
        target.updated_by = request.user
        target.save()

        ActivityLog.log(
            user=request.user, action=ActivityLog.Action.UPDATE,
            target_type=ActivityLog.TargetType.SUITE,
            target_name=f"Jenkins 자격증명 ({target.get_kind_display()})",
            detail=f"base_url={target.base_url or '(empty)'}",
        )
        messages.success(request, f"{target.get_kind_display()} 자격증명을 저장했습니다.")
        return redirect("suites:credentials")

    return render(request, "suites/credentials.html", {
        "credentials": [internal, external],
    })


@login_required
def gwt_tokens_generate(request, pk):
    """이 Suite 의 GWT 토큰 없는 활성 워커에 토큰을 일괄 발급. admin 전용."""
    suite = get_object_or_404(TestSuite, pk=pk)
    if not request.user.is_admin:
        messages.error(request, "관리자만 접근할 수 있습니다.")
        return redirect("suites:suite_detail", pk=suite.pk)
    if request.method == "POST":
        n = 0
        for job in suite.jobs.filter(is_active=True, gwt_token=""):
            job.gwt_token = TestSuiteJob.gen_gwt_token()
            job.save(update_fields=["gwt_token"])
            n += 1
        messages.success(
            request,
            f"{n}개 워커에 GWT 토큰을 발급했습니다. 각 워커 Jenkins → Configure → Build Triggers "
            "→ Generic Webhook Trigger → Token 에 동일하게 등록하세요.",
        )
    return redirect("suites:suite_detail", pk=suite.pk)


@login_required
def gwt_token_regen(request, pk):
    """워커 1개의 GWT 토큰 (재)발급. admin 전용. (재발급 시 Jenkins 워커 토큰도 갱신 필요)"""
    job = get_object_or_404(TestSuiteJob, pk=pk)
    if not request.user.is_admin:
        messages.error(request, "관리자만 접근할 수 있습니다.")
        return redirect("suites:suite_detail", pk=job.suite.pk)
    if request.method == "POST":
        job.gwt_token = TestSuiteJob.gen_gwt_token()
        job.save(update_fields=["gwt_token"])
        messages.success(
            request,
            f"{job.job_name} GWT 토큰을 발급했습니다 — Jenkins 워커의 GWT Token 도 이 값으로 갱신하세요.",
        )
    return redirect("suites:suite_detail", pk=job.suite.pk)


@login_required
def suite_register(request):
    if request.method == "POST":
        source_type = request.POST.get("source_type", "default")
        raw_input = request.POST.get("jenkins_folder_path", "").strip().strip("/")
        name = request.POST.get("name", "").strip()
        ext_url = request.POST.get("jenkins_base_url", "").strip().rstrip("/")
        ext_user = request.POST.get("jenkins_user", "").strip()
        ext_token = request.POST.get("jenkins_api_token", "").strip()

        form_ctx = {
            "source_type": source_type,
            "form": {
                "jenkins_folder_path": raw_input,
                "name": name,
                "jenkins_base_url": ext_url,
                "jenkins_user": ext_user,
                "jenkins_api_token": ext_token,
            },
        }

        if not raw_input:
            return render(request, "suites/suite_register.html", {**form_ctx, "error": "Jenkins 폴더 경로를 입력하세요."})

        if source_type == "external":
            # 비어있으면 default 외부 자격증명으로 폴백 — 평문은 form 에 다시 채우지 않는다.
            ext_default = SuiteJenkinsCredential.objects.filter(
                kind=SuiteJenkinsCredential.Kind.EXTERNAL,
            ).first()
            if ext_default:
                ext_url = ext_url or ext_default.base_url
                ext_user = ext_user or ext_default.user
                ext_token = ext_token or ext_default.api_token
            if not (ext_url and ext_user and ext_token):
                return render(request, "suites/suite_register.html", {
                    **form_ctx, "error": "외부 Jenkins URL / User / API Token을 모두 입력하세요. (default 자격증명 미설정)",
                })
            client = JenkinsClient(base_url=ext_url, user=ext_user, api_token=ext_token)
            suite_base_url, suite_user, suite_token = ext_url, ext_user, ext_token
        else:
            client = JenkinsClient()
            suite_base_url, suite_user, suite_token = "", "", ""

        folder_path = _parse_jenkins_input(raw_input)

        try:
            jobs = client.list_folder_jobs(folder_path)
        except JenkinsError as e:
            return render(request, "suites/suite_register.html", {**form_ctx, "error": f"Jenkins 연결 실패: {e}"})

        if not jobs:
            return render(request, "suites/suite_register.html", {**form_ctx, "error": "해당 폴더에 Job이 없습니다."})

        folder_info = client.get_job_info(folder_path)
        if not name:
            name = folder_info.get("name", folder_path.split("/")[-1])

        suite, created = TestSuite.objects.get_or_create(
            jenkins_base_url=suite_base_url,
            jenkins_folder_path=folder_path,
            defaults={
                "name": name,
                "jenkins_folder_url": folder_info.get("url", ""),
                "jenkins_user": suite_user,
                "jenkins_api_token": suite_token,
            },
        )

        if not created:
            suite.name = name
            suite.jenkins_user = suite_user
            suite.jenkins_api_token = suite_token
            suite.jenkins_folder_url = folder_info.get("url", suite.jenkins_folder_url)
            suite.save(update_fields=[
                "name", "jenkins_user", "jenkins_api_token",
                "jenkins_folder_url", "updated_at",
            ])
            suite.jobs.all().update(is_active=False)

        for i, job_data in enumerate(jobs):
            TestSuiteJob.objects.update_or_create(
                suite=suite,
                job_full_path=job_data["full_path"],
                defaults={
                    "job_name": job_data["name"],
                    "total_stages": job_data.get("total_stages", 0),
                    "is_active": True,
                    "order": i,
                },
            )

        ActivityLog.log(
            user=request.user,
            action=ActivityLog.Action.CREATE if created else ActivityLog.Action.UPDATE,
            target_type=ActivityLog.TargetType.SUITE,
            target=suite,
            detail=f"Jobs: {len(jobs)}",
        )

        return redirect("suites:suite_detail", pk=suite.pk)

    ext_default = SuiteJenkinsCredential.objects.filter(
        kind=SuiteJenkinsCredential.Kind.EXTERNAL,
    ).first()
    return render(request, "suites/suite_register.html", {
        "source_type": "default",
        "form": {
            "jenkins_base_url": ext_default.base_url if ext_default else "",
            "jenkins_user": ext_default.user if ext_default else "",
            "jenkins_api_token": "",
        },
        "has_external_default_token": bool(ext_default and ext_default.api_token),
    })


@login_required
def suite_detail(request, pk):
    suite = get_object_or_404(TestSuite, pk=pk)
    jobs = list(suite.jobs.filter(is_active=True))

    # 실행 중인 Run 상태 업데이트
    for run in suite.runs.filter(status=TestSuiteRun.Status.RUNNING):
        _poll_run_status(run)

    # 실행 이력 표가 행마다 job_runs/job 을 순회하므로 prefetch 로 N+1 방지.
    # 최근 활동(완료 시각, 없으면 시작 시각) 순 — 뒤늦게 완료된 실패도 상단 노출.
    from django.db.models.functions import Coalesce
    runs = (
        suite.runs.prefetch_related("job_runs__job")
        .annotate(_last_activity=Coalesce("completed_at", "started_at"))
        .order_by("-_last_activity")[:10]
    )

    # 각 Job의 Jenkins 실시간 상태 조회
    client = suite.get_jenkins_client()
    job_status_list = []
    for job in jobs:
        is_building = False
        try:
            is_building = client.is_job_building(job.job_full_path)
        except JenkinsError:
            pass
        job_status_list.append({
            "job": job,
            "is_building": is_building,
        })

    # Idle 먼저, Running 나중에 정렬
    job_status_list.sort(key=lambda x: x["is_building"])

    active_run = (
        suite.runs.filter(status=TestSuiteRun.Status.RUNNING)
        .order_by("-started_at")
        .first()
    )

    return render(request, "suites/suite_detail.html", {
        "suite": suite, "job_status_list": job_status_list, "runs": runs,
        "active_run": active_run,
    })


@login_required
def suite_edit(request, pk):
    suite = get_object_or_404(TestSuite, pk=pk)
    if not request.user.is_admin:
        return render(request, "suites/suite_detail.html", {
            "suite": suite, "error": "관리자만 수정할 수 있습니다.",
        })

    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        folder_path_raw = request.POST.get("jenkins_folder_path", "").strip()
        ext_url = request.POST.get("jenkins_base_url", "").strip().rstrip("/")
        ext_user = request.POST.get("jenkins_user", "").strip()
        ext_token = request.POST.get("jenkins_api_token", "").strip()

        if name:
            suite.name = name
        if folder_path_raw:
            suite.jenkins_folder_path = _parse_jenkins_input(folder_path_raw)

        # 재시도 횟수 = 최대 실행 횟수. 비정상 입력은 기존값 유지, 1 미만은 1 로 클램프.
        retry_raw = request.POST.get("retry_count", "").strip()
        try:
            suite.retry_count = max(1, int(retry_raw))
        except (TypeError, ValueError):
            pass

        # 잡별 실행 지연 시간(초). name="trigger_delay_<job_id>" 로 들어온 값만 반영.
        # 비정상/빈 입력은 그 잡의 기존값 유지, 0~3600(1시간) 으로 클램프(실수로 과도한
        # 값을 넣어 잡이 사실상 영원히 보류되는 것 방지). 화면에 노출된 활성 잡만 대상.
        for job in suite.jobs.filter(is_active=True):
            raw = request.POST.get(f"trigger_delay_{job.id}")
            if raw is None or raw.strip() == "":
                continue
            try:
                new_delay = min(3600, max(0, int(raw.strip())))
            except (TypeError, ValueError):
                continue
            if new_delay != job.trigger_delay_seconds:
                job.trigger_delay_seconds = new_delay
                job.save(update_fields=["trigger_delay_seconds"])

        if suite.is_external or ext_url:
            suite.jenkins_base_url = ext_url
            suite.jenkins_user = ext_user
            if ext_token:
                suite.jenkins_api_token = ext_token

        try:
            folder_info = suite.get_jenkins_client().get_job_info(suite.jenkins_folder_path)
            suite.jenkins_folder_url = folder_info.get("url", "")
        except JenkinsError:
            pass

        suite.save()
        ActivityLog.log(
            user=request.user, action=ActivityLog.Action.UPDATE,
            target_type=ActivityLog.TargetType.SUITE, target=suite,
        )
        return redirect("suites:suite_detail", pk=suite.pk)

    jobs = suite.jobs.filter(is_active=True).order_by("order", "job_name")
    return render(request, "suites/suite_edit.html", {"suite": suite, "jobs": jobs})


@login_required
def suite_delete(request, pk):
    suite = get_object_or_404(TestSuite, pk=pk)
    if request.method == "POST":
        suite_name = suite.name
        suite_id = str(suite.pk)
        suite.delete()
        ActivityLog.log(
            user=request.user, action=ActivityLog.Action.DELETE,
            target_type=ActivityLog.TargetType.SUITE,
            target_name=suite_name, detail=f"id={suite_id}",
        )
        return redirect("suites:suite_list")
    return render(request, "suites/suite_delete_confirm.html", {"suite": suite})


@login_required
def suite_sync(request, pk):
    suite = get_object_or_404(TestSuite, pk=pk)
    try:
        client = suite.get_jenkins_client()
        jobs = client.list_folder_jobs(suite.jenkins_folder_path)
        sync_suite_jobs(suite, jobs)
    except JenkinsError:
        pass
    return redirect("suites:suite_detail", pk=suite.pk)


@login_required
def suites_api_sync(request):
    """API 탭 상단 [Jenkins 싱크] 버튼 — 내부 Jenkins 'api' 폴더/잡 자동 탐색·등록.

    admin 전용(PRD docs/prd_ui_test_automation.md §3.4). 트리거/쓰기 없이 익명 read 로만
    스캔하며, 이미 등록된 Suite 는 건너뛴다.
    """
    from django.urls import reverse

    if not request.user.is_admin:
        messages.error(request, "관리자만 접근할 수 있습니다.")
        return redirect("suites:suite_list")
    if request.method == "POST":
        result = sync_api_suites()
        messages.success(
            request,
            f"Jenkins 싱크 완료 — 신규 등록 {result['created']}건 "
            f"(확인된 API Suite 총 {result['synced']}건).",
        )
        ActivityLog.log(
            user=request.user, action=ActivityLog.Action.UPDATE,
            target_type=ActivityLog.TargetType.SUITE,
            target_name="API 탭 Jenkins 자동 싱크",
            detail=f"created={result['created']} synced={result['synced']}",
        )
    return redirect(f"{reverse('suites:suite_list')}?tab=api")


# =============================================
# Suite Run (순차 실행 + 대기열)
# =============================================

@login_required
def suite_run(request, pk):
    """Run: 선택한 1개 Job 실행. (service 의 얇은 래퍼 — PRD §12 F-1)"""
    suite = get_object_or_404(TestSuite, pk=pk)
    job_id = request.POST.get("job_id", "")

    if not job_id:
        return redirect("suites:suite_detail", pk=suite.pk)

    try:
        suite_run = services.trigger_suite_run(
            suite=suite, user=request.user, job_id=job_id,
        )
    except services.SuiteRunError as e:
        messages.error(request, str(e))
        return redirect("suites:suite_detail", pk=suite.pk)

    return redirect("suites:run_detail", pk=suite_run.pk)


_RUN_LIST_NEXT_KEYS = ("suite", "status", "source", "result", "date", "sort", "page")

# Suite Runs 목록 페이지네이션 — 고정 page_size. count() 없이 offset/limit+1 로 «다음 페이지 있음» 만 판정.
_RUN_LIST_PAGE_SIZE = 50
_RUN_LIST_PAGE_MAX = 100000  # 이보다 큰 page 는 이 값으로 clamp (SQLite OFFSET 오버플로 방지 — 결과는 빈 페이지)

# 상태어는 본문에서 한글로 통일(필터 select·칩·배지 공용). 키 = TestSuiteRun.Status 값.
_RUN_STATUS_KO = {"pending": "대기", "running": "실행 중", "completed": "완료"}

# Suite Runs 목록 정렬 화이트리스트(sort GET). 파라미터 없음/무효값 = 기본(최근 완료순
# -Coalesce(completed_at, started_at)). 표시 라벨은 «정렬: …» 에 그대로 쓴다.
_RUN_LIST_DEFAULT_SORT_LABEL = "최근 완료순"
_RUN_LIST_SORTS = {
    "started_desc": "시작 최신순",
    "started_asc": "시작 오래된순",
    "duration_desc": "소요시간 긴 순",
    "duration_asc": "소요시간 짧은 순",
    "failed_desc": "실패 Job 많은 순",
}


def _safe_run_list_next(request):
    """run_detail 의 ``?next=`` 검증 → «Suite Runs 목록으로» 링크 URL.

    허용: 같은 호스트의 상대 경로이면서 path 가 ``reverse('suites:run_list')`` 와 정확히 같은 것뿐
    (SCRIPT_NAME 접두는 reverse()·request.get_full_path() 양쪽에 이미 포함돼 일치). 쿼리는 목록 필터
    키 화이트리스트만 재조립해 유지한다. 외부 URL/다른 경로/제어문자/이상 입력은 전부 무시하고
    필터 없는 plain run_list 로 폴백(open-redirect 방지).
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit

    from django.utils.http import url_has_allowed_host_and_scheme

    list_path = reverse("suites:run_list")
    nxt = request.GET.get("next", "")
    if not nxt or len(nxt) > 2000 or any(ord(c) < 32 for c in nxt):
        return list_path
    if not url_has_allowed_host_and_scheme(
            nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return list_path
    parts = urlsplit(nxt)
    if parts.scheme or parts.netloc or parts.path != list_path:
        return list_path
    def _ok(k, v):
        if k not in _RUN_LIST_NEXT_KEYS or not v:
            return False
        if k == "sort":
            return v in _RUN_LIST_SORTS
        if k == "page":  # 양의 정수(ASCII 숫자)만 — 상세에서 돌아와도 같은 페이지
            return v.isascii() and v.isdigit() and len(v) <= 6 and int(v) >= 1
        return True

    pairs = [(k, str(int(v)) if k == "page" else v)
             for k, v in parse_qsl(parts.query) if _ok(k, v)]
    return f"{list_path}?{urlencode(pairs)}" if pairs else list_path


def _run_status_context(suite_run):
    """run_detail / run_status_fragment 공용 컨텍스트 — Job Run 목록 + «실패 요약» 분류.

    분류는 ``TestSuiteRun.annotate_triage`` / ``triage_result`` 와 **같은 기준**:
      - fail    : status failure|aborted 이면서 (verdict=failure, 또는 status=failure 미분류)
                  → real_failed 에 세는 실장애 Job. (ABORTED 라도 verdict=failure 확정이면 fail)
      - skip    : status failure|aborted 이면서 verdict=skip
      - aborted : status=aborted 이고 verdict 미분류 (중단 — 장애 아님)
    각 jr 에 ``fail_kind``("fail"|"skip"|"aborted"|"") 와 ``failed_stage_names`` 를 붙인다(템플릿은
    ``_`` 시작 속성 접근 불가라 공개 이름).
    """
    job_runs = list(suite_run.job_runs.select_related("job", "triaged_by").all())
    fail_n = skip_n = aborted_n = 0
    bad = []
    for jr in job_runs:
        kind = ""
        if jr.status in ("failure", "aborted"):
            if jr.verdict == "skip":
                kind = "skip"
            elif jr.verdict == "failure":
                kind = "fail"
            elif jr.status == "aborted":
                kind = "aborted"
            else:
                kind = "fail"
        jr.fail_kind = kind
        jr.failed_stage_names = [
            s.get("name") for s in (jr.stages_json or [])
            if isinstance(s, dict) and s.get("name")
            and str(s.get("status", "")).lower() in ("failed", "failure")
        ] if kind else []
        if kind == "fail":
            fail_n += 1
        elif kind == "skip":
            skip_n += 1
        elif kind == "aborted":
            aborted_n += 1
        if kind:
            bad.append(jr)
    return {
        "suite_run": suite_run, "job_runs": job_runs,
        "bad_job_runs": bad,
        "fail_job_count": fail_n, "skip_job_count": skip_n, "aborted_job_count": aborted_n,
        # 폴링 상태줄(«마지막 갱신») 시각 마커 — 프래그먼트 #run-meta[data-fetched-at] 로 내려간다.
        "fetched_at": timezone.now(),
    }


@login_required
def run_detail(request, pk):
    suite_run = get_object_or_404(
        TestSuiteRun.objects.select_related("suite"), pk=pk,
    )
    if suite_run.status != TestSuiteRun.Status.COMPLETED:
        _poll_run_status(suite_run)

    ctx = _run_status_context(suite_run)
    ctx["back_to_list_url"] = _safe_run_list_next(request)
    return render(request, "suites/run_detail.html", ctx)


@login_required
def run_status_fragment(request, pk):
    """HTMX polling용."""
    # _poll_run_status → _try_trigger_next 가 suite_run.suite (Jenkins client/throttle)
    # 를 역참조하므로 select_related 로 폴링마다의 추가 SELECT 제거.
    suite_run = get_object_or_404(
        TestSuiteRun.objects.select_related("suite"), pk=pk,
    )
    if suite_run.status != TestSuiteRun.Status.COMPLETED:
        _poll_run_status(suite_run)

    return render(request, "suites/_run_status.html", _run_status_context(suite_run))


def _run_list_url(params):
    """Suite Runs 목록 URL — 값 있는 파라미터만, 고정 순서로 조립(칩 ×·정렬 링크·초기화 공용)."""
    from urllib.parse import urlencode
    pairs = [(k, params[k]) for k in _RUN_LIST_NEXT_KEYS if params.get(k)]
    base = reverse("suites:run_list")
    return f"{base}?{urlencode(pairs)}" if pairs else base


def _format_run_duration(seconds):
    """초 → ``1h 02m`` / ``3m 05s`` / ``45s`` (음수는 0 으로)."""
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


@login_required
def suite_run_list(request):
    """모든 Test Suite 의 단독 Run 을 한 곳에 모아 보는 '최근 실행' 뷰.

    대시보드는 최근 Test Suite Run 15건 요약만 보여주고, 이 화면은 필터로 전체
    이력을 조회한다. Jenkins 폴링은 하지 않고(목록 비용 보호) DB 상태를
    그대로 노출한다. 진행 중 Run 의 실시간 진행은 Detail 에서 확인.

    필터: ``suite`` / ``status`` / ``source`` / ``result``
      - source=manual    → 트리거 주체 있음 (API/UI 단독 실행)
      - source=scheduled → 트리거 주체 없음 (Reliability 스케줄 등 자동)
      - result=pass      → status=completed & failed_jobs=0
      - result=fail      → status=completed & failed_jobs>0
      (result 는 whitelist — "pass"/"fail" 이외의 값은 무시.
       result 는 완료 run 전제이므로 completed 외의 status 와 동시 지정되면
       모순 → status 쪽을 무시해 "결과 없음" 조용한 공집합을 막는다)
    """
    # 정렬 = 최근 활동(완료 시각, 없으면 시작 시각). long-running 실패가 뒤늦게 완료돼도
    # 목록 상단에 노출된다 — started_at 정렬이면 시작 시각 자리에 묻혀 방금 실패한 run 이
    # 안 보이던 문제(Slack 알림은 완료 시점에 오는데 목록은 시작 순이라 불일치).
    from django.db.models import DurationField, ExpressionWrapper, F
    from django.db.models.functions import Coalesce
    qs = (
        TestSuiteRun.annotate_triage(
            TestSuiteRun.objects.select_related("suite", "triggered_by"))
        .annotate(_last_activity=Coalesce("completed_at", "started_at"))
        .order_by("-_last_activity", "-pk")
    )
    f_suite = request.GET.get("suite", "")
    f_status = request.GET.get("status", "")
    f_source = request.GET.get("source", "")
    f_result = request.GET.get("result", "")
    f_date = request.GET.get("date", "")
    f_sort = request.GET.get("sort", "")
    if f_sort not in _RUN_LIST_SORTS:
        f_sort = ""

    if f_suite:
        # 비-UUID 값이 오면 ORM 이 ValueError 를 던져 500 이 되므로 사전 검증.
        try:
            uuid.UUID(str(f_suite))
        except (ValueError, TypeError):
            f_suite = ""
        else:
            qs = qs.filter(suite_id=f_suite)
    # date 필터 (대시보드 일별 막대 드릴다운) — started_at 의 로컬(Asia/Seoul) 날짜 기준.
    # 잘못된 형식은 조용히 무시. __date 는 USE_TZ 하에서 settings.TIME_ZONE 로 변환 후 비교.
    if f_date:
        from django.utils.dateparse import parse_date
        try:
            parsed = parse_date(f_date)  # 형식은 맞지만 존재하지 않는 날짜(2026-99-99)는 ValueError
        except ValueError:
            parsed = None
        if parsed is None:
            f_date = ""
        else:
            qs = qs.filter(started_at__date=parsed)
    # result 필터: whitelist 외 값은 빈 문자열로 초기화.
    # result 는 completed 전제 — completed 외의 status 와 동시 지정 시 항상
    # 공집합이 되므로 status 필터를 무시(f_status 도 비워 UI 선택 상태와 일치).
    if f_result not in ("pass", "fail", "skip"):
        f_result = ""
    if f_result and f_status and f_status != TestSuiteRun.Status.COMPLETED:
        f_status = ""

    # status / source 도 whitelist — 무효 값은 필터·칩·has_filters·폼 선택 모두에서 무시.
    if f_status not in dict(TestSuiteRun.Status.choices):
        f_status = ""
    if f_source not in ("manual", "scheduled"):
        f_source = ""

    if f_status:
        qs = qs.filter(status=f_status)
    if f_source == "manual":
        qs = qs.filter(triggered_by__isnull=False)
    elif f_source == "scheduled":
        qs = qs.filter(triggered_by__isnull=True)

    if f_result == "pass":
        qs = qs.filter(status=TestSuiteRun.Status.COMPLETED, failed_jobs=0)
    elif f_result == "fail":
        # Skip 분류·ABORTED(중단) 는 제외 (real_failed = Skip/중단 아닌 실패 Job 수)
        qs = qs.filter(status=TestSuiteRun.Status.COMPLETED, real_failed__gt=0)
    elif f_result == "skip":
        # 전부-중단(aborted) run 이 skip 으로 새지 않게 Skip 분류 존재를 명시 조건으로.
        qs = qs.filter(
            status=TestSuiteRun.Status.COMPLETED,
            _skipped_failed__gt=0, real_failed=0,
        )

    # 정렬 (sort 화이트리스트) — 필터와 독립. 무효/없음 = 위 기본 정렬 그대로(동작 불변).
    if f_sort.startswith("started"):
        started = F("started_at").desc(nulls_last=True) if f_sort.endswith("desc") \
            else F("started_at").asc(nulls_last=True)
        qs = qs.order_by(started, "-_last_activity", "-pk")
    elif f_sort.startswith("duration"):
        # 소요시간 = completed_at - started_at. 미완료(NULL)는 방향과 무관하게 뒤로.
        qs = qs.annotate(_duration=ExpressionWrapper(
            F("completed_at") - F("started_at"), output_field=DurationField()))
        dur = F("_duration").desc(nulls_last=True) if f_sort.endswith("desc") \
            else F("_duration").asc(nulls_last=True)
        qs = qs.order_by(dur, "-_last_activity", "-pk")
    elif f_sort == "failed_desc":
        qs = qs.order_by("-failed_jobs", "-_last_activity", "-pk")

    # 페이지네이션 — page(1-base, 잘못된 값 = 1), 고정 page_size. 별도 count() 는 annotate_triage 의
    # JOIN+GROUP BY 때문에 비용이 2배라 쓰지 않는다: offset 부터 page_size+1 건만 가져와 «다음 페이지 있음»
    # 만 판정한다(총건수는 알 수 없으므로 표기하지 않음 — «이 페이지 N건»).
    try:
        page = int(request.GET.get("page", ""))
    except (TypeError, ValueError):
        page = 1
    page = min(max(page, 1), _RUN_LIST_PAGE_MAX)
    page_size = _RUN_LIST_PAGE_SIZE
    offset = (page - 1) * page_size
    fetched = list(qs[offset:offset + page_size + 1])
    has_next = len(fetched) > page_size
    runs = fetched[:page_size]
    total_count = len(runs)  # 이 페이지의 건수

    # 소요시간 표시 (뷰에서 계산 — 템플릿은 `_` 시작 속성 접근 불가라 공개 이름).
    now = timezone.now()
    for r in runs:
        r.duration_text = "-"
        r.duration_running = False
        if r.started_at:
            if r.completed_at:
                r.duration_text = _format_run_duration((r.completed_at - r.started_at).total_seconds())
            elif r.status == TestSuiteRun.Status.RUNNING:
                r.duration_text = _format_run_duration((now - r.started_at).total_seconds())
                r.duration_running = True

    # 적용 조건 칩 — × 는 그 필터만 뺀 URL(다른 필터·정렬 유지).
    cur = {"suite": f_suite, "status": f_status, "source": f_source,
           "result": f_result, "date": f_date, "sort": f_sort}
    suite_names = {str(s.pk): s.name for s in TestSuite.objects.filter(pk=f_suite)} if f_suite else {}
    chip_labels = []
    if f_suite:
        chip_labels.append(("suite", "Suite", suite_names.get(str(f_suite), str(f_suite))))
    if f_status:
        chip_labels.append(("status", "상태", _RUN_STATUS_KO.get(f_status, f_status)))
    if f_source:
        chip_labels.append(("source", "트리거",
                            "단독 (API/UI)" if f_source == "manual" else "스케줄/자동"))
    if f_result:
        chip_labels.append(("result", "결과", {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}[f_result]))
    if f_date:
        chip_labels.append(("date", "날짜", f_date))
    chips = [{"key": k, "name": n, "value": v,
              "remove_url": _run_list_url({**cur, k: ""})} for k, n, v in chip_labels]

    # 정렬 헤더 링크 — 현재 방향이면 반대로 토글. (failed 는 desc 한 방향뿐이라 재클릭=기본 복귀)
    def _sort_link(asc_key, desc_key, first_key):
        if f_sort == desc_key:
            nxt, state = (asc_key or ""), "desc"
        elif asc_key and f_sort == asc_key:
            nxt, state = desc_key, "asc"
        else:
            nxt, state = first_key, ""
        return {"url": _run_list_url({**cur, "sort": nxt}), "state": state,
                "aria": {"asc": "ascending", "desc": "descending"}.get(state, "none")}

    sort_links = {
        "started": _sort_link("started_asc", "started_desc", "started_desc"),
        "duration": _sort_link("duration_asc", "duration_desc", "duration_desc"),
        "failed": _sort_link("", "failed_desc", "failed_desc"),
    }
    # 페이지 링크 — 필터·정렬 유지, page=1 은 파라미터 생략(기본). 필터/정렬 링크는 cur 에 page 가 없어 1로 리셋.
    def _page_url(n):
        return _run_list_url({**cur, "page": str(n) if n > 1 else ""})

    suites = TestSuite.objects.order_by("name")
    return render(request, "suites/run_list.html", {
        "runs": runs,
        "suites": suites,
        "f_suite": f_suite,
        "f_status": f_status,
        "f_source": f_source,
        "f_result": f_result,
        "f_date": f_date,
        "f_sort": f_sort,
        "status_choices": [(val, _RUN_STATUS_KO.get(val, label))
                           for val, label in TestSuiteRun.Status.choices],
        "chips": chips,
        "has_filters": bool(chips),
        "total_count": total_count,
        "page": page,
        "page_size": page_size,
        "has_prev": page > 1,
        "has_next": has_next,
        "prev_url": _page_url(page - 1) if page > 1 else "",
        "next_url": _page_url(page + 1) if has_next else "",
        "first_page_url": _page_url(1),
        "sort_label": _RUN_LIST_SORTS.get(f_sort, _RUN_LIST_DEFAULT_SORT_LABEL),
        "sort_links": sort_links,
        "reset_url": reverse("suites:run_list"),
    })


@login_required
def run_delete(request, pk):
    """개별 실행 이력 삭제 (QPE_ADMIN 전용). 실행 중인 Run은 삭제 불가."""
    run = get_object_or_404(TestSuiteRun.objects.select_related("suite"), pk=pk)
    suite_pk = run.suite.pk
    if not request.user.is_admin:
        messages.error(request, "실행 이력 삭제는 관리자(QPE Admin)만 가능합니다.")
        return redirect("suites:suite_detail", pk=suite_pk)
    if request.method != "POST":
        return redirect("suites:suite_detail", pk=suite_pk)
    if run.status == TestSuiteRun.Status.RUNNING:
        messages.error(request, "실행 중인 Run은 삭제할 수 없습니다. 먼저 중단 후 다시 시도하세요.")
        return redirect("suites:suite_detail", pk=suite_pk)
    run.delete()
    messages.success(request, "실행 이력 1건을 삭제했습니다.")
    return redirect("suites:suite_detail", pk=suite_pk)


@login_required
def runs_clear(request, pk):
    """Suite의 전체 실행 이력 초기화 (QPE_ADMIN 전용). 실행 중인 Run은 제외."""
    suite = get_object_or_404(TestSuite, pk=pk)
    if not request.user.is_admin:
        messages.error(request, "실행 이력 초기화는 관리자(QPE Admin)만 가능합니다.")
        return redirect("suites:suite_detail", pk=suite.pk)
    if request.method != "POST":
        return redirect("suites:suite_detail", pk=suite.pk)
    deletable = suite.runs.exclude(status=TestSuiteRun.Status.RUNNING)
    count = deletable.count()
    deletable.delete()
    remaining = suite.runs.filter(status=TestSuiteRun.Status.RUNNING).count()
    msg = f"실행 이력 {count}건을 삭제했습니다."
    if remaining:
        msg += f" (실행 중 {remaining}건은 제외)"
    messages.success(request, msg)
    return redirect("suites:suite_detail", pk=suite.pk)


def _parse_suite_filter(values):
    """suite 필터 값 목록 → 유효한 UUID 문자열 리스트 (형식 오류는 조용히 버림 —
    run_list 의 suite 필터와 동일한 관용 정책, 필터는 조회 조건일 뿐이라 400 불필요)."""
    ids = []
    for v in values:
        try:
            ids.append(str(uuid.UUID(str(v))))
        except (ValueError, TypeError):
            continue
    return ids


_QUEUE_PAGE_SIZE = 50  # 판정 큐 1페이지 건수(고정). 페이지 수에는 상한이 없다.


def _queue_page_num(data):
    try:
        return max(1, int(data.get("page", "")))
    except (TypeError, ValueError):
        return 1


def _page_window(page, num_pages, span=2):
    """페이지 번호 목록 — 처음/끝 + 현재 ±span, 건너뛴 구간은 ``None``(…)."""
    keep = sorted({1, num_pages} | set(range(max(1, page - span), min(num_pages, page + span) + 1)))
    out, prev = [], 0
    for n in keep:
        if n - prev > 1:
            out.append(None)
        out.append(n)
        prev = n
    return out


def _queue_pagination(request, total, base_params):
    """판정 큐 페이지네이션 컨텍스트 ``(page_ctx, offset, page_size)``.

    ``page`` 가 마지막 페이지를 넘으면(판정으로 건수가 줄어든 경우) 마지막 페이지로 보정.
    ``base_params`` = 링크에 보존할 쿼리(kind/brand/suite…) ``[(k, v)]``.
    """
    from urllib.parse import urlencode

    size = _QUEUE_PAGE_SIZE
    num_pages = max(1, -(-total // size))
    page = min(_queue_page_num(request.GET), num_pages)
    offset = (page - 1) * size
    params = [(k, v) for k, v in base_params if v != ""]
    return {
        "page": page, "num_pages": num_pages, "size": size,
        "start": offset + 1 if total else 0, "end": min(offset + size, total),
        "has_prev": page > 1, "has_next": page < num_pages,
        "prev": page - 1, "next": page + 1,
        "window": _page_window(page, num_pages),
        "qs": urlencode(params),   # 링크: ?{{ qs }}&page=N
    }, offset, size


def _queue_page_params(request):
    """POST 로 넘어온 현재 페이지(page) → redirect 쿼리 ``[(k, v)]`` (없으면 빈 목록)."""
    if request.POST.get("page"):
        return [("page", str(_queue_page_num(request.POST)))]
    return []


def _untriaged_redirect(request):
    """미판정 큐로 복귀 — POST 로 넘어온 suite 필터(filter_suite)·페이지(page)를 보존한 redirect."""
    from urllib.parse import urlencode

    from django.urls import reverse

    ids = _parse_suite_filter(request.POST.getlist("filter_suite"))
    url = reverse("suites:untriaged_list")
    params = [("suite", i) for i in ids] + _queue_page_params(request)
    if params:
        url += "?" + urlencode(params)
    return redirect(url)


_RECUR_SECTION_LIMIT = 200  # «이미 조치한 건(재발생)» 섹션 표시 상한(페이지네이션 없음)


@login_required
def untriaged_list(request):
    """미 장애 판정(triage) 대기 큐 — ``?kind=api|ui``(기본 api, 잘못된 값→api).

    **api**: **실패 스텝 1건 = 판정 1건** (``TestSuiteJobRun.untriaged_steps`` — 컷오프 이후 실패
    Job 의 미판정 실패 스텝, 스텝 행이 아직 없는 대기 Job 은 합성 스텝 1건) 최신 200건 — 컨텍스트
    ``api_steps``. 각 행에서 Failure(실장애) / Skip(자동화 판정 오류 의심) 로 확정하면 그 스텝은
    큐에서 사라지고, Job 의 스텝이 전부 확정되면 Job.verdict 도 채워진다.
    **Suite 필터 (복수 선택, 즉시 적용)**: ``?suite=<uuid>&suite=<uuid>`` — 대기 스텝이 있는 Suite
    만 건수(스텝 수)와 함께 체크박스 칩으로 노출하고, 칩을 누르면 별도 적용 버튼 없이 바로 그
    Suite 들의 대기분만 표시된다(onchange submit). 판정(단건/일괄) 후에도 필터가 유지된다
    (``filter_suite`` hidden → ``_untriaged_redirect``).

    **ui**: **실패 케이스 1건 = 판정 1건** (``TapRun.untriaged_cases`` — 최종 시도 · UI
    컷오프 이후 · 아직 ``TapCaseTriage`` 판정 없는 실패 케이스) 최신 200건 — 컨텍스트
    ``tap_cases``. Suite 필터 칩은 없다. ``ui_count`` 도 케이스 건수.

    공통 컨텍스트 ``kind`` / ``api_count``(스텝 총 대기 건수) / ``ui_count``(탭 배지용 전체 대기 건수, 필터 무관).
    """
    from .models import TapRun

    from .brands import brand_tabs, valid_brand

    kind = "ui" if request.GET.get("kind") == "ui" else "api"
    api_count = TestSuiteJobRun.untriaged_step_count()  # API 는 실패 스텝 건수
    ui_brand_counts = TapRun.untriaged_case_counts_by_brand()
    ui_count = sum(ui_brand_counts.values())  # UI 는 실패 케이스 건수
    ctx = {"kind": kind, "api_count": api_count, "ui_count": ui_count}

    if kind == "ui":
        brand = valid_brand(request.GET.get("brand", ""))
        total = ui_brand_counts.get(brand, 0) if brand else ui_count
        # «조치 후 재발생» 은 아래 별도 섹션으로 분리 — 본 목록·페이지 수는 재발생을 뺀 신규 대기 기준.
        rec = TapRun.untriaged_recurrence(brand)
        rec_count = sum(len(v) for v in rec.values())
        pg, offset, per_page = _queue_pagination(
            request, max(0, total - rec_count), [("kind", "ui"), ("brand", brand)])
        cases, total = TapRun.untriaged_cases(
            limit=per_page, brand=brand, offset=offset, recurrence=rec, mode="new" if rec else "all")
        recur_cases = (TapRun.untriaged_cases(limit=_RECUR_SECTION_LIMIT, brand=brand, recurrence=rec,
                                              mode="recurred")[0] if rec else [])
        ctx.update({
            "pg": pg,
            "brand": brand,
            "brand_tabs": brand_tabs(ui_brand_counts, brand),
            "tap_cases": cases,
            "recur_cases": recur_cases, "recur_count": rec_count,
            "recur_shown_limit": _RECUR_SECTION_LIMIT,

            "api_steps": [], "recur_steps": [],
            "total_count": total,
            "shown_count": len(cases),
            "truncated": False,
            "suite_counts": [],
            "selected_suite_ids": [],
            "is_filtered": False,
        })
        return render(request, "suites/untriaged_list.html", ctx)

    selected_ids = _parse_suite_filter(request.GET.getlist("suite"))
    # 필터 없으면 total == api_count — 같은 집계를 두 번 돌리지 않고 재사용.
    total = (TestSuiteJobRun.untriaged_step_count(selected_ids) if selected_ids else api_count)
    # «조치 후 재발생» 은 아래 별도 섹션으로 분리 — 본 목록·페이지 수는 재발생을 뺀 신규 대기 기준.
    rec = TestSuiteJobRun.untriaged_recurrence(selected_ids or None)
    new_total = max(0, total - len(rec))
    pg, offset, per_page = _queue_pagination(
        request, new_total, [("kind", "api")] + [("suite", i) for i in selected_ids])
    steps, total = TestSuiteJobRun.untriaged_steps(
        limit=per_page, suite_ids=selected_ids or None, total=new_total, offset=offset,
        exclude_keys=set(rec) if rec else None)
    recur_steps = []
    if rec:
        recur_steps, _n = TestSuiteJobRun.untriaged_steps(
            limit=_RECUR_SECTION_LIMIT, suite_ids=selected_ids or None, total=len(rec), only_keys=set(rec))
        for it in recur_steps:
            it["recur"] = rec[it["key"]]

    # 필터 칩 — 대기 스텝이 있는 Suite 만, 이름순 + 스텝 건수 (스텝 행 + 행 없는 Job 의 합성 1건).
    suite_counts = TestSuiteJobRun.untriaged_suite_counts()

    ctx.update({
        "pg": pg,
        "api_steps": steps,
        "recur_steps": recur_steps, "recur_count": len(rec),
        "recur_shown_limit": _RECUR_SECTION_LIMIT,
        "total_count": total,
        "shown_count": len(steps),
        "truncated": False,
        "suite_counts": suite_counts,
        "selected_suite_ids": selected_ids,
        "is_filtered": bool(selected_ids),
    })
    return render(request, "suites/untriaged_list.html", ctx)


def _job_triage_back(request, job_run):
    """Job/스텝 판정 후 복귀 — next=run_detail → Suite Run 상세, job_detail → Job 상세(에러 로그),
    그 외 → 미판정 큐(suite 필터 filter_suite 유지)."""
    nxt = request.POST.get("next")
    if nxt == "run_detail":
        return redirect("suites:run_detail", pk=job_run.suite_run_id)
    if nxt == "job_detail":
        return redirect("suites:job_run_error_log", pk=job_run.pk)
    return _untriaged_redirect(request)


@login_required
def job_run_triage(request, pk):
    """포털에서 실패 Job 의 verdict(Failure/Skip)를 **모든 실패 스텝에 일괄** 확정한다 — Slack 버튼과 동일 코어.

    권한 = ``can_write``(Viewer 불가). 확정 후 Slack 원본 메시지 갱신·쓰레드 멘션은
    ``apply_verdict`` 가 담당(해당 run 에 Slack 메시지가 있을 때만). 저장은
    ``TestSuiteJobRun.apply_job_verdict`` (Job.verdict + 그 Job 의 모든 실패 스텝 행).
    스텝 1건 단위 판정은 ``job_step_triage``.
    """
    job_run = get_object_or_404(
        TestSuiteJobRun.objects.select_related("job", "suite_run", "suite_run__suite"),
        pk=pk,
    )

    def _back():
        return _job_triage_back(request, job_run)

    if request.method != "POST":
        return _back()
    if not request.user.can_write:
        messages.error(request, "판정 권한이 없습니다 (Viewer).")
        return _back()

    verdict = request.POST.get("verdict", "")
    if verdict not in (TestSuiteJobRun.Verdict.FAILURE, TestSuiteJobRun.Verdict.SKIP):
        messages.error(request, "잘못된 판정 값입니다.")
        return _back()

    from apps.notifications.triage import apply_verdict
    apply_verdict(job_run, verdict, request.user)

    job_name = job_run.job.job_name if job_run.job else "Job"
    ActivityLog.log(
        request.user, "job_triaged", "job_run", target=job_run,
        target_name=job_name, detail=f"verdict={verdict}",
    )
    label = "장애(Failure)" if verdict == TestSuiteJobRun.Verdict.FAILURE else "Skip"
    messages.success(request, f"{job_name} → {label} 로 판정했습니다.")
    return _back()


_MAX_STEP_SEQ = 100000  # 스텝 seq 상한 (이 값 미만만 유효)
_MAX_SKIP_REASON = 500  # TapCaseTriage/JobRunFailedStep.reason·action max_length


def _skip_reason_or_error(request, verdict):
    """판정 POST 의 사유 검증 → ``(reason, action, error)``.

    - **Skip**: 원인(``reason``)과 조치사항(``action``) **둘 다 필수**.
    - **Failure(장애)**: 장애 사유(``reason``) **필수**, ``action`` 은 받지 않는다(``""``).
    - 그 외 verdict 는 ``("", "", None)`` (호출부가 잘못된 값을 따로 거른다).
    공백뿐이거나 각 500자 초과면 ``error`` 메시지(저장 금지).
    """
    if verdict == "failure":
        fields = (("장애 사유", (request.POST.get("reason") or "").strip()),)
        reason = fields[0][1]
        action = ""
    elif verdict == "skip":
        reason = (request.POST.get("reason") or "").strip()
        action = (request.POST.get("action") or "").strip()
        fields = (("원인", reason), ("조치사항", action))
    else:
        return "", "", None
    for label, val in fields:
        name = f"Skip {label}" if verdict == "skip" else label   # «Skip 원인»·«Skip 조치사항» / «장애 사유»
        if not val:
            return "", "", f"{name}{'를' if label == '장애 사유' else '을'} 입력해야 합니다."
        if len(val) > _MAX_SKIP_REASON:
            return "", "", f"{name}{'는' if label == '장애 사유' else '은'} {_MAX_SKIP_REASON}자 이내로 입력하세요 (현재 {len(val)}자)."
    return reason, action, None


@login_required
def job_step_triage(request, pk, seq):
    """API(Jenkins) **실패 스텝 1건**의 verdict(Failure/Skip)를 포털에서 확정한다.

    권한 = ``can_write``. 대상 Job 은 status=FAILURE, ``seq`` 는 실존 실패 스텝(행이 없는 Job 은
    콘솔을 파싱해 행을 만든 뒤 판정 — 합성 스텝 seq=0 포함). 재분류(덮어쓰기) 허용.
    스텝이 전부 확정되면 Job.verdict 가 파생되고(``sync_verdict_from_steps``) 그때 Slack 원본
    메시지 갱신·멘션. ``next=job_detail`` → Job 상세(에러 로그), ``queue``(기본) → 판정 큐(suite 필터 유지).
    """
    from .models import JobRunFailedStep

    job_run = get_object_or_404(
        TestSuiteJobRun.objects.select_related("job", "suite_run", "suite_run__suite")
        .defer("console_output"),
        pk=pk,
    )

    def _back():
        return _job_triage_back(request, job_run)

    if request.method != "POST":
        return _back()
    if not request.user.can_write:
        messages.error(request, "판정 권한이 없습니다 (Viewer).")
        return _back()

    verdict = request.POST.get("verdict", "")
    if verdict not in (JobRunFailedStep.Verdict.FAILURE, JobRunFailedStep.Verdict.SKIP):
        messages.error(request, "잘못된 판정 값입니다.")
        return _back()
    if not (0 <= seq < _MAX_STEP_SEQ):  # SQLite 정수 오버플로/비정상 요청 차단
        return HttpResponseBadRequest("invalid seq")
    reason, action, reason_err = _skip_reason_or_error(request, verdict)
    if reason_err:
        messages.error(request, reason_err)
        return _back()
    if job_run.status != TestSuiteJobRun.Status.FAILURE:
        messages.error(request, "판정 대상이 아닙니다 (실패한 Job 의 실패 스텝만 가능).")
        return _back()
    if not job_run.ensure_step_rows():
        messages.error(request, "판정 대상이 아닙니다 (실패 스텝을 찾을 수 없음).")
        return _back()
    step = JobRunFailedStep.objects.filter(job_run=job_run, seq=seq).first()
    if step is None:
        messages.error(request, "판정 대상이 아닙니다 (이 Job 의 실패 스텝이 아님).")
        return _back()

    old = TestSuiteJobRun.objects.filter(pk=job_run.pk).values_list("verdict", flat=True).first() or ""
    JobRunFailedStep.apply(job_run, [seq], verdict, request.user, reason=reason, action=action)

    from apps.notifications.triage import notify_job_verdict_synced
    notify_job_verdict_synced(job_run, old)

    job_name = job_run.job.job_name if job_run.job else "Job"
    name = f"{job_name} · {step.name}"
    ActivityLog.log(
        request.user, "job_run_triaged", "job_run", target=job_run,
        target_name=job_name,
        detail=f"step {seq}/{step.name[:200]} verdict={verdict}" + (f" reason={reason[:120]} action={action[:120]}" if reason else ""),
    )
    label = "장애(Failure)" if verdict == JobRunFailedStep.Verdict.FAILURE else "Skip"
    messages.success(request, f"{name} → {label} 로 판정했습니다.")
    return _back()


@login_required
def untriaged_bulk_triage(request):
    """미 장애 판정 큐(API) — 체크박스로 선택한 **실패 스텝들**을 일괄 장애/Skip 확정.

    권한 = ``can_write``. ``step_keys`` = ``"<job_run uuid>:<seq>"`` 목록(최대 300). 각 키는
    status=FAILURE 인 Job 의 **실존 실패 스텝**일 때만 처리(그 외 키는 건너뜀 — 행이 없는 Job 은
    콘솔을 파싱해 행을 만든 뒤 판정). 이미 판정된 스텝도 **재분류(덮어쓰기)**. verdict/키 형식이
    비정상(seq 가 0 <= seq < 100000 밖 포함)이거나 300건 초과면 400. 한 Job 의 파싱/저장 예외는
    그 Job 만 건너뛰고(로그) 계속. Job 의 스텝이 전부 확정돼 Job.verdict 가 새로 채워진 Job 은
    Slack 원본 메시지 갱신·멘션 — **데몬 스레드로 비동기**(suite_run 별 chat.update 는 dedupe,
    ``notify_jobs_verdict_synced_async``).
    """
    from .models import JobRunFailedStep

    if request.method != "POST":
        return _untriaged_redirect(request)
    if not request.user.can_write:
        messages.error(request, "판정 권한이 없습니다 (Viewer).")
        return _untriaged_redirect(request)

    verdict = request.POST.get("verdict", "")
    if verdict not in (JobRunFailedStep.Verdict.FAILURE, JobRunFailedStep.Verdict.SKIP):
        return HttpResponseBadRequest("invalid verdict")
    reason, action, reason_err = _skip_reason_or_error(request, verdict)
    if reason_err:
        messages.error(request, reason_err)
        return _untriaged_redirect(request)

    raw_keys = request.POST.getlist("step_keys")
    if len(raw_keys) > 300:  # 큐는 최신 200건만 노출 — 그 이상은 비정상 요청
        return HttpResponseBadRequest("too many step_keys")
    by_job = {}
    for k in raw_keys:
        try:
            rid, sq = str(k).split(":", 1)
            seq_i = int(sq)
            if not (0 <= seq_i < _MAX_STEP_SEQ):
                return HttpResponseBadRequest("invalid step key")
            by_job.setdefault(uuid.UUID(rid), set()).add(seq_i)
        except (ValueError, TypeError):
            return HttpResponseBadRequest("invalid step key")
    if not by_job:
        messages.error(request, "선택된 스텝이 없습니다.")
        return _untriaged_redirect(request)

    job_runs = (TestSuiteJobRun.objects
                .filter(pk__in=by_job, status=TestSuiteJobRun.Status.FAILURE)
                .select_related("job", "suite_run", "suite_run__suite")
                .defer("console_output"))
    from apps.notifications.triage import notify_jobs_verdict_synced_async

    done, names, synced = 0, [], []
    for jr in job_runs:
        old = jr.verdict
        try:
            if not jr.ensure_step_rows():
                continue
            valid = set(JobRunFailedStep.objects.filter(
                job_run=jr, seq__in=by_job[jr.pk]).values_list("seq", flat=True))
            if not valid:
                continue
            done += JobRunFailedStep.apply(jr, sorted(valid), verdict, request.user, reason=reason, action=action)
        except Exception:  # noqa: BLE001 — Job 별 격리: 콘솔 파싱/저장 실패 Job 은 건너뛰고 계속
            logger.exception("일괄 판정 건너뜀 (job_run=%s)", jr.pk)
            continue
        synced.append((jr, old))
        names.append(f"{jr.job.job_name if jr.job else 'Job'}({len(valid)})")
    # DB 저장은 위에서 동기 완료 — Slack(chat.update/멘션)은 데몬 스레드로 분리해 요청을 막지 않는다.
    notify_jobs_verdict_synced_async(synced)
    if not done:
        messages.error(request, "처리 가능한 실패 스텝이 없습니다 (이미 삭제/변경됨).")
        return _untriaged_redirect(request)

    shown = ", ".join(names[:10]) + (f" 외 {len(names) - 10}건" if len(names) > 10 else "")
    ActivityLog.log(
        request.user, "job_triaged", "job_run",
        target_name=f"일괄 판정 {done}건",
        detail=f"verdict={verdict}" + (f" reason={reason[:150]} action={action[:150]}" if reason else "") + f" steps / {shown}",
    )
    label = "장애(Failure)" if verdict == JobRunFailedStep.Verdict.FAILURE else "Skip"
    messages.success(request, f"실패 스텝 {done}건을 {label} 로 일괄 판정했습니다.")
    return _untriaged_redirect(request)


def _untriaged_ui_redirect(request=None):
    """UI 판정 큐(?kind=ui)로 복귀 — POST 로 넘어온 브랜드 탭(``brand``)을 보존."""
    from .brands import valid_brand

    from urllib.parse import urlencode

    params = [("kind", "ui")]
    if request is not None:
        brand = valid_brand(request.POST.get("brand", ""))
        if brand:
            params.append(("brand", brand))
        params += _queue_page_params(request)
    return redirect(f"{reverse('suites:untriaged_list')}?{urlencode(params)}")


def _tap_case_triage_label(verdict):
    from .models import TapCaseTriage
    return "장애(Failure)" if verdict == TapCaseTriage.Verdict.FAILURE else "Skip"


def _failed_case_map(run):
    """{case_id: title} — 이 run 의 실패(status=failed) 케이스. 판정 대상 검증용."""
    return {c["case_id"]: (c.get("title") or "")
            for c in run.failed_cases() if c.get("case_id") is not None}


@login_required
def tap_case_triage(request, pk, case_id):
    """UI(TAP) **실패 케이스 1건**의 verdict(Failure/Skip)를 포털에서 확정한다 — 포털 전용.

    권한 = ``can_write``(Viewer 불가). 대상은 completed run 의 **실패(failed) 케이스**만.
    재분류(덮어쓰기) 허용. ``next=run_detail`` 이면 TAP Run 상세로, 아니면 UI 판정 큐로 복귀.
    """
    from .models import TapCaseTriage, TapRun

    run = get_object_or_404(TapRun.objects.select_related("tap_suite"), pk=pk)

    def _back():
        if request.POST.get("next") == "run_detail":
            return redirect("suites:tap_run_detail", pk=run.pk)
        return _untriaged_ui_redirect(request)

    if request.method != "POST":
        return _back()
    if not request.user.can_write:
        messages.error(request, "판정 권한이 없습니다 (Viewer).")
        return _back()

    verdict = request.POST.get("verdict", "")
    if verdict not in (TapCaseTriage.Verdict.FAILURE, TapCaseTriage.Verdict.SKIP):
        messages.error(request, "잘못된 판정 값입니다.")
        return _back()
    reason, action, reason_err = _skip_reason_or_error(request, verdict)
    if reason_err:
        messages.error(request, reason_err)
        return _back()
    if run.status != TapRun.Status.COMPLETED:
        messages.error(request, "판정 대상이 아닙니다 (완료된 Run 의 실패 케이스만 가능).")
        return _back()
    if run.retries.exists():
        messages.error(request, "재시도로 대체된 이전 시도입니다 — 최종 시도의 실패 케이스에서 판정하세요.")
        return _back()
    failed = _failed_case_map(run)
    if case_id not in failed:
        messages.error(request, "판정 대상이 아닙니다 (이 Run 의 실패 케이스가 아님).")
        return _back()

    TapCaseTriage.apply(run, [(case_id, failed[case_id])], verdict, request.user, reason=reason, action=action)

    name = f"[TAP] {run.tap_suite.name} · {failed[case_id] or case_id}"
    ActivityLog.log(
        request.user, "tap_run_triaged", "tap_run", target=run,
        target_name=name,
        detail=f"verdict={verdict} case_id={case_id}" + (f" reason={reason[:120]} action={action[:120]}" if reason else ""),
    )
    messages.success(request, f"{name} → {_tap_case_triage_label(verdict)} 로 판정했습니다.")
    return _back()


@login_required
def untriaged_bulk_triage_ui(request):
    """UI(TAP) 미 장애 판정 큐 — 체크박스로 고른 **실패 케이스들**을 일괄 장애/Skip 확정.

    권한 = ``can_write``. ``case_keys`` = ``"<run uuid>:<case_id>"`` 목록(최대 300).
    각 키는 completed run 의 **실패 케이스**일 때만 처리(그 외는 건너뜀). ``verdict`` 가
    비정상이거나 키 형식이 틀리거나 300건 초과면 400. 이미 판정된 케이스도 덮어쓴다.
    """
    from .models import TapCaseTriage, TapRun

    if request.method != "POST":
        return _untriaged_ui_redirect(request)
    if not request.user.can_write:
        messages.error(request, "판정 권한이 없습니다 (Viewer).")
        return _untriaged_ui_redirect(request)

    verdict = request.POST.get("verdict", "")
    if verdict not in (TapCaseTriage.Verdict.FAILURE, TapCaseTriage.Verdict.SKIP):
        return HttpResponseBadRequest("invalid verdict")
    reason, action, reason_err = _skip_reason_or_error(request, verdict)
    if reason_err:
        messages.error(request, reason_err)
        return _untriaged_ui_redirect(request)

    raw_keys = request.POST.getlist("case_keys")
    if len(raw_keys) > 300:  # 큐는 최신 200건만 노출 — 그 이상은 비정상 요청
        return HttpResponseBadRequest("too many case_keys")
    by_run = {}
    for k in raw_keys:
        try:
            rid, cid = str(k).split(":", 1)
            by_run.setdefault(uuid.UUID(rid), set()).add(int(cid))
        except (ValueError, TypeError):
            return HttpResponseBadRequest("invalid case key")
    if not by_run:
        messages.error(request, "선택된 케이스가 없습니다.")
        return _untriaged_ui_redirect(request)

    runs = (TapRun.objects.filter(pk__in=by_run, status=TapRun.Status.COMPLETED,
                                  retries__isnull=True)
            .select_related("tap_suite").defer("raw_cases_json", "excluded_case_ids"))
    done, names = 0, []
    for run in runs:
        failed = _failed_case_map(run)
        targets = [(cid, failed[cid]) for cid in sorted(by_run[run.pk]) if cid in failed]
        if not targets:
            continue
        done += TapCaseTriage.apply(run, targets, verdict, request.user, reason=reason, action=action)
        names.append(f"{run.tap_suite.name}#{run.session_id}({len(targets)})")
    if not done:
        messages.error(request, "처리 가능한 실패 케이스가 없습니다 (이미 삭제/변경됨).")
        return _untriaged_ui_redirect(request)

    shown = ", ".join(names[:10]) + (f" 외 {len(names) - 10}건" if len(names) > 10 else "")
    ActivityLog.log(
        request.user, "tap_run_triaged", "tap_run",
        target_name=f"[TAP] 케이스 일괄 판정 {done}건",
        detail=f"verdict={verdict}" + (f" reason={reason[:150]} action={action[:150]}" if reason else "") + f" / {shown}",
    )
    messages.success(
        request, f"실패 케이스 {done}건을 {_tap_case_triage_label(verdict)} 로 일괄 판정했습니다.")
    return _untriaged_ui_redirect(request)


@login_required
def tap_run_list(request):
    """대시보드 UI 결과 분포 도넛 드릴다운 — TAP Run 목록 (읽기 전용).

    도넛과 동일하게 **최근 14일 · COMPLETED · 최종 시도(retries__isnull=True)** 만, 최신순 200건.
    ``result`` 필터 (케이스 단위 도넛 기준 — 판정은 실패 케이스별 ``TapCaseTriage``):
      - success : passed>0
      - failure : Skip 판정 아닌 실패 케이스가 1건 이상 (미분류 포함)
      - skip    : Skip 판정 케이스가 1건 이상
    각 run 에 ``_skip_n``/``_failure_n``/``_untriaged_n`` 어노테이션 (행의 판정 현황 표시)
    ``status=running`` 이면 진행 중(queued/pending/running) Run 목록으로 전환(대시보드 Running Now 드릴다운 —
    14일·최종 시도·result/date 필터 무시). optional ``suite``(TapSuite uuid, 형식 오류는 무시), ``date``(YYYY-MM-DD 로컬 날짜, started_at 기준 —
    대시보드 UI 일별 막대 드릴다운, 형식 오류는 무시). 판정은 여기서 안 함(판정 큐/Run 상세에서).
    """
    from datetime import timedelta
    from django.db.models import F
    from .models import TapCaseTriage, TapRun, TapSuite

    f_result = request.GET.get("result", "")
    if f_result not in ("success", "failure", "skip"):
        f_result = ""
    f_suite = request.GET.get("suite", "")

    # status=running → 진행 중(대기/실행) Run 목록(대시보드 "Running Now" 카드 드릴다운, 기간·결과 필터 없음).
    f_status = "running" if request.GET.get("status") == "running" else ""
    if f_status:
        base = TapRun.objects.filter(status__in=TapRun.ACTIVE_STATUSES)
        f_result = ""
    else:
        window_ago = timezone.now() - timedelta(days=14)
        base = TapRun.objects.filter(status=TapRun.Status.COMPLETED, started_at__gte=window_ago,
                                     retries__isnull=True)
    qs = (base
          .select_related("tap_suite", "triggered_by")
          # raw_cases_json 은 run 당 수백 KB~MB — 목록에선 쓰지 않으므로 로드하지 않는다.
          .defer("raw_cases_json", "excluded_case_ids")
          .annotate(_skip_n=TapCaseTriage.count_subquery(TapCaseTriage.Verdict.SKIP),
                    _failure_n=TapCaseTriage.count_subquery(TapCaseTriage.Verdict.FAILURE))
          .order_by("-started_at"))

    if f_result == "success":
        qs = qs.filter(passed__gt=0)
    elif f_result == "failure":
        qs = qs.filter(failed__gt=F("_skip_n"))
    elif f_result == "skip":
        qs = qs.filter(_skip_n__gt=0)

    if f_suite:
        try:
            uuid.UUID(str(f_suite))
        except (ValueError, TypeError):
            f_suite = ""
        else:
            qs = qs.filter(tap_suite_id=f_suite)

    f_date = "" if f_status else request.GET.get("date", "")
    if f_date:
        try:
            d = datetime.date.fromisoformat(f_date)
        except ValueError:
            f_date = ""
        else:
            qs = qs.filter(started_at__date=d)  # 로컬(Asia/Seoul) 날짜 — 대시보드 일별 막대 드릴다운

    tap_runs = list(qs[:200])
    for tr in tap_runs:
        # 템플릿은 '_' 시작 속성에 접근 못 하므로 공개 이름으로 복사.
        tr.skip_n, tr.failure_n = tr._skip_n, tr._failure_n
        tr.untriaged_n = max(0, tr.failed - tr.skip_n - tr.failure_n)
    tap_suites = TapSuite.objects.order_by("name")
    return render(request, "suites/tap_run_list.html", {
        "tap_runs": tap_runs,
        "tap_suites": tap_suites,
        "f_result": f_result,
        "f_suite": f_suite,
        "f_date": f_date,
        "f_status": f_status,
        "shown_count": len(tap_runs),
    })


@login_required
def job_run_list(request):
    """대시보드 결과 분포 도넛 드릴다운 — Job(worker) 목록 (읽기 전용). **도넛은 스텝 단위**.

    도넛과 동일하게 **최근 14일 완료 Suite Run 의 Job Run** 만, 최신순 200건.
    ``result`` 필터 (도넛의 스텝 단위 정의와 일치 — 스텝 통계 ``JobRunStepStat`` 이 있는 Job 은 스텝
    기준, 없는 Job(백필 전)은 종전 Job 단위 기준. 미분류 ABORTED 중단은 장애 아님, 사람이 verdict
    확정한 ABORTED 는 그 판정을 따름):
      - success : status=success, 또는 실패 Job 이어도 통과 스텝(passed>0)이 있는 Job
      - failure : Skip 판정 아닌 실패 스텝이 1건 이상 (미분류 포함) / (통계 없음) status=failure & verdict≠skip
                  / status=aborted & verdict=failure
      - skip    : Skip 판정 스텝이 1건 이상 / (통계 없음) status=failure·aborted & verdict=skip
    행마다 ``passed_n/failed_n/blocked_n`` + 스텝 판정 건수 ``failure_n/skip_n/untriaged_n`` 와
    ``has_steps`` 를 붙인다(스텝 행이 없으면 Job 단위 verdict 로 환산). 템플릿용으로
    ``step_stat``(select_related) / ``failed_steps``(prefetch) 도 로드(2단계 조회: pk 정렬/절단 → 본조회). optional ``suite`` 필터.
    판정은 여기서 안 함(판정 큐/Job 상세에서).
    """
    from datetime import timedelta
    from django.db.models import F, Q
    from django.db.models.functions import Coalesce

    from .models import JobRunFailedStep

    f_result = request.GET.get("result", "")
    if f_result not in ("success", "failure", "skip"):
        f_result = ""
    f_suite = request.GET.get("suite", "")

    St = TestSuiteJobRun.Status
    window_ago = timezone.now() - timedelta(days=14)
    qs = (TestSuiteJobRun.objects
          .filter(suite_run__status=TestSuiteRun.Status.COMPLETED,
                  suite_run__started_at__gte=window_ago)
          .annotate(_evt=Coalesce("completed_at", "started_at", "suite_run__started_at"),
                    _skip_n=JobRunFailedStep.count_subquery(JobRunFailedStep.Verdict.SKIP))
          .order_by("-_evt"))

    has_stat = Q(step_stat__isnull=False, status__in=[St.SUCCESS, St.FAILURE])
    legacy = ~has_stat
    if f_result == "success":
        qs = qs.filter(Q(status=St.SUCCESS) | Q(status=St.FAILURE, step_stat__passed__gt=0))
    elif f_result == "failure":
        qs = qs.filter(
            (has_stat & Q(status=St.FAILURE, step_stat__failed__gt=F("_skip_n")))
            | (legacy & Q(status=St.FAILURE) & ~Q(verdict="skip"))
            | Q(status=St.ABORTED, verdict="failure")
        )
    elif f_result == "skip":
        qs = qs.filter(
            (has_stat & Q(status=St.FAILURE, _skip_n__gt=0))
            | (legacy & Q(status__in=[St.FAILURE, St.ABORTED], verdict="skip"))
            | Q(status=St.ABORTED, verdict="skip")
        )

    if f_suite:
        try:
            uuid.UUID(str(f_suite))
        except (ValueError, TypeError):
            f_suite = ""
        else:
            qs = qs.filter(suite_run__suite_id=f_suite)

    # 2단계 조회 — ① pk 만 ORDER BY _evt LIMIT 200 (정렬·절단에 job_run 의 큰 행을 싣지 않는다)
    # ② 그 pk 로만 본조회(select_related/prefetch, 콘솔 defer) 후 ①의 순서대로 재배열.
    pks = list(qs.values_list("pk", flat=True)[:200])
    by_pk = {jr.pk: jr for jr in (
        TestSuiteJobRun.objects.filter(pk__in=pks)
        .select_related("job", "suite_run", "suite_run__suite", "step_stat")
        .prefetch_related("failed_steps")
        # 콘솔(수 MB~)은 목록에서 안 쓴다.
        .defer("console_output", "stages_json"))}
    job_runs = [by_pk[pk] for pk in pks if pk in by_pk]
    for jr in job_runs:
        steps = list(jr.failed_steps.all())  # prefetch — 추가 쿼리 없음
        try:
            stat = jr.step_stat
        except Exception:  # noqa: BLE001 — RelatedObjectDoesNotExist (스텝 통계 없음)
            stat = None
        jr.has_steps = bool(steps)
        jr.passed_n = stat.passed if stat else 0
        jr.blocked_n = stat.blocked if stat else 0
        if steps:
            jr.failed_n = len(steps)
            jr.skip_n = sum(1 for x in steps if x.verdict == "skip")
            jr.failure_n = sum(1 for x in steps if x.verdict == "failure")
            jr.untriaged_n = sum(1 for x in steps if not x.verdict)
        elif jr.status == St.FAILURE:  # 스텝 행 없음 → Job 1건(=합성 스텝)으로 환산
            jr.failed_n = 1
            jr.skip_n = 1 if jr.verdict == "skip" else 0
            jr.failure_n = 1 if jr.verdict == "failure" else 0
            jr.untriaged_n = 1 if not jr.verdict else 0
        else:
            jr.failed_n = jr.skip_n = jr.failure_n = jr.untriaged_n = 0
    suites = TestSuite.objects.order_by("name")
    return render(request, "suites/job_run_list.html", {
        "job_runs": job_runs,
        "suites": suites,
        "f_result": f_result,
        "f_suite": f_suite,
        "shown_count": len(job_runs),
    })


@login_required
def job_run_console(request, pk):
    """Job Run의 저장된 Jenkins 콘솔 로그 표시."""
    job_run = get_object_or_404(
        TestSuiteJobRun.objects.select_related("job", "suite_run", "suite_run__suite"),
        pk=pk,
    )
    return render(request, "suites/console_output.html", {
        "job_run": job_run,
        "console_diagnostics": analyze_console_output(job_run.console_output),
    })


@login_required
def job_run_error_log(request, pk):
    """Job Run 의 콘솔 로그에서 실패 원인 부분만 파싱해서 보여준다."""
    from apps.integrations.url_matcher import extract_urls, invalidate_match_cache
    from apps.integrations.forms import ApiEndpointOwnerForm
    # 담당자 변경이 즉시 반영되도록 페이지 진입 시 캐시 명시 무효화 (signal 보강).
    invalidate_match_cache()
    from django.db.models import Prefetch

    from .models import JobRunFailedStep
    job_run = get_object_or_404(
        TestSuiteJobRun.objects.select_related("job", "suite_run", "suite_run__suite", "triaged_by")
        # 템플릿이 job_run.failed_steps.all 로 읽는다 — 판정자(st.triaged_by) N+1 방지.
        .prefetch_related(Prefetch(
            "failed_steps", queryset=JobRunFailedStep.objects.select_related("triaged_by"))),
        pk=pk,
    )
    error_log = extract_error_log(job_run.console_output)
    # «조치 후 재발생» — 같은 Suite·같은 스텝명이 조치(Skip+조치사항) 판정일 다음 날 이후 다시 실패.
    # 색인 1회 조회 + 파이썬 매칭. prefetch 된 스텝 인스턴스에 .recur 를 붙여 템플릿(failed_steps.all)이 읽는다.
    from .recurrence import api_actioned_index, find_recurrence
    steps = list(job_run.failed_steps.all())
    if steps:
        suite_run = job_run.suite_run
        recur_index = api_actioned_index(suite_ids=[suite_run.suite_id], names={st.name for st in steps})
        occurred_at = job_run.completed_at or job_run.started_at or suite_run.started_at
        for st in steps:
            st.recur = (find_recurrence(recur_index, (str(suite_run.suite_id), st.name), occurred_at)
                        if recur_index else None)
    return render(request, "suites/error_log.html", {
        "job_run": job_run,
        "error_log": error_log,
        # 표는 "추출된 에러" 카드 안의 URL 만 매칭. 정상 step URL 은 제외.
        "matched_urls": extract_urls(error_log or ""),
        # "+ 등록" 모달용 폼 (admin 전용). repo/category/area 드롭다운.
        "owner_form": ApiEndpointOwnerForm() if request.user.is_admin else None,
        "notify_source_type": "suite_job",
        "notify_source_id": str(job_run.pk),
        "notify_stage": "",
    })


def _abort_suite_run(suite_run):
    """진행 중인 SuiteRun 을 강제 중단한다.
    - QUEUED/RUNNING job 은 Jenkins stop 호출 후 ABORTED 로 마킹
      (중단 시점까지의 콘솔 로그를 best-effort 수집해 사유와 함께 저장)
    - PENDING job 은 트리거 없이 ABORTED 로 마킹 (사유만 기록)
    - SuiteRun 은 COMPLETED 로 마무리하여 더 이상 폴링/트리거되지 않도록 한다.
    """
    if suite_run.status == TestSuiteRun.Status.COMPLETED:
        return False

    client = suite_run.suite.get_jenkins_client()
    aborted_any = False
    reason = (
        f"[aborted] 사용자/스케줄 중지 요청으로 "
        f"{timezone.localtime(timezone.now()):%Y-%m-%d %H:%M:%S} 에 강제 중단되었습니다."
    )

    job_runs = list(suite_run.job_runs.select_related("job").all())
    for jr in job_runs:
        if jr.status in (TestSuiteJobRun.Status.QUEUED, TestSuiteJobRun.Status.RUNNING):
            if jr.jenkins_build_number:
                try:
                    client.stop_build(jr.job.job_full_path, jr.jenkins_build_number)
                except Exception:
                    logger.exception(
                        "stop_build failed for %s #%s",
                        jr.job.job_full_path, jr.jenkins_build_number,
                    )
            # 중단 사유 + 중단 시점까지의 콘솔을 남긴다 — 무증거 중단 방지.
            console = ""
            if jr.jenkins_build_number:
                try:
                    console = client.get_console_output(
                        jr.job.job_full_path, jr.jenkins_build_number,
                    ) or ""
                except Exception:
                    logger.exception(
                        "abort: console fetch failed for %s #%s",
                        jr.job.job_full_path, jr.jenkins_build_number,
                    )
            marker = f"{reason} (중단 전 상태: {jr.status}, build #{jr.jenkins_build_number or '-'})"
            jr.console_output = f"{marker}\n\n{console}" if console else marker
            jr.status = TestSuiteJobRun.Status.ABORTED
            jr.completed_at = timezone.now()
            jr.save(update_fields=["status", "completed_at", "console_output"])
            aborted_any = True
        elif jr.status in (
            TestSuiteJobRun.Status.PENDING,
            TestSuiteJobRun.Status.WAITING,
        ):
            # 아직 Jenkins 로 트리거되지 않은 잡(PENDING/지연 보류 WAITING) → 바로 ABORTED.
            jr.console_output = (
                f"{reason} (중단 전 상태: {jr.status} — Jenkins 트리거 전, 빌드/콘솔 없음)"
            )
            jr.status = TestSuiteJobRun.Status.ABORTED
            jr.completed_at = timezone.now()
            jr.save(update_fields=["status", "completed_at", "console_output"])
            aborted_any = True

    # 집계 갱신
    all_jrs = suite_run.job_runs.all()
    suite_run.passed_jobs = all_jrs.filter(
        status=TestSuiteJobRun.Status.SUCCESS
    ).count()
    suite_run.failed_jobs = all_jrs.filter(
        status__in=[
            TestSuiteJobRun.Status.FAILURE,
            TestSuiteJobRun.Status.ABORTED,
        ]
    ).count()
    suite_run.status = TestSuiteRun.Status.COMPLETED
    suite_run.completed_at = timezone.now()
    suite_run.save()
    return aborted_any


_STOP_ALL_PREVIEW_LIMIT = 10


def _stop_all_targets(after_schedule_stop=False):
    """Stop All 의 전역 중단 대상 조회 — 미리보기(queue_view)와 실제 중단(queue_stop_all)의 단일 기준.

    - ``schedules``: ``is_running=True`` 인 모든 RobustnessSchedule.
    - ``suite_runs``: RUNNING SuiteRun 중 «실행 중 Jenkins 스케줄의 활성 RobustnessRun 에 속한 것» 을
      제외한 나머지. 스케줄 소속 Run 은 stop_schedule 이 스케줄과 함께 abort 하므로(완료 메시지의
      «Suite Run M개» 에는 안 잡힘) 스케줄 건수에 포함해 이중 집계하지 않는다. 스케줄을 이미
      멈춘 뒤 다시 호출하면 제외 집합이 비어 RUNNING 전부가 된다.
    - ``orphan_runs``: PENDING/RUNNING RobustnessRun 중 위 스케줄(Jenkins, 실행 중)의 stop_schedule 이
      ABORTED 처리할 것을 제외한 나머지(= 고아). 스케줄 정지 후 재호출하면 남은 활성 Run 전부.
    ``after_schedule_stop=True`` 는 스케줄 정지 이후 «남은 전부» 조회(제외 집합 없음 — 정지 실패한
    스케줄의 Run 도 포함해 기존 동작 유지).
    각 값은 QuerySet — 건수/이름은 호출 측이 평가한다.
    """
    from apps.robustness.models import RobustnessRun, RobustnessSchedule

    active_rr = [RobustnessRun.Status.PENDING, RobustnessRun.Status.RUNNING]
    # stop_schedule 이 직접 정리하는 Run (Jenkins 스케줄 — TAP 스케줄은 RobustnessRun 을 정리하지 않는다)
    owned = RobustnessRun.objects.filter(
        status__in=active_rr,
        schedule__is_running=True,
        schedule__tap_suite__isnull=True,
    )
    if after_schedule_stop:
        owned = owned.none()
    schedules = (
        RobustnessSchedule.objects.filter(is_running=True)
        .select_related("robustness_test", "test_suite", "tap_suite")
        .order_by("created_at")
    )
    suite_runs = (
        TestSuiteRun.objects.filter(status=TestSuiteRun.Status.RUNNING)
        .exclude(pk__in=owned.exclude(suite_run__isnull=True).values("suite_run_id"))
        .select_related("suite")
        .order_by("-started_at")
    )
    orphan_runs = (
        RobustnessRun.objects.filter(status__in=active_rr)
        .exclude(pk__in=owned.values("pk"))
        .select_related(
            "schedule__robustness_test", "schedule__test_suite", "schedule__tap_suite",
        )
        .order_by("-triggered_at")
    )
    return {"schedules": schedules, "suite_runs": suite_runs, "orphan_runs": orphan_runs}


def _stop_all_preview(targets):
    """_stop_all_targets() 결과 → 모달 표시용(건수 + 이름 최대 10개 + 초과 건수)."""
    def _section(qs, label):
        items = list(qs)
        names = [label(o) for o in items[:_STOP_ALL_PREVIEW_LIMIT]]
        return {
            "count": len(items),
            "names": names,
            "more": max(len(items) - _STOP_ALL_PREVIEW_LIMIT, 0),
        }

    sections = {
        "schedules": _section(targets["schedules"], str),
        "suite_runs": _section(
            targets["suite_runs"],
            lambda r: (
                f"{r.suite.name} ({timezone.localtime(r.started_at):%m/%d %H:%M})"
                if r.started_at else r.suite.name
            ),
        ),
        "orphan_runs": _section(targets["orphan_runs"], str),
    }
    sections["total"] = sum(v["count"] for v in sections.values())
    return sections


def _queue_fmt_duration(seconds):
    """초 → «N초» / «N분» / «N시간 M분» (표시용, 음수는 0)."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}초"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}분"
    h, m = divmod(minutes, 60)
    return f"{h}시간 {m}분" if m else f"{h}시간"


def _queue_wait_info(jr, run, now):
    """대기 중 Job(PENDING/WAITING/QUEUED)의 «이유 + 경과» 표시 데이터. 대기 상태가 아니면 None.

    경과 기준 시각은 상태별로 근거가 있는 것만 쓴다(추가 쿼리 없음 — run.suite/jr.job 는 select_related).
    - QUEUED: Jenkins 로 트리거한 시각 ``jr.started_at`` (트리거 시점에 기록됨) → «Jenkins 큐 대기 · 트리거 후 N 경과».
    - PENDING/WAITING: Job 단위 «대기 시작» 시각 필드가 모델에 없다(started_at 은 트리거 때 기록) →
      ``run.started_at``(Run 시작) 기준으로 계산하고 문구에 «Run 시작 후» 라고 명시.
    - WAITING(지연 대기) 의 남은 시간: ``suite.last_job_triggered_at + job.trigger_delay_seconds - now``
      (apps/suites/throttle.py:claim_trigger_slot 의 게이트와 동일 기준). 다른 Job 이 슬롯을 먼저 점유하면
      더 늦어질 수 있어 «빠르면 약» 으로 표기한다.
    """
    S = TestSuiteJobRun.Status
    if jr.status == S.QUEUED:
        elapsed = (
            f"트리거 후 {_queue_fmt_duration((now - jr.started_at).total_seconds())} 경과"
            if jr.started_at else ""
        )
        return {"kind": "queued", "reason": "Jenkins 큐 대기", "elapsed": elapsed}
    if jr.status not in (S.PENDING, S.WAITING):
        return None
    elapsed = (
        f"Run 시작 후 {_queue_fmt_duration((now - run.started_at).total_seconds())} 경과"
        if run.started_at else ""
    )
    if jr.status == S.WAITING:
        delay = jr.job.trigger_delay_seconds or 0
        last = run.suite.last_job_triggered_at
        remain = max(0, int(delay - (now - last).total_seconds())) if (last and delay) else 0
        reason = (
            f"지연 대기 — 빠르면 약 {_queue_fmt_duration(remain)} 후 자동 실행"
            if remain > 0 else "지연 대기 — 곧 자동 실행(다음 갱신 시 트리거)"
        )
        return {"kind": "delay", "reason": reason, "elapsed": elapsed}
    reason = "슬롯 대기"
    if jr.attempt > 1:
        reason = f"재시도 슬롯 대기 (시도 {jr.attempt}회차)"
    return {"kind": "slot", "reason": reason, "elapsed": elapsed}


def _queue_context():
    """Queue 목록(요약 + Run 카드) 컨텍스트. 쿼리 = Run 1 + Job Run 1(prefetch) 로 Run 수와 무관."""
    from django.db.models import Prefetch

    now = timezone.now()
    S = TestSuiteJobRun.Status
    active_runs = (
        TestSuiteRun.objects.filter(status=TestSuiteRun.Status.RUNNING)
        .select_related("suite", "triggered_by")
        .prefetch_related(Prefetch(
            "job_runs",
            # console_output 은 행당 수십 KB~MB — 이 화면은 쓰지 않으므로 로드하지 않는다.
            queryset=TestSuiteJobRun.objects.select_related("job").defer("console_output"),
        ))
        .order_by("-started_at")
    )

    queue_data = []
    totals = {"runs": 0, "running": 0, "waiting": 0, "failed": 0}
    for run in active_runs:
        job_runs = list(run.job_runs.all())
        # PENDING + WAITING(지연 대기) 모두 '아직 트리거 안 된 잡' → 대기 배지에 합산. QUEUED 는 별도.
        pending = [jr for jr in job_runs if jr.status in (S.PENDING, S.WAITING)]
        queued = [jr for jr in job_runs if jr.status == S.QUEUED]
        running = [jr for jr in job_runs if jr.status == S.RUNNING]
        failed = [jr for jr in job_runs if jr.status == S.FAILURE]
        done = [jr for jr in job_runs if jr.status in (S.SUCCESS, S.FAILURE, S.ABORTED)]
        for jr in job_runs:
            jr.wait = _queue_wait_info(jr, run, now)
        queue_data.append({
            "run": run,
            "job_runs": job_runs,
            "pending_count": len(pending),
            "queued_count": len(queued),
            "running_count": len(running),
            "failed_count": len(failed),
            "done_count": len(done),
        })
        totals["runs"] += 1
        totals["running"] += len(running)
        totals["waiting"] += len(pending) + len(queued)
        totals["failed"] += len(failed)

    return {"queue_data": queue_data, "queue_summary": totals, "fetched_at": now}


_QUEUE_POLL_COOLDOWN = 4.0  # 초 — queue_view 가 같은 Run 을 다시 폴링하기 전 최소 간격
_queue_poll_last = {}  # {run_pk: time.monotonic()} — 프로세스 내 메모리(멀티 프로세스면 프로세스별)
_queue_poll_lock = threading.Lock()


def _queue_poll_allowed(run_pk):
    """queue_view 전용 Run 별 폴링 쿨다운. 허용이면 시각을 기록하고 True, 쿨다운 중이면 False.

    Run 상세 폴링(run_status_fragment)·그 외 경로는 이 가드를 쓰지 않는다(동작 불변).
    오래된 항목(쿨다운의 15배 초과)은 호출 때마다 정리해 dict 가 무한히 커지지 않게 한다.
    """
    now = time.monotonic()
    with _queue_poll_lock:
        stale = now - _QUEUE_POLL_COOLDOWN * 15
        for k in [k for k, t in _queue_poll_last.items() if t < stale]:
            del _queue_poll_last[k]
        last = _queue_poll_last.get(run_pk)
        if last is not None and now - last < _QUEUE_POLL_COOLDOWN:
            return False
        _queue_poll_last[run_pk] = now
        return True


@login_required
def queue_view(request):
    """대기열 현황: 실행 중인 모든 Suite Run + 대기 중인 Job 목록.

    ``HX-Request`` 헤더(10초 자동 갱신/새로고침)면 목록 프래그먼트만 렌더한다 — 같은 URL·GET 조회 전용이라
    로그인/RolePermissionMiddleware(Viewer 는 /suites/queue/ 접근 불가) 정책이 그대로 적용된다.
    Stop All 모달은 프래그먼트에 포함하지 않는다(갱신이 폼/모달 상태를 건드리지 않게).
    """
    from django.utils.cache import patch_vary_headers

    # Stop All 모달 열기 직전 재조회 — Jenkins 폴링 없이 최신 대상 건수·이름만 조각으로 응답.
    # queue 접근 정책(로그인 + RolePermissionMiddleware)은 그대로, 쓰기 권한자에게만 응답한다.
    if request.GET.get("stop_all_preview"):
        if not request.user.can_write:
            return HttpResponseForbidden("forbidden")
        resp = render(request, "suites/_stop_all_body.html",
                      {"stop_all": _stop_all_preview(_stop_all_targets())})
        resp["Cache-Control"] = "no-store"
        patch_vary_headers(resp, ["HX-Request"])
        return resp

    # Running 상태 Run 전부 폴링 업데이트 (Jenkins 호출 — 자동 갱신 간격 10초의 비용 근거).
    # Run 별 최소 간격(4초) 쿨다운 — 여러 탭/수동 새로고침이 겹쳐도 같은 Run 을 연달아 폴링하지 않는다.
    for run in TestSuiteRun.objects.filter(status=TestSuiteRun.Status.RUNNING).select_related("suite"):
        if _queue_poll_allowed(run.pk):
            _poll_run_status(run)

    ctx = _queue_context()
    if request.headers.get("HX-Request"):
        resp = render(request, "suites/_queue_list.html", ctx)
        patch_vary_headers(resp, ["HX-Request"])
        return resp
    if request.user.can_write:
        # Stop All 확인 모달용 — queue_stop_all 과 같은 기준(_stop_all_targets)으로 미리보기.
        ctx["stop_all"] = _stop_all_preview(_stop_all_targets())
    resp = render(request, "suites/queue.html", ctx)
    patch_vary_headers(resp, ["HX-Request"])
    return resp


@login_required
def queue_stop_all(request):
    """대기열의 모든 실행 중인 항목(Robustness 스케줄 + Suite Run + Job)을 중단한다."""
    if request.method != "POST":
        return redirect("suites:queue")

    # Robustness 스케줄을 먼저 정지 — stop_schedule 이 자체적으로 자기 SuiteRun 도 abort
    from apps.robustness.models import RobustnessRun, RobustnessSchedule
    from apps.robustness.services import stop_schedule

    schedule_count = 0
    for sched in _stop_all_targets()["schedules"]:
        try:
            stop_schedule(sched)
            schedule_count += 1
        except Exception:
            logger.exception("Failed to stop schedule %s", sched.pk)

    # 남아있는 모든 RUNNING SuiteRun 강제 중단
    # (스케줄을 멈춘 뒤 다시 조회 — 스케줄 소속 Run 은 이미 정리돼 남은 RUNNING 전부가 대상)
    after = _stop_all_targets(after_schedule_stop=True)
    run_count = 0
    for run in after["suite_runs"]:
        try:
            if _abort_suite_run(run):
                run_count += 1
        except Exception:
            logger.exception("Failed to abort suite_run %s", run.pk)

    # 혹시 남은 진행중 RobustnessRun(고아) 도 ABORTED 처리
    after["orphan_runs"].update(
        status=RobustnessRun.Status.ABORTED,
        completed_at=timezone.now(),
    )

    messages.success(
        request,
        f"실행을 중단했습니다. (스케줄 {schedule_count}개, Suite Run {run_count}개)",
    )
    return redirect("suites:queue")


# =============================================
# Internal: 순차 트리거 + 폴링
# =============================================

def pick_idle_job(suite, jobs):
    """worker 풀에서 '실행 중이지 않은(idle)' Job 을 앞 순서부터 1개 골라 반환.

    - ``jobs``: 활성 대상 Job 목록 (호출자가 order 정렬해서 넘긴다).
    - **검증된 idle 만 선택**한다:
      · Jenkins ``lastBuild`` 조회 성공 + ``building`` 아님 → idle → 반환.
      · 빌드 이력 없음(404) → 한 번도 안 돈 worker = 사용 가능 → idle → 반환.
      · ``building=True`` → busy → 건너뜀.
      · 그 외 조회 실패(연결/인증/5xx 등 = **상태 확인 불가**) → idle 로 간주하지
        않고 건너뜀. "검증되지 않은 worker 는 실행하지 않는다."
    - 검증된 idle 가 하나도 없으면 ``None`` — 호출자가 409 로 막고 Run 을 만들지
      않는다 (전부 busy 거나 Jenkins 상태를 확인할 수 없는 비정상 상황).

    Jenkins ``lastBuild`` 조회는 요청당 최대 8초 블로킹이라 worker 수만큼 직렬로
    돌면 단일 스레드 runserver 가 8s×N 동안 멈춘다. 따라서 **병렬로 조회**하고
    (벽시계 ≈ 1회 왕복), 그 결과에서 order 가 가장 앞선 idle worker 를 고른다.
    """
    if not jobs:
        return None
    client = suite.get_jenkins_client()

    def _is_idle(job):
        """True=idle, False=busy, None=상태 확인 불가(검증 안 됨)."""
        try:
            last_build = client.get_last_build_info(job.job_full_path)
        except JenkinsError as e:
            if getattr(e, "status", None) == 404:
                return True  # 빌드 이력 없음 = 한 번도 안 돈 worker → 사용 가능.
            return None  # 연결/인증/5xx 등 → 검증 안 됨.
        return not last_build.get("building")

    with ThreadPoolExecutor(max_workers=min(len(jobs), 8)) as ex:
        idle_flags = list(ex.map(_is_idle, jobs))

    # order 정렬 입력을 그대로 유지하므로 앞 순서의 idle worker 가 우선 선택된다.
    for job, idle in zip(jobs, idle_flags):
        if idle:
            return job
    return None


def _try_trigger_next(suite_run):
    """
    PENDING/WAITING 상태인 Job 을 순서(job__order)대로 순회하면서:
    1. Jenkins에서 이미 돌고 있으면 → 그 빌드를 추적 (새로 트리거 안 함)
    2. 안 돌고 있으면, 트리거할 '다음' 잡 1개에 대해 **실행 지연 throttle 게이트** 적용:
       - 전역 마지막 트리거 후 그 잡의 ``trigger_delay_seconds`` 가 지났으면 → 트리거(QUEUED)
       - 아직이면 → WAITING 으로 보류 (다음 폴링/sweep 에서 재시도)
    한 번에 1개만 새로 트리거하며, 순서를 건너뛰지 않는다(딜레이로 보류돼도 뒤 잡을
    먼저 트리거하지 않음).
    """
    client = suite_run.suite.get_jenkins_client()
    candidates = suite_run.job_runs.filter(
        status__in=[
            TestSuiteJobRun.Status.PENDING,
            TestSuiteJobRun.Status.WAITING,
        ],
    ).select_related("job").order_by("job__order")

    triggered_new = False
    decided_next = False  # 이번 호출에서 '다음 트리거 슬롯' 을 이미 처리(트리거 또는 보류)했는지

    for job_run in candidates:
        try:
            last_build = client.get_last_build_info(job_run.job.job_full_path)
        except JenkinsError:
            last_build = {}

        is_building = last_build.get("building", False)

        if is_building:
            # 이미 Jenkins에서 돌고 있음 → 그 빌드를 추적 (트리거 안 함)
            job_run.status = TestSuiteJobRun.Status.RUNNING
            job_run.jenkins_build_number = last_build.get("number")
            job_run.jenkins_build_url = last_build.get("url", "")
            job_run.started_at = timezone.now()
            job_run.save(update_fields=[
                "status", "jenkins_build_number", "jenkins_build_url", "started_at",
            ])
            logger.info(f"{job_run.job.job_name}: already running #{last_build.get('number')}, tracking it")
            continue  # 다른 잡도 추적할 수 있게 계속

        if decided_next:
            continue  # 이번 사이클의 '다음' 슬롯은 이미 처리 — 순서 건너뛰기 방지

        # 비-building 인 첫 후보 = 트리거할 '다음' 잡.
        decided_next = True

        # 실행 지연 throttle 게이트(suite 단위): 이 suite 의 마지막 트리거 후 딜레이가
        # 지나야 트리거. 안 지났으면 WAITING 으로 보류.
        if not claim_trigger_slot(suite_run.suite, job_run.job.trigger_delay_seconds):
            if job_run.status != TestSuiteJobRun.Status.WAITING:
                job_run.status = TestSuiteJobRun.Status.WAITING
                job_run.save(update_fields=["status"])
            logger.info(
                "%s: trigger deferred (delay %ss) → WAITING",
                job_run.job.job_name, job_run.job.trigger_delay_seconds,
            )
            continue

        # 안 돌고 있음 + 딜레이 통과 → 트리거
        try:
            result = client.trigger_job(job_run.job.job_full_path, gwt_token=job_run.job.gwt_token)
            job_run.status = TestSuiteJobRun.Status.QUEUED
            job_run.jenkins_build_number = result.get("build_number")
            job_run.started_at = timezone.now()
            job_run.save(update_fields=["status", "jenkins_build_number", "started_at"])
            logger.info(f"Triggered {job_run.job.job_name} #{job_run.jenkins_build_number}")
            triggered_new = True  # 1개만 새로 트리거
        except JenkinsError as e:
            logger.error(f"Failed to trigger {job_run.job.job_name}: {e}")
            job_run.status = TestSuiteJobRun.Status.FAILURE
            job_run.completed_at = timezone.now()
            job_run.console_output = f"[trigger failed] {e}"
            job_run.save(update_fields=["status", "completed_at", "console_output"])

    return triggered_new


def _jenkins_build_end(build_info):
    """Jenkins build_info(timestamp=시작 epoch ms, duration=ms) → 실제 빌드 종료 시각.

    완료 마킹을 폴링(감지) 시각이 아니라 **실제 종료 시각**으로 찍기 위한 값 —
    폴링이 늦어도(예: 외부 폴러 중단으로 하루 뒤 감지) '소요 시간' 이 39초짜리
    빌드에 24시간+ 로 부풀지 않는다(2026-07-21 am-mapp-regression-api-dev
    seq 1284 사건). timestamp 가 없으면 None (호출부에서 now() 폴백).
    """
    import datetime as _dt

    ts = build_info.get("timestamp")
    if not ts:
        return None
    try:
        return _dt.datetime.fromtimestamp(
            (ts + (build_info.get("duration") or 0)) / 1000, tz=_dt.timezone.utc,
        )
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _poll_run_status(suite_run):
    """트리거한 빌드 상태를 조회 + 완료 시 다음 Job 트리거."""
    client = suite_run.suite.get_jenkins_client()

    # 1. QUEUED/RUNNING 상태인 Job의 빌드 결과 업데이트
    active_runs = suite_run.job_runs.filter(
        status__in=[
            TestSuiteJobRun.Status.QUEUED,
            TestSuiteJobRun.Status.RUNNING,
        ]
    ).select_related("job")

    any_completed = False
    retried = False  # 이 폴링에서 실패한 잡을 재시도용 PENDING 으로 되돌렸는지

    for job_run in active_runs:
        build_number = job_run.jenkins_build_number
        if not build_number:
            continue

        try:
            build_info = client.get_build_info(
                job_run.job.job_full_path, build_number
            )
        except JenkinsError as e:
            if hasattr(e, "status") and e.status == 404:
                continue
            logger.warning(f"Failed to poll {job_run.job.job_name} #{build_number}: {e}")
            continue

        building = build_info.get("building", False)
        result = build_info.get("result")
        job_run.jenkins_build_url = build_info.get("url", "")

        # 스테이지 정보
        stages = client.get_build_stages(job_run.job.job_full_path, build_number)
        if stages:
            job_run.stages_json = stages
            in_progress = [s for s in stages if s["status"] == "IN_PROGRESS"]
            if in_progress:
                job_run.current_stage = in_progress[0]["name"]
            else:
                completed_stages = [s for s in stages if s["status"] in ("SUCCESS", "FAILED")]
                if completed_stages:
                    job_run.current_stage = completed_stages[-1]["name"]

        if building:
            job_run.status = TestSuiteJobRun.Status.RUNNING
        elif result == "SUCCESS":
            job_run.status = TestSuiteJobRun.Status.SUCCESS
            job_run.duration_ms = build_info.get("duration")
            job_run.completed_at = _jenkins_build_end(build_info) or timezone.now()
            any_completed = True
            # 콘솔 로그 저장
            try:
                job_run.console_output = client.get_console_output(
                    job_run.job.job_full_path, build_number
                )
            except JenkinsError:
                logger.warning(f"Failed to fetch console for {job_run.job.job_name} #{build_number}")
        elif result == "FAILURE":
            job_run.duration_ms = build_info.get("duration")
            # 콘솔 로그 저장 (재시도 여부와 무관하게 마지막 실패본 보존)
            try:
                job_run.console_output = client.get_console_output(
                    job_run.job.job_full_path, build_number
                )
            except JenkinsError:
                logger.warning(f"Failed to fetch console for {job_run.job.job_name} #{build_number}")

            if job_run.attempt < suite_run.retry_limit:
                # 재시도: 이 잡을 PENDING 으로 되돌려 새 빌드를 트리거한다.
                # 실패로 집계하지 않고, 다음 시도가 성공하면 PASS 로 끝난다.
                ActivityLog.log(
                    user=suite_run.triggered_by,
                    action=ActivityLog.Action.RETRY,
                    target_type=ActivityLog.TargetType.SUITE_RUN,
                    target=suite_run,
                    target_name=f"{suite_run.suite.name} / {job_run.job.job_name}",
                    detail=f"auto retry {job_run.attempt + 1}/{suite_run.retry_limit} (build #{build_number} FAILURE)",
                )
                job_run.attempt += 1
                job_run.status = TestSuiteJobRun.Status.PENDING
                job_run.jenkins_build_number = None
                job_run.jenkins_build_url = ""  # 직전 실패 빌드 URL 이 남지 않게 초기화
                job_run.completed_at = None
                job_run.current_stage = ""
                job_run.stages_json = []
                retried = True
            else:
                job_run.status = TestSuiteJobRun.Status.FAILURE
                job_run.completed_at = _jenkins_build_end(build_info) or timezone.now()
                any_completed = True
        elif result == "ABORTED":
            job_run.status = TestSuiteJobRun.Status.ABORTED
            job_run.completed_at = _jenkins_build_end(build_info) or timezone.now()
            any_completed = True
            # 콘솔 로그 저장
            try:
                job_run.console_output = client.get_console_output(
                    job_run.job.job_full_path, build_number
                )
            except JenkinsError:
                logger.warning(f"Failed to fetch console for {job_run.job.job_name} #{build_number}")

        # 빌드 완료 시 전체 스테이지 수 업데이트
        if not building and stages and len(stages) > job_run.job.total_stages:
            job_run.job.total_stages = len(stages)
            job_run.job.save(update_fields=["total_stages"])

        job_run.save()

        # 스텝(케이스) 단위 판정용 요약 파싱 — terminal 로 확정된 Job 만(재시도 PENDING 복귀·진행 중은
        # 건너뜀). 실패해도 폴링을 깨뜨리지 않는다. Slack 알림(아래 SUITE_RUN_FAILED) 전에 기록.
        if job_run.status in (TestSuiteJobRun.Status.SUCCESS,
                              TestSuiteJobRun.Status.FAILURE,
                              TestSuiteJobRun.Status.ABORTED):
            from .step_parser import record_job_steps_safe
            record_job_steps_safe(job_run, job_run.console_output or "")

    # 2. 집계 업데이트
    all_job_runs = suite_run.job_runs.all()
    passed = all_job_runs.filter(status=TestSuiteJobRun.Status.SUCCESS).count()
    failed = all_job_runs.filter(
        status__in=[TestSuiteJobRun.Status.FAILURE, TestSuiteJobRun.Status.ABORTED]
    ).count()

    suite_run.passed_jobs = passed
    suite_run.failed_jobs = failed

    if passed + failed >= suite_run.total_jobs:
        suite_run.status = TestSuiteRun.Status.COMPLETED
        # 마지막 잡의 실제 종료 시각으로 마감 — 폴링이 늦어도 소요 시간이 안 부풀게.
        from django.db.models import Max
        last_end = suite_run.job_runs.aggregate(m=Max("completed_at"))["m"]
        suite_run.completed_at = last_end or timezone.now()
        suite_run.save()
        if failed > 0:
            send_suite_run_event_async(nev.SUITE_RUN_FAILED, suite_run)
        else:
            send_suite_run_event_async(nev.SUITE_RUN_PASSED, suite_run)
        return

    suite_run.save(update_fields=["passed_jobs", "failed_jobs"])

    # 3. Job이 완료됐거나(또는 실패 → 재시도용 PENDING 으로 되돌렸으면) 다음 PENDING Job 트리거
    if any_completed or retried:
        _try_trigger_next(suite_run)
    else:
        # 아무것도 QUEUED/RUNNING이 아닌데 PENDING이 있으면 트리거 시도
        has_active = suite_run.job_runs.filter(
            status__in=[TestSuiteJobRun.Status.QUEUED, TestSuiteJobRun.Status.RUNNING]
        ).exists()
        if not has_active:
            _try_trigger_next(suite_run)
