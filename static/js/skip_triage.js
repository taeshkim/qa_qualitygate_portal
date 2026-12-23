/* 판정 사유 입력 다이얼로그 — 두 모드, 모두 필수(각 500자 이내).
 *   skip    : «원인» + «조치사항» 두 칸 (Skip 판정)
 *   failure : «장애 사유» 한 칸 (장애/Failure 판정 — action 은 받지 않는다)
 * 진입점: qgSkipReason(form, event) / qgBulkSkipReason(btn) / qgFailureReason(form, event) / qgBulkFailureReason(btn).
 *
 * 사용처: 미 장애 판정 큐(단건·일괄) / TAP Run 상세 / Error Log.
 *   단건 Skip 폼   : <form onsubmit="return qgSkipReason(this, event);" data-skip-target="대상 이름(선택)">
 *   일괄 Skip 버튼 : <button name="verdict" value="skip" onclick="return qgBulkSkipReason(this);">
 *   장애 폼도 같은 방식(<form onsubmit="return qgFailureReason(this, event);">, 일괄은 qgBulkFailureReason(this)).
 *   폼 안에 <input type="hidden" name="reason"> (skip 은 추가로 name="action") 가 있어야 한다.
 * 동작: 핸들러는 항상 false 를 돌려 기본 제출을 막고 <dialog> 를 연다. «Skip 처리» 확정 시 hidden reason/action 에
 *   값을 넣고 form.requestSubmit(submitter) 로 다시 제출한다(submitter 를 넘겨 일괄 폼의 verdict=skip 이 실린다).
 *   <dialog> 미지원 브라우저는 prompt() 두 번으로 폴백한다.
 * 접근성: 라벨 연결(for/aria-describedby), 오류 role=alert + aria-invalid, 포커스 트랩, 닫힐 때 트리거로 포커스 복원.
 */
