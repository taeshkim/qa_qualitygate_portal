import uuid
from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models import Count, Max, Q
from django.utils import timezone


class SuiteJenkinsCredential(models.Model):
    """Test Suite 가 사용하는 Jenkins 자격증명(내부/외부) 중앙 저장소.

    - internal: `JenkinsClient()` 가 (env 변수보다 우선) 사용하는 전용 Jenkins.
    - external: 새 Suite 등록 시 폼에 미리 채워줄 default 외부 Jenkins.
    """

    class Kind(models.TextChoices):
        INTERNAL = "internal", "내부 Jenkins"
        EXTERNAL = "external", "외부 Jenkins (default)"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=20, choices=Kind.choices, unique=True)
    base_url = models.CharField(max_length=500, blank=True, default="")
    user = models.CharField(max_length=200, blank=True, default="")
    api_token = models.CharField(max_length=500, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
    )

    class Meta:
        db_table = "suites_jenkins_credential"

    def __str__(self):
        return f"{self.get_kind_display()} ({self.base_url or '-'})"

    @property
    def has_token(self) -> bool:
        return bool(self.api_token)

    @property
    def token_masked(self) -> str:
        """저장된 token 의 마스킹 표시. 평문은 절대 노출하지 않는다."""
        if not self.api_token:
            return ""
        prefix = self.api_token[:4]
        return f"{prefix}{'*' * 8}"


class TestSuite(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200, verbose_name="스위트명")
    jenkins_folder_path = models.CharField(
        max_length=500, verbose_name="Jenkins 폴더 경로",
        help_text="예: 100_jk_regression_test_group/PC/dev_jk_regression_api_test",
    )
    jenkins_folder_url = models.URLField(max_length=500, blank=True)
    # 외부 Jenkins 연결 정보. 비어있으면 기본(전용) Jenkins 환경변수를 사용한다.
    jenkins_base_url = models.CharField(
        max_length=500, blank=True, default="",
        verbose_name="Jenkins Base URL",
        help_text="외부 Jenkins를 사용할 경우의 서버 URL. 비우면 전용 Jenkins 사용.",
    )
    jenkins_user = models.CharField(max_length=200, blank=True, default="", verbose_name="Jenkins User")
    jenkins_api_token = models.CharField(max_length=500, blank=True, default="", verbose_name="Jenkins API Token")
    service = models.ForeignKey(
        "services.Service", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="test_suites",
    )
    is_active = models.BooleanField(default=True)
    # 재시도 횟수 = 잡(worker) 1개의 '최대 실행 횟수'. 1=재시도 없음(1번 실패하면 오류),
    # 3=실패 시 최대 3번까지 실행하고 3번 모두 실패해야 오류로 판정. 통과한 잡은 재실행 안 함.
    # 단독 Suite Run / Quality Gate / Reliability Test 모든 실행 경로에 적용된다.
    retry_count = models.PositiveIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
        verbose_name="재시도 횟수",
        help_text="잡 1개의 최대 실행 횟수. 1=재시도 없음, 3=실패 시 최대 3번까지 실행.",
    )
    # 잡 트리거 throttle — 이 suite 의 '마지막 잡 트리거 시각'. 잡을 Jenkins 로
    # 트리거하기 직전, 이 값으로부터 잡의 trigger_delay_seconds 가 지났는지 보고
    # 안 지났으면 WAITING 으로 보류한다(apps/suites/throttle.py:claim_trigger_slot).
    # **suite 단위** 라 서로 다른 suite/스케줄은 서로 간섭하지 않고, 한 suite 안에서만
    # (병렬 run 의 잡들 · 동시 idle 호출) 딜레이 간격으로 트리거가 분산된다 — 병렬
    # 실행 시 잡들이 '동시'가 아니라 딜레이만큼 '엇갈려' 시작/완료되게 한다.
    last_job_triggered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "suites_test_suite"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["jenkins_base_url", "jenkins_folder_path"],
                name="uniq_suite_base_url_folder_path",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def is_external(self) -> bool:
        return bool(self.jenkins_base_url)

    # 목록(여러 suite 혼합)에서 # 컬럼 앞 구분자로 쓰는 짧은 식별자.
    # suite 이름이 보통 '<org>-<plat>-regression-api-<env>' 컨벤션이라 공통 토큰
    # (regression/api/test)을 떼어 'am-dweb-prd' 처럼 압축한다. 컨벤션과 다른
    # 이름이면 (떼어낼 토큰이 없거나 dash 가 없으면) 거의 원본 그대로 — graceful.
    _SHORT_LABEL_GENERIC = {"regression", "api", "test"}

    @property
    def short_label(self) -> str:
        parts = [p for p in self.name.split("-") if p.strip()]
        kept = [p for p in parts if p.lower() not in self._SHORT_LABEL_GENERIC]
        return "-".join(kept) if kept else self.name

    def get_jenkins_client(self):
        """Suite에 저장된 외부 자격증명이 있으면 그 설정으로, 없으면 기본 Jenkins Client."""
        from apps.integrations.jenkins import JenkinsClient
        if self.is_external:
            return JenkinsClient(
                base_url=self.jenkins_base_url,
                user=self.jenkins_user,
                api_token=self.jenkins_api_token,
            )
        return JenkinsClient()

    @property
    def job_count(self):
        return self.jobs.filter(is_active=True).count()

    @property
    def latest_run(self):
        return self.runs.order_by("-started_at").first()

    def _completed_totals(self):
        """완료 이력의 (passed, total) — DB 집계. 과거에는 run 을 전부 객체로 읽어 Python 으로
        합산해 Suite 당 수만 행을 만들었다(목록 화면에서 Suite 마다 4번 호출)."""
        from django.db.models import Sum
        agg = self.runs.filter(status="completed").aggregate(
            total=Sum("total_jobs"), passed=Sum("passed_jobs"))
        return (agg["passed"] or 0), (agg["total"] or 0)

    @property
    def overall_pass_rate(self):
        """전체 완료된 실행 이력 기준 Pass Rate."""
        passed, total = self._completed_totals()
        if total == 0:
            return 0
        return round(passed / total * 100, 1)

    @property
    def overall_stats(self):
        """전체 완료 이력의 passed/total."""
        passed, total = self._completed_totals()
        return {"passed": passed, "total": total}


