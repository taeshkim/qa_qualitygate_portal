"""Weekly AI 코멘트 — 서비스(JK/AM/GJ/기타)별 장애 대비·Skip 비교용 다이제스트 + 프롬프트 지침.

다이제스트의 ``services`` 는 화면의 브랜드 블록과 **같은 집계**(``weekly_table(..., brand=)``)를 쓴다. 픽스처·시계 mock 은
``tests_weekly_env_ai`` 의 ``_AiBase``(주차 12/10~12/16, 다이제스트 기준일 12/20)를 재사용한다.
"""
import json

from apps.dashboard import weekly_ai as ai
from apps.suites.models import JobRunFailedStep, TapCaseTriage

from .tests_weekly_env_ai import FRI, THU, THU_FIRST, _AiBase
from datetime import date


class _Fx(_AiBase):
    TODAY = date(2026, 12, 20)

    def digest(self, kind="api"):
        return ai.build_digest(kind, THU_FIRST, self.TODAY)

    def svc(self, kind="api"):
        return {s["service"]: s for s in self.digest(kind)["services"]}

    def act(self, jr, seq, action):
        JobRunFailedStep.objects.filter(job_run=jr, seq=seq).update(action=action)


class ServiceBlockTests(_Fx):
    def setUp(self):
        super().setUp()
        # JK: 실행 20 = 통과 15 + 장애 3 + Skip 2 / AM: 실행 105 = 통과 100 + 장애 1 + Skip 4 / GJ: 통과만 10
        self.jk = self.api_job("jk-api-dev", THU, passed=15, failed=5,
                               steps=[("a", "failure", ""), ("b", "failure", ""), ("c", "", ""), ("d", "skip", "env down"), ("e", "skip", "env down")])
        self.api_job("am-api-prd", FRI, passed=100, failed=5,
                     steps=[("x", "failure", ""), ("s1", "skip", "계정 만료"), ("s2", "skip", "계정 만료"),
                            ("s3", "skip", "계정 만료"), ("s4", "skip", "셀렉터 변경")])
        self.api_job("gj-api-prd", FRI, status="success", passed=10, failed=0)
        self.act(self.jk, 3, "환경 복구")      # d 만 조치 기재, e 는 미기재

    def test_service_totals_and_rates(self):
        s = self.svc()
        self.assertEqual(set(s), {"JK 잡코리아", "AM 알바몬", "GJ 게임잡"})
        jk = s["JK 잡코리아"]
        self.assertEqual((jk["failure"], jk["skip"], jk["executed"]), (3, 2, 20))
        self.assertEqual(jk["failure_rate_pct"], 15.0)
        self.assertEqual(jk["skip_rate_pct"], 10.0)
        am = s["AM 알바몬"]
        self.assertEqual((am["failure"], am["skip"], am["executed"]), (1, 4, 105))
        self.assertEqual(am["failure_rate_pct"], 0.952)
        gj = s["GJ 게임잡"]
        self.assertEqual((gj["failure"], gj["skip"], gj["executed"], gj["failure_rate_pct"]), (0, 0, 10, 0.0))

    def test_service_sum_equals_overall(self):
        d = self.digest()
        for key in ("failure", "skip", "executed"):
            self.assertEqual(sum(s[key] for s in d["services"]), d["total"][key], key)

    def test_env_breakdown_per_service(self):
        s = self.svc()
        self.assertEqual([(e["env"], e["failure"], e["skip"], e["executed"]) for e in s["JK 잡코리아"]["envs"]],
                         [("DEV", 3, 2, 20)])
        self.assertEqual([e["env"] for e in s["AM 알바몬"]["envs"]], ["PRD"])

    def test_skip_causes_pair_reason_and_action_with_unrecorded_marker(self):
        c = {(x["reason"], x["action"]): x["count"] for x in self.svc()["JK 잡코리아"]["skip_causes"]}
        self.assertEqual(c, {("env down", "환경 복구"): 1, ("env down", "(조치 미기재)"): 1})
        am = self.svc()["AM 알바몬"]["skip_causes"]
        self.assertEqual((am[0]["reason"], am[0]["count"]), ("계정 만료", 3))     # 건수 내림차순
        self.assertTrue(all(x["action"] == "(조치 미기재)" for x in am))

    def test_services_without_data_are_omitted(self):
        self.assertNotIn("기타", self.svc())

    def test_forbidden_keys_and_size_limit(self):
        d = self.digest()
        keys = set()

        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    keys.add(k.lower())
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(d)
        self.assertFalse(keys & set(ai.FORBIDDEN_DIGEST_KEYS), keys & set(ai.FORBIDDEN_DIGEST_KEYS))
        self.assertLessEqual(len(ai.digest_json(d).encode()), ai.DIGEST_MAX_BYTES)

    def test_action_text_is_masked(self):
        jr = self.api_job("jk-api-stg_103", THU, passed=1, failed=1, steps=[("m", "skip", "r")])
        self.act(jr, 0, "계정 qa_tester01 로 로그인 https://jenkins.example/x 후 재실행")
        txt = json.dumps(self.digest(), ensure_ascii=False)
        self.assertNotIn("qa_tester01", txt)
        self.assertNotIn("jenkins.example", txt)


