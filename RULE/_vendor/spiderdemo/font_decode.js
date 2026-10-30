// T8 字体反爬：把接口返回的 page_data（按字体字形编码的串）解回页面上真正显示的数字。
//
// 站点结构（已逐页实测）：字体是同 10 个字形（Font Awesome 数字轮廓）的 TTF，
// 每页只把 cmap 打乱一次，并且恒定满足  gid - 1 == 该字形真正代表的数字
// （逐页校验：gid1..gid10 的轮廓哈希完全一致，顺序即 1,2,3,4,5,6,7,8,9,0）。
// 因此解码只需读 cmap：数字 = cmap[码点] - 1。
// 该函数对字体结构做严格自检，任何不符预期（缺码点/映射重复/越界）都直接抛错，
// 绝不"猜"一个答案出来。
'use strict';

function _u16(b, o) { return (b[o] << 8) | b[o + 1]; }
function _u32(b, o) {
  return ((b[o] * 0x1000000) + (b[o + 1] << 16) + (b[o + 2] << 8) + b[o + 3]) >>> 0;
}

function _bytes(b64) {
  const bin = atob(String(b64 || ''));
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i) & 0xff;
  return out;
}

function _tables(raw) {
  const n = _u16(raw, 4);
  const tabs = {};
  for (let k = 0; k < n; k++) {
    const o = 12 + 16 * k;
    const tag = String.fromCharCode(raw[o], raw[o + 1], raw[o + 2], raw[o + 3]);
    const off = _u32(raw, o + 8), len = _u32(raw, o + 12);
    tabs[tag] = raw.subarray(off, off + len);
  }
  return tabs;
}

// 支持 format 4（站点当前使用）与 format 12（预留），返回 {码点: gid}
function _cmap(d) {
  const n = _u16(d, 2);
  const out = {};
  for (let k = 0; k < n; k++) {
    const off = _u32(d, 8 + 8 * k);
    const fmt = _u16(d, off);
    if (fmt === 4) {
      const segX2 = _u16(d, off + 6), seg = segX2 / 2;
      let p = off + 14;
      const end = [], start = [], delta = [], roff = [];
      for (let s = 0; s < seg; s++) end.push(_u16(d, p + 2 * s));
      p += segX2 + 2;
      for (let s = 0; s < seg; s++) start.push(_u16(d, p + 2 * s));
      p += segX2;
      for (let s = 0; s < seg; s++) delta.push((_u16(d, p + 2 * s) << 16) >> 16);
      p += segX2;
      const roffPos = p;
      for (let s = 0; s < seg; s++) roff.push(_u16(d, p + 2 * s));
      for (let s = 0; s < seg; s++) {
        const hi = Math.min(end[s], 0xfffe);
        for (let cp = start[s]; cp <= hi; cp++) {
          let g;
          if (roff[s] === 0) {
            g = (cp + delta[s]) & 0xffff;
          } else {
            g = _u16(d, roffPos + 2 * s + roff[s] + 2 * (cp - start[s]));
            if (g) g = (g + delta[s]) & 0xffff;
          }
          if (g && out[cp] === undefined) out[cp] = g;
        }
      }
    } else if (fmt === 12) {
      const ng = _u32(d, off + 12);
      let p = off + 16;
      for (let k2 = 0; k2 < ng; k2++) {
        const sc = _u32(d, p), ec = _u32(d, p + 4), sg = _u32(d, p + 8);
        p += 12;
        for (let cp = sc; cp <= ec; cp++) {
          if (out[cp] === undefined) out[cp] = sg + (cp - sc);
        }
      }
    }
  }
  return out;
}

// 入口：入参 [page_data 数组, b64Font] -> 解码后的四位数字串数组
function decodeFontNumbers(pageData, b64Font) {
  const tabs = _tables(_bytes(b64Font));
  if (!tabs.cmap) throw new Error('字体缺少 cmap 表，结构不符预期');
  const cm = _cmap(tabs.cmap);
  const digitOf = [];
  for (let i = 0; i < 10; i++) {
    const gid = cm[0x30 + i];
    if (gid === undefined) throw new Error('cmap 缺少数字码点 ' + (0x30 + i));
    digitOf.push(gid - 1);
  }
  const used = {};
  for (let i = 0; i < 10; i++) {
    const d = digitOf[i];
    if (d < 0 || d > 9) throw new Error('gid 映射越界：' + digitOf.join(','));
    if (used[d] !== undefined) throw new Error('gid 映射重复（字体结构与假设不符）：' + digitOf.join(','));
    used[d] = 1;
  }
  const out = [];
  const list = pageData || [];
  for (let i = 0; i < list.length; i++) {
    const str = String(list[i]);
    let t = '';
    for (let j = 0; j < str.length; j++) {
      const code = str.charCodeAt(j);
      if (code < 0x30 || code > 0x39) throw new Error('page_data 含非数字字符：' + str);
      t += String(digitOf[code - 0x30]);
    }
    out.push(t);
  }
  return out;
}
