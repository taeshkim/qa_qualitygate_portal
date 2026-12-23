"""UI/UX P2 공통 영역 — 신규 공통 컴포넌트 클래스·WCAG AA 대비(계산)·최소 글자 크기·base.html 인라인 style 정리.

CSS 를 파싱해 **실제 style.css 의 토큰/규칙 값**으로 대비비를 계산한다(하드코딩 복사본이 아님).
"""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

CSS = Path(settings.BASE_DIR, "static/css/style.css").read_text(encoding="utf-8")
BASE_HTML = Path(settings.BASE_DIR, "templates/base.html").read_text(encoding="utf-8")


# ── 색 / 대비 유틸 ─────────────────────────────────────────────
def _rgb(color: str):
    c = color.strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _lin(v: float) -> float:
    v /= 255
    return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4


def luminance(color: str) -> float:
    r, g, b = _rgb(color)
    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def contrast(fg: str, bg: str) -> float:
    a, b = luminance(fg), luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def blend(rgba: str, under: str) -> str:
    """rgba(r,g,b,a) 를 under(#hex) 위에 합성한 #hex."""
    m = re.match(r"rgba\(\s*(\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\)", rgba.strip())
    r, g, b, a = int(m[1]), int(m[2]), int(m[3]), float(m[4])
    ur, ug, ub = _rgb(under)
    return "#%02x%02x%02x" % (round(r * a + ur * (1 - a)), round(g * a + ug * (1 - a)), round(b * a + ub * (1 - a)))


# ── CSS 파싱 ────────────────────────────────────────────────
def _block(selector_regex: str) -> str:
    m = re.search(r"(?m)^" + selector_regex + r"\s*\{([^}]*)\}", CSS)
    assert m, f"CSS 블록 없음: {selector_regex}"
    return m.group(1)


ROOT = _block(r":root")
DARK = _block(r'\[data-theme="dark"\]')


def _tokens(block: str) -> dict:
    return {m[1]: m[2].strip() for m in re.finditer(r"(--[\w-]+)\s*:\s*([^;]+);", block)}


LIGHT_TOK = _tokens(ROOT)
DARK_TOK = {**LIGHT_TOK, **_tokens(DARK)}


def tok(theme: str, name: str) -> str:
    v = (DARK_TOK if theme == "dark" else LIGHT_TOK)[name]
    return re.sub(r"\s*/\*.*", "", v).strip()


def decl(selector: str, prop: str) -> str:
    """`selector { ... }`(줄 시작) 블록의 prop 값. 한 줄/여러 줄 모두."""
    block = _block(re.escape(selector))
    m = re.search(r"(?:^|[;\s])" + re.escape(prop) + r"\s*:\s*([^;]+?)\s*(?:;|$)", block)
    assert m, f"{selector} 에 {prop} 없음"
    return re.sub(r"\s*/\*.*?\*/", "", m.group(1)).strip()


def resolve(theme: str, value: str, under: str | None = None) -> str:
    """var(--x) / #hex / rgba() → #hex (rgba 는 under 위 합성)."""
    value = value.strip()
    m = re.match(r"var\((--[\w-]+)", value)
    if m:
        return resolve(theme, tok(theme, m[1]), under)
    if value.startswith("rgba"):
        return blend(value, under)
    return value