class FailureReasonInDigestTests(_Fx):
    def test_failure_reasons_listed_per_service_only_when_present(self):
        jr = self.api_job("am-api-dev", THU, passed=1, failed=2, steps=[("f1", "failure", "결제 API 500 응답"), ("f2", "failure", "")])
        JobRunFailedStep.objects.filter(job_run=jr, seq=0).update(reason="결제 API 500 응답")
        s = self.svc()
        self.assertEqual(s["AM 알바몬"]["failure_reasons"], [{"reason": "결제 api 500 응답", "count": 1}])

    def test_no_failure_reasons_key_for_legacy_failures(self):
        self.api_job("am-api-dev", THU, passed=1, failed=1, steps=[("f", "failure", "")])
        self.assertNotIn("failure_reasons", self.svc()["AM 알바몬"])


class UiServiceTests(_Fx):
    def test_ui_services_from_tap_triage(self):
        run = self.ui_run("jk-ui-dev", THU, passed=4, failed=3, skip=2)   # 장애 1, Skip 2
        TapCaseTriage.objects.filter(run=run, case_id=1001).update(reason="리다이렉트 반복", action="환경 점검")
        TapCaseTriage.objects.filter(run=run, case_id=1002).update(reason="리다이렉트 반복")
        self.ui_run("am-ui-dev", THU, passed=10, failed=0)
        s = self.svc("ui")
        jk = s["JK 잡코리아"]
        self.assertEqual((jk["failure"], jk["skip"], jk["executed"]), (1, 2, 7))
        c = {(x["reason"], x["action"]): x["count"] for x in jk["skip_causes"]}
        self.assertEqual(c, {("리다이렉트 반복", "환경 점검"): 1, ("리다이렉트 반복", "(조치 미기재)"): 1})
        self.assertEqual(s["AM 알바몬"]["failure_rate_pct"], 0.0)


class TrimServicesTests(_Fx):
    def test_nested_lists_trimmed_to_fit(self):
        d = {"kind": "api", "failure_targets": [], "skip_reasons": [], "suites": [], "environments": [],
             "services": [{"service": "JK", "skip_causes": [{"reason": "r" * 100, "action": "a" * 100, "count": i} for i in range(200)]}]}
        out = ai._trim_to_size(d)
        self.assertLessEqual(len(ai.digest_json(out).encode()), ai.DIGEST_MAX_BYTES)
        self.assertTrue(out["truncated"])
        self.assertTrue(out["services"][0]["skip_causes"])       # 앞쪽(상위)은 남는다


class PromptInstructionTests(_Fx):
    def test_prompt_pins_service_comparison_and_skip_followup(self):
        p = ai.SYSTEM_PROMPT
        for needle in ("서비스별 장애 대비", "failure_rate_pct", "상대적으로 안정적 추정", "추정",
                       "서비스별 Skip", "테스트 자동화 엔지니어링", "F/U", "skip_rate_pct", "skip_causes",
                       "조치 미기재", "안정성 검증", "보완", "지어내지"):
            self.assertIn(needle, p, needle)

    def test_definition_mentions_services_and_skip_owner(self):
        self.assertIn("테스트 자동화 엔지니어링 F/U", ai.DEFINITION)
        self.assertIn("failure_rate_pct", ai.DEFINITION)