class TestSuiteJob(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    suite = models.ForeignKey(TestSuite, on_delete=models.CASCADE, related_name="jobs")
    job_name = models.CharField(max_length=200, verbose_name="Job 이름")
    job_full_path = models.CharField(max_length=500, verbose_name="Jenkins Full Path")
    total_stages = models.IntegerField(default=0, verbose_name="전체 스테이지 수")
    is_target = models.BooleanField(default=True, verbose_name="실행 대상")
    is_active = models.BooleanField(default=True)
    order = models.IntegerField(default=0)
    # 이 잡을 Jenkins 로 트리거하기 직전, 전역 '마지막 잡 트리거 시각' 으로부터 이
    # 시간(초) 이 지나야 실제로 트리거한다. 그 전이면 잡을 WAITING 으로 보류하고
    # 다음 폴링/sweep 에서 재시도. 동시에 여러 API 를 쏠 때 Jenkins 가 꼬이는 이슈를
    # 막기 위한 잡별 순차 throttle. 0 = 지연 없음. 단독 실행/Reliability Test(병렬
    # 포함) 전 경로에 적용 — single source of truth 는 apps/suites/throttle.py.
    trigger_delay_seconds = models.PositiveIntegerField(
        default=30,
        verbose_name="실행 지연 시간(초)",
        help_text="직전에 트리거된 잡으로부터 이 시간이 지나야 실행. 0=지연 없음. 기본 30초.",
    )
    # 내부 Jenkins 가 Keycloak SSO 뒤라 UserAPIToken 으로 트리거가 안 돼서, 이 워커(잡)는
    # Jenkins Generic Webhook Trigger(GWT) 토큰으로 트리거한다. 워커마다 '고유' 토큰이어야
    # sequential(특정 워커만 트리거)이 된다 — 같은 토큰을 여러 워커에 걸면 invoke 1번에 다
    # 같이 돈다. 이 값을 Jenkins 워커의 GWT Token 과 동일하게 넣어야 한다. (외부 Jenkins
    # suite 는 사용 안 함 — 기존 user:api_token Basic auth 로 트리거)
    gwt_token = models.CharField(
        max_length=128, blank=True, default="",
        verbose_name="GWT 토큰",
        help_text="이 워커를 트리거할 Generic Webhook Trigger 토큰(워커별 고유). Jenkins 워커의 GWT Token 과 동일하게 등록.",
    )

    @staticmethod
    def gen_gwt_token() -> str:
        """워커별 고유 GWT 토큰 값 생성(추측 어려운 랜덤)."""
        import secrets
        return "qgwt_" + secrets.token_hex(20)

    class Meta:
        db_table = "suites_test_suite_job"
        ordering = ["order", "job_name"]

    def __str__(self):
        return self.job_name


class TestSuiteRun(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    suite = models.ForeignKey(TestSuite, on_delete=models.CASCADE, related_name="runs")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    total_jobs = models.IntegerField(default=0)
    passed_jobs = models.IntegerField(default=0)
    failed_jobs = models.IntegerField(default=0)
    # Run 시작 시점의 suite.retry_count 스냅샷 — 진행 중 suite 설정을 바꿔도 이 Run 에는
    # 영향 없게 한다. _poll_run_status 의 잡별 재시도 판정이 이 값을 읽는다.
    retry_limit = models.PositiveIntegerField(default=1)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
    )
    # suite 별 1부터 순증가하는 표시용 일련번호. 같은 suite 의 여러 Run 을 동시에
    # 비교할 때 어떤 게 최신인지 즉시 식별하기 위한 번호 — 시간 외 별도 식별 키.
    seq_no = models.PositiveIntegerField(default=0)
    # 실패 알림 Slack 메시지 참조 — 버튼(Failure/Skip) 클릭 시 chat.update 로 이 메시지를
    # 갱신(처리됨 표시)하기 위해 발송 시 ts/channel 을 저장한다.
    slack_message_ts = models.CharField(max_length=32, blank=True, default="")
    slack_channel_id = models.CharField(max_length=32, blank=True, default="")
    # 스케줄 실패 알림의 '스케줄 중단/재활성화' 버튼 상태(메시지별) — "" / "stopped" / "reactivated".
    slack_schedule_action = models.CharField(max_length=16, blank=True, default="")

    class Meta:
        db_table = "suites_test_suite_run"
        ordering = ["-started_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["suite", "seq_no"],
                condition=Q(seq_no__gt=0),
                name="suites_test_suite_run_suite_seq_no_uniq",
            ),
        ]

    def __str__(self):
        return f"{self.suite.name} - {self.status} ({self.started_at})"

    @property
    def pass_rate(self):
        if self.total_jobs == 0:
            return 0
        return round(self.passed_jobs / self.total_jobs * 100, 1)

    @property
    def completed_jobs(self):
        return self.passed_jobs + self.failed_jobs

    @property
    def progress_percent(self):
        if self.total_jobs == 0:
            return 0
        return round(self.completed_jobs / self.total_jobs * 100, 1)

    @property
    def passed_percent(self):
        if self.total_jobs == 0:
            return 0
        return round(self.passed_jobs / self.total_jobs * 100, 1)

    @property
    def failed_percent(self):
        if self.total_jobs == 0:
            return 0
        return round(self.failed_jobs / self.total_jobs * 100, 1)

    @classmethod
    def annotate_triage(cls, qs):
        """queryset 에 `real_failed`(= failed_jobs − Skip 처리 − ABORTED 실패 Job 수) 주석 추가.

        대시보드/목록 집계에서 verdict=skip(자동화 판정 오류)과 **미분류
        ABORTED(중단)** 를 실패(장애)로 세지 않기 위해 사용 — 중단은 사용자/
        스케줄 정지·취소의 결과라 기본적으로 장애가 아니다. 단 **사람이 Slack/
        포털 버튼으로 verdict=failure 를 명시 확정한 ABORTED 는 장애로 인정**해
        빼지 않는다(Run 상세의 '🔴 FAILURE — 실제 장애로 분류' 배지와 집계가
        모순되지 않게). 저장된 `failed_jobs`(FAILURE+ABORTED 합산) 카운트에서
        해당 Job 수만 빼므로, job_run 레코드가 없는 레거시 run 은 기존처럼
        failed_jobs 그대로 실패로 남는다. run 단위 `triage_result` 도 이 주석이
        있으면 재사용.
        """
        from django.db.models import Count, F, Q
        return qs.annotate(
            _skipped_failed=Count(
                "job_runs",
                filter=Q(job_runs__status__in=["failure", "aborted"])
                & Q(job_runs__verdict="skip"),
                distinct=True,
            ),
            _aborted_untriaged=Count(
                "job_runs",
                filter=Q(job_runs__status="aborted")
                & Q(job_runs__verdict=""),
                distinct=True,
            ),
        ).annotate(
            real_failed=F("failed_jobs") - F("_skipped_failed") - F("_aborted_untriaged"),
        )

    @property
    def triage_result(self):
        """triage(verdict)·중단 반영 결과 — 완료 run 은 'pass'|'fail'|'skip'|'aborted', 그 외 status.

        - pass: 실패 Job 없음
        - fail: 실장애 Job 존재 — 미분류/Failure 확정 FAILURE, 또는 사람이
          Failure 로 명시 확정한 ABORTED
        - skip: 실장애는 없고 Skip 분류된 실패 Job 이 있음 (자동화 판정 오류 의심)
        - aborted: 실패 Job 이 전부 미분류 ABORTED (중단 — 장애로 보지 않음)
        """
        if self.status != self.Status.COMPLETED:
            return self.status
        if (self.failed_jobs or 0) == 0:
            return "pass"
        real = getattr(self, "real_failed", None)
        skipped = getattr(self, "_skipped_failed", None)
        if real is None or skipped is None:
            skipped = (self.job_runs
                       .filter(status__in=["failure", "aborted"], verdict="skip").count())
            aborted = (self.job_runs
                       .filter(status="aborted", verdict="").count())
            real = (self.failed_jobs or 0) - skipped - aborted
        if real > 0:
            return "fail"
        return "skip" if skipped > 0 else "aborted"

    @staticmethod
    def next_seq_no(suite) -> int:
        """해당 suite 의 다음 seq_no 를 반환한다 (Max + 1).

        호출부는 반드시 transaction.atomic() 으로 감싸야 한다 — aggregate/create
        사이에 경쟁이 없도록. QualityGateRun 쪽(apps/qualitygates/services.py:109-113)
        과 동일한 패턴.
        """
        return (
            TestSuiteRun.objects.filter(suite=suite)
            .aggregate(m=Max("seq_no"))["m"] or 0
        ) + 1