class NewComponentClassTests(SimpleTestCase):
    def test_new_classes_defined(self):
        for sel in (".empty-state", ".empty-state-icon", ".empty-state-title", ".empty-state-hint",
                    ".loading-indicator", ".poll-error", ".sr-only"):
            self.assertRegex(CSS, r"(?m)^" + re.escape(sel) + r"\s*\{", sel)

    def test_loading_indicator_hidden_by_default_and_shown_on_htmx_request(self):
        self.assertEqual(decl(".loading-indicator", "display"), "none")
        self.assertIn(".htmx-request .loading-indicator", CSS)
        self.assertIn(".htmx-request.loading-indicator", CSS)
        self.assertRegex(CSS, r"\.htmx-request\.loading-indicator\s*\{\s*display:\s*inline-flex")

    def test_loading_spinner_stops_for_reduced_motion(self):
        m = re.search(r"@media \(prefers-reduced-motion: reduce\) \{\s*\.loading-indicator::before \{ animation: none; \}", CSS)
        self.assertIsNotNone(m)

    def test_poll_error_has_icon_and_respects_hidden(self):
        self.assertIn(".poll-error::before", CSS)
        self.assertIn(".poll-error[hidden]", CSS)

    def test_empty_state_and_poll_error_text_contrast(self):
        for theme in ("light", "dark"):
            for bg_tok in ("--surface", "--bg"):
                bg = resolve(theme, tok(theme, bg_tok))
                self.assertGreaterEqual(contrast(resolve(theme, tok(theme, "--text-muted")), bg), 4.8, (theme, bg_tok))
            warn_bg = tok(theme, "--warn-bg")
            under = resolve(theme, tok(theme, "--surface"))
            wb = resolve(theme, warn_bg, under)
            self.assertGreaterEqual(contrast(resolve(theme, tok(theme, "--warn-text")), wb), 4.8, theme)


# (라벨, theme, fg, bg, 최소) — fg/bg 는 var()/#hex/rgba. rgba 는 UNDER[theme] 위에 합성.
UNDER = {"light": "#ffffff", "dark": "#131d31"}           # 카드(--surface)
PAGE_BG = {"light": "#ebeff9", "dark": "#0a111e"}          # 오로라 배경 최암부 (라이트 #ebeff9)


