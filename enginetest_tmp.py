
import sys, json, urllib.request, http.cookiejar, os
sys.stdout.reconfigure(encoding='utf-8')
from cncrawler import browser, rules
from cncrawler.derive import run_in_browser
base = "https://www.spiderdemo.cn"
cj = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
req = urllib.request.Request(base+"/admin_I/api/auth/login", data=json.dumps({"username":os.environ["FLOW_USER"],"password":os.environ["FLOW_PASS"]}).encode(),
    headers={"Content-Type":"application/json","Origin":base,"Referer":base+"/admin/login","User-Agent":"Mozilla/5.0"})
op.open(req, timeout=30).read()
ck = {c.name: c.value for c in cj}
print("cookies:", list(ck))
url = "https://www.spiderdemo.cn/sec1/wasm_challenge/?challenge_type=wasm_challenge"
for attempt in range(3):
    try:
        v = run_in_browser(url, "encrypt_simple", ["wasm_challenge_page_1", "1792824173"], timeout=40, cookies=ck)
        print("OK", attempt, str(v)[:60])
        break
    except Exception as e:
        print("FAIL", attempt, str(e)[:200])
browser.close_browser()

