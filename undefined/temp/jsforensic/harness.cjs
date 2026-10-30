
const vm = require('node:vm');
function autoStub(name){
  const f = function(){ return f; };
  return new Proxy(f, {
    get(t,k){
      if (k === Symbol.toPrimitive) return ()=>'';
      if (k === 'then') return undefined;
      if (k === 'toString') return ()=>'';
      if (k === 'valueOf') return 0;
      if (k === 'length') return 0;
      if (typeof k === 'symbol') return undefined;
      if (k === 'style' || k === 'dataset') return {};
      if (k === 'userAgent') return 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36';
      if (k === 'now') return ()=> 1730000000000;
      return autoStub(String(k));
    },
    apply(){ return autoStub(name+'()'); },
    construct(){ return {}; },
    set(){ return true; },
    has(){ return true; },
  });
}
function buildConsole(logArr){
  const sink = (...a)=>{ try{ logArr.push(a.map(x=>{ try{ return typeof x==='string'?x:JSON.stringify(x);}catch(e){ return String(x);} }).join(' | ')); }catch(e){} };
  return { log:sink, warn:sink, error:sink, info:sink, debug:sink, trace:sink, table:sink, dir:sink, group:sink, groupEnd:sink, time:sink, timeEnd:sink, assert:sink, count:sink, clear:sink };
}
function makeRealGlobals(opts){
  const logs = opts.logs;
  const g = {
    console: buildConsole(logs),
    setTimeout: (fn,ms)=>{ try{ if (typeof fn==='function' && (ms||0) <= 60000) fn(); }catch(e){} return 0; },
    setInterval: ()=>0, clearTimeout(){}, clearInterval(){},
    requestAnimationFrame: (fn)=>{ try{ fn && fn(0); }catch(e){} return 0; }, cancelAnimationFrame(){},
    atob: s=>Buffer.from(String(s),'base64').toString('binary'),
    btoa: s=>Buffer.from(String(s),'binary').toString('base64'),
    escape: encodeURIComponent, unescape: decodeURIComponent,
    encodeURIComponent, decodeURIComponent,
    JSON, Math, Date, RegExp, Error, TypeError, RangeError, String, Number, Boolean, Array, Object, Symbol, Map, Set, WeakMap, WeakSet, Promise, Proxy, Reflect, Function, EvalError,
    Uint8Array, Uint16Array, Uint32Array, Int8Array, Int16Array, Int32Array, Float32Array, Float64Array, ArrayBuffer, DataView, BigInt, TextEncoder, TextDecoder, URL, URLSearchParams, isNaN, isFinite, parseInt, parseFloat,
    navigator: { userAgent:'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36', appVersion:'5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36', platform:'Win32', language:'zh-CN', languages:['zh-CN','en'], hardwareConcurrency:8, maxTouchPoints:0, vendor:'Google Inc.', vendorSub:'', webdriver:false, doNotTrack:null, plugins:{length:0}, mimeTypes:{length:0}, javaEnabled:()=>false, sendBeacon:()=>true, product:'Chrome', productSub:'20030107' },
    location: { href:'https://www.spiderdemo.cn/sec1/header_check/?challenge_type=header_check', protocol:'https:', host:'www.spiderdemo.cn', hostname:'www.spiderdemo.cn', port:'', pathname:'/sec1/header_check/', search:'?challenge_type=header_check', hash:'', origin:'https://www.spiderdemo.cn', reload(){}, assign(){}, replace(){}, toString(){return 'https://www.spiderdemo.cn/sec1/header_check/?challenge_type=header_check';} },
    localStorage: { _m:{}, getItem(k){return null;}, setItem(){}, removeItem(){}, clear(){}, key(){return null;}, length:0 },
    sessionStorage: { getItem(){return null;}, setItem(){}, removeItem(){}, clear(){}, key(){return null;}, length:0 },
    performance: { now:()=>1234.5, timing:{navigationStart:1730000000000, loadEventStart:1730000002000, domContentLoadedEventStart:1730000001000}, memory:{jsHeapSizeLimit:2147483648, totalJSHeapSize:10000000, usedJSHeapSize:5000000}, getEntries:()=>[], getEntriesByName:()=>[], getEntriesByType:()=>[], mark(){}, measure(){}, timeOrigin:1730000000000 },
    screen: { width:1920, height:1080, availWidth:1920, availHeight:1040, availLeft:0, availTop:0, colorDepth:24, pixelDepth:24, orientation:{type:'landscape-primary', angle:0} },
    history: { pushState(){}, replaceState(){}, back(){}, forward(){}, go(){}, length:2, state:null, scrollRestoration:'auto' },
    crypto: { getRandomValues: a=>{ for(let i=0;i<a.length;i++) a[i]=(i*7+3)&0xff; return a; }, randomUUID:()=>'00000000-0000-4000-8000-000000000000' },
    document: (()=>{ const el=()=>{ const e={ style:{}, classList:{add(){},remove(){},toggle(){},contains(){return false}}, setAttribute(){}, getAttribute(){return null;}, removeAttribute(){}, addEventListener(){}, removeEventListener(){}, appendChild(){return e;}, removeChild(){return e;}, insertBefore(){return e;}, querySelector(){return el();}, querySelectorAll(){return [];}, getElementById(){return el();}, getElementsByTagName(){return [];}, innerHTML:'', outerHTML:'', textContent:'', innerText:'', value:'', dataset:{}, children:[], childNodes:[], attributes:[], parentNode:el(), firstChild:null, tagName:'DIV', id:'', className:'', type:'', href:'', src:'', focus(){}, blur(){}, click(){}, scrollIntoView(){}, getBoundingClientRect(){return {top:0,left:0,width:100,height:30,bottom:30,right:100,x:0,y:0};}, contains(){return false;}, cloneNode(){return el();}, remove(){}, closest(){return null;}, dispatchEvent(){return true;}, toDataURL:()=>'data:image/png;base64,', getContext:()=>null }; return e; }; return { documentElement:el(), head:el(), body:el(), title:'T1-请求头检测', referrer:'https://www.spiderdemo.cn/admin_I/', cookie:'', domain:'www.spiderdemo.cn', URL:location.href, readyState:'complete', hidden:false, visibilityState:'visible', characterSet:'UTF-8', charset:'UTF-8', doctype:{publicId:''}, createElement:()=>el(), createElementNS:()=>el(), createTextNode:()=>el(), createDocumentFragment:()=>el(), createEvent:()=>({initEvent(){},initCustomEvent(){}}), getElementById:()=>el(), querySelector:()=>el(), querySelectorAll:()=>[], addEventListener(){}, removeEventListener(){}, attachEvent(){}, write(){}, writeln(){}, open(){}, close(){}, getElementsByTagName:()=>[], getElementsByName:()=>[], getElementsByClassName:()=>[], scripts:[], images:[], links:[], forms:[], all:[], activeElement:el(), currentScript:el(), hasFocus:()=>true, dispatchEvent:()=>true, execCommand:()=>false, createRange:()=>({selectNodeContents(){},cloneRange(){return{};},getClientRects(){return [];},setStart(){},setEnd(){}}), fonts:{ready:Promise.resolve(),check:()=>true}, defaultView:null }; })(),
    XMLHttpRequest: function XHR(){ return { open(){}, send(){}, setRequestHeader(){}, getAllResponseHeaders:()=>'', getResponseHeader:()=>null, addEventListener(){}, removeEventListener(){}, abort(){}, overrideMimeType(){}, setAttribute(){}, readyState:4, status:200, statusText:'OK', responseText:'', response:null, withCredentials:false, upload:{addEventListener(){}}, onreadystatechange:null }; },
    fetch: (u,o)=>Promise.resolve({ ok:true, status:200, statusText:'OK', headers:{get:()=>null, forEach(){}}, json:()=>Promise.resolve({}), text:()=>Promise.resolve(''), clone(){return this;} }),
    Event: function(t,o){ return { type:t, ...o }; }, CustomEvent: function(t,o){ return { type:t, detail:(o&&o.detail) }; },
    MutationObserver: function(){ return { observe(){}, disconnect(){}, takeRecords:()=>[] }; },
    IntersectionObserver: function(){ return { observe(){}, unobserve(){}, disconnect(){} }; },
    ResizeObserver: function(){ return { observe(){}, disconnect(){} }; },
    Worker: function(){ return { postMessage(){}, terminate(){}, addEventListener(){}, onmessage:null }; },
    SharedWorker: function(){ return { port:{ postMessage(){}, start(){} }, addEventListener(){} }; },
    Blob: function(parts,opts){ return { size:0, type:'', text:()=>Promise.resolve(''), arrayBuffer:()=>Promise.resolve(new ArrayBuffer(0)), slice(){return this;} }; },
    File: function(){ return {}; }, FileReader: function(){ return { readAsText(){}, readAsDataURL(){}, onload:null, onloadend(){}, onerror(){} }; },
    Image: function(){ return { addEventListener(){}, removeEventListener(){}, src:'', width:1, height:1, decode:()=>Promise.resolve(), onload:null, onerror:null }; },
    WebSocket: function(){ return { send(){}, close(){}, addEventListener(){}, readyState:1 }; },
    alert(){}, confirm:()=>true, prompt:()=>null, open:()=>null, close(){}, focus(){}, blur(){}, scroll(){}, scrollTo(){}, scrollBy(){}, getComputedStyle:()=>({ getPropertyValue:()=>'' }), matchMedia:()=>({ matches:false, addListener(){}, addEventListener(){}, media:'' }),
    innerWidth:1920, innerHeight:900, outerWidth:1920, outerHeight:1040, devicePixelRatio:1, screenX:0, screenY:0, screenLeft:0, screenTop:0, frameElement:null, frames:[], length:0, name:'', origin:'https://www.spiderdemo.cn',
    addEventListener(){}, removeEventListener(){}, dispatchEvent:()=>true, postMessage(){}, atobExists:true,
    btoaSafe: null,
    cookieStore: { get:()=>undefined, set(){return Promise.resolve();}, delete(){return Promise.resolve();}, addEventListener(){}, getAll:()=>Promise.resolve([]) },
    indexedDB: { open:()=>({ addEventListener(){}, onsuccess:null, onerror:null, result:{ createObjectStore(){}, transaction:()=>({ objectStore:()=>({ get:()=>({ addEventListener(){} }), put:()=>({}) }) }) } }) },
    caches: { open:()=>Promise.resolve({}) },
    webkitRequestFileSystem: undefined, mozRequestFileSystem: undefined,
    Notification: function(){ return {}; },
    CryptoJS: { MD5:s=>({toString:()=>'MD5:'+s}), HmacMD5:(m,k)=>({toString:()=>'HMACMD5:'+m+'|'+k}), SHA1:s=>({toString:()=>'SHA1:'+s}), SHA256:s=>({toString:()=>'SHA256:'+s}), HmacSHA256:(m,k)=>({toString:()=>'HMACSHA256:'+m+'|'+k}), HmacSHA1:(m,k)=>({toString:()=>'HMACSHA1:'+m+'|'+k}), enc:{ Utf8:{ stringify:x=>String(x), parse:x=>({sigBytes:[String(x).length]}) }, Hex:{ stringify:x=>String(x), parse:x=>({}) }, Base64:{ stringify:x=>String(x), parse:x=>({}) } }, lib:{ WordArray:function(){ return {}; } } },
    $: null, jQuery: null,
    process: undefined, require: undefined, module: undefined, exports: undefined, define: undefined, global: undefined,
  };
  g.window = g; g.self = g; g.globalThis = g; g.top = g; g.parent = g; g.window.top = g; g.window.parent = g;
  g.document.defaultView = g;
  const jq = function(sel){ const r = jq.fn(); return r; };
  jq.fn = function(){ const o = { ajax:(opts)=>Promise.resolve({}), get:()=>{}, post:()=>{}, getJSON:()=>{}, addClass(){return o;}, removeClass(){return o;}, on(){return o;}, off(){return o;}, trigger(){return o;}, html(){return o;}, text(){return o;}, val(){return o;}, attr(){return o;}, css(){return o;}, append(){return o;}, find(){return o;}, each(){return o;}, ready(cb){try{cb&&cb();}catch(e){} return o;}, ajaxSetup(){}, extend:Object.extend||Object.assign, eachArr(){}, length:0 }; return o; };
  jq.ajax = (opts)=>Promise.resolve({});
  jq.get = ()=>{}; jq.post = ()=>{}; jq.extend = Object.assign; jq.each = ()=>{};
  g.$ = jq; g.jQuery = jq;
  return g;
}
function runWithReal(srcText, filename, opts){
  opts = opts || {};
  const logs = [];
  const g = makeRealGlobals({logs});
  const context = vm.createContext(g);
  if (opts.preload) { for (const [name, code] of Object.entries(opts.preload)) vm.runInContext(code, context, {filename:name}); }
  let err = null;
  try { vm.runInContext(srcText, context, {filename:filename||'injected.js', timeout: opts.timeout||60000}); }
  catch (e) { err = (e && e.constructor && e.constructor.name) + ': ' + (e && e.message); }
  return { g, context, logs, err };
}
function runWithProxy(srcText, filename, opts){
  opts = opts || {};
  const logs = [];
  const real = makeRealGlobals({logs});
  const target = Object.assign({}, real);
  const seen = new Set(Object.keys(real));
  const proxy = new Proxy(target, {
    get(t,k){
      if (typeof k === 'symbol') { if (k===Symbol.unscopables) return undefined; return t[k]; }
      if (k in t) return t[k];
      seen.add(k);
      return autoStub(String(k));
    },
    has(t,k){ return true; },
    set(t,k,v){ t[k]=v; seen.add(k); return true; },
  });
  target.window = target; target.self = target; target.globalThis = target; target.top = target; target.parent = target;
  const context = vm.createContext(proxy);
  let err = null;
  try { vm.runInContext(srcText, context, {filename:filename||'injected.js', timeout: opts.timeout||60000}); }
  catch (e) { err = (e && e.constructor && e.constructor.name) + ': ' + (e && e.message); }
  return { g: target, context, logs, err, seen: [...seen] };
}
module.exports = { runWithReal, runWithProxy, makeRealGlobals, autoStub };
