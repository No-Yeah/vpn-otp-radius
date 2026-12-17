/* 화면 도움말 (static/app.js 에 붙인다)
   - 화면마다 ! 버튼 하나([data-help-open]). 누르면 반투명 막을 덮고, 기능마다 번호를 달고, 같은 번호의 설명 카드를 옆에 둔다.
   - 기능: [data-help="문구키"][data-help-group="묶음 이름"]. 문구: id="help-texts" 인 JSON 스크립트 {키: [제목, 동작, 사용법]}
   - 범위: 열린 창(dialog.dlg[open]) > 열린 상세 창(.drawer) > 화면 전체. 그 범위 안의 기능만 설명한다.
   - 닫기: '닫기' 버튼, 어두운 곳 누르기, Esc. 설명 번호에 마우스를 올리면 짝인 기능이 노랗게 강조된다. */
(function () {
  "use strict";
  var CARD_W = 264, GAP = 14;
  var layer = null, opened = null, texts = null;

  function readTexts() {
    if (texts) { return texts; }
    var el = document.getElementById("help-texts");
    try { texts = el ? JSON.parse(el.textContent) : {}; } catch (e) { texts = {}; }
    return texts;
  }
  function shown(el) {
    var r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== "hidden";
  }
  function scopeEl() {
    var list = function (sel) { return Array.prototype.filter.call(document.querySelectorAll(sel), shown); };
    var d = list("dialog.dlg[open]");
    if (d.length) { return d[d.length - 1]; }
    var dr = list(".drawer");
    return dr.length ? dr[dr.length - 1] : document.body;
  }
  function box(el, base) {
    var r = el.getBoundingClientRect();
    return { x: r.left - base.left, y: r.top - base.top, w: r.width, h: r.height };
  }
  function grow(r, d) { return { x: r.x - d, y: r.y - d, w: r.w + 2 * d, h: r.h + 2 * d }; }
  function hit(a, b) { return a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h; }
  function union(rs) {
    var x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
    rs.forEach(function (r) { x1 = Math.min(x1, r.x); y1 = Math.min(y1, r.y); x2 = Math.max(x2, r.x + r.w); y2 = Math.max(y2, r.y + r.h); });
    return { x: x1, y: y1, w: x2 - x1, h: y2 - y1 };
  }
  function esc(s) {
    return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  /* 카드 자리 찾기: 1) 기능을 가리지 않고 묶음 가까이 2) 번호만 피하고 가까이 3) 번호만 피하고 어디든 */
  function place(card, target, blocks, W, H, area) {
    var xs = [target.x + target.w + GAP, target.x - card.w - GAP, target.x, target.x + target.w - card.w,
              target.x + target.w / 2 - card.w / 2, 8, 16, W - card.w - 8];
    area.forEach(function (a) { xs.push(a.x - card.w - 24, a.x + a.w + 24); });
    function gapScore(r) {
      var gx = Math.max(0, r.x - (target.x + target.w), target.x - (r.x + r.w));
      var gy = Math.max(0, r.y - (target.y + target.h), target.y - (r.y + r.h));
      return gy + 0.7 * gx + 0.02 * Math.abs(r.y - target.y);
    }
    var passes = [[blocks.all, 280], [blocks.badges, 280], [blocks.badges, 2000]];
    for (var p = 0; p < passes.length; p++) {
      var obstacles = passes[p][0], reach = passes[p][1], best = null;
      for (var i = 0; i < xs.length; i++) {
        var x = Math.round(xs[i]);
        if (x < 8 || x + card.w > W - 8) { continue; }
        for (var y = Math.round(target.y - reach - card.h); y <= target.y + target.h + reach; y += 10) {
          if (y < blocks.top || y + card.h > H - 8) { continue; }
          var r = { x: x, y: y, w: card.w, h: card.h }, ok = true;
          for (var k = 0; k < obstacles.length && ok; k++) { if (hit(r, obstacles[k])) { ok = false; } }
          if (!ok) { continue; }
          var sc = gapScore(r);
          if (!best || sc < best.score) { best = { x: x, y: y, score: sc }; }
        }
      }
      if (best) { return best; }
    }
    return { x: Math.max(8, W - card.w - 16), y: H + 8, overflow: true };
  }

  /* 맨 위 막대 자리: 상단 바의 빈 곳(로고와 오른쪽 메뉴 사이), 위쪽에 붙은 열린 창은 피한다 */
  function barSpot(base, W, scopeBox) {
    var left = 16, right = W - 16;
    var brand = document.querySelector(".topbar .brand"), tr = document.querySelector(".topbar .top-right");
    if (brand) { var b = box(brand, base); left = Math.round(b.x + b.w + 24); }
    if (tr) { right = Math.round(box(tr, base).x - 16); }
    if (scopeBox && scopeBox.y < 80) { right = Math.min(right, Math.round(scopeBox.x - 16)); }
    return { left: left, width: Math.max(320, Math.min(640, right - left)) };
  }

  function close() {
    if (!layer) { return; }
    layer.parentNode.removeChild(layer);
    layer = null;
    document.removeEventListener("keydown", onKey, true);
    window.removeEventListener("resize", reopen);
    if (opened && opened.scroller) { opened.scroller.removeEventListener("scroll", reopen); }
    if (opened && opened.button) { opened.button.setAttribute("aria-expanded", "false"); opened.button.focus(); }
    opened = null;
  }
  function onKey(ev) { if (ev.key === "Escape") { ev.preventDefault(); close(); } }
  function reopen() { if (opened) { var b = opened.button; close(); open(b); } }

  function open(button, host) {
    close();
    var T = readTexts(), scope = scopeEl();
    host = host || document.querySelector(".app-root") || document.body;
    var base = host.getBoundingClientRect();
    var W = Math.max(host.scrollWidth, host.clientWidth), H = Math.max(host.scrollHeight, host.clientHeight);
    var feats = Array.prototype.filter.call(scope.querySelectorAll("[data-help]"), function (el) { return shown(el) && T[el.getAttribute("data-help")]; });
    var groups = [], byName = {};
    feats.forEach(function (el) {
      var g = el.getAttribute("data-help-group") || "이 화면";
      if (!byName[g]) { byName[g] = { name: g, els: [] }; groups.push(byName[g]); }
      byName[g].els.push(el);
    });
    var introKey = (scope !== document.body && scope.getAttribute("data-help-intro")) || document.body.getAttribute("data-help-intro") || "";
    var intro = T[introKey] || null;

    layer = document.createElement("div");
    layer.className = "help-layer";
    layer.setAttribute("role", "dialog");
    layer.setAttribute("aria-modal", "true");
    layer.setAttribute("aria-label", "이 화면 도움말");
    layer.style.width = W + "px";
    layer.style.height = H + "px";
    var html = ['<div class="help-dim" data-help-close></div>'];
    var n = 0, featRects = [];
    groups.forEach(function (g) {
      g.items = [];
      g.els.forEach(function (el) {
        n += 1;
        var r = box(el, base);
        featRects.push(r);
        g.items.push({ n: n, key: el.getAttribute("data-help"), r: r });
        html.push('<span class="help-ring" data-n="' + n + '" style="left:' + Math.round(r.x - 4) + 'px;top:' + Math.round(r.y - 4) +
                  'px;width:' + Math.round(r.w + 8) + 'px;height:' + Math.round(r.h + 8) + 'px"></span>');
        html.push('<span class="help-badge" data-n="' + n + '" style="left:' + Math.round(r.x - 18) + 'px;top:' + Math.round(r.y - 12) + 'px">' + n + '</span>');
      });
    });
    html.push('<div class="help-bar"><div><strong>도움말' + (intro ? ' · ' + esc(intro[0]) : '') + '</strong>' +
              '<p>' + (intro ? esc(intro[1]) + ' ' : '') + '번호가 같은 설명이 그 기능입니다.</p></div>' +
              '<button type="button" class="help-close" data-help-close>닫기 ✕</button></div>');
    groups.forEach(function (g, gi) {
      var lis = g.items.map(function (it) {
        var t = T[it.key];
        return '<li data-n="' + it.n + '"><span class="help-no">' + it.n + '</span><div><strong>' + esc(t[0]) + '</strong><p>' + esc(t[1]) +
               '</p><p class="how"><b>사용법</b>' + esc(t[2]) + '</p>' + server(t[3]) + '</div></li>';
      }).join("");
      var wide = g.items.some(function (it) { return T[it.key][3]; });
      html.push('<section class="help-card' + (wide ? ' has-server' : '') + '" data-g="' + gi + '" style="left:0;top:0;visibility:hidden"><h3>' + esc(g.name) + '</h3><ol>' + lis + '</ol></section>');
    });
    layer.innerHTML = html.join("");
    host.appendChild(layer);

    /* 막대·카드 자리 정하기 */
    var area = scope === document.body ? [] : [box(scope, base)];
    var barEl = layer.querySelector(".help-bar"), bs = barSpot(base, W, area[0]);
    barEl.style.left = bs.left + "px";
    barEl.style.width = bs.width + "px";
    var barR = box(barEl, base);
    var badgeRects = featRects.map(function (r) { return { x: r.x - 20, y: r.y - 14, w: 26, h: 26 }; });
    var placed = [];
    /* 큰 카드부터 자리를 잡는다(작은 카드는 남은 틈에 들어가기 쉽다) */
    var order = groups.map(function (g, gi) { return { g: g, gi: gi, h: layer.querySelector('.help-card[data-g="' + gi + '"]').offsetHeight }; });
    order.sort(function (a, b) { return b.h - a.h; });
    order.forEach(function (o) {
      var g = o.g, gi = o.gi;
      var el = layer.querySelector('.help-card[data-g="' + gi + '"]');
      var card = { w: el.offsetWidth || CARD_W, h: el.offsetHeight };
      var own = g.items.map(function (it) { return it.r; });
      var target = union(own);
      var common = placed.map(function (p) { return grow(p, 10); }).concat(own.map(function (r) { return grow(r, 12); }),
                                                                       area.map(function (a) { return grow(a, 6); }), [grow(barR, 8)]);
      var spot = place(card, target, { all: common.concat(featRects.map(function (r) { return grow(r, 10); })),
                                       badges: common.concat(badgeRects), top: 8 }, W, H, area);
      el.style.left = spot.x + "px";
      el.style.top = spot.y + "px";
      el.style.visibility = "";
      placed.push({ x: spot.x, y: spot.y, w: card.w, h: card.h });
      if (spot.overflow) { H = Math.max(H, spot.y + card.h + 16); layer.style.height = H + "px"; }
    });

    /* 닫기·짝 강조 */
    Array.prototype.forEach.call(layer.querySelectorAll("[data-help-close]"), function (el) { el.addEventListener("click", close); });
    function hot(num, on) {
      Array.prototype.forEach.call(layer.querySelectorAll('[data-n="' + num + '"]'), function (el) { el.classList.toggle("is-hot", on); });
    }
    Array.prototype.forEach.call(layer.querySelectorAll("li[data-n], .help-badge"), function (el) {
      var num = el.getAttribute("data-n");
      el.addEventListener("mouseenter", function () { hot(num, true); });
      el.addEventListener("mouseleave", function () { hot(num, false); });
    });
    opened = { button: button || null, scroller: scope === document.body ? null : scope };
    if (button) { button.setAttribute("aria-expanded", "true"); }
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", reopen);
    if (opened.scroller) { opened.scroller.addEventListener("scroll", reopen); }
    var closeBtn = layer.querySelector(".help-close");
    if (closeBtn) { closeBtn.focus(); }
    return layer;
  }

  /* 서버에서 바뀌는 곳: vi 편집기 모양 (줄 번호, ~, 아래 상태 줄). [[...]] 는 바뀌는 부분 */
  function viLine(n, text) {
    var t = esc(text).replace(/\[\[(.*?)\]\]/g, '<mark>$1</mark>');
    return '<div class="vi-l"><span class="vi-n">' + n + '</span><span class="vi-t">' + t + '</span></div>';
  }
  function server(list) {
    if (!list || !list.length) { return ""; }
    return '<div class="srv"><b class="srv-h">서버에서 바뀌는 곳 <span>· 노란색이 바뀌는 부분</span></b>' + list.map(function (s) {
      var cmd = s.kind === "cmd", body = s.lines.map(function (l, i) { return viLine(cmd ? "#" : String(i + 1), cmd ? l.replace(/^# /, "") : l); }).join("");
      var tildes = cmd ? "" : '<div class="vi-l vi-tilde"><span class="vi-n"></span><span class="vi-t">~</span></div>';
      var left = cmd ? "-- 명령 --" : '"' + esc(s.path) + '"' + (s.kind === "db" ? " [SQLite]" : "") + " " + s.lines.length + "L";
      return '<figure class="vi' + (cmd ? " vi-cmd" : "") + '">' +
             (cmd ? '<div class="vi-top">' + esc(s.path) + '</div>' : '') +
             '<div class="vi-body">' + body + tildes + '</div>' +
             '<div class="vi-status"><span>' + left + '</span><span>' + (cmd ? "" : "1,1  All") + '</span></div>' +
             (s.note ? '<figcaption>' + esc(s.note) + '</figcaption>' : '') + '</figure>';
    }).join("") + '</div>';
  }

  document.addEventListener("click", function (ev) {
    var b = ev.target.closest ? ev.target.closest("[data-help-open]") : null;
    if (b) { ev.preventDefault(); open(b); }
  });
  window.HelpOverlay = { open: open, close: close };
})();
