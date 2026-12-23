"""`python manage.py weekly_ai_comment` — Weekly AI 분석 코멘트 생성 (주차 마감 후 ``claude`` CLI).

평소에는 ``sweep_reliability`` → ``weekly_ai.maybe_run_due()`` 가 이 명령을 백그라운드로 띄운다(``--claimed``).
수동 실행 예::

    python manage.py weekly_ai_comment --dry-run                      # 다이제스트 크기·키만 (claude 호출 없음, DB 쓰기 없음)
    python manage.py weekly_ai_comment --kind api --week 2026-12-10   # 지정 주차 생성
    python manage.py weekly_ai_comment --force                        # 이미 ok 인 행 재생성

``WEEKLY_AI_FIRST_WEEK`` 이전·진행 중/미래 주차는 ``--force`` 여도 거부한다(소급 금지). ``--dry-run`` 은 읽기 전용이라 예외.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.dashboard import weekly as wk
from apps.dashboard import weekly_ai as ai
from apps.dashboard.models import WeeklyAiComment as W


class Command(BaseCommand):
    help = "Weekly AI 분석 코멘트 생성 (claude CLI). --dry-run 은 다이제스트 크기·키만 출력."

    def add_arguments(self, parser):
        parser.add_argument("--kind", choices=["api", "ui", "both"], default="both")
        parser.add_argument("--week", help="주차 시작 목요일 YYYY-MM-DD (기본: 방금 끝난 주차)")
        parser.add_argument("--force", action="store_true", help="ok 인 행도 재생성")
        parser.add_argument("--dry-run", action="store_true", help="다이제스트 JSON 크기·키만 출력 (claude 호출·DB 쓰기 없음)")
        parser.add_argument("--claimed", action="store_true",
                            help="(내부용) maybe_run_due 가 이미 행을 점유함 — 점유 단계를 건너뜀")

    def handle(self, *args, **opts):
        now = timezone.now()
        if opts["week"]:
            d = wk.parse_iso_date(opts["week"])
            if d is None:
                raise CommandError("--week 는 YYYY-MM-DD 형식이어야 합니다.")
            week = wk.week_start_of(d)
        else:
            week = ai.last_finished_week(now)
        kinds = ["api", "ui"] if opts["kind"] == "both" else [opts["kind"]]
        failed = False
        for kind in kinds:
            failed |= not self._one(kind, week, now, opts)
        if failed:
            raise CommandError("일부 생성이 실패/거부됨 (위 메시지 참고)")

    def _one(self, kind, week, now, opts) -> bool:
        reason = ai.ineligible_reason(kind, week, now)
        if opts["dry_run"]:
            digest = ai.build_digest(kind, week)
            payload = ai.digest_json(digest)
            self.stdout.write(
                f"[dry-run] {kind} {week} ({digest['week']['label']}): digest {len(payload.encode('utf-8'))} bytes"
                f" (limit {ai.DIGEST_MAX_BYTES}), keys={sorted(digest)}"
                + (f"  [생성 불가: {reason}]" if reason else ""))
            return True
        if reason:
            self.stderr.write(f"{kind} {week}: 거부 — {reason}")
            return False
        if opts["claimed"]:
            if not W.objects.filter(kind=kind, week_start=week, status=W.Status.RUNNING).exists():
                self.stderr.write(f"{kind} {week}: 점유된 running 행이 없음")
                return False
        elif ai.claim(kind, week, now, manual=True, force=opts["force"]) is None:
            self.stderr.write(f"{kind} {week}: 이미 완료됐거나 다른 프로세스가 생성 중 (재생성은 --force)")
            return False
        row = ai.generate(kind, week)
        if row.status == W.Status.OK:
            self.stdout.write(f"{kind} {week}: ok ({len(row.body)}자, digest {row.digest_bytes}B)")
            return True
        self.stderr.write(f"{kind} {week}: failed — {row.error}")
        return False