class TestSuiteJobRun(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        # WAITING = 실행 지연 throttle 로 보류된 상태. PENDING 과 마찬가지로 '아직
        # 트리거되지 않음' 이지만, 전역 마지막 트리거 후 잡의 trigger_delay_seconds
        # 가 지나지 않아 다음 폴링/sweep 으로 미뤄둔 상태. 딜레이가 지나면 QUEUED 로
        # 전이. (PENDING 과 분리해 화면에서 '지연 대기' 로 구분 표시)
        WAITING = "waiting", "Waiting"
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        SUCCESS = "success", "Success"
        FAILURE = "failure", "Failure"
        ABORTED = "aborted", "Aborted"

    class Verdict(models.TextChoices):
        # 실패 알림 Slack 버튼(Failure/Skip)으로 확정하는 '실패의 성격'.
        UNTRIAGED = "", "미분류"
        FAILURE = "failure", "Failure (실장애)"   # 실제 서비스 장애 — F/U 필요
        SKIP = "skip", "Skip (자동화 판정 오류 의심)"        # 테스트 코드/환경 문제로 넘김

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    suite_run = models.ForeignKey(
        TestSuiteRun, on_delete=models.CASCADE, related_name="job_runs",
    )
    job = models.ForeignKey(TestSuiteJob, on_delete=models.CASCADE, related_name="runs")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    # 이 잡의 현재 시도 회차 (1-based). retry_limit 까지 재시도되며, FAILURE 가 나도
    # attempt < suite_run.retry_limit 이면 PENDING 으로 되돌려 다시 트리거한다.
    attempt = models.PositiveIntegerField(default=1)
    jenkins_build_number = models.IntegerField(null=True, blank=True)
    jenkins_build_url = models.URLField(max_length=500, blank=True)
    duration_ms = models.IntegerField(null=True, blank=True)
    current_stage = models.CharField(max_length=200, blank=True, verbose_name="현재 스테이지")
    stages_json = models.JSONField(default=list, blank=True, verbose_name="스테이지 목록")
    console_output = models.TextField(blank=True, default="", verbose_name="Jenkins 콘솔 로그")
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # 실패 분류(triage) — Slack Failure/Skip 버튼 또는 포털에서 확정. 덮어쓰기 허용(최신값).
    verdict = models.CharField(
        max_length=10, choices=Verdict.choices, blank=True, default="",
        verbose_name="실패 분류",
    )
    triaged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="triaged_job_runs", verbose_name="분류자",
    )
    triaged_at = models.DateTimeField(null=True, blank=True, verbose_name="분류 시각")

    class Meta:
        db_table = "suites_test_suite_job_run"
        ordering = ["job__order", "job__job_name"]
        indexes = [
            # 대시보드/판정 큐 집계 전용 커버링 인덱스 — console_output(행당 수십 KB~MB) 뒤에 있는
            # verdict/completed_at 등을 읽으려면 overflow 페이지를 끝까지 훑어야 해서 집계가
            # 수 초~수십 초 걸린다. 필요한 컬럼을 전부 인덱스에 넣어 테이블 행을 안 읽게 한다.
            models.Index(
                fields=["suite_run", "status", "verdict", "completed_at", "started_at", "id"],
                name="jobrun_triage_cov_idx",
            ),
        ]

    def __str__(self):
        return f"{self.job.job_name} - {self.status}"

    @property
    def is_failure_status(self):
        return self.status in (self.Status.FAILURE, self.Status.ABORTED)

    @property
    def result_label(self):
        """화면/알림 표시용 결과 — verdict 반영. 실패건은 분류에 따라 Failure/Skip/Fail(미분류).

        미분류 ABORTED 는 'Fail(판정 대기)' 가 아니라 'Aborted' — 중단은 장애가
        아니고 판정 큐(untriaged_pending) 대상도 아니므로 분류 대기처럼 보이면 안 됨.
        """
        if self.status == self.Status.SUCCESS:
            return "Pass"
        if self.is_failure_status:
            if self.verdict == self.Verdict.FAILURE:
                return "Failure"
            if self.verdict == self.Verdict.SKIP:
                return "Skip"
            if self.status == self.Status.ABORTED:
                return "Aborted"
            return "Fail"
        return self.get_status_display()

    @property
    def duration_seconds(self):
        if self.duration_ms:
            return round(self.duration_ms / 1000, 1)
        return None

    @classmethod
    def untriaged_pending(cls):
        """'미 장애 판정' 대기 큐 — 아직 verdict 미확정인 **실패(FAILURE)** Job Run.

        ABORTED(중단)는 장애가 아니므로 판정 대상에서 제외한다 — 스케줄 정지·
        수동 취소로 중단된 Job 이 판정 큐에 쌓이지 않게.

        `settings.UNTRIAGED_QUEUE_SINCE`(컷오프) **이후** 발생한 것만 포함한다
        (기능 도입 이전 과거 대량 미분류를 판정 대상에서 제외). 발생 시각은
        완료→시작→상위 run 시작 순으로 Coalesce. 최신순 정렬.
        """
        from django.conf import settings
        from django.db.models.functions import Coalesce
        from django.utils.dateparse import parse_datetime

        cutoff = parse_datetime(settings.UNTRIAGED_QUEUE_SINCE)
        qs = (cls.objects
              .filter(status=cls.Status.FAILURE, verdict="")
              .annotate(_evt=Coalesce("completed_at", "started_at", "suite_run__started_at")))
        if cutoff is not None:
            qs = qs.filter(_evt__gte=cutoff)
        return qs.order_by("-_evt")

    # ------------------------------------------------------------------
    # 실패 스텝(케이스) 단위 판정 — 판정(triage)의 최소 단위는 Job 이 아니라 **실패 스텝 1건**.
    # 스텝 목록은 콘솔 요약 블록에서 파싱(apps/suites/step_parser.py)해 별도 테이블
    # (JobRunFailedStep / JobRunStepStat)에 둔다 — 이 테이블(console_output 수 GB)은 건드리지 않는다.
    # Job.verdict 는 스텝 판정의 파생값(전부 확정 시에만 채워짐) 이자 Slack 알림의 Job 단위 판정값.
    # ------------------------------------------------------------------

    @staticmethod
    def _queue_cutoff():
        from django.conf import settings
        from django.utils.dateparse import parse_datetime
        return parse_datetime(settings.UNTRIAGED_QUEUE_SINCE)

    def ensure_step_rows(self):
        """실패(FAILURE) Job 인데 실패 스텝 행이 없으면 콘솔을 파싱해 만든다(없으면 합성 스텝 1건).

        행 없는 대기 Job(백필 전/파싱 실패)을 판정하기 직전에 호출 — 단건 Job 의 콘솔만 읽는다.
        """
        if self.status != self.Status.FAILURE:
            return False
        if JobRunFailedStep.objects.filter(job_run_id=self.pk).exists():
            return True
        from .step_parser import record_job_steps
        record_job_steps(self)
        return JobRunFailedStep.objects.filter(job_run_id=self.pk).exists()

    def sync_verdict_from_steps(self, user=None):
        """실패 스텝 판정 → Job.verdict 동기화.

        스텝이 있고 **전부 확정**이면 Job.verdict = (하나라도 failure → failure, 아니면 skip),
        하나라도 미판정이면 "" (큐 유지). 스텝이 없으면 아무것도 안 한다. 반환: 갱신 후
        verdict(스텝 없으면 None).

        저장은 ``QuerySet.update()`` — verdict/triaged_by/triaged_at 3개 컬럼만 UPDATE 하는 SQL 이다.
        (참고: SQLite 는 행 단위 저장이라 UPDATE 가 행 전체를 다시 쓸 수 있어 console_output 이
        수 MB 인 행에서는 쓰기 비용이 0 이 아니다 — 대신 ``save()`` 처럼 모든 필드를 직렬화/전송하지
        않고, 이 인스턴스에 defer 된 console_output 을 읽지도 않는다.)
        """
        rows = list(JobRunFailedStep.objects.filter(job_run_id=self.pk)
                    .values_list("verdict", "triaged_by_id", "triaged_at"))
        if not rows:
            return None
        verdicts = [r[0] for r in rows]
        if all(verdicts):
            verdict = (self.Verdict.FAILURE if self.Verdict.FAILURE in verdicts
                       else self.Verdict.SKIP)
            if user is not None:
                by_id, at = user.pk, timezone.now()
            else:  # 사용자 미지정 → 가장 최근 스텝 판정자/시각을 승계
                latest = max((r for r in rows if r[2]), key=lambda r: r[2], default=None)
                by_id, at = (latest[1], latest[2]) if latest else (None, None)
            fields = {"verdict": verdict, "triaged_by_id": by_id, "triaged_at": at}
        else:
            verdict = ""
            fields = {"verdict": "", "triaged_by_id": None, "triaged_at": None}
        TestSuiteJobRun.objects.filter(pk=self.pk).update(**fields)
        self.verdict = fields["verdict"]
        self.triaged_by_id = fields["triaged_by_id"]
        self.triaged_at = fields["triaged_at"]
        return verdict

    def apply_job_verdict(self, verdict, user, now=None):
        """**Job 단위 판정**(Slack 버튼 · 포털 Job 판정 · 일괄 판정)의 공용 저장 코어.

        Job.verdict 저장 + 그 Job 의 **모든 실패 스텝 행**에 같은 verdict/판정자/시각 기록.
        두 쓰기는 ``transaction.atomic()`` 으로 묶여 부분 반영되지 않는다.
        (행이 아직 없는 Job 은 Job.verdict 만 — 이후 파싱 시 행이 이 판정을 승계한다.)

        **의도된 동작**: Job 단위 판정은 "모든 스텝 일괄" 이므로, 이미 스텝별로 개별 판정된 행도
        이 판정으로 **덮어쓴다**(스텝별 재판정은 ``JobRunFailedStep.apply``).
        """
        now = now or timezone.now()
        with transaction.atomic():
            self.verdict = verdict
            self.triaged_by = user
            self.triaged_at = now
            self.save(update_fields=["verdict", "triaged_by", "triaged_at"])
            JobRunFailedStep.objects.filter(job_run_id=self.pk).update(
                verdict=verdict, triaged_by=user, triaged_at=now, reason="", action="")

    @classmethod
    def _pending_jobs_qs(cls, suite_ids=None):
        """대기 Job(``untriaged_pending`` 조건 + suite 필터)의 ``_evt`` annotate queryset.

        status/verdict/완료·시작 시각/suite_run_id/id 는 전부 커버링 인덱스(``jobrun_triage_cov_idx``)
        컬럼이라 **``.values("pk")`` / ``values_list("pk", "_evt")`` 로만 읽으면** job_run 행(console_output
        overflow 체인 뒤쪽 컬럼)을 읽지 않는다. (suite_run.started_at 은 작은 suite_run 테이블 join.)
        """
        qs = cls.untriaged_pending()
        if suite_ids:
            qs = qs.filter(suite_run__suite_id__in=suite_ids)
        return qs

    @classmethod
    def _pending_job_ids_sq(cls, suite_ids=None):
        """대기 Job id 서브쿼리 — ``job_run_id IN (SELECT id FROM job_run WHERE …)`` 형태로 쓴다
        (job_run 을 직접 join 하지 않고 커버링 인덱스 스캔으로 처리되게)."""
        return cls._pending_jobs_qs(suite_ids).order_by().values("pk")

    @classmethod
    def _untriaged_step_qs(cls, suite_ids=None):
        """대기 Job 의 **미판정 실패 스텝 행** queryset — job_run 은 서브쿼리(IN)로만 참조(행 미접근)."""
        return JobRunFailedStep.objects.filter(
            verdict="", job_run_id__in=cls._pending_job_ids_sq(suite_ids))

    @classmethod
    def untriaged_step_count(cls, suite_ids=None):
        """판정 대기 **스텝** 수 — 미판정 스텝 행 수 + 행 없는 대기 Job 수(합성 1건). SQL 집계만
        (대기 Job 은 커버링 인덱스 서브쿼리로 한정 — job_run 행/콘솔 미접근)."""
        sq = cls._pending_job_ids_sq(suite_ids)
        pending_n = cls._pending_jobs_qs(suite_ids).order_by().count()
        with_rows_n = (JobRunFailedStep.objects.filter(job_run_id__in=sq)
                       .order_by().values("job_run_id").distinct().count())
        return (JobRunFailedStep.objects.filter(verdict="", job_run_id__in=sq).count()
                + max(0, pending_n - with_rows_n))

    @classmethod
    def untriaged_suite_counts(cls):
        """대기 스텝이 있는 Suite 별 건수 ``[{id, name, n}]`` (이름순) — 필터 칩용.

        job_run 행을 읽지 않는다: 대기 Job(id→suite) 은 커버링 인덱스 쿼리, 스텝 건수는 스텝
        테이블 집계, 행 없는 Job 은 합성 1건으로 Python 에서 합산.
        """
        sq = cls._pending_job_ids_sq()
        jobs = {pk: (sid, name) for pk, sid, name in
                cls._pending_jobs_qs().order_by()
                .values_list("pk", "suite_run__suite_id", "suite_run__suite__name")}
        open_per_job = dict(
            JobRunFailedStep.objects.filter(job_run_id__in=sq)
            .order_by().values("job_run_id")
            .annotate(open_n=Count("pk", filter=Q(verdict="")))
            .values_list("job_run_id", "open_n"))
        chips = {}
        for jid, (sid, name) in jobs.items():
            n = open_per_job.get(jid, 1)  # 스텝 행 없음 → 합성 1건
            if not n:
                continue
            c = chips.setdefault(str(sid), {"id": str(sid), "name": name, "n": 0})
            c["n"] += n
        return sorted(chips.values(), key=lambda c: c["name"] or "")

    @classmethod
    def untriaged_recurrence(cls, suite_ids=None):
        """판정 대기 스텝 중 **조치한 건이 다시 난 것** ``{step_key: info}`` (``recurrence.find_recurrence`` 정의).

        조치 Skip 이력이 있는 Suite 의 대기 Job 만 본다 — 이력이 없으면 쿼리 1건(색인)만 쓰고 끝난다.
        합성 스텝(스텝 행 없는 대기 Job)은 이름이 일정하지 않아 대상이 아니다.
        """
        from .recurrence import api_actioned_index, find_recurrence

        index = api_actioned_index()
        if not index:
            return {}
        suites = {k[0] for k in index}
        names = {k[1] for k in index}
        pending = cls._pending_jobs_qs(suite_ids).filter(suite_run__suite_id__in=suites)
        jobs = {pk: (str(sid), evt) for pk, evt, sid in
                pending.order_by().values_list("pk", "_evt", "suite_run__suite_id")}
        if not jobs:
            return {}
        out = {}
        for jid, seq, name in (JobRunFailedStep.objects
                               .filter(verdict="", name__in=names,
                                       job_run_id__in=pending.order_by().values("pk"))
                               .order_by().values_list("job_run_id", "seq", "name")):
            sid, evt = jobs[jid]
            info = find_recurrence(index, (sid, name), evt)
            if info:
                out[f"{jid}:{seq}"] = info
        return out

    @classmethod
    def untriaged_steps(cls, limit=200, suite_ids=None, total=None, offset=0,
                        exclude_keys=None, only_keys=None):
        """판정 대기 스텝 목록 → ``(items, total)``. 최신 발생순(같은 Job 은 seq 순).

        item = dict(key="<job_run uuid>:<seq>", job_run, seq, name, url, completed_at).
        job_run 은 job / suite_run__suite 가 select_related 돼 있고 console_output 은 defer.
        행 없는 대기 Job 은 합성 스텝(seq=0, "(Job 실행 실패) …")으로 노출. total 은 SQL 집계
        (호출부가 이미 계산했으면 ``total=`` 로 넘겨 재사용).

        **2단계 조회**(큰 job_run 행을 정렬/조인하지 않도록): ① 커버링 인덱스로 대기 Job 의
        ``(pk, _evt)`` 를 ``ORDER BY _evt DESC LIMIT limit`` 로 뽑고(Job 1건 = 최소 1행이므로 상위
        limit 개 Job 이면 충분) ② 그 pk 들로만 스텝 행/Job 객체를 본조회해 Python 에서 조립한다.

        ``exclude_keys``/``only_keys`` — 스텝 key 집합. «조치 후 재발생» 분리용(``untriaged_recurrence`` 결과):
        ``exclude_keys`` 는 그 스텝을 뺀 목록, ``only_keys`` 는 그 스텝만. 지정하면 상위 N개 Job 만으로는
        페이지를 채울 수 없어 대기 Job 전체를 훑는다(재발생이 없으면 지정하지 않아 기존 경로 그대로).
        """
        from .step_parser import synthetic_step_name

        offset = max(0, offset)
        filtered = bool(exclude_keys) or only_keys is not None
        # Job 1건 = 최소 스텝 1건 → 상위 (offset+limit) 개 Job 이면 그 페이지를 채우기에 충분.
        head_qs = cls._pending_jobs_qs(suite_ids).order_by("-_evt", "-pk").values_list("pk", "_evt")
        head = list(head_qs if filtered else head_qs[:offset + limit])
        if only_keys is not None:
            want = {str(k).split(":")[0] for k in only_keys}
            head = [(pk, e) for pk, e in head if str(pk) in want]
        evt = dict(head)
        job_ids = [pk for pk, _ in head]
        items = []
        if job_ids:
            steps = list(JobRunFailedStep.objects.filter(job_run_id__in=job_ids, verdict="")
                         .order_by().values_list("pk", "job_run_id", "seq", "name", "url"))
            with_rows = set(JobRunFailedStep.objects.filter(job_run_id__in=job_ids)
                            .order_by().values_list("job_run_id", flat=True).distinct())
            jobs = {jr.pk: jr for jr in (
                cls.objects.filter(pk__in=job_ids)
                .select_related("job", "suite_run", "suite_run__suite")
                .defer("console_output", "stages_json"))}
            by_job = {}
            for _pk, jid, seq, name, url in steps:
                by_job.setdefault(jid, []).append((seq, name, url))
            for jid in job_ids:  # _evt 내림차순 유지
                jr = jobs.get(jid)
                if jr is None:
                    continue
                if jid in by_job:
                    for seq, name, url in sorted(by_job[jid]):
                        items.append({"key": f"{jid}:{seq}", "job_run": jr, "seq": seq,
                                      "name": name, "url": url, "completed_at": evt[jid]})
                elif jid not in with_rows:  # 행 없음 → 합성 스텝
                    items.append({"key": f"{jid}:0", "job_run": jr, "seq": 0,
                                  "name": synthetic_step_name(jr.current_stage), "url": "",
                                  "completed_at": evt[jid]})
        if only_keys is not None:
            items = [i for i in items if i["key"] in only_keys]
        elif exclude_keys:
            items = [i for i in items if i["key"] not in exclude_keys]
        items = items[offset:offset + limit]
        return items, (total if total is not None else cls.untriaged_step_count(suite_ids))

    @property
    def display_stages_json(self):
        """화면 표시용 stages — Jenkins 가 NOT_EXECUTED 로 보고한 stage(예: when{...}
        조건 미충족으로 skip) 는 제외해 사용자 화면의 dot 게이지와 카운트가 '실제 실행된
        stage 수' 기준이 되게 한다. 7 SUCCESS + 2 NOT_EXECUTED 빌드는 7/7 로 표시.
        """
        return [s for s in (self.stages_json or [])
                if s.get("status") != "NOT_EXECUTED"]

    @property
    def stages_total(self):
        """실제 실행된 전체 스테이지 수 (NOT_EXECUTED 제외)."""
        return len(self.display_stages_json)

    @property
    def stages_done(self):
        """완료(SUCCESS/FAILED) 스테이지 수."""
        return sum(1 for s in self.display_stages_json
                   if s.get("status") in ("SUCCESS", "FAILED"))

    @property
    def stages_running(self):
        """현재 진행 중인 스테이지 수."""
        return sum(1 for s in self.display_stages_json
                   if s.get("status") == "IN_PROGRESS")

    @property
    def stages_current_number(self):
        """현재 몇 번째 스테이지인지 (1-based). 완료 + 진행중."""
        return self.stages_done + self.stages_running


