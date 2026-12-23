"""과거 Jenkins Job 콘솔 로그에서 스텝(케이스) 단위 결과를 일괄 파싱해 기록한다 (백필).

``JobRunStepStat`` / ``JobRunFailedStep`` 은 폴링 완료 시점에만 채워지므로, 스텝 단위 판정 도입
이전 Job 은 이 명령으로 한 번에 채운다(사람/에이전트가 로그를 일일이 보지 않도록 스크립트화).

- 대상 = 완료(terminal) Job 중 스텝 통계가 아직 없는 것. 기본 범위 = **max(최근 ``--days`` 일 도넛
  윈도우, ``settings.UNTRIAGED_QUEUE_SINCE`` 컷오프) 이후 발생한 Job 전부 ∪ "status=FAILURE &
  verdict='' & 컷오프 이후" 대기 큐 전부** — 도넛 윈도우가 필요로 하는 범위 + 판정 큐가 합성 스텝
  (실제 스텝이 아닌 "(Job 실행 실패)" 1건)으로 노출되지 않게 큐 전체를 미리 파싱.
  ``--since`` 로 직접 지정(그 시각 이후만), ``--all`` 은 전 기간.
- id 만 먼저 뽑고(``values_list("pk")``) **행 하나씩** console_output 을 읽어 처리 → 메모리 일정,
  건별 짧은 트랜잭션이라 서비스가 도는 중에도 안전(읽기 후 작은 쓰기). 재실행 안전(멱등).
- 예외는 건별로 카운트만 올리고 계속한다. ``database is locked`` 는 짧게(최대 3회) 재시도 후 오류로
  카운트 — 오류가 있으면 재실행(멱등)하면 된다. 진행 로그는 매번 flush(nohup 리다이렉트에서도 보이게).

운영 DB(db.sqlite3)는 수 GB — 메인이 백그라운드(nohup)로 실행한다.
"""
import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime


class Command(BaseCommand):
    help = "과거 Job 콘솔 요약 블록을 파싱해 스텝 통계/실패 스텝 행을 일괄 기록한다."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=14,
                            help="도넛 윈도우(일). 기본 14")
        parser.add_argument("--since", default="",
                            help="이 ISO 시각 이후 Job 만 (지정 시 --days/컷오프 무시)")
        parser.add_argument("--all", action="store_true", help="전 기간")
        parser.add_argument("--dry-run", action="store_true", help="대상 건수만 출력, 기록 안 함")
        parser.add_argument("--chunk", type=int, default=200, help="N건마다 진행 로그 (기본 200)")
        parser.add_argument("--limit", type=int, default=0, help="최대 처리 건수 (0=무제한)")
        parser.add_argument("--force", action="store_true", help="이미 통계가 있는 Job 도 재파싱")

    def _log(self, msg, err=False):
        """진행 로그 — 매번 flush (nohup/파일 리다이렉트는 블록 버퍼링이라 안 하면 안 보인다)."""
        stream = self.stderr if err else self.stdout
        stream.write(msg)
        stream.flush()

    @staticmethod
    def _record_with_retry(record_job_steps, jr, tries=3):
        """``record_job_steps`` — SQLite ``database is locked`` 는 짧게 재시도(0.5s·1s)."""
        for attempt in range(1, tries + 1):
            try:
                return record_job_steps(jr)
            except OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == tries:
                    raise
                time.sleep(0.5 * attempt)

    def _since(self, opts):
        if opts["all"]:
            return None
        if opts["since"]:
            dt = parse_datetime(opts["since"])
            if dt is None:
                raise CommandError(f"--since 형식 오류: {opts['since']}")
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt)
            return dt
        window = timezone.now() - timedelta(days=opts["days"])
        cutoff = parse_datetime(settings.UNTRIAGED_QUEUE_SINCE)
        return max(window, cutoff) if cutoff is not None else window

    def handle(self, *args, **opts):
        from apps.suites.models import JobRunStepStat, TestSuiteJobRun
        from apps.suites.step_parser import record_job_steps

        St = TestSuiteJobRun.Status
        qs = (TestSuiteJobRun.objects
              .filter(status__in=[St.SUCCESS, St.FAILURE, St.ABORTED])
              .annotate(_evt=Coalesce("completed_at", "started_at", "suite_run__started_at")))
        since = self._since(opts)
        if since is not None:
            in_range = Q(_evt__gte=since) | Q(suite_run__started_at__gte=since)
            if not opts["since"]:
                # 기본(--since 미지정): 윈도우 ∪ 컷오프 이후 판정 대기 큐 전부 (합성 스텝 경로 최소화)
                cutoff = parse_datetime(settings.UNTRIAGED_QUEUE_SINCE)
                if cutoff is not None:
                    in_range |= Q(status=St.FAILURE, verdict="", _evt__gte=cutoff)
            qs = qs.filter(in_range)
        if not opts["force"]:
            qs = qs.filter(step_stat__isnull=True)
        qs = qs.order_by("-_evt")
        if opts["limit"]:
            qs = qs[: opts["limit"]]
        ids = list(qs.values_list("pk", flat=True))  # 값만 — console_output 은 건별로 읽는다

        self._log(f"대상 {len(ids)}건 (since={since.isoformat() if since else '전체'}"
                  f"{', force' if opts['force'] else ''})")
        if opts["dry_run"]:
            return

        t0 = time.monotonic()
        done = skipped = nosum = fails = errors = 0
        chunk = max(1, opts["chunk"])
        for i, pk in enumerate(ids, 1):
            try:
                jr = (TestSuiteJobRun.objects.filter(pk=pk)
                      .defer("console_output", "stages_json").first())
                if jr is None:
                    skipped += 1
                    continue
                if not opts["force"] and JobRunStepStat.objects.filter(job_run_id=pk).exists():
                    skipped += 1  # 그 사이 폴링이 채움
                    continue
                stat = self._record_with_retry(record_job_steps, jr)  # 이 Job 1건의 콘솔만 읽는다
                if stat is None:
                    skipped += 1
                    continue
                done += 1
                if not getattr(stat, "had_summary", True):
                    nosum += 1
                if jr.status == St.FAILURE:
                    fails += stat.failed
            except Exception as exc:  # noqa: BLE001 — 건별 격리
                errors += 1
                self._log(f"  실패 job_run={pk}: {exc!r}"[:300], err=True)
            finally:  # continue 경로(건너뜀)에서도 진행 로그가 나가도록
                if i % chunk == 0:
                    self._log(f"  진행 {i}/{len(ids)} (처리 {done} / 건너뜀 {skipped} / "
                              f"요약없음 {nosum} / 오류 {errors})")
        self._log(
            f"완료: 처리 {done} / 건너뜀 {skipped} / 요약없음 {nosum} / 실패 스텝 {fails} / "
            f"오류 {errors} / 소요 {time.monotonic() - t0:.1f}s"
            + (f"  ※ 오류 {errors}건 — 멱등이므로 같은 명령을 재실행하세요." if errors else ""))
