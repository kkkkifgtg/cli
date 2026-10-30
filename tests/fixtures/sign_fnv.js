// 本地假站点用的签名算法夹具：FNV-1a 32 位十六进制。
// 纯 JS、零依赖、无浏览器 API —— 专门用来证明 sign 规则只依赖"脚本里有个全局函数"。
function fnv1a_hex(input) {
  let h = 0x811c9dc5;
  const s = String(input);
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i) & 0xff;
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return ('00000000' + h.toString(16)).slice(-8);
}
function sign(input) { return fnv1a_hex(input); }