def _pairs():
    out = []
    for th in ("light", "dark"):
        T = lambda n, th=th: tok(th, n)  # noqa: E731
        # 본문/보조 텍스트
        for surf in ("--surface", "--surface-2", "--bg", "--gray-100"):
            out.append((f"text-muted on {surf}", th, "var(--text-muted)", f"var({surf})", 4.8))
            out.append((f"gray-500 on {surf}", th, "var(--gray-500)", f"var({surf})", 4.8))
        out.append(("gray-500 on 오로라 최암부", th, "var(--gray-500)", PAGE_BG[th], 4.5))
        out.append(("gray-600 table th on gray-50", th, "var(--gray-600)", "var(--gray-50)", 4.8))
        out.append(("text on surface", th, "var(--text)", "var(--surface)", 7.0))
        # 의미색 텍스트
        for name in ("--success-text", "--warning-text", "--danger-text", "--primary-text"):
            out.append((f"{name} on surface", th, f"var({name})", "var(--surface)", 4.5))
            out.append((f"{name} on bg", th, f"var({name})", "var(--bg)", 4.5))
        # 버튼
        out.append(("btn-primary", th, "#ffffff", "var(--btn-primary-bg)", 4.5))
        out.append(("btn-primary hover", th, "#ffffff", "var(--btn-primary-hover)", 4.5))
        out.append(("btn-danger", th, "#ffffff", "var(--btn-danger-bg)", 4.5))
        out.append(("btn-secondary", th, decl(".btn-secondary", "color"), decl(".btn-secondary", "background"), 4.5))
        # 환경 배지(흰 글씨)
        for e in ("--env-dev", "--env-stg", "--env-prd"):
            out.append((f"env-badge {e}", th, "#ffffff", f"var({e})", 4.5))
        # 사이드바(두 테마 공통 다크)
        out.append(("sidebar-text on sidebar-bg", th, "var(--sidebar-text)", "var(--sidebar-bg)", 4.8))
        out.append(("user-info/logout on sidebar", th, decl(".user-info", "color"), "var(--sidebar-bg)", 4.8))
        out.append(("logout hover on sidebar", th, decl(".logout-link:hover", "color"), "var(--sidebar-bg)", 4.5))
        out.append(("role-badge", th, decl(".role-badge", "color"), decl(".role-badge", "background"), 4.5))
        out.append(("sidebar active", th, "var(--sidebar-text-active)", "var(--sidebar-hover-bg)", 4.5))
        # 알림/경고 박스
        out.append(("warn-text on warn-bg", th, "var(--warn-text)", "var(--warn-bg)", 4.5))
        out.append(("info-text on info-bg", th, "var(--info-text)", "var(--info-bg)", 4.5))
    # 라이트 배지(리터럴)
    for cls in (".status-pass", ".status-fail", ".status-running", ".status-queued", ".status-na"):
        out.append((cls, "light", decl(cls, "color"), decl(cls, "background"), 4.5))
    out.append((".status-pending", "light", decl(".status-pending", "color"), "#ffffff", 4.5))
    out.append((".status-done", "light", decl(".status-done", "color"), decl(".status-done", "background"), 4.5))
    for cls in (".category-bug", ".category-environment", ".category-flaky", ".category-configuration"):
        m = re.search(r"(?m)^" + re.escape(cls) + r"\s*\{\s*background:\s*(#\w+);\s*color:\s*(#\w+);", CSS)
        out.append((cls, "light", m[2], m[1], 4.5))
    # 다크 배지(rgba 합성)
    for cls in (".status-pass", ".status-fail", ".status-running", ".status-queued", ".status-done"):
        pre = r'\[data-theme="dark"\] ' + re.escape(cls)
        out.append(("dark " + cls, "dark", decl('[data-theme="dark"] ' + cls, "color"), decl('[data-theme="dark"] ' + cls, "background"), 4.5))
    out.append(("dark .status-pending", "dark", decl('[data-theme="dark"] .status-pending', "color"), "var(--surface)", 4.5))
    # 번호 원(흰 숫자)
    for i, col in enumerate(("#2563eb", "#7c3aed", "#c2410c"), 1):
        sel = f".qg-section:nth-of-type({i}) .qg-section-title::before"
        out.append((f"section circle {i}", "light", "#ffffff", decl(sel, "background"), 4.5))
        self_col = decl(f".qg-section:nth-of-type({i}) .qg-step:not(.qg-step-active):not(.qg-step-done):not(.qg-step-fail) .qg-step-number", "background")
        out.append((f"step number {i}", "light", "#ffffff", self_col, 4.5))
    out.append(("step number idle", "light", "#ffffff", decl(".qg-step-number", "background"), 4.5))
    out.append(("step number done", "light", "#ffffff", decl(".qg-step-done .qg-step-number", "background"), 4.5))
    out.append(("step number active", "light", decl(".qg-step-active .qg-step-number", "color"), "var(--warning)", 4.5))
    out.append(("step number fail", "light", "#ffffff", "var(--danger)", 4.5))
    out.append(("step number idle (dark)", "dark", "#ffffff", "var(--gray-300)", 4.5))
    for c, bg in (("done", "--success"), ("active", "--warning"), ("fail", "--danger")):
        out.append((f"step number {c} (dark)", "dark", "#0a111e", f"var({bg})", 4.5))
    # 큰 글씨(24px bold) 그라데이션 타이틀 — 양 끝색 3:1
    out.append(("h1 gradient start", "light", "#4f46e5", PAGE_BG["light"], 3.0))
    out.append(("h1 gradient end", "light", "#0e7490", PAGE_BG["light"], 3.0))
    out.append(("h1 gradient start", "dark", "#818cf8", PAGE_BG["dark"], 3.0))
    out.append(("h1 gradient end", "dark", "#22d3ee", PAGE_BG["dark"], 3.0))
    # base.html 클래스(진단 버튼)
    out.append(("OS 알림 테스트 버튼", "light", "#ffffff", "#2563eb", 4.5))
    out.append(("? 도움말 버튼 light", "light", "#2563eb", "var(--surface)", 4.5))
    out.append(("? 도움말 버튼 dark", "dark", "#60a5fa", "var(--surface)", 4.5))
    return out


