/* 관리 웹 화면 동작 (외부 라이브러리 없음, CSP script-src 'self')
   - 남은 시간 표시(자동 로그아웃·가림 해제), 표 검색, 전체 선택, 두 번 누름 방지
   - RADIUS JSON 편집기(형식 맞추기·장비 틀 넣기·문법 표시), 장비 요청 기다리기, 복사
   - 조직도 끌어다 놓기, 고르면 바로 보기(선택 상자), 등록 안 된 계정 카드 자동 갱신 */
(function () {
  "use strict";
  function $all(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  function mmss(n) { n = Math.max(0, n); var m = Math.floor(n / 60), s = n % 60; return (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s; }

  // ---- 남은 시간 -----------------------------------------------------------------
  var timers = $all(".js-countdown[data-left]").map(function (el) {
    return { el: el, end: Date.now() + parseInt(el.getAttribute("data-left"), 10) * 1000, expire: el.hasAttribute("data-expire") };
  });
  function tick() {
    timers.forEach(function (t) {
      var left = Math.round((t.end - Date.now()) / 1000);
      t.el.textContent = mmss(left);
      if (t.expire) {
        var form = t.el.closest("form");
        if (form) {
          form.classList.toggle("is-warn", left < 300);
          var lab = form.querySelector(".session-label");
          if (lab) { lab.textContent = left < 300 ? "곧 자동 로그아웃" : "자동 로그아웃까지"; }
        }
        if (left <= 0 && !t.done) {
          t.done = true;
          location.href = t.el.getAttribute("data-expire-url") || ("/admin/login?next=" + encodeURIComponent(location.pathname + location.search));
        }
      } else if (left <= 0 && !t.done) {
        t.done = true;           // 가림 해제 시간이 끝나면 다시 그려 가림을 되돌린다
        setTimeout(function () { location.reload(); }, 1500);
      }
    });
  }
  if (timers.length) { tick(); setInterval(tick, 1000); }

  // ---- 표 검색 ------------------------------------------------------------------
  $all("input[data-filter]").forEach(function (inp) {
    var sel = inp.getAttribute("data-filter");
    function run() {
      var q = inp.value.trim().toLowerCase(), n = 0;
      $all(sel + " tbody tr").forEach(function (tr) {
        var hay = ((tr.getAttribute("data-key") || "") + " " + tr.textContent).toLowerCase();
        var hit = !q || hay.indexOf(q) >= 0;
        tr.hidden = !hit;
        if (hit) { n++; }
      });
      $all('[data-filter-count="' + sel + '"]').forEach(function (c) { c.textContent = q ? n + "건" : ""; });
      $all('[data-filter-empty="' + sel + '"]').forEach(function (c) { c.hidden = n > 0; });
    }
    inp.addEventListener("input", run);
    inp.form && inp.form.addEventListener("submit", function (ev) { if (!inp.form.getAttribute("action")) { ev.preventDefault(); } });
  });

  // ---- 전체 선택 ------------------------------------------------------------------
  $all(".js-checkall[data-target]").forEach(function (box) {
    box.addEventListener("change", function () {
      $all(box.getAttribute("data-target") + ' tbody tr:not([hidden]) input[type="checkbox"]:not([disabled])').forEach(function (c) { c.checked = box.checked; });
    });
  });

  // ---- 두 번 누름 방지 (값은 그대로 보내고 바로 뒤에 잠금) ------------------------------------
  document.addEventListener("submit", function (ev) {
    var f = ev.target;
    $all("button.js-once", f).forEach(function (b) {
      setTimeout(function () { b.disabled = true; b.dataset.label = b.textContent; b.textContent = "처리 중…"; }, 0);
    });
  });
  window.addEventListener("pageshow", function () {
    // 뒤로 가기로 돌아온 화면: 이 스크립트가 잠근 버튼만 푼다 (서버가 처음부터 끈 버튼은 그대로)
    $all("button.js-once[data-label]").forEach(function (b) { b.disabled = false; b.textContent = b.dataset.label; delete b.dataset.label; });
  });

  // ---- 고르면 바로 보기 ---------------------------------------------------------------
  $all("select[data-autosubmit]").forEach(function (s) {
    s.addEventListener("change", function () { if (s.form) { s.form.submit(); } });
  });

  // ---- 화면을 열어 둔 동안 다시 물어보기 (등록 안 된 계정의 VPN 접속 시도) ---------------------------
  function pollBox(id) {
    var el = document.getElementById(id);
    if (!el) { return; }
    var url = el.getAttribute("data-poll"), sec = parseInt(el.getAttribute("data-poll-sec") || "30", 10);
    setTimeout(function again() {
      if (document.hidden) { setTimeout(again, sec * 1000); return; }
      fetch(url, { credentials: "same-origin" }).then(function (r) {
        if (!r.ok || (r.headers.get("content-type") || "").indexOf("json") < 0) { throw new Error("poll"); }
        return r.json();
      }).then(function (d) {
        var cur = document.getElementById(id);
        if (!cur) { return; }
        var box = document.createElement("div");
        box.innerHTML = d.html;
        var fresh = box.firstElementChild;
        if (fresh) {
          if (cur.querySelector("tbody") && fresh.querySelector("tbody") && cur.querySelector("tbody").innerHTML !== fresh.querySelector("tbody").innerHTML) {
            fresh.classList.add("is-new");
          }
          cur.parentNode.replaceChild(fresh, cur);
        }
        setTimeout(again, sec * 1000);
      }).catch(function () { setTimeout(again, sec * 2000); });
    }, sec * 1000);
  }
  $all("[data-poll][id]").forEach(function (el) { pollBox(el.id); });

  // ---- 조직도: 끌어다 놓기 ------------------------------------------------------------------
  var mv = document.getElementById("org-move");
  if (mv) {
    var dragging = null;
    function canDrop(zone, d) {
      if (!d) { return false; }
      var t = zone.getAttribute("data-drop");
      if (d.indexOf("dept:") === 0) { return t.indexOf("dept:") === 0 && t !== d; }
      return t !== "dept:0";
    }
    function clearOver() { $all(".is-over").forEach(function (z) { z.classList.remove("is-over"); }); }
    $all("[data-drag]").forEach(function (el) {
      el.addEventListener("dragstart", function (ev) {
        dragging = el.getAttribute("data-drag");
        ev.stopPropagation();
        ev.dataTransfer.effectAllowed = "move";
        try { ev.dataTransfer.setData("text/plain", dragging); } catch (e) { /* 일부 브라우저 */ }
        el.classList.add("is-dragging");
        document.body.classList.add(dragging.indexOf("user:") === 0 ? "drag-user" : "drag-dept");
      });
      el.addEventListener("dragend", function () {
        el.classList.remove("is-dragging");
        document.body.classList.remove("drag-user", "drag-dept");
        clearOver();
        dragging = null;
      });
    });
    $all("[data-drop]").forEach(function (zone) {
      zone.addEventListener("dragover", function (ev) {
        if (!canDrop(zone, dragging)) { return; }
        ev.preventDefault();
        ev.stopPropagation();
        ev.dataTransfer.dropEffect = "move";
        clearOver();
        zone.classList.add("is-over");
      });
      zone.addEventListener("dragleave", function (ev) {
        if (!zone.contains(ev.relatedTarget)) { zone.classList.remove("is-over"); }
      });
      zone.addEventListener("drop", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        clearOver();
        var d = dragging || ev.dataTransfer.getData("text/plain");
        if (!canDrop(zone, d)) { return; }
        var at = d.indexOf(":");
        mv.elements.kind.value = d.slice(0, at);
        mv.elements.id.value = d.slice(at + 1);
        mv.elements.to.value = zone.getAttribute("data-drop");
        document.body.classList.add("is-saving");
        mv.submit();
      });
    });
  }

  // ---- 되돌리기 어려운 작업 확인 (form[data-confirm]) ------------------------------------
  $all("form[data-confirm]").forEach(function (f) {
    f.addEventListener("submit", function (ev) {
      if (!window.confirm(f.getAttribute("data-confirm"))) { ev.preventDefault(); ev.stopImmediatePropagation(); }
    }, true);
  });

  // ---- 복사 ----------------------------------------------------------------------
  $all("code.copy").forEach(function (c) {
    c.title = "눌러서 복사";
    c.style.cursor = "pointer";
    c.addEventListener("click", function () {
      if (navigator.clipboard) { navigator.clipboard.writeText(c.textContent).then(function () { c.classList.add("is-copied"); }); }
    });
  });

  // ---- RADIUS JSON 편집기 --------------------------------------------------------------
  function randSecret() {
    var al = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789", a = new Uint32Array(24), out = "";
    (window.crypto || window.msCrypto).getRandomValues(a);
    for (var i = 0; i < a.length; i++) { out += al[a[i] % al.length]; }
    return out;
  }
  function where(text, err) {
    var m = /position (\d+)/.exec(err.message || "");
    if (!m) { return ""; }
    var pos = parseInt(m[1], 10), before = text.slice(0, pos).split("\n");
    return before.length + "행 " + (before[before.length - 1].length + 1) + "열";
  }
  function status(sel, ok, msg) {
    $all('[data-json-status="' + sel + '"]').forEach(function (s) {
      s.textContent = msg;
      s.classList.toggle("is-bad", !ok);
    });
  }
  function check(sel) {
    var ta = document.querySelector(sel);
    if (!ta) { return null; }
    try {
      var d = JSON.parse(ta.value || '{"clients": []}');
      var n = Array.isArray(d) ? d.length : (d.clients || []).length;
      status(sel, true, "JSON 문법 정상 · 장비 " + n + "대 (저장 전에 서버가 한 번 더 검사합니다)");
      return d;
    } catch (e) {
      status(sel, false, "JSON 문법 오류 " + where(ta.value, e) + ": 쉼표, 따옴표, 중괄호를 확인하세요");
      return null;
    }
  }
  $all("textarea.json-editor").forEach(function (ta) {
    var sel = "#" + ta.id;
    ta.addEventListener("input", function () { check(sel); });
    check(sel);
  });
  $all("[data-json-format]").forEach(function (b) {
    b.addEventListener("click", function () {
      var sel = b.getAttribute("data-json-format"), d = check(sel);
      if (d) { document.querySelector(sel).value = JSON.stringify(d, null, 2); }
    });
  });
  $all("[data-json-add]").forEach(function (b) {
    b.addEventListener("click", function () {
      var sel = b.getAttribute("data-json-add"), d = check(sel);
      if (!d) { return; }
      if (Array.isArray(d)) { d = { clients: d }; }
      d.clients = d.clients || [];
      d.clients.push({ name: "new-vpn-" + (d.clients.length + 1), ipaddr: "192.0.2.1", secret: randSecret(), description: "",
                       enabled: true, require_message_authenticator: true, nas_type: "other" });
      var ta = document.querySelector(sel);
      ta.value = JSON.stringify(d, null, 2);
      check(sel);
      ta.focus();
      var at = ta.value.lastIndexOf('"new-vpn-');
      if (at >= 0) { ta.setSelectionRange(at + 1, at + 1 + ("new-vpn-" + d.clients.length).length); }
    });
  });

  // ---- 장비에서 오는 요청 기다리기 --------------------------------------------------------
  $all("[data-watch-start]").forEach(function (btn) {
    var box = btn.closest(".watch"), list = box.querySelector(".watch-log"), name = box.getAttribute("data-watch-name");
    btn.addEventListener("click", function () {
      var since = null, until = Date.now() + 60000, seen = {};
      btn.disabled = true;
      list.innerHTML = "";
      function add(state, text) {
        var li = document.createElement("li");
        li.className = "w-" + state;
        li.textContent = text;
        list.appendChild(li);
      }
      add("info", "기다리는 중… 지금 VPN 장비에서 테스트를 실행하세요.");
      function poll() {
        var url = "/admin/radius/watch?poll=1&name=" + encodeURIComponent(name) + (since ? "&since=" + encodeURIComponent(since) : "");
        fetch(url, { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (d) {
          if (!since) { since = d.now; }
          (d.items || []).forEach(function (it) {
            var k = it.ts + it.text;
            if (!seen[k]) { seen[k] = 1; add(it.state, it.ts.slice(11) + "  " + it.text); }
          });
          if (Date.now() < until) { setTimeout(poll, 3000); }
          else {
            if (!Object.keys(seen).length) { add("bad", "60초 동안 이 장비에서 온 요청이 없습니다. 장비의 RADIUS 서버 주소·포트(1812)와 방화벽을 확인하세요."); }
            add("info", "기다리기를 마쳤습니다.");
            btn.disabled = false;
          }
        }).catch(function () { add("bad", "서버에 묻지 못했습니다. 화면을 새로 고쳐 보세요."); btn.disabled = false; });
      }
      poll();
    });
  });
})();
