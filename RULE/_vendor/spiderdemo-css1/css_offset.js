// CSS 偏移还原：把 display_html 里的「span + calc 像素位移」还原成真实字符顺序。
// 站点数据本身是干净的，反爬只发生在展示层：每个 span 用 left/right 造一个水平位移，
// 位移量由 CSS 变量 calc() 算出，且以 15px（一个等宽字符宽）为单位。
// 因此字符真正所属的槽位 = 文档序 + round(offset / 15)。
//
// 入口用一套"自定位"的写法：既能在 Node 沙箱里作为顶层函数被调用，也能整段
// 注入页面上下文后由 __cssOffsetEntry 调起（两条通道共用同一份实现，不另写副本）。
'use strict';

var CHAR_PX = 15;

function __cssEvalCalc(expr, vars, depth) {
  depth = depth || 0;
  if (depth > 12) throw new Error('var 定义成环');
  var s = String(expr);
  s = s.replace(/var\(\s*(--[\w-]+)\s*\)/g, function (m, name) {
    if (!(name in vars)) throw new Error('未知变量 ' + name);
    return '(' + __cssEvalCalc(vars[name], vars, depth + 1) + ')';
  });
  s = s.replace(/calc\(/g, '(');
  s = s.replace(/px/g, '');
  var toks = s.match(/[0-9]*\.?[0-9]+|[+\-*/(),]|min|max|sqrt/gi) || [];
  var i = 0;
  function peek() { return toks[i]; }
  function next() { return toks[i++]; }
  function expect(t) { if (next() !== t) throw new Error('缺少 ' + t); }
  function primary() {
    var t = next();
    if (t === undefined) throw new Error('表达式不完整');
    if (t === '(') { var v = addsub(); expect(')'); return v; }
    if (t === '-') return -primary();
    if (t === '+') return primary();
    var low = String(t).toLowerCase();
    if (low === 'min' || low === 'max' || low === 'sqrt') {
      expect('(');
      var args = [addsub()];
      while (peek() === ',') { next(); args.push(addsub()); }
      expect(')');
      if (low === 'min') return Math.min.apply(null, args);
      if (low === 'max') return Math.max.apply(null, args);
      return Math.sqrt(args[0]);
    }
    var n = Number(t);
    if (isNaN(n)) throw new Error('无法识别的记号 ' + t);
    return n;
  }
  function muldiv() {
    var v = primary();
    for (;;) {
      var t = peek();
      if (t === '*') { next(); v = v * primary(); }
      else if (t === '/') { next(); v = v / primary(); }
      else return v;
    }
  }
  function addsub() {
    var v = muldiv();
    for (;;) {
      var t = peek();
      if (t === '+') { next(); v = v + muldiv(); }
      else if (t === '-') { next(); v = v - muldiv(); }
      else return v;
    }
  }
  return addsub();
}

function __cssUnescape(s) {
  return String(s)
    .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'").replace(/&nbsp;/g, ' ').replace(/&amp;/g, '&');
}

// 单条 display_html → 还原后的字符串（只保留可见字符，槽位对齐到文档序）
function __cssDecodeOne(displayHtml) {
  var html = String(displayHtml || '');
  var vars = {};
  var styleRe = /<style[^>]*>([\s\S]*?)<\/style>/gi, m;
  while ((m = styleRe.exec(html))) {
    var declRe = /(--[\w-]+)\s*:\s*([^;]+)/g, d;
    while ((d = declRe.exec(m[1]))) vars[d[1]] = d[2].trim();
  }
  var body = html.replace(/<style[^>]*>[\s\S]*?<\/style>/gi, '');

  var items = [], index = 0, t;
  var tokenRe = /<span([^>]*)>([\s\S]*?)<\/span>|([^<]+)/gi;
  while ((t = tokenRe.exec(body))) {
    if (t[3] !== undefined) {
      var txt = __cssUnescape(t[3]);
      for (var k = 0; k < txt.length; k++) {
        if (/\S/.test(txt[k])) { items.push({ ch: txt[k], off: 0, idx: index }); index++; }
      }
    } else {
      var attrs = t[1] || '', off = 0;
      var lm = /left\s*:\s*var\(\s*(--[\w-]+)\s*\)/i.exec(attrs);
      var rm = /right\s*:\s*var\(\s*(--[\w-]+)\s*\)/i.exec(attrs);
      try {
        if (lm && vars[lm[1]] !== undefined) off = __cssEvalCalc(vars[lm[1]], vars);
        else if (rm && vars[rm[1]] !== undefined) off = -__cssEvalCalc(vars[rm[1]], vars);
      } catch (e) { off = 0; }
      var inner = __cssUnescape(t[2].replace(/<[^>]*>/g, ''));
      for (var j = 0; j < inner.length; j++) {
        if (/\S/.test(inner[j])) { items.push({ ch: inner[j], off: off, idx: index }); index++; }
      }
    }
  }

  var n = items.length, slots = new Array(n);
  for (var p = 0; p < n; p++) {
    var it = items[p];
    var slot = it.idx + Math.round(it.off / CHAR_PX);
    if (slot >= 0 && slot < n && slots[slot] === undefined) slots[slot] = it.ch;
    else if (slots[it.idx] === undefined) slots[it.idx] = it.ch;   // 越界兜底：留在原位
  }
  var out = '';
  for (var q = 0; q < n; q++) out += (slots[q] === undefined ? '' : slots[q]);
  return out;
}

// 规则入口：入参为各页 page_data[*].display_html 的字符串数组，回传还原后的数字串数组
function cssOffsets(pages) {
  var list = typeof pages === 'string' ? JSON.parse(pages) : (pages || []);
  var out = [];
  for (var i = 0; i < list.length; i++) {
    var v = typeof list[i] === 'string' ? list[i]
      : ((list[i] && list[i].display_html) || '');
    out.push(__cssDecodeOne(v));
  }
  return out;
}

// 页面通道入口：参数是"整篇页面 HTML"（供 req_engine: page 把原始响应文本原样递进来），
// 这里把其中的 JSON 取出来再走同一份还原实现。
function __cssOffsetEntry(rawText) {
  var text = String(rawText == null ? '' : rawText);
  var payload = null;
  try { payload = JSON.parse(text); } catch (e) { payload = null; }
  if (payload && payload.page_data) return cssOffsets(payload.page_data);
  return [];
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { cssOffsets: cssOffsets, __cssDecodeOne: __cssDecodeOne, __cssOffsetEntry: __cssOffsetEntry };
}
