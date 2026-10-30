// 规则引擎的 JS 签名驱动器：通用能力，不含任何站点知识。
// 用法：node sign_driver.js <环境JSON文件> <算法文件> <函数名> <参数JSON数组>
'use strict';
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function loadEnv() {
  const { g } = require(path.join(__dirname, 'browser_env.js'));
  return g;
}

function run(scriptPath, fnName, args) {
  const g = loadEnv();
  vm.createContext(g);
  const code = fs.readFileSync(scriptPath, 'utf8');
  // 站点脚本常自带顶层执行（DOM 就绪钩子等），抛错也继续：签名函数通常已声明完成
  try { vm.runInContext(code, g, { timeout: 20000, filename: scriptPath }); } catch (e) { g.__load_error = String(e); }
  let target = g[fnName];
  if (typeof target !== 'function') {
    // 允许 "a.b.c" 形式的全局路径（混淆文件常把函数挂在某个全局对象上）
    target = String(fnName).split('.').reduce((o, k) => (o == null ? o : o[k]), g);
  }
  if (typeof target !== 'function') {
    throw new Error('算法文件里没有可调用的全局函数 ' + fnName +
                    (g.__load_error ? ('（脚本执行报错：' + g.__load_error + '）') : ''));
  }
  return target.apply(null, args);
}

const [scriptPath, fnName, argsJson] = process.argv.slice(2);
let args = [];
try { args = JSON.parse(argsJson || '[]'); } catch (e) { console.error('参数 JSON 解析失败：' + e); process.exit(2); }
try {
  const value = run(scriptPath, fnName, args);
  process.stdout.write(JSON.stringify({ ok: true, value: value === undefined ? null : value }));
} catch (e) {
  console.error(String(e && e.stack ? e.stack : e));
  process.exit(3);
}