(function () {
    'use strict';
    var MAX = 500;
    var dlg = null;      // 공용 <dialog> (처음 열 때 한 번만 생성)
    var cur = null;      // 열려 있는 동안의 상태 {form, submitter, opener, mode}

    var TEXT = {
        skip: {
            title: 'Skip 처리', bulkTitle: 'Skip 일괄 처리', ok: 'Skip 처리', okClass: 'btn btn-primary',
            desc: '자동화 판정 오류 의심 및 자동화 코드 이슈 추정으로 Skip 처리합니다. <strong>원인</strong>과 <strong>조치사항</strong>을 모두 입력해야 합니다.',
            bulk: '같은 원인·조치사항이 적용됩니다.',
            label: '원인', hint: '실패한 이유 — 왜 장애가 아닌지',
            ph: '예: 테스트 계정 만료 / 환경 점검 중 / 자동화 스크립트 셀렉터 변경'
        },
        failure: {
            title: '장애 처리', bulkTitle: '장애 일괄 처리', ok: '장애 처리', okClass: 'btn btn-danger',
            desc: '실제 장애(Failure)로 판정합니다. 대시보드 장애 집계에 반영됩니다. <strong>장애 사유</strong>를 입력하세요.',
            bulk: '같은 사유가 적용됩니다.',
            label: '장애 사유', hint: '실제 장애로 보는 이유 — 어떤 문제가 발생했는지',
            ph: '예: 결제 API 500 응답 / 배포 후 신규 이슈 / 인프라 장애'
        }
    };
    var HTML =
        '<form class="qg-skip-form" novalidate>' +
        '<div class="qg-skip-head"><h2 id="qg-skip-title">Skip 처리</h2></div>' +
        '<div class="qg-skip-body">' +
        '<p id="qg-skip-desc" class="qg-skip-desc"></p>' +
        '<p id="qg-skip-bulk" class="qg-skip-bulk" hidden></p>' +
        '<p id="qg-skip-target" class="qg-skip-target" hidden></p>' +
        field('reason', '원인', '실패한 이유 — 왜 장애가 아닌지',
            '예: 테스트 계정 만료 / 환경 점검 중 / 자동화 스크립트 셀렉터 변경') +
        field('action', '조치사항', '이미 한 조치 또는 할 조치 — 다음 날 이후 같은 실패가 다시 나면 «조치 후 재발생» 으로 표시됩니다',
            '예: 계정 갱신함 / 스크립트 수정 PR #123 / 재실행 확인') +
        '</div>' +
        '<div class="qg-skip-foot">' +
        '<button type="button" class="btn btn-secondary" id="qg-skip-cancel">취소</button>' +
        '<button type="submit" class="btn btn-primary" id="qg-skip-ok">Skip 처리</button>' +
        '</div></form>';

    function field(key, label, hint, placeholder) {
        var id = 'qg-skip-' + key;
        return '<div class="qg-skip-field" id="' + id + '-field">' +
            '<div class="qg-skip-label-row">' +
            '<label for="' + id + '"><span id="' + id + '-label">' + label + '</span> <span class="qg-skip-req">(필수)</span></label>' +
            '<span class="qg-skip-count" id="' + id + '-count" aria-live="off">0 / ' + MAX + '</span>' +
            '</div>' +
            '<div class="qg-skip-hint" id="' + id + '-hint">' + hint + '</div>' +
            '<textarea id="' + id + '" rows="3" placeholder="' + placeholder + '" ' +
            'aria-required="true" aria-describedby="' + id + '-hint ' + id + '-count ' + id + '-err"></textarea>' +
            '<p class="qg-skip-err" id="' + id + '-err" role="alert"></p>' +
            '</div>';
    }

    function $(id) { return document.getElementById(id); }

    function build() {
        dlg = document.createElement('dialog');
        dlg.id = 'qg-skip-dialog';
        dlg.className = 'qg-skip-dialog';
        dlg.setAttribute('aria-labelledby', 'qg-skip-title');
        dlg.setAttribute('aria-describedby', 'qg-skip-desc');
        dlg.innerHTML = HTML;   // 정적 문자열만 — 사용자 입력은 넣지 않는다
        document.body.appendChild(dlg);

        ['reason', 'action'].forEach(function (k) {
            $('qg-skip-' + k).addEventListener('input', function () { refresh(k, false); });
        });
        dlg.querySelector('form').addEventListener('submit', function (e) {
            e.preventDefault();
            confirmOk();
        });
        $('qg-skip-cancel').addEventListener('click', function () { dlg.close('cancel'); });
        dlg.addEventListener('close', onClose);
        dlg.addEventListener('keydown', function (e) {
            if (e.key === 'Tab') {            // 포커스 트랩 — 다이얼로그 안에서만 순환
                var f = Array.prototype.filter.call(dlg.querySelectorAll('textarea, button:not([disabled])'),
                    function (el) { return !el.closest('[hidden]'); });
                if (!f.length) return;
                var first = f[0], last = f[f.length - 1];
                if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
                else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
            } else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                confirmOk();
            }
        });
    }

    // 한 필드의 카운터/오류 갱신. strict=true 면 빈 값도 오류(확인 시), 아니면 초과만 즉시 표시.
    function refresh(k, strict) {
        var ta = $('qg-skip-' + k), n = ta.value.trim().length;
        var fail = k === 'reason' && cur && cur.mode === 'failure';
        var label = k === 'reason' ? TEXT[cur ? cur.mode : 'skip'].label : '조치사항';
        var msg = '';
        if (n > MAX) msg = label + (fail ? '는 ' : '은 ') + MAX + '자 이내로 입력하세요 (현재 ' + n + '자).';
        else if (strict && n === 0) msg = label + (fail ? '를 ' : '을 ') + '입력하세요.';
        var cnt = $('qg-skip-' + k + '-count');
        cnt.textContent = n + ' / ' + MAX;
        cnt.classList.toggle('is-over', n > MAX);
        $('qg-skip-' + k + '-err').textContent = msg;
        if (msg) ta.setAttribute('aria-invalid', 'true'); else ta.removeAttribute('aria-invalid');
        return !msg;
    }

    function confirmOk() {
        var s = cur, skip = s.mode === 'skip';
        var okR = refresh('reason', true), okA = skip ? refresh('action', true) : true;
        if (!okR) { $('qg-skip-reason').focus(); return; }
        if (!okA) { $('qg-skip-action').focus(); return; }
        setHidden(s.form, 'reason', $('qg-skip-reason').value.trim());
        if (skip) setHidden(s.form, 'action', $('qg-skip-action').value.trim());
        dlg.close('ok');
        submitForm(s.form, s.submitter);
    }

    function onClose() {
        var s = cur;
        cur = null;
        if (!s || dlg.returnValue === 'ok') return;       // 제출 경로 — 페이지가 곧 이동
        if (s.opener && typeof s.opener.focus === 'function' && document.contains(s.opener)) s.opener.focus();
    }

    function setHidden(form, name, value) {
        var inp = form.querySelector('input[name="' + name + '"]');
        if (!inp) {
            inp = document.createElement('input');
            inp.type = 'hidden';
            inp.name = name;
            form.appendChild(inp);
        }
        inp.value = value;
    }

    // 확정 후 재제출 — onsubmit 핸들러가 한 번 더 호출되므로 __qgSkipOk 로 통과시킨다.
    function submitForm(form, submitter) {
        form.__qgSkipOk = true;
        try {
            if (typeof form.requestSubmit === 'function') {
                form.requestSubmit(submitter || undefined);
                return;
            }
            if (submitter && submitter.name) {            // requestSubmit 미지원 — verdict 등 submitter 값 보존
                setHidden(form, submitter.name, submitter.value);
            }
            HTMLFormElement.prototype.submit.call(form);
        } finally {
            form.__qgSkipOk = false;
        }
    }

    function fallbackPrompt(form, submitter, mode) {
        if (mode === 'failure') {
            var f = prompt('실제 장애(Failure)로 판정합니다. 대시보드 장애 집계에 반영됩니다.\n\n장애 사유를 입력하세요 (필수, ' + MAX + '자 이내)');
            if (f === null) return;
            f = f.trim();
            if (!f) { alert('장애 사유는 필수입니다.'); return; }
            if (f.length > MAX) { alert('장애 사유는 ' + MAX + '자 이내로 입력하세요.'); return; }
            setHidden(form, 'reason', f);
            submitForm(form, submitter);
            return;
        }
        var r = prompt('자동화 판정 오류 의심 및 자동화 코드 이슈 추정으로 Skip 처리합니다.\n\nSkip 원인을 입력하세요 (필수, ' + MAX + '자 이내)');
        if (r === null) return;
        var a = prompt('조치사항을 입력하세요 (필수, ' + MAX + '자 이내)');
        if (a === null) return;
        r = r.trim(); a = a.trim();
        if (!r || !a) { alert('Skip 원인과 조치사항은 모두 필수입니다.'); return; }
        if (r.length > MAX || a.length > MAX) { alert('원인·조치사항은 각각 ' + MAX + '자 이내로 입력하세요.'); return; }
        setHidden(form, 'reason', r);
        setHidden(form, 'action', a);
        submitForm(form, submitter);
    }

    // 다이얼로그 열기. opts: {bulk: 선택 건수(일괄이면), target: 대상 이름(단건)}
    function open(form, submitter, opts) {
        opts = opts || {};
        if (typeof HTMLDialogElement === 'undefined' || typeof document.createElement('dialog').showModal !== 'function') {
            fallbackPrompt(form, submitter, opts.mode);
            return;
        }
        if (!dlg) build();
        if (dlg.open) return;
        var mode = opts.mode === 'failure' ? 'failure' : 'skip', tx = TEXT[mode];
        cur = { form: form, submitter: submitter || null, opener: document.activeElement, mode: mode };
        $('qg-skip-dialog').setAttribute('data-mode', mode);
        $('qg-skip-desc').innerHTML = tx.desc;   // 정적 문자열(TEXT)만 — 사용자 입력 아님
        $('qg-skip-reason-label').textContent = tx.label;
        $('qg-skip-reason-hint').textContent = tx.hint;
        $('qg-skip-reason').setAttribute('placeholder', tx.ph);
        $('qg-skip-action-field').hidden = mode !== 'skip';
        var okBtn = $('qg-skip-ok');
        okBtn.textContent = tx.ok;
        okBtn.className = tx.okClass;
        $('qg-skip-reason').value = '';
        $('qg-skip-action').value = '';
        refresh('reason', false);
        refresh('action', false);
        var bulk = $('qg-skip-bulk'), target = $('qg-skip-target');
        $('qg-skip-title').textContent = opts.bulk ? tx.bulkTitle : tx.title;
        bulk.hidden = !opts.bulk;
        bulk.textContent = opts.bulk ? '선택한 ' + opts.bulk + '건에 ' + tx.bulk : '';
        target.hidden = !opts.target;
        target.textContent = opts.target ? '대상: ' + opts.target : '';
        dlg.returnValue = '';
        dlg.showModal();
        $('qg-skip-reason').focus();
    }

    // 단건 Skip 폼 onsubmit — 항상 false(기본 제출 취소), 확정 시 다이얼로그가 requestSubmit 으로 재제출.
    function single(mode) {
        return function (form, ev) {
            if (form.__qgSkipOk) return true;
            var sub = (ev && ev.submitter) || form.querySelector('button[type="submit"], input[type="submit"]');
            open(form, sub, { mode: mode, target: form.getAttribute('data-skip-target') || '' });
            return false;
        };
    }
    function bulk(mode) {
        return function (btn) {
            var n = typeof window.utSelectedCount === 'function' ? window.utSelectedCount() : 0;
            if (!n) return false;
            open(btn.form, btn, { mode: mode, bulk: n });
            return false;
        };
    }
    window.qgSkipReason = single('skip');
    window.qgFailureReason = single('failure');

    // 일괄 Skip 버튼 onclick — 버튼의 name/value(verdict=skip)를 실어 폼을 재제출한다.
    window.qgBulkSkipReason = bulk('skip');
    window.qgBulkFailureReason = bulk('failure');

    window.qgSkipDialog = open;
})();
