/* Contact(개선·의견) 접수/수정 양식 — 첨부 선택·끌어다 놓기·스크린샷 붙여넣기·미리보기·클라이언트 검사·이중 제출 방지.
 *
 * 폼: <form data-cf data-max-files="5" data-max-mb="10">
 *   [data-cf-input]  <input type=file multiple name=files> (제출되는 실제 입력, DataTransfer 로 files 갱신)
 *   [data-cf-drop]   끌어다 놓기 영역      [data-cf-pick] 파일 선택 버튼
 *   [data-cf-list]   선택 파일 목록(ul)     [data-cf-msg]  오류 안내
 *   [data-cf-submit] 제출 버튼              [data-cf-required] 비면 제출 비활성인 필드(select/input/textarea)
 *   input[name=remove_attachment] (수정 폼) — 체크 안 된 기존 첨부 수가 개수 상한에 합산된다.
 */
(function () {
    'use strict';

    function pad(n) { return (n < 10 ? '0' : '') + n; }

    function fmtSize(b) {
        if (b < 1024) return b + ' B';
        if (b < 1024 * 1024) return (b / 1024).toFixed(1) + ' KB';
        return (b / 1024 / 1024).toFixed(1) + ' MB';
    }

    function stamp() {
        var d = new Date();
        return d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) + '-' +
            pad(d.getHours()) + pad(d.getMinutes()) + pad(d.getSeconds());
    }

    function extOf(mime) {
        var m = { 'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif', 'image/webp': 'webp', 'image/bmp': 'bmp' };
        return m[mime] || 'png';
    }

    function init(form) {
        var maxFiles = parseInt(form.getAttribute('data-max-files'), 10) || 5;
        var maxMb = parseInt(form.getAttribute('data-max-mb'), 10) || 10;
        var maxBytes = maxMb * 1024 * 1024;
        var input = form.querySelector('[data-cf-input]');
        var drop = form.querySelector('[data-cf-drop]');
        var pick = form.querySelector('[data-cf-pick]');
        var list = form.querySelector('[data-cf-list]');
        var msg = form.querySelector('[data-cf-msg]');
        var submit = form.querySelector('[data-cf-submit]');
        var required = form.querySelectorAll('[data-cf-required]');
        var files = [];
        var urls = [];
        var submitting = false;
        var submitLabel = submit ? submit.innerHTML : '';

        function say(text) { if (msg) { msg.textContent = text || ''; } }

        function existingKept() {
            var all = form.querySelectorAll('input[name="remove_attachment"]');
            var removed = form.querySelectorAll('input[name="remove_attachment"]:checked');
            return all.length - removed.length;
        }

        function syncInput() {
            if (!input || typeof DataTransfer === 'undefined') return;
            try {
                var dt = new DataTransfer();
                files.forEach(function (f) { dt.items.add(f); });
                input.files = dt.files;
            } catch (e) { /* 일부 브라우저: 미지원 — 선택한 파일 그대로 제출 */ }
        }

        function revokeAll() {
            urls.forEach(function (u) { try { URL.revokeObjectURL(u); } catch (e) {} });
            urls = [];
        }

        function render() {
            if (!list) return;
            revokeAll();
            list.innerHTML = '';
            files.forEach(function (f, idx) {
                var li = document.createElement('li');
                if (f.type && f.type.indexOf('image/') === 0) {
                    var img = document.createElement('img');
                    var u = URL.createObjectURL(f);
                    urls.push(u);
                    img.src = u;
                    img.alt = f.name;
                    li.appendChild(img);
                } else {
                    var ic = document.createElement('span');
                    ic.className = 'ct-file-icon';
                    ic.innerHTML = '<i class="fas fa-file"></i>';
                    li.appendChild(ic);
                }
                var nm = document.createElement('span');
                nm.className = 'ct-file-name';
                nm.textContent = f.name;
                li.appendChild(nm);
                var sz = document.createElement('span');
                sz.className = 'ct-file-size';
                sz.textContent = fmtSize(f.size);
                li.appendChild(sz);
                var rm = document.createElement('button');
                rm.type = 'button';
                rm.className = 'btn btn-sm btn-secondary';
                rm.textContent = '빼기';
                rm.addEventListener('click', function () {
                    files.splice(idx, 1);
                    say('');
                    syncInput();
                    render();
                });
                li.appendChild(rm);
                list.appendChild(li);
            });
        }

        function addFiles(incoming) {
            var errs = [];
            Array.prototype.forEach.call(incoming, function (f) {
                if (f.size > maxBytes) {
                    errs.push(f.name + ' 은 ' + maxMb + 'MB 를 넘어 붙일 수 없습니다. 크기를 줄여 다시 올려 주세요.');
                    return;
                }
                if (files.length + existingKept() >= maxFiles) {
                    errs.push('첨부는 한 글에 최대 ' + maxFiles + '개까지 붙일 수 있습니다. ' + f.name + ' 은(는) 추가하지 않았습니다.');
                    return;
                }
                var dup = files.some(function (x) {
                    return x.name === f.name && x.size === f.size && x.lastModified === f.lastModified;
                });
                if (!dup) files.push(f);
            });
            say(errs.join(' '));
            syncInput();
            render();
        }

        function pasteName(type) {
            var base = '스크린샷-' + stamp();
            var ext = extOf(type);
            var name = base + '.' + ext, n = 2;
            var taken = function (nm) { return files.some(function (x) { return x.name === nm; }); };
            while (taken(name)) { name = base + '-' + n + '.' + ext; n++; }
            return name;
        }

        function recompute() {
            if (!submit) return;
            var ok = !submitting;
            required.forEach(function (el) {
                if (!String(el.value || '').trim()) ok = false;
            });
            submit.disabled = !ok;
        }

        if (pick && input) pick.addEventListener('click', function () { input.click(); });
        if (input) {
            input.addEventListener('change', function () {
                var picked = Array.prototype.slice.call(input.files || []);
                // 이번 선택분을 누적 목록에 합친다(input.files 는 syncInput 이 다시 채움).
                addFiles(picked);
                recompute();
            });
        }

        if (drop) {
            ['dragenter', 'dragover'].forEach(function (ev) {
                drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.add('is-over'); });
            });
            ['dragleave', 'drop'].forEach(function (ev) {
                drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.remove('is-over'); });
            });
            drop.addEventListener('drop', function (e) {
                if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
                    addFiles(e.dataTransfer.files);
                }
            });
        }

        // 양식 안 어디서든 Ctrl+V 이미지 붙여넣기(텍스트 붙여넣기는 그대로 둠)
        form.addEventListener('paste', function (e) {
            var items = e.clipboardData && e.clipboardData.items;
            if (!items) return;
            var imgs = [];
            for (var i = 0; i < items.length; i++) {
                if (items[i].kind === 'file' && items[i].type.indexOf('image/') === 0) {
                    var blob = items[i].getAsFile();
                    if (blob) imgs.push(blob);
                }
            }
            if (!imgs.length) return;
            e.preventDefault();
            imgs.forEach(function (blob) {
                var f = new File([blob], pasteName(blob.type), { type: blob.type || 'image/png', lastModified: Date.now() });
                addFiles([f]);
            });
        });

        required.forEach(function (el) {
            el.addEventListener('input', recompute);
            el.addEventListener('change', recompute);
        });
        form.querySelectorAll('input[name="remove_attachment"]').forEach(function (el) {
            el.addEventListener('change', function () { say(''); });
        });

        form.addEventListener('submit', function (e) {
            if (submitting) { e.preventDefault(); return; }
            var bad = false;
            required.forEach(function (el) { if (!String(el.value || '').trim()) bad = true; });
            if (bad) { e.preventDefault(); return; }
            if (files.length + existingKept() > maxFiles) {
                e.preventDefault();
                say('첨부는 한 글에 최대 ' + maxFiles + '개까지 붙일 수 있습니다.');
                return;
            }
            submitting = true;
            if (submit) {
                submit.disabled = true;
                submit.textContent = '처리 중…';
            }
        });

        // 뒤로 가기(bfcache) 로 돌아왔을 때 제출 상태 초기화
        window.addEventListener('pageshow', function (e) {
            if (e.persisted) {
                submitting = false;
                if (submit) submit.innerHTML = submitLabel;
                recompute();
            }
        });

        recompute();
    }

    document.addEventListener('DOMContentLoaded', function () {
        document.querySelectorAll('form[data-cf]').forEach(init);
    });
})();
