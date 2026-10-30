// 通用浏览器环境替身：让"站点自己的算法文件"能在 Node 里被调用（execjs 同路子）。
// 这里只有环境桩，不含任何站点知识——哪个文件、哪个函数、传什么参数，全部由规则给出。
'use strict';
function stubCtor(name) {
  const F = function () { return new Proxy({}, { get: () => F, apply: () => F }); };
  F.prototype = {};
  return F;
}
const el = {
  style: {}, appendChild() {}, setAttribute() {}, addEventListener() {}, remove() {},
  getContext() { return new Proxy({}, { get: () => () => 0 }); },
  querySelector() { return null; }, querySelectorAll() { return []; },
  classList: { add() {}, remove() {}, contains() { return false; } },
  value: '', textContent: '', innerHTML: '',
};
const NAMES = ['WheelEvent','MouseEvent','KeyboardEvent','PointerEvent','TouchEvent','Event','CustomEvent','Image','Audio',
  'Worker','MutationObserver','IntersectionObserver','ResizeObserver','RTCPeerConnection','WebSocket','XMLHttpRequest',
  'FontFace','Element','HTMLElement','Node','DocumentFragment','CSS','History','Location','Notification','ServiceWorker',
  'Blob','File','FileReader','CanvasRenderingContext2D','Path2D','ImageData'];
const g = {
  console: { log() {}, error() {}, warn() {}, info() {}, table() {}, group() {} },
  document: {
    addEventListener() {}, removeEventListener() {}, getElementById() { return null; },
    querySelector() { return null; }, querySelectorAll() { return []; }, createElement() { return el; },
    createTextNode() { return {}; }, getElementsByTagName() { return []; }, getElementsByClassName() { return []; },
    body: el, head: el, documentElement: el, cookie: '',
  },
  navigator: {
    appName: 'Netscape', appVersion: '5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    platform: 'Win32', language: 'zh-CN', languages: ['zh-CN', 'zh'], onLine: true, doNotTrack: null,
    plugins: { length: 0, refresh() {} }, mimeTypes: { length: 0 }, webdriver: false,
    hardwareConcurrency: 8, deviceMemory: 8, maxTouchPoints: 0, vendor: 'Google Inc.', product: 'Gecko',
    sendBeacon() { return false; }, mediaDevices: {}, connection: {}, userAgentData: {}, credentials: {}, storage: {},
    permissions: { query() { return Promise.resolve({ state: 'prompt' }); } }, clipboard: {},
  },
  localStorage: { getItem() { return null; }, setItem() {}, removeItem() {}, clear() {}, key() { return null; }, length: 0 },
  sessionStorage: { getItem() { return null; }, setItem() {}, removeItem() {}, clear() {}, key() { return null; }, length: 0 },
  screen: { width: 1920, height: 1080, availWidth: 1920, availHeight: 1040, colorDepth: 24, pixelDepth: 24 },
  location: { href: 'https://example.invalid/', search: '', hash: '', hostname: 'example.invalid',
              pathname: '/', protocol: 'https:', host: 'example.invalid', origin: 'https://example.invalid',
              reload() {}, assign() {}, replace() {} },
  history: { pushState() {}, replaceState() {}, back() {}, forward() {}, go() {}, length: 1, state: null },
  setInterval() { return 0; }, clearInterval() {}, setTimeout(cb) { try { cb && cb(); } catch (e) {} return 0; },
  clearTimeout() {}, setImmediate() { return 0; }, requestAnimationFrame() { return 0; }, cancelAnimationFrame() {},
  alert() {}, confirm() { return false; }, prompt() { return null; }, open() { return null; },
  focus() {}, blur() {}, scrollBy() {}, scrollTo() {}, getComputedStyle() { return {}; }, matchMedia() { return { matches: false, addListener() {}, addEventListener() {} }; },
  JSON, Math, Number, Boolean, String, Array, Object, Date, RegExp, Error, Function, isNaN, isFinite,
  parseInt, parseFloat, encodeURIComponent, decodeURIComponent, encodeURI, decodeURI, escape, unescape,
  atob: (s) => Buffer.from(String(s), 'base64').toString('binary'),
  btoa: (s) => Buffer.from(String(s), 'binary').toString('base64'),
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve('') }),
  XMLHttpRequest: stubCtor('XMLHttpRequest'), jQuery: Object.assign(() => el, { fn: {}, ajax() { return Promise.resolve({}); } }),
  crypto: { getRandomValues(a) { for (let i = 0; i < (a ? a.length : 0); i++) a[i] = i % 256; return a; },
            randomUUID() { return '00000000-0000-4000-8000-000000000000'; } },
  performance: { now() { return 0; }, timing: {}, getEntriesByType() { return []; }, mark() {}, measure() {} },
  TextEncoder, TextDecoder, URL, URLSearchParams, Uint8Array, Uint16Array, Uint32Array, Int32Array,
  ArrayBuffer, DataView, Float32Array, Float64Array, Promise, Map, Set, WeakMap, WeakSet, Proxy, Reflect, Symbol,
  addEventListener() {}, removeEventListener() {}, dispatchEvent() { return true; }, postMessage() {},
  structuredClone: (x) => x,
};
for (const n of NAMES) if (!(n in g)) g[n] = stubCtor(n);
g.window = g; g.self = g; g.top = g; g.parent = g; g.globalThis = g; g.frames = [g]; g.$ = g.jQuery;
g.module = undefined; g.exports = undefined; g.require = undefined;   // 站点脚本里不该拿到 Node 能力
module.exports = { g };