class ContrastAATests(SimpleTestCase):
    def test_pairs_meet_wcag_aa(self):
        failures = []
        for label, theme, fg, bg, minimum in _pairs():
            under = UNDER[theme]
            bg_hex = resolve(theme, bg, under)
            fg_hex = resolve(theme, fg, bg_hex)
            ratio = contrast(fg_hex, bg_hex)
            if ratio < minimum:
                failures.append(f"{theme} {label}: {fg_hex} on {bg_hex} = {ratio:.2f} < {minimum}")
        self.assertEqual(failures, [], "\n".join(failures))

    def test_contrast_util_sanity(self):
        self.assertAlmostEqual(contrast("#000000", "#ffffff"), 21.0, places=1)
        self.assertAlmostEqual(contrast("#777777", "#ffffff"), 4.48, places=1)

    def test_muted_token_has_margin_over_boundary(self):
        # 구 #6b7280 은 --bg 위 4.51:1(경계) — 보정 후 여유 ≥ 4.8
        self.assertGreaterEqual(contrast(tok("light", "--text-muted"), tok("light", "--bg")), 4.8)
        self.assertGreaterEqual(contrast(tok("light", "--gray-500"), tok("light", "--gray-100")), 4.8)

    def test_old_failing_colors_not_used_for_text(self):
        # 옅은 gray-400 을 글자색으로 쓰던 규칙이 남아 있지 않다
        for sel in (".metric-sub", ".select-item-meta"):
            self.assertNotIn("gray-400", decl(sel, "color"), sel)
        self.assertNotIn("gray-700", decl(".role-badge", "background"))


class FontSizeTests(SimpleTestCase):
    # 허용: Font Awesome 글리프를 그리는 8px 단계 점 ::after(role=img·aria-label 이 의미 전달, 장식)
    ALLOWED = {"8px"}

    def test_no_text_smaller_than_13px(self):
        bad = []
        for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", CSS):
            for f in re.finditer(r"font-size:\s*([\d.]+)(rem|px)", m.group(2)):
                px = float(f.group(1)) * (16 if f.group(2) == "rem" else 1)
                if px < 13 and f.group(0).split(":")[1].strip() not in self.ALLOWED:
                    bad.append(f"{' '.join(m.group(1).split())[-60:]} → {f.group(0)}")
        self.assertEqual(bad, [])

    def test_badges_at_least_13px(self):
        for sel in (".status-badge", ".env-badge", ".stage-current", ".qg-section-count", ".category-badge", ".role-badge"):
            v = decl(sel, "font-size")
            self.assertRegex(v, r"^0\.(8125|85|9)rem$|^[1-9]", f"{sel} {v}")


class BaseTemplateTests(SimpleTestCase):
    def test_css_cache_token_bumped(self):
        self.assertIn("style.css' %}?v=20261222a", BASE_HTML)
        self.assertNotIn("?v=20261221b", BASE_HTML)

    def test_inline_styles_only_for_js_toggled_display(self):
        inline = re.findall(r'style="([^"]*)"', BASE_HTML)
        # JS(qg_notify.js / onclick)가 style.display 로 토글하는 3곳만 인라인 유지
        self.assertEqual(sorted(inline), ["display:none"] * 3, inline)

    def test_moved_classes_exist_in_css(self):
        for cls in ("sidebar-brand", "nav-admin-sep", "sidebar-footer-btn", "qg-notify-banner", "qg-notify-banner-row",
                    "qg-notify-banner-main", "qg-notify-hint", "qg-notify-actions", "qg-notify-test-btn",
                    "qg-notify-help-btn", "qg-guide-title", "qg-guide-lead", "qg-guide-os", "qg-guide-note",
                    "qg-guide-close-row", "qg-guide-close"):
            self.assertIn(cls, BASE_HTML, cls)
            self.assertRegex(CSS, r"\." + re.escape(cls) + r"[\s,{:]", cls)
        for ident in ("#qg-toast-container", "#qg-global-notify-test", "#qg-notify-guide", "#qg-diag-result"):
            self.assertIn(ident, CSS)

    def test_responsive_overrides_come_after_base_rules(self):
        # 모바일 재배치(@media)가 인라인이 아니라 CSS 라 이기려면 base 규칙이 앞에 있어야 한다
        self.assertLess(CSS.index("#qg-toast-container {\n    position: fixed"), CSS.index("Responsive — 태블릿/모바일"))
        self.assertLess(CSS.index("#qg-global-notify-test {\n    position: fixed"), CSS.index("Responsive — 태블릿/모바일"))

    def test_toggled_elements_keep_ids_used_by_js(self):
        for ident in ('id="qg-notify-banner"', 'id="qg-notify-banner-text"', 'id="qg-notify-guide"', 'id="qg-diag-result"',
                      'id="notify-toggle-btn"', 'id="theme-toggle-btn"', 'id="qg-toast-container"'):
            self.assertIn(ident, BASE_HTML)