class JobRunStepStat(models.Model):
    """Job Run 콘솔 요약 블록의 스텝 통계(통과/실패/BLOCKED) — 도넛(스텝 단위) 집계용.

    ``suites_test_suite_job_run`` 은 console_output(수 GB)이 있어 컬럼을 추가하지 않고 별도 테이블에 둔다.
    요약 블록이 없는 Job 은 Job 1건으로 환산(success→passed=1, failure→failed=1, aborted→0).
    """
    job_run = models.OneToOneField(
        TestSuiteJobRun, on_delete=models.CASCADE, primary_key=True, related_name="step_stat")
    passed = models.IntegerField(default=0)
    failed = models.IntegerField(default=0)
    blocked = models.IntegerField(default=0)

    class Meta:
        db_table = "suites_job_run_step_stat"

    def __str__(self):
        return f"job_run={self.job_run_id} pass={self.passed} fail={self.failed} blocked={self.blocked}"


class JobRunFailedStep(models.Model):
    """Jenkins Job 의 **실패(✗ FAIL) 스텝 1건** — 장애 판정(triage)의 최소 단위.

    Job 1건에 실패 스텝이 4개면 판정도 4건. ``seq`` 는 콘솔 요약 블록 안 FAIL 등장 순번(0부터) —
    같은 스텝명이 중복될 수 있어 이름이 아닌 순번이 식별자. 요약 블록이 없는 실패 Job 은 합성
    스텝(seq=0, "(Job 실행 실패) …") 1건. ``verdict=""`` = 미분류. ``TestSuiteJobRun.verdict`` 는
    이 판정들의 파생값(``sync_verdict_from_steps``).
    """

    class Verdict(models.TextChoices):
        FAILURE = "failure", "Failure (실장애)"
        SKIP = "skip", "Skip (자동화 판정 오류 의심)"

    job_run = models.ForeignKey(
        TestSuiteJobRun, on_delete=models.CASCADE, related_name="failed_steps")
    seq = models.IntegerField()
    name = models.CharField(max_length=500)
    url = models.CharField(max_length=1000, blank=True, default="")
    verdict = models.CharField(
        max_length=10, choices=Verdict.choices, blank=True, default="")  # ""=미분류
    triaged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="triaged_job_steps",
    )
    triaged_at = models.DateTimeField(null=True, blank=True)
    # reason = Skip 원인 / Failure 장애 사유(포털 입력 필수, 2026-12-22 이전 판정은 ""일 수 있음), action = Skip 조치사항(Skip 만).
    # 미분류/Job 단위(Slack) 판정이면 둘 다 "".
    reason = models.CharField(max_length=500, blank=True, default="")   # 원인
    action = models.CharField(max_length=500, blank=True, default="")   # 조치사항

    class Meta:
        db_table = "suites_job_run_failed_step"
        ordering = ["seq"]
        constraints = [
            models.UniqueConstraint(fields=["job_run", "seq"], name="jobrunfailedstep_run_seq_uniq"),
        ]
        indexes = [models.Index(fields=["verdict", "job_run"], name="jobrunfailedstep_verdict_idx")]

    def __str__(self):
        return f"job_run={self.job_run_id} step#{self.seq} {self.name[:40]} → {self.verdict or '미분류'}"

    @classmethod
    def count_subquery(cls, verdict=None):
        """``TestSuiteJobRun`` 어노테이트용 — Job 별 실패 스텝 수(verdict 지정 시 그 값만) 서브쿼리."""
        from django.db.models import Count, OuterRef, Subquery
        from django.db.models.functions import Coalesce

        qs = cls.objects.filter(job_run=OuterRef("pk"))
        if verdict is not None:
            qs = qs.filter(verdict=verdict)
        sub = qs.order_by().values("job_run").annotate(c=Count("pk")).values("c")
        return Coalesce(Subquery(sub, output_field=models.IntegerField()), 0)

    @classmethod
    def apply(cls, job_run, seqs, verdict, user, reason="", action=""):
        """``seqs`` 스텝을 ``verdict`` 로 확정(재분류=덮어쓰기) → Job.verdict 동기화. 처리 건수 반환.

        행 없는 대기 Job 이면 먼저 콘솔을 파싱해 행(없으면 합성 스텝)을 만든다.
        ``reason`` = Skip 은 원인 / Failure 는 장애 사유(둘 다 저장), ``action``(조치사항)은 Skip 일 때만 저장(Failure 면 비운다).
        """
        from django.db import transaction

        job_run.ensure_step_rows()
        with transaction.atomic():
            n = cls.objects.filter(job_run_id=job_run.pk, seq__in=list(seqs)).update(
                verdict=verdict, triaged_by=user, triaged_at=timezone.now(),
                reason=(reason or "").strip(),   # Skip=원인 / Failure=장애 사유 (둘 다 포털 입력 필수)
                action=(action or "").strip() if verdict == cls.Verdict.SKIP else "")   # 조치사항은 Skip 만
            job_run.sync_verdict_from_steps(user)
        return n


