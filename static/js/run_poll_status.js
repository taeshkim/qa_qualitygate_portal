/* Run 상세(Suite Run · QG Run) 폴링 상태줄 — htmx 5초 폴링의 갱신 시각·오류·진행 표시.
 *
 * 마크업 계약(templates/suites/run_detail.html, templates/qualitygates/run_detail.html):
 *   #run-pollbar[data-target="run-status"]
 *     #run-poll-time      마지막 갱신 시각 텍스트(aria-live=polite — 이 시각만 낭독, 목록 전체는 낭독 금지)
 *     #run-poll-mode      «자동 갱신 중(5초)» / «완료 — 자동 갱신 중지»
 *     #run-poll-loading   요청 중 «갱신 중…» (.loading-indicator)
 *   #run-poll-error       갱신 실패 배너 (.poll-error, role=alert)
 *   #run-status 안 프래그먼트의 #run-meta[data-fetched-at][data-polling] — 시각·폴링 지속 여부 마커
 *
 * 실패(응답 오류·네트워크·timeout·200 이지만 로그인 페이지 등 마커 없는 응답)는 목록을 덮어쓰지 않고
 * 배너만 띄운다. 다음 성공 swap 에서 배너가 사라진다. 표시 토글은 [hidden] 이 아니라 inline display 로 한다
 * (.loading-indicator/.poll-error 가 display 를 지정해도 숨김이 유지되도록).
 */
(function () {
    'use strict';
    var bar = document.getElementById('run-pollbar');
    if (!bar) return;
    var live = document.getElementById(bar.getAttribute('data-target') || 'run-status');
    var timeEl = document.getElementById('run-poll-time');
    var modeEl = document.getElementById('run-poll-mode');
    var loadEl = document.getElementById('run-poll-loading');
    var errEl = document.getElementById('run-poll-error');
    if (!live || !timeEl) return;

    var lastOk = (timeEl.getAttribute('data-time') || '').trim();
    var failing = false;

    var stopped = false;           // 종료 상태 — htmx 의 every 5s 타이머는 속성을 지워도 멈추지 않으므로 요청 자체를 취소한다
    var focusKey = null;           // swap 으로 재생성되는 요소(실패만 보기 토글 등)의 포커스 복원용

    // disp: 표시할 때의 display 값. '' 로 두면 인라인이 지워져 CSS(.loading-indicator{display:none})가 이기므로
    // 기본 숨김 CSS 를 가진 요소는 명시 값('inline-flex')을 준다.
    function show(el, on, disp) { if (el) el.style.display = on ? (disp || '') : 'none'; }

    function setMode(polling) {
        if (modeEl) {
            modeEl.textContent = polling ? '· 자동 갱신 중(5초)' : '· 완료 — 자동 갱신 중지';
        }
        if (!polling) { stopped = true; show(loadEl, false); }
    }

    function fail() {
        show(loadEl, false);
        if (failing) return;           // 같은 장애 중에는 문구를 다시 쓰지 않는다 → role=alert 재낭독 방지
        failing = true;
        if (errEl) {
            errEl.textContent = '갱신 실패 — 마지막 성공 ' + (lastOk || '-') + ' KST';
            show(errEl, true);
        }
    }

    function recover() {
        failing = false;
        show(errEl, false);
    }

    function isPoll(evt) {
        var d = evt && evt.detail;
        return !!d && (d.elt === live || d.target === live);
    }

    document.addEventListener('htmx:beforeRequest', function (evt) {
        if (!evt.detail || evt.detail.elt !== live) return;
        if (stopped) { evt.preventDefault(); return; }   // 완료 후에는 더 이상 요청하지 않는다(문구 «자동 갱신 중지» 와 일치)
        show(loadEl, true, 'inline-flex');
    });
    document.addEventListener('htmx:afterRequest', function (evt) {
        if (!evt.detail || evt.detail.elt !== live) return;
        show(loadEl, false);
    });
    document.addEventListener('htmx:beforeSwap', function (evt) {
        var d = evt.detail;
        if (!d || d.target !== live) return;
        var xhr = d.xhr;
        // 세션 만료로 로그인 페이지가 200 으로 내려오거나 5xx 오류 페이지면 목록을 덮어쓰지 않는다
        if (!xhr || xhr.status !== 200 || (xhr.responseText || '').indexOf('id="run-meta"') === -1) {
            d.shouldSwap = false;
            fail();
            return;
        }
        // 포커스가 목록 안에 있으면 swap 후 복원할 수 있게 기억(5초마다 요소가 재생성되어 포커스를 잃는다)
        var a = document.activeElement;
        focusKey = null;
        if (a && a !== document.body && live.contains(a)) {
            if (a.id) focusKey = '#' + a.id;
            else if (a.hasAttribute('data-fail-toggle')) focusKey = '[data-fail-toggle]';
        }
    });
    document.addEventListener('htmx:afterSwap', function (evt) {
        if (!evt.detail || evt.detail.target !== live) return;
        var meta = document.getElementById('run-meta');
        if (!meta) return;
        var t = meta.getAttribute('data-fetched-at') || '';
        if (t) { lastOk = t; timeEl.textContent = '마지막 갱신 ' + t + ' KST'; }
        recover();
        setMode(meta.getAttribute('data-polling') !== '0');
        if (focusKey) {
            var n = document.querySelector(focusKey);
            if (n && n !== document.activeElement) n.focus();
            focusKey = null;
        }
    });
    ['htmx:responseError', 'htmx:sendError', 'htmx:timeout'].forEach(function (name) {
        document.addEventListener(name, function (evt) {
            if (isPoll(evt)) fail();
        });
    });
})();
