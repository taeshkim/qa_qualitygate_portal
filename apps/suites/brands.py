"""서비스(브랜드) 구분 — TAP Suite 이름 앞글자(``jk-…``/``am-…``)로 식별.

UI 판정 대기 큐·대시보드 카드의 브랜드별 집계에 쓴다. 새 브랜드(예: 게임잡 ``gj``)는 ``BRANDS``
에 한 줄 추가하면 된다. 접두사가 ``BRANDS`` 에 없는 Suite 는 ``ETC`` ("기타")로 묶는다.
"""
import re

# (접두사, 표시 이름, 대기 0건이어도 탭 노출 여부)
BRANDS = [
    ("jk", "잡코리아", True),
    ("am", "알바몬", True),
    ("gj", "게임잡", False),
]
ETC = "etc"
ETC_LABEL = "기타"

_LABELS = {k: label for k, label, _ in BRANDS}
_LABELS[ETC] = ETC_LABEL
_PREFIX_RE = re.compile(r"^([A-Za-z0-9]+)[-_]")


def brand_of(suite_name):
    """Suite 이름 → 브랜드 키(``jk``/``am``/``gj``…, 모르면 ``etc``)."""
    m = _PREFIX_RE.match(suite_name or "")
    key = m.group(1).lower() if m else ""
    return key if key in _LABELS and key != ETC else ETC


def brand_label(key):
    return _LABELS.get(key, ETC_LABEL)


def valid_brand(key):
    """GET/POST 로 온 값 검증 — 알려진 키면 그대로, 아니면 ``""``(전체)."""
    return key if key in _LABELS else ""


def brand_tabs(counts, selected=""):
    """탭 목록 ``[{key,label,count,active}]`` — 전체 + (상시 노출 브랜드 또는 대기>0 브랜드) + 기타(대기>0)."""
    tabs = [{"key": "", "label": "전체", "count": sum(counts.values())}]
    for key, label, always in BRANDS:
        if always or counts.get(key):
            tabs.append({"key": key, "label": label, "count": counts.get(key, 0)})
    if counts.get(ETC):
        tabs.append({"key": ETC, "label": ETC_LABEL, "count": counts[ETC]})
    for t in tabs:
        t["active"] = t["key"] == selected
    return tabs


# ── 환경(DEV/STG/PRD) — Suite 이름의 ``-dev``/``-stg``/``-prd`` 토큰으로 식별 ──
ENVS = [("dev", "DEV"), ("stg", "STG"), ("prd", "PRD")]
ENV_ETC = "etc"          # 이름에서 환경을 못 찾은 Suite(집계 누락 방지용 «기타»)
_ENV_LABELS = dict(ENVS)
_ENV_LABELS[ENV_ETC] = "기타"
_ENV_RE = re.compile(r"(?<![a-z0-9])(dev|stg|prd)(?![a-z])")


def env_of(suite_name):
    """Suite 이름 → 환경 키(``dev``/``stg``/``prd``, 못 찾으면 ``etc``)."""
    m = _ENV_RE.search((suite_name or "").lower())
    return m.group(1) if m else ENV_ETC


def valid_env(key):
    """GET 값 검증 — 알려진 환경 키면 그대로, 아니면 ``""``(전체)."""
    return key if key in _ENV_LABELS else ""


def env_label(key):
    return _ENV_LABELS.get(key, "")