# 잡 트리거 throttle 의 상태(마지막 트리거 시각)는 ``TestSuite.last_job_triggered_at``
# (suite 단위) 에 둔다. 과거의 전역 singleton ``JobTriggerThrottle`` 은 서로 다른
# 스케줄/suite 의 잡까지 한 슬롯으로 묶어 병렬 실행이 서로 굶주리고(starve) interval
# 타임아웃으로 실패하는 문제가 있어 제거했다. 판정/갱신 로직 single source of truth 는
# ``apps/suites/throttle.py:claim_trigger_slot(suite, delay_seconds)``.


# =====================================================================
# UI Test Automation (TAP 연동) — docs/prd_ui_test_automation.md
# =====================================================================

class TapSuite(models.Model):
    """TAP(tapilot) 의 Test Suite 미러 — 매분 cron 이 GET /api/v2/suites/ 로 싱크.

    포털은 이 미러를 목록으로 보여주고, 실행은 tap_id 로 TAP API 를 호출한다.
    TAP 쪽에서 사라진 Suite 는 삭제하지 않고 is_removed=True 로 표시(실행 이력 보존).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tap_id = models.IntegerField(unique=True, verbose_name="TAP Suite ID")
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    owner_display = models.CharField(max_length=100, blank=True, default="")
    project_id = models.IntegerField(null=True, blank=True)
    project_name = models.CharField(max_length=200, blank=True, default="")
    milestone_name = models.CharField(max_length=100, blank=True, default="")
    case_count = models.IntegerField(default=0)
    raw_json = models.JSONField(default=dict, blank=True)  # TAP 응답 원본 (필드 추가 대비)
    # 재시도 횟수 = 최대 실행 횟수 (API Suite 의 retry_count 와 동일 의미).
    # 1=재시도 없음, 3=완료 결과에 실패 케이스가 있으면 전체를 최대 3번까지 재실행.
    # 재시도 대상은 completed+failed>0 만 — error(타임아웃)/stopped(취소)는 재시도 안 함
    # (Jenkins 경로의 '순수 FAILURE 만 재시도' 정책 승계). 포털 로컬 설정 — TAP 싱크가 덮어쓰지 않음.
    retry_count = models.PositiveIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
        verbose_name="재시도 횟수",
        help_text="최대 실행 횟수. 1=재시도 없음, 3=실패 시 최대 3번까지 실행.",
    )
    is_removed = models.BooleanField(default=False, verbose_name="TAP 에서 제거됨")
    synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "suites_tap_suite"
        ordering = ["name"]

    def __str__(self):
        return f"[TAP] {self.name}"

    @property
    def latest_run(self):
        return self.runs.order_by("-started_at").first()


# TAP 케이스 결과 중 "실패" 로 세는 상태 (TAP Run.failed 집계 기준과 동일 — error 포함)
TAP_FAILED_STATUSES = ("failed", "error")


class TapRun(models.Model):
    """TAP Suite 1회 실행 기록 — TAP session 을 미러링.

    진행바는 Jenkins stage 가 아니라 **케이스 수 기준**(completed_cases/total_cases).
    상태 매핑(포털 표기): queued/pending→대기, running→실행 중,
    completed→PASS/FAIL(failed>0), stopped→ABORTED(장애 아님 정책 승계), error→FAIL.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        STOPPED = "stopped", "Stopped"
        ERROR = "error", "Error"

    ACTIVE_STATUSES = ("queued", "pending", "running")

    class Verdict(models.TextChoices):
        # 포털에서 확정하는 '실패의 성격' — TestSuiteJobRun.Verdict 와 동일 값.
        UNTRIAGED = "", "미분류"
        FAILURE = "failure", "Failure (실장애)"
        SKIP = "skip", "Skip (자동화 판정 오류 의심)"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tap_suite = models.ForeignKey(TapSuite, on_delete=models.CASCADE, related_name="runs")
    session_id = models.IntegerField(unique=True, verbose_name="TAP 세션 ID")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    run_env = models.CharField(max_length=20, blank=True, default="")
    total_cases = models.IntegerField(default=0)
    completed_cases = models.IntegerField(default=0)
    passed = models.IntegerField(default=0)
    failed = models.IntegerField(default=0)
    others = models.IntegerField(default=0)  # skipped/stopped/error 등
    excluded_case_ids = models.JSONField(default=list, blank=True)  # 자동화 스크립트 없어 제외
    tap_url = models.URLField(max_length=500, blank=True, default="")
    testrail_run_id = models.IntegerField(null=True, blank=True)
    # [레거시] 케이스별 결과는 이제 ``TapRunCases`` 별도 테이블(``cases``/``set_cases``)에 둔다.
    # run 당 수백 KB~MB 인 JSON 이 이 테이블 행 안에 있으면 SQLite 가 started_at/failed 같은
    # 뒤쪽 컬럼 하나만 읽어도 overflow 페이지를 끝까지 훑어 목록·집계가 수십 초 걸린다.
    # 컬럼은 호환용으로 남기되 마이그레이션 0019 이후 항상 빈 리스트('[]').
    raw_cases_json = models.JSONField(default=list, blank=True)
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
    )
    # 이 run 의 시도 회차 (1-based). retry_count 까지 자동 재시도되며, 재시도 run 은
    # retry_origin 으로 이전 시도를 가리킨다. 통계/최종 판정은 최종 시도만 사용.
    attempt = models.PositiveIntegerField(default=1)
    retry_origin = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="retries", verbose_name="재시도 원본 run",
    )
    # Reliability(UI Automation) 스케줄이 트리거한 run 이면 그 스케줄 — 세션 통계
    # (RobustnessSchedule._tap_aggregate) 의 집계 기준. 수동 실행은 None.
    robustness_schedule = models.ForeignKey(
        "robustness.RobustnessSchedule", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="tap_runs",
    )
    # [레거시] run 단위 판정. 판정은 이제 실패 케이스 단위(``TapCaseTriage``) — 마이그레이션
    # 0021 이 기존 값을 케이스 판정으로 풀어놓았고, 이후 이 컬럼은 읽지도 쓰지도 않는다.
    verdict = models.CharField(
        max_length=10, choices=Verdict.choices, blank=True, default="",
        verbose_name="장애 판정",
    )
    triaged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="triaged_tap_runs",
    )
    triaged_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "suites_tap_run"
        ordering = ["-started_at"]

    def __str__(self):
        return f"[TAP] {self.tap_suite.name} #{self.session_id}"

    @property
    def is_active(self):
        return self.status in self.ACTIVE_STATUSES

    @property
    def cases(self):
        """케이스별 결과 리스트 — ``TapRunCases`` 에서 읽는다(없으면 레거시 컬럼 폴백).

        ``case_id`` 는 숫자 문자열(``'148080'``)로 저장된 케이스가 있어 **int 로 정규화**한다
        (판정 행 매칭·URL 의 ``<int:case_id>`` 와 일치시키기 위해).
        """
        row = (TapRunCases.objects.filter(run_id=self.pk)
               .values_list("cases_json", flat=True).first())
        cases = (row or []) if row is not None else (self.raw_cases_json or [])
        for c in cases:
            cid = c.get("case_id")
            if isinstance(cid, str) and cid.strip().isdigit():
                c["case_id"] = int(cid)
        return cases

    def set_cases(self, cases):
        """케이스별 결과 저장 (별도 테이블 upsert) — run 행 자체는 건드리지 않는다."""
        TapRunCases.objects.update_or_create(
            run_id=self.pk, defaults={"cases_json": cases or []})

    @property
    def progress_percent(self):
        if not self.total_cases:
            return 0
        return min(100, round(self.completed_cases / self.total_cases * 100))

    @property
    def result_label(self):
        """포털 표기 결과 — 기존 Suite Run 배지와 동일한 시각 언어."""
        if self.status in (self.Status.QUEUED, self.Status.PENDING):
            return "대기"
        if self.status == self.Status.RUNNING:
            return "실행 중"
        if self.status == self.Status.STOPPED:
            return "Aborted"  # 중단 — 장애로 보지 않음 (전역 정책)
        if self.status == self.Status.ERROR:
            return "Fail"
        return "Fail" if self.failed > 0 else "Pass"

    def failed_cases(self):
        """케이스 결과 중 실패 케이스(status=failed **또는 error**) — 판정(triage)의 단위.

        TAP 의 ``failed`` 집계는 error(실행 오류) 케이스를 포함하므로 같은 기준으로 센다.
        """
        return [c for c in self.cases if c.get("status") in TAP_FAILED_STATUSES]

    @classmethod
    def untriaged_pending(cls):
        """UI(TAP) '미 장애 판정' 대기 큐 — **판정 안 된 실패 케이스가 남아있는** run.

        판정 단위는 run 이 아니라 **실패 케이스 1건**(``TapCaseTriage``). 실패 케이스 N건인
        run 은 N건 모두 판정돼야 큐에서 빠진다. ``_triaged_n`` 어노테이션(케이스 판정 수)이
        붙어 반환되므로 남은 건수 = ``failed - _triaged_n``.

        재시도가 있는 run 은 **최종 시도만**(`retries__isnull=True`) 대상. 발생 시각
        (`Coalesce(finished_at, started_at)`)이 `settings.UNTRIAGED_QUEUE_SINCE_UI`
        (컷오프) 이후인 것만 포함한다. 최신순 정렬. `select_related` 는 호출측에서.
        """
        from django.conf import settings
        from django.db.models import F
        from django.db.models.functions import Coalesce
        from django.utils.dateparse import parse_datetime

        cutoff = parse_datetime(settings.UNTRIAGED_QUEUE_SINCE_UI)
        qs = (cls.objects
              .filter(status=cls.Status.COMPLETED, failed__gt=0, retries__isnull=True)
              .annotate(_evt=Coalesce("finished_at", "started_at"),
                        _triaged_n=TapCaseTriage.count_subquery())
              .filter(failed__gt=F("_triaged_n")))
        if cutoff is not None:
            qs = qs.filter(_evt__gte=cutoff)
        return qs.order_by("-_evt")

    @classmethod
    def untriaged_case_count(cls):
        """판정 대기 **케이스** 수 (= Σ(failed − 판정된 케이스 수)). JSON 을 읽지 않는 SQL 집계."""
        return sum(f - t for f, t in cls.untriaged_pending().values_list("failed", "_triaged_n"))

    @classmethod
    def untriaged_case_counts_by_brand(cls):
        """브랜드(Suite 이름 접두사: jk/am/gj…, 그 외 etc)별 판정 대기 케이스 수 ``{brand: n}`` (SQL 집계)."""
        from .brands import brand_of

        out = {}
        for name, f, t in cls.untriaged_pending().values_list("tap_suite__name", "failed", "_triaged_n"):
            if f - t > 0:
                b = brand_of(name)
                out[b] = out.get(b, 0) + (f - t)
        return out

    @classmethod
    def untriaged_recurrence(cls, brand=""):
        """판정 대기 케이스 중 **조치한 건이 다시 난 것** ``{run.pk: {case_id: info}}`` (``recurrence.find_recurrence`` 정의).

        조치 Skip 이력이 있는 TAP Suite 의 대기 Run 만 케이스 JSON 을 읽는다 — 이력이 없으면 색인 쿼리 1건으로 끝난다.
        """
        from .brands import brand_of
        from .recurrence import find_recurrence, norm_case_id, ui_actioned_index

        index = ui_actioned_index()
        if not index:
            return {}
        suites = {k[0] for k in index}
        out = {}
        runs = [r for r in (cls.untriaged_pending().filter(tap_suite_id__in=suites).select_related("tap_suite")
                            .defer("raw_cases_json", "excluded_case_ids"))
                if not brand or brand_of(r.tap_suite.name) == brand]
        if not runs:
            return out
        # Run 별 쿼리 반복을 피한다 — 판정 완료 케이스·케이스 JSON 을 한 번에 읽는다(큐를 열 때마다 도는 경로).
        ids = [r.pk for r in runs]
        done_by_run, json_by_run = {}, dict(TapRunCases.objects.filter(run_id__in=ids)
                                            .values_list("run_id", "cases_json"))
        for rid, cid in TapCaseTriage.objects.filter(run_id__in=ids).values_list("run_id", "case_id"):
            done_by_run.setdefault(rid, set()).add(cid)
        for run in runs:
            raw = json_by_run.get(run.pk)
            cases = (raw or []) if raw is not None else run.cases   # TapRunCases 행이 없으면 레거시 컬럼 폴백
            done = done_by_run.get(run.pk, ())
            hit = {}
            for c in cases:
                if c.get("status") not in TAP_FAILED_STATUSES:
                    continue
                cid = norm_case_id(c.get("case_id"))
                if cid is None or cid in done:
                    continue
                info = find_recurrence(index, (run.tap_suite_id, cid), run._evt)
                if info:
                    hit[cid] = info
            if hit:
                out[run.pk] = hit
        return out

    @classmethod
    def untriaged_cases(cls, limit=200, brand="", offset=0, recurrence=None, mode="all"):
        """판정 대기 케이스 한 페이지 → ``(items, total)``. 최신 run 순, run 안에서는 케이스 순서.

        item = dict(run, case_id, title, section_name, tail, diagnosis, tap_case_url,
        testrail_url, worker_node, key="<run uuid>:<case_id>"). ``total`` = 전체 대기 건수(SQL 집계,
        페이지 무관). ``offset``/``limit`` 페이지네이션 — **앞쪽 run 은 run 별 SQL 대기 건수
        (failed − 판정 수)로 건너뛰고 페이지에 걸치는 run 의 케이스 JSON 만 읽는다**(대기 run 전체
        JSON 을 읽지 않음). ``brand`` 지정 시 그 브랜드 Suite(``suites.brands.brand_of``)의 Run 만.

        ``recurrence`` = ``untriaged_recurrence`` 결과, ``mode`` = ``"all"``(기본, 전부) / ``"new"``(재발생 제외) /
        ``"recurred"``(재발생만 — item 에 ``recur`` info 가 붙는다).
        """
        from .brands import brand_of
        from .recurrence import norm_case_id

        recurrence = recurrence or {}

        runs = list(cls.untriaged_pending().select_related("tap_suite")
                    .defer("raw_cases_json", "excluded_case_ids"))
        if brand:
            runs = [r for r in runs if brand_of(r.tap_suite.name) == brand]

        def _n(r):
            n = max(0, r.failed - r._triaged_n)
            k = len(recurrence.get(r.pk, ()))
            return max(0, n - k) if mode == "new" else k if mode == "recurred" else n

        total = sum(_n(r) for r in runs)

        items, skip = [], max(0, offset)
        for run in runs:
            if len(items) >= limit:
                break
            n = _n(run)
            if skip >= n:  # 이 run 은 통째로 앞 페이지 — JSON 안 읽음
                skip -= n
                continue
            done = set(TapCaseTriage.objects.filter(run=run).values_list("case_id", flat=True))
            rec = recurrence.get(run.pk, {})
            pending = [c for c in run.failed_cases()
                       if c.get("case_id") is not None and c.get("case_id") not in done]
            if mode == "new":
                pending = [c for c in pending if norm_case_id(c["case_id"]) not in rec]
            elif mode == "recurred":
                pending = [c for c in pending if norm_case_id(c["case_id"]) in rec]
            for c in pending[skip:skip + (limit - len(items))]:
                cid = c["case_id"]
                diag = c.get("failure_diagnosis") or {}
                items.append({
                    "run": run,
                    "case_id": cid,
                    "title": c.get("title") or f"case {cid}",
                    "section_name": c.get("section_name") or "",
                    "tail": (c.get("raw_output_tail") or "")[-300:],
                    "diagnosis": diag.get("effective_label") or diag.get("category_label") or "",
                    "tap_case_url": c.get("tap_case_url") or "",
                    "testrail_url": c.get("testrail_url") or "",
                    "worker_node": c.get("worker_node") or "",
                    "key": f"{run.pk}:{cid}",
                    "recur": rec.get(norm_case_id(cid)),
                })
            skip = 0
        return items, total


