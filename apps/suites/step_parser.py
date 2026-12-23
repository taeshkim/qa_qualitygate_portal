"""Jenkins Job 콘솔 요약 블록 → 스텝(케이스) 단위 결과 파싱/기록.

콘솔 끝의 마지막 "테스트 결과 요약" 블록::

    테스트 결과 요약 (실패)
      ✓ PASS - 회원가입 페이지 방문 (로깅)  → https://...
      ✗ FAIL - 개인회원 회원가입  → https://bff-general.dev.albamon.com/member/users/sign-up
      ⊘ BLOCKED(선행실패) - 이력서 기본번호 조회 (신규 확인)

- ✗ FAIL = 실패 스텝(판정 대상) / ⊘ BLOCKED = 선행 실패로 실행 제외(실패로 세지 않음) / ✓ PASS = 통과.
- 줄 앞에 로그 섞임 잡음(`21  ✓ PASS`, `f  ⊘ BLOCKED`)이 붙을 수 있어 앞쪽 ``[0-9a-z]*\\s*`` 허용.
- 같은 스텝명이 중복될 수 있으므로 식별자는 **요약 블록 안 FAIL 등장 순번 seq(0부터)**.

``parse_step_summary`` 는 순수 함수, ``record_job_steps`` 가 DB(``JobRunStepStat`` /
``JobRunFailedStep``)에 멱등 기록한다. 호출 지점: Jenkins 폴링 완료 처리(apps/suites/views.py
``_poll_run_status``) 및 백필 명령(``manage.py backfill_job_steps``).
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

SUMMARY_MARKER = "테스트 결과 요약"
SYNTHETIC_PREFIX = "(Job 실행 실패) "

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# [잡음] [기호] PASS|FAIL|BLOCKED[(사유)] - 이름 [→ url]
#  - 기호: ✓/✗/⊘ 뿐 아니라 variation selector 가 붙은 변형(`✗️` = ✗ + U+FE0F)도 허용 — 기호(비단어·비공백) 최대 3자.
#  - 구분자: 하이픈(-) 외에 en-dash(–)/em-dash(—) 변형(`FAIL – x`) 허용.
_LINE_RE = re.compile(
    r"^[0-9a-zA-Z]*\s*(?:[^\w\s]\s*){0,3}(?P<kind>PASS|FAIL|BLOCKED)(?:\([^)]*\))?"
    r"\s+[-\u2013\u2014]\s+(?P<rest>.*?)\s*$"
)


def synthetic_step_name(current_stage) -> str:
    """요약 블록이 없는 실패 Job 의 합성 실패 스텝 이름."""
    return f"{SYNTHETIC_PREFIX}{(current_stage or '').strip() or '알 수 없음'}"[:500]


def parse_step_summary(text):
    """콘솔 텍스트 → ``{"passed","failed","blocked","fails":[{"seq","name","url"}]}`` (요약 블록 없으면 None)."""
    if not text:
        return None
    idx = text.rfind(SUMMARY_MARKER)
    if idx < 0:
        return None
    block = text[idx + len(SUMMARY_MARKER):]
    out = {"passed": 0, "failed": 0, "blocked": 0, "fails": []}
    for raw in block.splitlines():
        line = _ANSI_RE.sub("", raw).replace("\r", "")
        m = _LINE_RE.match(line)
        if not m:
            continue
        kind = m.group("kind")
        if kind == "PASS":
            out["passed"] += 1
        elif kind == "BLOCKED":
            out["blocked"] += 1
        else:
            name, _, url = m.group("rest").partition("→")
            out["fails"].append({
                "seq": out["failed"],
                "name": name.strip()[:500],
                "url": url.strip()[:1000],
            })
            out["failed"] += 1
    return out


def record_job_steps(job_run, console=None):
    """Job Run 의 콘솔을 파싱해 ``JobRunStepStat`` / ``JobRunFailedStep`` 에 멱등 기록한다.

    - terminal(success/failure/aborted) 아니면 None. console 이 None 이면 DB 에서 그 Job 것만 읽는다.
    - 통계는 항상 update_or_create. 요약 블록이 없으면 Job 1건으로 환산(success→passed=1,
      failure→failed=1(합성 스텝), aborted→0) — 반환 stat 에 ``had_summary`` 속성(bool) 부여.
    - 실패 스텝 행은 **status=failure 에서만**: FAIL 줄마다 seq 기준 get_or_create(**기존 verdict
      보존**), FAIL 줄이 없으면 합성 스텝 1건(seq=0). 재파싱으로 줄어든 seq 는 **미판정 행만** 삭제.
      success/aborted 는 stat 만(남아 있는 미판정 행은 정리).
    - 이미 Job 단위로 판정된 Job(Slack/포털) 이면 새 행이 그 verdict/판정자/시각을 승계.
    """
    from django.db import transaction

    from .models import JobRunFailedStep, JobRunStepStat, TestSuiteJobRun

    St = TestSuiteJobRun.Status
    if job_run.status not in (St.SUCCESS, St.FAILURE, St.ABORTED):
        return None
    if console is None:
        console = (TestSuiteJobRun.objects.filter(pk=job_run.pk)
                   .values_list("console_output", flat=True).first()) or ""

    parsed = parse_step_summary(console)
    had_summary = parsed is not None
    is_failure = job_run.status == St.FAILURE

    if had_summary:
        stat_vals = {"passed": parsed["passed"], "failed": parsed["failed"],
                     "blocked": parsed["blocked"]}
        fails = parsed["fails"]
    else:
        stat_vals = {"passed": 1 if job_run.status == St.SUCCESS else 0,
                     "failed": 1 if is_failure else 0, "blocked": 0}
        fails = []
    if is_failure and not fails:
        cur = (TestSuiteJobRun.objects.filter(pk=job_run.pk)
               .values_list("current_stage", flat=True).first()
               if not job_run.current_stage else job_run.current_stage)
        fails = [{"seq": 0, "name": synthetic_step_name(cur), "url": ""}]
        stat_vals["failed"] = 1  # 합성 스텝 1건

    with transaction.atomic():
        stat, _ = JobRunStepStat.objects.update_or_create(
            job_run_id=job_run.pk, defaults=stat_vals)
        existing = {r.seq: r for r in JobRunFailedStep.objects.filter(job_run_id=job_run.pk)}
        if is_failure:
            by_seq = {f["seq"]: f for f in fails}
            job_v = (TestSuiteJobRun.objects.filter(pk=job_run.pk)
                     .values_list("verdict", "triaged_by_id", "triaged_at").first()
                     ) or ("", None, None)
            new_rows = []
            for seq, f in by_seq.items():
                row = existing.get(seq)
                if row is None:
                    new_rows.append(JobRunFailedStep(
                        job_run_id=job_run.pk, seq=seq, name=f["name"], url=f["url"],
                        verdict=job_v[0] or "",
                        triaged_by_id=job_v[1] if job_v[0] else None,
                        triaged_at=job_v[2] if job_v[0] else None))
                elif (row.name, row.url) != (f["name"], f["url"]):
                    JobRunFailedStep.objects.filter(pk=row.pk).update(name=f["name"], url=f["url"])
            if new_rows:
                JobRunFailedStep.objects.bulk_create(new_rows, ignore_conflicts=True)
            stale = [r.pk for s, r in existing.items() if s not in by_seq and not r.verdict]
        else:
            stale = [r.pk for r in existing.values() if not r.verdict]
        if stale:
            JobRunFailedStep.objects.filter(pk__in=stale).delete()
            job_run.sync_verdict_from_steps()
    stat.had_summary = had_summary
    return stat


def record_job_steps_safe(job_run, console=None):
    """``record_job_steps`` — 예외는 삼키고 로그만(폴링/종결 흐름을 깨뜨리지 않기 위함)."""
    try:
        return record_job_steps(job_run, console)
    except Exception:  # noqa: BLE001
        logger.exception("record_job_steps 실패 (job_run=%s)", getattr(job_run, "pk", "?"))
        return None