class TapRunCases(models.Model):
    """TapRun 의 케이스별 결과 JSON (종결 시 1회 저장) — 큰 컬럼을 run 행에서 분리.

    run 당 수백 KB~MB 라 run 목록/집계 쿼리와 같은 행에 두면 안 된다(상세 화면에서만 읽음).
    """
    run = models.OneToOneField(
        TapRun, on_delete=models.CASCADE, primary_key=True, related_name="cases_row")
    cases_json = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "suites_tap_run_cases"


class TapCaseTriage(models.Model):
    """UI(TAP) **실패 케이스 1건**의 장애 판정 — 판정(triage)의 최소 단위.

    TAP Run 1건에 실패 케이스가 34개면 판정도 34건이다(담당자가 건건이 확정). 행이 없으면
    미분류. ``TapRun.verdict`` 는 레거시(마이그레이션 0021 이 케이스 판정으로 풀어놓음).
    """

    class Verdict(models.TextChoices):
        FAILURE = "failure", "Failure (실장애)"
        SKIP = "skip", "Skip (자동화 판정 오류 의심)"

    run = models.ForeignKey(TapRun, on_delete=models.CASCADE, related_name="case_triages")
    case_id = models.IntegerField(verbose_name="TAP 케이스 ID")
    case_title = models.CharField(max_length=500, blank=True, default="")
    verdict = models.CharField(max_length=10, choices=Verdict.choices)
    triaged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="triaged_tap_cases",
    )
    triaged_at = models.DateTimeField(default=timezone.now)
    # reason = Skip 원인 / Failure 장애 사유(포털 입력 필수, 이전 판정은 ""일 수 있음), action = Skip 조치사항(Skip 만).
    reason = models.CharField(max_length=500, blank=True, default="")   # 원인
    action = models.CharField(max_length=500, blank=True, default="")   # 조치사항

    class Meta:
        db_table = "suites_tap_case_triage"
        constraints = [
            models.UniqueConstraint(fields=["run", "case_id"], name="tapcasetriage_run_case_uniq"),
        ]
        indexes = [models.Index(fields=["verdict", "run"], name="tapcasetriage_verdict_idx")]

    def __str__(self):
        return f"[TAP] run={self.run_id} case={self.case_id} → {self.verdict}"

    @classmethod
    def count_subquery(cls, verdict=None):
        """``TapRun`` 어노테이트용 — run 별 케이스 판정 수(verdict 지정 시 그 값만) 서브쿼리."""
        from django.db.models import Count, OuterRef, Subquery
        from django.db.models.functions import Coalesce

        qs = cls.objects.filter(run=OuterRef("pk"))
        if verdict:
            qs = qs.filter(verdict=verdict)
        sub = qs.order_by().values("run").annotate(c=Count("pk")).values("c")
        return Coalesce(Subquery(sub, output_field=models.IntegerField()), 0)

    @classmethod
    def apply(cls, run, cases, verdict, user, reason="", action=""):
        """``cases``=[(case_id, title)] 를 ``verdict`` 로 확정(재분류=덮어쓰기). 처리 건수 반환.

        ``reason`` = Skip 은 원인 / Failure 는 장애 사유(둘 다 저장), ``action``(조치사항)은 Skip 일 때만 저장(Failure 면 비운다).
        """
        from django.db import transaction

        now = timezone.now()
        reason = (reason or "").strip()   # Skip=원인 / Failure=장애 사유 (둘 다 포털 입력 필수)
        action = (action or "").strip() if verdict == cls.Verdict.SKIP else ""   # 조치사항은 Skip 만
        with transaction.atomic():
            for case_id, title in cases:
                cls.objects.update_or_create(
                    run=run, case_id=case_id,
                    defaults={"verdict": verdict, "case_title": (title or "")[:500],
                              "triaged_by": user, "triaged_at": now, "reason": reason, "action": action},
                )
        return len(cases)
