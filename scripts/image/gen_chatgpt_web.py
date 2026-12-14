#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""provider = chatgpt_web：用本机 Chrome 的登录态（cookie）驱动 chatgpt.com 出图。

✅ 状态：2026-10-20 端到端跑通（超值底板 856x2048 英雄带，出图 1201x1309，文字保真）。

⚠ 当天上午同一台机器上 chatgpt.com 三路出口 TLS 全超时（出口侧封 OpenAI），
   下午恢复。所以本 provider 依然把「不可达 / 未登录 / 额度用尽」一律判成 rc=3（黄），
   Jenkins 里不阻断整个 job —— 这是环境问题，不是代码缺陷。

🔴 登录态来自**复制**的 Chrome profile（Cookies + Local State + Preferences），
   不要让 Chrome 自己去解密重写：cookie 一旦经 CDP addCookies 重建就会失效
   （Chrome 155 的分片 __Secure-next-auth.session-token.0/.1 重建后不被认），
   实测只有「整份 profile 交给 Chrome 自己读」才进得去。

为什么不用 API
--------------
用户诉求是「用浏览器 cookie 调 chatgpt.com」，走的是包月订阅额度而不是 API 计费。
所以这里刻意不读 OPENAI_API_KEY，只复用一个已登录的 Chrome profile。

流程
----
1. 预检：代理能否真的和 chatgpt.com 完成 TLS 握手（不要等 Chrome 起来才发现被墙）
2. 复制最小 profile（Cookies / Preferences / Local State）到临时目录 —— 不碰用户正在用的 profile
3. 起 Chrome（--remote-debugging-port，必须 --no-sandbox --disable-gpu，本机沙箱里否则起不来）
4. 交给 node driver（playwright-core connectOverCDP）：上传图 → 填提示词 → 等出图 → 取回
5. 无论成败都杀 Chrome、删临时 profile（里面是明文可解的登录态）

用法
----
    gen_chatgpt_web.py --image SRC.png --prompt-file prompt.txt --out gen.png \
        [--proxy http://127.0.0.1:7890] [--profile "Profile 5"] [--timeout 300] [--check-only]

退出码：0 成功 / 1 失败 / 2 用法 / 3 环境不可用（黄，不阻断；含「出图额度已用尽」）
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:                                                          # macOS/Linux 走 flock
    import fcntl
except ImportError:                                           # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_DATA = Path.home() / "Library/Application Support/Google/Chrome"
HERE = Path(__file__).resolve().parent
DRIVER = HERE / "chatgpt_web_driver.mjs"
RC_OK, RC_FAIL, RC_USAGE, RC_WARN = 0, 1, 2, 3
# 内部信号（都不对外暴露，main 里转成 RC_WARN）：
#   RC_QUOTA   = driver rc=4：账号级额度用尽 → 先尝试自动换号
#   RC_REFUSED = driver rc=5：模型安全策略拒绝 → 重试/换号都没用，必须改提示词
RC_QUOTA = 5
RC_REFUSED = 6


def log(msg: str) -> None:
    print(f"[chatgpt_web] {msg}", flush=True)


def find_sunbrowser_ports(exclude: int | None = None) -> list[int]:
    """反查 AdsPower / SunBrowser 的 CDP 端口（已登录的另一个账号）。

    直接复用 find_browser_cdp.py 的实现（进程 → lsof → 试 /json/version），
    这里只多做一件事：**排除当前正在用的端口**，否则「换号」会连回同一个额度已空的账号。
    """
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import find_browser_cdp as fb
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 反查端口失败（{e}）")
        return []
    cand: list[tuple[int, int]] = []
    for pid in fb.candidate_pids():
        for port in fb.listening_ports(pid):
            if exclude and port == exclude:
                continue
            info = fb.probe(port)
            if info:
                cand.append((info.get("chatgpt_tabs", 0), port))
    # 优先「已经开着 chatgpt 标签」的，其次端口小（稳定）
    cand.sort(key=lambda t: (-t[0], t[1]))
    return [p for _, p in cand]


def read_fail(out: Path) -> dict:
    """读 driver 落的结构化失败证据 `<out>.fail.json`（reason / message / reset / url）。

    🔴 2026-10-21：额度用尽以前只体现在「页面尾部文本」里，人要自己去控制台里捞。
       现在 driver 命中即退出 rc=4 并落这个文件，这里读出来直接进 Jenkins 摘要与 artifacts。
    """
    p = Path(str(out) + ".fail.json")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _ledger():
    """额度台账（同目录 provider_ledger.py）。导入失败返回 None —— 台账只是加速器，缺了照样能跑。"""
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import provider_ledger as pl
        return pl
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 导入 provider_ledger 失败（{e}）：本轮不做额度台账记忆")
        return None


def find_node() -> str | None:
    cand = [os.environ.get("NODE_BIN"), shutil.which("node"),
            "/Users/wangxufeng/.workbuddy/binaries/node/versions/22.22.2-6/bin/node",
            "/usr/local/bin/node"]
    for c in cand:
        if c and Path(c).is_file():
            return c
    return None


def find_playwright_core() -> str | None:
    cand = [os.environ.get("PW_CORE"),
            "/usr/local/lib/node_modules/agent-browser/node_modules/playwright-core",
            "/usr/local/lib/node_modules/playwright-core"]
    for c in cand:
        if c and Path(c, "package.json").is_file():
            return c
    return None


def probe(url_host: str, proxy: str | None, timeout: float = 12.0) -> tuple[bool, str]:
    """显式做一次 CONNECT + TLS 握手。

    只用 HTTP 探活是不够的：这些出口对 chatgpt.com 的典型表现正是
    「CONNECT 200 established，随后 TLS 握手一直不返回」——必须握到手才能算通。
    """
    try:
        if proxy:
            host, port = proxy.replace("http://", "").split(":")[:2]
            sock = socket.create_connection((host, int(port)), timeout=timeout)
            sock.sendall(f"CONNECT {url_host}:443 HTTP/1.1\r\nHost: {url_host}:443\r\n\r\n".encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(1024)
                if not chunk:
                    return False, "代理提前断开"
                head += chunk
            if b" 200 " not in head.split(b"\r\n")[0] + b" ":
                return False, f"CONNECT 被拒：{head.split(b'\r\n')[0].decode(errors='replace')}"
        else:
            sock = socket.create_connection((url_host, 443), timeout=timeout)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with ctx.wrap_socket(sock, server_hostname=url_host) as tls:
            tls.settimeout(timeout)
            tls.do_handshake()
            return True, f"TLS 就绪（{tls.version()}）"
    except Exception as e:                                   # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def probe_any(proxy: str | None) -> tuple[bool, str]:
    """先试直连（本机 ClashX 的 TUN 模式把 fake-ip 整段接走），不通再试显式代理。

    只试一条路会误判：上午封的是代理出口、直连压根没试；下午通了但 7890 那台
    东京节点仍是死的。两条都试完才下结论。
    """
    ok, detail = probe("chatgpt.com", None)
    if ok:
        return True, f"直连 {detail}"
    ok2, detail2 = probe("chatgpt.com", proxy) if proxy else (False, "未配置代理")
    if ok2:
        return True, f"经 {proxy} {detail2}"
    return False, f"直连 {detail}；代理 {detail2}"



def copy_min_profile(dest: Path, profile: str) -> bool:
    """只复制登录必需的三样东西，别把几个 GB 的 profile 搬来搬去。"""
    src = CHROME_DATA / profile
    if not (src / "Cookies").is_file():
        log(f"🔴 找不到 {src/'Cookies'}")
        return False
    (dest / profile).mkdir(parents=True, exist_ok=True)
    for f in ("Cookies", "Preferences", "Secure Preferences"):
        s = src / f
        if s.is_file():
            # Chrome 运行时会锁 Cookies（-journal/-wal），复制副本即可
            shutil.copy2(s, dest / profile / f)
    ls = CHROME_DATA / "Local State"
    if ls.is_file():
        shutil.copy2(ls, dest / "Local State")

    # ★ 2026-12-09：只搬 Cookies/Preferences 的时代结束了。
    #   ChatGPT 新版前端（用户 profile 里已有 `codex_composer_mode` 这个 cookie，说明首页
    #   已切到 Codex 风格 composer）把「登录后进入工作区」的会话状态放在 Local Storage；
    #   缺了它，页面骨架能渲染、附件按钮（input[type=file]）也在，但 composer 永远挂不出来
    #   —— 表现就是 `locator.waitFor('#prompt-textarea, div[contenteditable="true"]')`
    #   40s 超时。TD 抖音出图 2026-11-20 22:07 之后连续 19 天全是这个形态。
    #   体积可控（Local Storage ~14MB / Session Storage ~24KB），IndexedDB 动辄几百 MB 仍不搬。
    #   复制失败只告警不阻断：老账号缺存储也该继续走心跳/出图流程。
    #   关闭开关：TD_GEN_PROFILE_STORAGE=0
    if str(os.environ.get("TD_GEN_PROFILE_STORAGE", "1")).strip().lower() not in ("0", "false", "no", "off", ""):
        for sub in ("Local Storage", "Session Storage"):
            s = src / sub
            if not s.is_dir():
                continue
            try:
                shutil.copytree(s, dest / profile / sub, dirs_exist_ok=True)
            except Exception as exc:  # noqa: BLE001
                log(f"⚠ 复制 {sub} 失败（忽略，继续）：{exc}")
    return True


def wait_cdp(port: int, deadline: float) -> bool:
    import urllib.request
    url = f"http://127.0.0.1:{port}/json/version"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as r:
                if r.status == 200:
                    return True
        except Exception:                                    # noqa: BLE001
            time.sleep(0.5)
    return False


def text_ping(prompt_file: Path, out: Path, port: int, timeout: int) -> int:
    """纯文本心跳：只发一句话等一句回复，不建图。与 gen_gemini.py --text-ping 对称。

    🔴 为什么需要它（2026-11-04 用户报障）：
       gen_pace._ping_once 以前把心跳**硬编码**发给 gen_gemini.py，于是 GPT 账号的心跳
       实际戳的是 Gemini 页面 —— 既养不了 GPT 的会话，又白给 Google 多送一次请求
       （2026-10-30 刚因为出图节奏被判「绕过用量限制」封过号）。心跳必须打在自己这条通道上。

    退出码对齐 gen_pace.maybe_heartbeat 的判读口径（和 gen_gemini 的 text-ping 一致）：
       0 = 有回复（会话活着）
       3 = 需要登录 / 被拦 → gen_pace 记 no_google，24h 内不再戳这台
       4 = 额度/频率受限 → 只记日志，不封号
       1 = 其它失败
    """
    node, pw = find_node(), find_playwright_core()
    if not node or not pw:
        log(f"🔴 心跳缺少依赖：node={node} playwright-core={pw}")
        return RC_FAIL
    if not DRIVER.is_file():
        log(f"🔴 缺驱动 {DRIVER}")
        return RC_FAIL
    if not wait_cdp(port, time.time() + 5):
        log(f"🔴 心跳：端口 {port} 上没有 CDP 服务")
        # 不能返回 3：gen_pace 把 rc==3 读成「这台没登录 → 24h 别再戳」。
        # 端口不通只说明浏览器这会儿不在，下次开了就该照常戳，所以按普通失败报。
        return RC_FAIL

    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    env = dict(os.environ)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env["PW_KEEP_BROWSER"] = "1"          # 窗口是用户自己的浏览器，只断不关
    cmd = [node, str(DRIVER), "--cdp", f"http://127.0.0.1:{port}",
           "--prompt-file", str(prompt_file), "--out", str(out),
           "--timeout", str(timeout), "--pw", pw, "--text-ping"]
    log(f"   driver: chatgpt_web_driver  port={port}  文本心跳")
    try:
        drv = subprocess.run(cmd, timeout=timeout + 120, env=env)
    except subprocess.TimeoutExpired:
        log("🔴 心跳超时（driver 没在预算内返回）")
        return RC_FAIL
    rc = drv.returncode
    if rc == 0:
        log("   ✅ 心跳：有回复")
        return RC_OK
    if rc == 4:
        log("   ⚠ 心跳：ChatGPT 返回额度/频率受限（号还在，只是被限了）")
        return 4
    if rc == 3:
        log("   ⚠ 心跳：需要登录 / 被人机验证挡住（这台浏览器没有可用的 GPT 登录态）")
        return 3
    ping = Path(str(out) + ".ping.json")
    if ping.is_file():
        try:
            d = json.loads(ping.read_text(encoding="utf-8"))
            if d.get("detail"):
                log(f"   心跳结论：{str(d['detail'])[:200]}")
        except Exception:                                    # noqa: BLE001
            pass
    log(f"   🔴 心跳失败（driver rc={rc}）")
    return RC_FAIL


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="用 Chrome 登录态驱动 chatgpt.com 出图")
    ap.add_argument("--image", default="", help="作为参考图的本地文件（--text-ping 时不需要）")
    ap.add_argument("--prompt-file", required=True, help="提示词文件（restyle_pipeline prompt 的输出）")
    ap.add_argument("--out", required=True, help="生成图落盘路径")
    ap.add_argument("--proxy", default=os.environ.get("CHATGPT_PROXY", ""),
                    help="显式代理（默认空=走系统/TUN；直连不通时才用它）")
    ap.add_argument("--profile", default=os.environ.get("CHROME_PROFILE", "Profile 5"))
    ap.add_argument("--port", type=int, default=9333)
    ap.add_argument("--timeout", type=int, default=360, help="等图上限（秒）")
    ap.add_argument("--attempts", type=int, default=2,
                    help="整轮尝试次数（Chrome 中途掉线时重起一次；不可达/未登录/额度用尽不重试）")
    ap.add_argument("--crop-height", type=int, default=0,
                    help="参考图先从顶部裁到这么高（超长条底板只把「英雄带」喂给模型；0=整幅）")
    ap.add_argument("--reuse-cdp", action="store_true",
                    help="复用已经在跑的 Chrome 调试端口（本机调试用，此时不启动也不关闭 Chrome）")
    # 🔴 用户 2026-10-24 要求「后台画，不要每次都弹浏览器」：
    #    自建 Chrome 时加 --headless=new ⇒ 无窗口跑，CDP 与 driver 完全一样（连的还是复制出来的 profile）。
    #    注意它只对**自建**通道生效；--reuse-cdp / AdsPower 的 SunBrowser 是别人起的窗口，这里管不到。
    ap.add_argument("--headless", action="store_true",
                    help="自建 Chrome 以 --headless=new 后台跑（不弹窗，不占前台）；"
                         "对 --reuse-cdp / AdsPower 通道无效。⚠ 实测 chatgpt.com 在 headless 下"
                         "被反爬挡在「请稍候…」页（没有 input[type=file]）⇒ 出不了图，"
                         "要「后台画但不弹窗」请用 --background")
    ap.add_argument("--background", action="store_true",
                    help="后台画：真窗口模式（能过 Cloudflare）但窗口摆到屏幕外不抢视线。"
                         "比 --headless 实用：2026-10-24 实测 headless 被反爬拦死，本模式登录态正常")
    ap.add_argument("--grab-existing", action="store_true",
                    help="不发送，直接取当前 chatgpt 对话里已有的生成图。"
                         "图其实已经画好、只是 driver 没认出来时用它，别再烧一次额度")
    # 🔴 额度用尽默认自动换号：先接已开着的 SunBrowser，再让 AdsPower 现开一个 profile。
    #    关掉它（--no-auto-fallback）只在「明确要验证某个账号的额度」时用。
    ap.add_argument("--auto-fallback", dest="auto_fallback", action="store_true", default=True,
                    help="额度用尽时自动换号：已开着的 SunBrowser → AdsPower 现开一个 profile（默认开）")
    ap.add_argument("--no-auto-fallback", dest="auto_fallback", action="store_false",
                    help="额度用尽直接失败，不自动换号")
    ap.add_argument("--adspower-profiles", default=os.environ.get("ADSPOWER_PROFILES", ""),
                    help="指定换号顺序（逗号分隔的 AdsPower user_id），排在最前；留空=自动排"
                         "（上次成功的 → 今天没空的 → chatgpt cookie 多的）")
    ap.add_argument("--adspower-max-profiles", type=int,
                    default=int(os.environ.get("ADSPOWER_MAX_PROFILES", "3")),
                    help="最多现开几个号（默认 3）。每开一个都要等一次完整出图，别贪多")
    ap.add_argument("--allow-gamble", action="store_true",
                    default=(os.environ.get("TSG_ALLOW_GAMBLE", "").strip().lower()
                             in ("1", "true", "yes", "on")),
                    help="所有号都在额度封锁期内时，仍然挑最快恢复的那个硬试。"
                         "🔴 默认关：被拒之后继续开新对话，正是 Google 判「绕过用量限制」的行为")
    ap.add_argument("--fallback-budget", type=int,
                    default=int(os.environ.get("FALLBACK_BUDGET", "960")),
                    help="整条换号链的总时间预算（秒，默认 960=16 分钟）。用完就停，别把 job 拖爆")
    ap.add_argument("--adspower-stop-when-done", action="store_true",
                    help="换号成功后也关掉现开的那个号（默认留着：下次跑直接接入，不用再等启动）")
    ap.add_argument("--ignore-ledger", action="store_true",
                    help="忽略额度台账（provider_ledger.py）。默认会跳过「还没到恢复时间」的号，"
                         "免得每轮都拿同一个空号从头试；要验某个号的额度时加这个开关")
    # 🔴 2026-10-22 并发三项（用户要求）：
    #    ① 用完就关：额度用尽立刻关掉那台浏览器，别让一排空号浏览器挂着；
    #    ② 不许挤同一台：每个通道开画前抢独占租约（provider_ledger.lease_claim），
    #       多个任务同时开跑时各自拿不同的号 —— 以前两边会连进同一个 ChatGPT 标签页，
    #       互相覆盖提示词、拿回对方的图，还各报一次「额度用尽」；
    #    ③ 钉住本轮成功的那台：同一轮 batch 的第 2 张图直接接着它画，不重新猜。
    ap.add_argument("--owner", default=os.environ.get("TSG_LEASE_OWNER", ""),
                    help="租约 owner（Jenkins 传 TSG_LEASE_OWNER=$JOB_NAME-$BUILD_NUMBER）。"
                         "留空=本机名:pid")
    ap.add_argument("--lease-ttl", type=int, default=int(os.environ.get("TSG_LEASE_TTL", "1200")),
                    help="独占租约的 TTL（秒）。进程被 kill 时最多占这么久")
    ap.add_argument("--no-pin", action="store_true",
                    help="不读/不写「本轮钉住的浏览器」（排查换号逻辑时用）")
    ap.add_argument("--keep-browser-on-exhaust", action="store_true",
                    help="额度用尽后**不关**那台浏览器（默认关：省内存，也顺手把号放回池子）")
    # 🔴 2026-10-26（用户要求）：**同一个号两条通道**。GPT 额度用尽时先别换号 ——
    #    在**同一台浏览器**上改用第二通道接着画，两条都画不了才换号。
    #    这样一个号的可用额度 = chatgpt 的 6~9 张 + gemini 那一份（按 Google 账号算）。
    # 🔴 2026-11-01（用户要求，**反转了上面这条的默认**）：Google 封号太狠
    #    （2026-10-30 因出图节奏被判绕过用量限制直接封），第二通道默认**关**。
    #    以前默认开在库里，是为了「任何一个口子都不漏掉 gemini 那份额度」；
    #    现在反过来 —— 任何没显式要 gemini 的调用都不许碰它：
    #      要开：--second-provider gemini，或 export SECOND_PROVIDER=gemini。
    #    各 job 侧的显式开关是 GOOGLE_ART（默认 false），见 .jenkins/jobs/TS-Art-*.groovy。
    ap.add_argument("--second-provider", default=os.environ.get("SECOND_PROVIDER", "none"),
                    help="第二出图通道（目前支持 gemini，**默认关**）。GPT 额度用尽后在同一台浏览器上"
                         "接着画，都画不了才换号。none=关闭（默认：GPT 空即换号，不碰 Google 账号）")
    ap.add_argument("--second-image", default=os.environ.get("SECOND_IMAGE", ""),
                    help="第二通道的参考图。**`none` = 纯文生图，一张图都不传**（推荐，不拿原图当种子）；"
                         "留空=沿用 --image；给路径=i2i 拿它当参考图（会继承原构图/配色）")
    ap.add_argument("--second-prompt-file", default=os.environ.get("SECOND_PROMPT_FILE", ""),
                    help="第二通道的提示词文件（默认沿用 --prompt-file）")
    ap.add_argument("--second-timeout", type=int, default=int(os.environ.get("GEM_TIMEOUT", "300")),
                    help="第二通道单张等图上限（秒）")
    ap.add_argument("--check-only", action="store_true", help="只做连通性与登录态预检")
    # 🔴 2026-11-04：心跳必须打在自己这条通道上。以前 gen_pace 把 GPT 号的心跳发给
    #    gen_gemini.py，戳的是 Gemini 页面 —— 养不了 GPT 会话，还平白给 Google 多送请求。
    ap.add_argument("--text-ping", dest="text_ping", action="store_true",
                    help="纯文本心跳：不发图、不取图，只发一句话等一句回复"
                         "（会话保活用，由 gen_pace.maybe_heartbeat 调用；不需要 --image）")
    args = ap.parse_args(argv)

    # 心跳走独立短路：不碰额台账、不做代理探测、不换号 —— 它只该说一句话就回来。
    # 位置必须在这里，晚一步就会先撞上「参考图/提示词不存在」之类的出图校验。
    if args.text_ping:
        if not args.prompt_file or not args.out:
            log("🔴 心跳需要 --prompt-file 与 --out")
            return RC_USAGE
        pf = Path(args.prompt_file).expanduser().resolve()
        if not pf.is_file():
            log(f"🔴 提示词不存在：{pf}")
            return RC_USAGE
        # 故意不在这里做 probe_any：那是一次最长 12s×2 的 TLS 探测，
        # 心跳本身只要 5~30 秒，加进去等于把保活成本翻倍；而且浏览器通道自带代理，
        # 探测不通也不代表发不出去（2026-10-21 实测过直连 403、浏览器照常出图）。
        return text_ping(pf, Path(args.out).expanduser().resolve(),
                         args.port, args.timeout)

    image = Path(args.image).expanduser().resolve()
    prompt_file = Path(args.prompt_file).expanduser().resolve()
    out = Path(args.out).expanduser().resolve()
    for p, what in ((image, "参考图"), (prompt_file, "提示词")):
        if not p.is_file():
            log(f"🔴 {what}不存在：{p}")
            return RC_USAGE
    prompt_file.read_text(encoding="utf-8")

    ok, detail = probe_any(args.proxy or None)
    if not ok:
        # 🔴 这个探测是「本机直连」打的，而 SunBrowser / AdsPower 里的号**自带代理**：
        #    本机出口被封时直连必然 403/超时，浏览器里却照常出图（2026-10-21 实测：
        #    直连 403，CDP 56540 三分钟前刚出过两张）。所以它是提示，不是闸门。
        log(f"⚠ 本机直连 chatgpt.com 不通（{detail}）")
        log("  这只说明本机出口被封，不代表出不了图：浏览器通道自带代理，接着试。")
        log("  若浏览器也失败，driver 会给出它自己的判定（未登录/额度/拒画）。")
    else:
        log(f"连通性 OK：{detail}")
    if args.check_only:
        return RC_OK if ok else RC_WARN

    node, pw = find_node(), find_playwright_core()
    if not node or not pw:
        log(f"🔴 缺少依赖：node={node} playwright-core={pw}")
        return RC_WARN

    # 🔴 Chrome 偶发在等待出图中途整页被关（实测 2026-10-20：driver 报
    #    "Target page, context or browser has been closed"，5 分钟后整轮报废）。
    #    这种是环境抖动、不消耗出图额度，值得自动重起一次；而「不可达/未登录/人机验证/
    #    额度用尽」重试一万次也没用，必须直接返回 RC_WARN。
    attempts = 1 if args.grab_existing else max(1, args.attempts)
    last = RC_FAIL

    # 🔴 台账先行：本机 Chrome 上一轮已经额度用尽、又还没到恢复时间 ⇒ 别再花 3~9 分钟撞一次。
    #    2026-10-21 实测：一轮里 3 个号轮流「额度已用尽」，光等失败就烧掉 9 分钟，
    #    而这件事本来是「上一轮就知道的」。台账记的是**什么时候恢复**，不是「今天空过」。
    pl = _ledger()
    owner = resolve_owner(args)
    pin = {} if (args.no_pin or args.reuse_cdp or args.grab_existing) else load_pin(owner)
    if pin.get("kind") == "chrome":
        # 本机 Chrome 这一路每次都是「复制 profile → 起临时实例 → 用完杀」，没有可接的端口，
        # 钉子对它没意义（用户手上的 Chrome 不会被复用），下面按正常流程重走一遍即可。
        pin = {}

    # ⓪ 本轮已经钉住的浏览器（同一轮 batch 的第 2 张图）：直接接着它画，
    #    不再从「本机 Chrome → 谁有额度」重新猜一遍（每猜错一次就是一次 3~9 分钟的额度空转）。
    if pin:
        log(f"↩ 本轮钉住的浏览器：{pin.get('kind')}:{pin.get('id')}"
            f"{('（CDP ' + str(pin.get('port')) + '）') if pin.get('port') else ''}")
        if args.auto_fallback:
            rc = try_fallback(args, image, prompt_file, out, node, pw, pl=pl, owner=owner, pin=pin)
            if rc == RC_OK:
                return RC_OK
            if rc == RC_REFUSED:
                return RC_WARN
        log("🔴 钉住的那台也没拿到图（换号链已走完）")
        return RC_WARN

    # 🔴 显式指定了 AdsPower 账号（--adspower-profiles）⇒ 直接从它起手，别先撞本机 Chrome。
    #   2026-12-09 实测（用户「打开 AdsPower 了，你再试试」）：本机 temp profile 解不开
    #   cookie（macOS 把解密钥匙放 Keychain，profile 副本带不走）⇒ 页面永远「未登录」，
    #   driver 返回 rc=1 而不是 rc=4。而换号链只在 rc=4（额度用尽）触发 ⇒ 每晚都死在
    #   同一处，海报只能拿旧图当底纹。台账既然已经点名某个号，就该先用那个号。
    _explicit = [x.strip() for x in (args.adspower_profiles or "").split(",") if x.strip()]
    if _explicit and not args.reuse_cdp and not args.grab_existing and args.auto_fallback:
        log(f"↪ 显式指定 AdsPower 账号 {','.join(_explicit)} ⇒ 直接从它起手（不先试本机 Chrome）")
        rc = try_fallback(args, image, prompt_file, out, node, pw, pl=pl, owner=owner)
        if rc == RC_OK:
            return RC_OK
        if rc == RC_REFUSED:
            return RC_WARN
        log("⚠ 指定号没拿到图 ⇒ 退回本机 Chrome 再试一次（老路径，兜底用）")

    # 🔴 显式 --cdp-port 进来的是「某台已开着的浏览器」，它到底是哪个号由端口反查：
    #    这一步不做，下面画的每一张都绕过这个号自己的额度封锁（2026-10-30 封号的直接原因）。
    if args.reuse_cdp and args.port and pl and not args.ignore_ledger:
        uid = _profile_for_port(_fb(), int(args.port))
        t = pl.blocked_until("adspower", uid) if uid else None
        if t:
            log(f"⛔ CDP {args.port} = adspower:{uid}，台账封锁到 {t:%m-%d %H:%M}"
                f"（还有 {pl.human_left(t)}）")
            log("   冷却期内不新建对话（继续画＝把「被拒后换入口」演给 Google 看）"
                "⇒ 本轮不出图。确要硬试加 --ignore-ledger")
            return RC_WARN
        if uid:
            log(f"   CDP {args.port} → adspower:{uid}（台账按这个号记账）")

    # 显式 --cdp-port 也要占：两个任务指同一个端口 = 同一个标签页两路在画。
    if args.reuse_cdp and args.port and pl:
        ok, info = pl.lease_claim("cdp", str(args.port), owner=owner, note="explicit --cdp-port")
        if not ok:
            log(f"🔴 CDP {args.port} 正被 {info.get('held_by')} 使用"
                f"（心跳 {info.get('heartbeat')}，TTL {info.get('ttl')}s）")
            log("   同一端口不能两路同时画（会互相覆盖提示词、拿回对方的图）"
                "⇒ 换一个端口，或等它先画完")
            return RC_WARN

    if pl and not args.ignore_ledger and not args.reuse_cdp and not args.grab_existing:
        t = pl.blocked_until("chrome", args.profile)
        if t:
            log(f"↪ 台账：本机 Chrome（{args.profile}）额度封锁到 "
                f"{t:%m-%d %H:%M}（还有 {pl.human_left(t)}），本轮跳过它")
            if args.auto_fallback:
                rc = try_fallback(args, image, prompt_file, out, node, pw, pl=pl, owner=owner)
                if rc == RC_OK:
                    return RC_OK
                if rc == RC_REFUSED:
                    return RC_WARN
            log("🔴 换号链也没拿到图，而本机 Chrome 台账封锁中 —— 本轮不再试它")
            return RC_WARN

    # 本机 Chrome 也是一个「账号通道」：并行任务同时复制同一个 profile 就是同一个号在
    # 两个标签页里画，最后双双撞额度。先抢租约再画。
    chrome_ok = True
    if pl and not args.reuse_cdp and not args.grab_existing:
        chrome_ok, info = pl.lease_claim("chrome", args.profile, owner=owner,
                                        note="local chrome profile copy")
        if not chrome_ok:
            log(f"↪ 本机 Chrome（{args.profile}）正被 {info.get('held_by')} 使用"
                f"（心跳 {info.get('heartbeat')}，TTL {info.get('ttl')}s）⇒ 本任务改用号池")
            if args.auto_fallback:
                rc = try_fallback(args, image, prompt_file, out, node, pw, pl=pl, owner=owner)
                if rc == RC_OK:
                    return RC_OK
                if rc == RC_REFUSED:
                    return RC_WARN
            return RC_WARN

    # 🔴 同一个号**今天 GPT 已经空了**（上一张图时撞过）⇒ 第一张也别再空跑一次 GPT。
    #    空跑一次就是 3~9 分钟，而这个结论上一张已经得出来了。
    _skip_gpt = bool(_second_provider(args) and args.reuse_cdp and args.port
                     and _gpt_spent("cdp", str(args.port)))
    if _skip_gpt:
        log(f"↪ CDP {args.port} 今天 GPT 额度已空 → 直接用 {_second_provider(args)}（不空跑 GPT）")

    for i in range(1, attempts + 1):
        if i > 1:
            log(f"↻ 第 {i}/{attempts} 次重试（上一次页面/浏览器被关，判定为环境抖动）")
        last = RC_QUOTA if (_skip_gpt and i == 1) else run_once(args, image, prompt_file, out, node, pw)
        if last == RC_OK:
            # 本机 Chrome profile 也记进钥匙缓存：下次同一台机器直接从它开始
            record_key("chrome", args.profile, port=args.port)
            if pl:
                pl.mark_ok("chrome", args.profile)
                save_pin(owner, "chrome", args.profile, None)
            return RC_OK
        if last == RC_REFUSED:
            # 被拒是「这张图/这句话不能画」，不是环境问题：不重试、不换号，改 LAYOUT 再说。
            detail = read_fail(out)
            log("🔴 模型安全策略拒绝（重试同一句提示词、换号都不会变）")
            log(f"   站点原文：{detail.get('message') or '站点未给出原文'}")
            log("   处理：改 LAYOUT —— 去掉可能触发的描述（衣着/姿势/身体细节），"
                "强调全年龄向、衣着完整；或换一张参考图")
            return RC_WARN
        if last == RC_QUOTA:
            # 🔴 额度用尽是账号级限制：重试没用，换号才有用。
            #    换号链（见 try_fallback）：⓪ 本轮钉住的那台 → ① 已开的 SunBrowser → ② AdsPower 现开一个。
            detail = read_fail(out)
            if pl and not args.reuse_cdp:
                # 把「什么时候恢复」写进台账，下一轮直接从换号链起步
                pl.mark_exhausted("chrome", args.profile,
                                  raw=str(detail.get("reset") or ""),
                                  message=str(detail.get("message") or ""))
                t = pl.blocked_until("chrome", args.profile)
                log(f"   台账：chrome:{args.profile} 记额度用尽"
                    f"{'，恢复时间 ' + t.strftime('%m-%d %H:%M') if t else ''}")
                # 用完即关：run_once 的 finally 已经杀掉临时 Chrome，这里只放掉租约
                pl.lease_release("chrome", args.profile, owner=owner)
                pl.note_event("chrome", args.profile, "quota_released", owner=owner,
                              detail=str(detail.get("message") or "")[:120])
                clear_pin(owner)
            # 🔴 换号之前先试「同一个号换通道」：GPT 空了不等于这个号空了。
            #    显式 --reuse-cdp 时端口还在手上，就地换 gemini 再画一次（42s 左右），
            #    成了就把这个号连同 gemini 一起钉住，后面几张图也不再空跑 GPT。
            sp = _second_provider(args)
            if sp and args.reuse_cdp and args.port:
                _mark_gpt_spent("cdp", str(args.port))
                rc2 = gen_second(args, args.port, out, ref=image, account=f"cdp:{args.port}")
                if rc2 == RC_OK:
                    save_pin(owner, "cdp", str(args.port), args.port, sp)
                    log(f"✅ {sp} 在同一台浏览器（CDP {args.port}）出图成功"
                        f"→ 本轮后续图钉住这个号、直接用 {sp}")
                    return RC_OK
                if rc2 == RC_QUOTA:
                    log(f"🔴 {sp} 也额度用尽 → 进换号链")
                elif rc2 == RC_REFUSED:
                    return RC_WARN
                else:
                    log(f"⚠ {sp} 在这台浏览器上用不了（rc={rc2}，多半没登录 Google）→ 进换号链")
            elif sp:
                log("⚠ 本机 Chrome 通道用完即关（没有常驻端口），没法在同一台浏览器上换通道 → 进换号链")
            if args.auto_fallback:
                rc = try_fallback(args, image, prompt_file, out, node, pw, pl=pl, owner=owner)
                if rc == RC_OK:
                    return RC_OK
                if rc == RC_REFUSED:
                    return RC_WARN
            log(f"🔴 出图额度已用尽（账号级，重试无效）：{detail.get('message') or '站点未给出原文'}")
            log("   处理：在 AdsPower 里换一个已登录 ChatGPT 的 profile 后重跑，或等额度重置")
            return RC_WARN
        if last in (RC_USAGE, RC_WARN):
            return last
    return last


def resolve_owner(args) -> str:
    """租约 owner：Jenkins 传构建号，命令行跑就用「本机:pid」。

    为什么不能只用 pid：一条构建里每张图都是独立的 python 进程，pid 天天变；
    而「同一轮 batch 的第 2 张图接着第 1 张那台浏览器画」正需要跨进程认得出自己人。
    """
    o = (getattr(args, "owner", "") or os.environ.get("TSG_LEASE_OWNER") or "").strip()
    return o or f"{socket.gethostname().split('.')[0]}:{os.getpid()}"


# 「本轮钉住的浏览器」：一轮 batch 里第 2、3 张图直接回到上一张成功的那台，
# 不再从「本机 Chrome → 谁有额度」重新猜（每猜错一次都是 3~9 分钟的额度空转）。
# 按 owner 分文件：两个并行任务各钉各的，互不覆盖。
PIN_DIR = Path(__file__).resolve().parents[2] / "_output/art_translate/_pins"


def _pin_path(owner: str) -> Path:
    safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in owner)[:80]
    return PIN_DIR / f"{safe}.json"


def load_pin(owner: str) -> dict:
    try:
        return json.loads(_pin_path(owner).read_text(encoding="utf-8"))
    except Exception:                                         # noqa: BLE001
        return {}


def save_pin(owner: str, kind: str, ident: str, port: int | None,
             provider: str = "chatgpt") -> None:
    try:
        PIN_DIR.mkdir(parents=True, exist_ok=True)
        _pin_path(owner).write_text(json.dumps(
            {"kind": kind, "id": str(ident), "port": int(port) if port else 0,
             "provider": provider or "chatgpt",
             "owner": owner, "at": time.strftime("%Y-%m-%d %H:%M:%S")},
            ensure_ascii=False, indent=2), encoding="utf-8")
        # 顺手清掉 2 天前的旧钉子（每条构建一个文件，不清会越攒越多）
        cutoff = time.time() - 2 * 86400
        for f in PIN_DIR.glob("*.json"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 钉住记录写不进去（{e}），不影响出图")


def clear_pin(owner: str) -> None:
    try:
        _pin_path(owner).unlink(missing_ok=True)
    except Exception:                                         # noqa: BLE001
        pass


def _profile_for_port(fb, port: int) -> str:
    """反查某个 CDP 端口属于哪个 AdsPower profile。取不到就返回空。

    🔴 先走 `fb.adspower_uid_for_port()`（lsof 认 pid / DevToolsActivePort，**离线且准**），
       再退回挨个问 AdsPower API。以前只有 API 这一条路，而它依赖客户端在线 + 每个号问一次，
       实测经常返回空 —— 于是同一台机器上的同一个号在台账里变成 `cdp:<端口>`，
       它的封锁标记整个失效。2026-10-30 被封的 992694856@qq.com 就是这么继续被用的。
    """
    if not port:
        return ""
    try:
        uid = getattr(fb, "adspower_uid_for_port", lambda _p: None)(int(port))
        if uid:
            return str(uid)
    except Exception:                                         # noqa: BLE001
        pass
    try:
        for r in fb.adspower_profiles()[:8]:
            st, p = fb.adspower_state(r["user_id"])
            if p and int(p) == int(port):
                return str(r["user_id"])
    except Exception:                                         # noqa: BLE001
        return ""
    return ""


def _release_and_maybe_close(fb, pl, owner, kind, ident, port, why: str) -> None:
    """一次失败的收尾：记审计流水 → 释放租约 → （额度/不可用）关掉那台浏览器。

    🔴 用户 2026-10-22 明确要求「额度用完就关掉，换下一个继续画」：
       空额度的浏览器留着没有任何价值，还占内存、占号、让别的任务误以为这个号还活着。
    """
    if pl:
        pl.lease_release(kind, ident, owner=owner)
        pl.note_event(kind, ident, why, owner=owner,
                      detail=f"port={port or '-'} closed={not args_keep}")
    try:
        if kind == "adspower":
            ok = fb.adspower_stop(ident) if fb else False
            log(f"   🗑 关闭 adspower:{ident}（{why}）{'成功' if ok else '失败，下次启动会复用同一实例'}")
        elif kind == "cdp":
            uid = _profile_for_port(fb, port) if fb else ""
            if uid:
                fb.adspower_stop(uid)
                log(f"   🗑 关闭 CDP {port} 对应的 profile {uid}（{why}）")
            else:
                log(f"   ⚠ CDP {port} 反查不到 profile（外部/手工开的浏览器），不主动关（{why}）")
    except Exception as e:                                    # noqa: BLE001
        log(f"   ⚠ 关闭浏览器时出错：{e}")
    clear_pin(owner)


args_keep = False  # --keep-browser-on-exhaust 时置 True（见 try_fallback 开头）


def try_fallback(args, image: Path, prompt_file: Path, out: Path, node: str, pw: str,
                 pl=None, owner: str | None = None, pin: dict | None = None) -> int:
    """额度用尽后的换号链 —— 「一个号画完了就换下一个继续画」的唯一入口。

    ⓪ 本轮钉住的那台（同一轮 batch 的第 2 张图）：接着它画，不重新猜；
    ① 已经开着的另一台 SunBrowser：只连不断，秒级接上；
    ② 让 AdsPower 现开一个 profile：本进程负责起，失败自己收。

    🔴 **并发**：任何一步开画之前都要先抢该通道的独占租约（provider_ledger.lease_claim）。
       两个任务同时挑中同一个 profile 时，AdsPower 的 browser/start 会把同一个调试端口
       交回来，两边就连进同一个 ChatGPT 标签页 —— 互相覆盖提示词、拿回对方的图，
       而且各自都会报一次「额度用尽」（2026-10-22 用户反馈的就是这个）。
       抢不到就**跳过换下一个**，谁也不等谁：号池里 4~5 个号 = 最多 5 路并行。
    🔴 **用完即关**：额度用尽/不可用的通道立刻关掉浏览器并放租约，然后继续下一个号。
    🔴 不搬 cookie、不改登录态：换的只是「连哪个浏览器」。
    """
    global args_keep
    args_keep = bool(getattr(args, "keep_browser_on_exhaust", False))
    fb = _fb()
    if fb is None:
        log("⚠ find_browser_cdp.py 不可用，换号链跳过")
        return RC_QUOTA

    pl = pl if pl is not None else _ledger()
    owner = owner or resolve_owner(args)
    pin = load_pin(owner) if (pin is None and not args.no_pin) else (pin or {})
    if pin.get("kind") == "chrome":
        pin = {}                       # 本机 Chrome 没有常驻端口可接，钉子对它不适用

    state = load_state()
    deadline = time.time() + max(0, args.fallback_budget)
    tried_ports = {args.port} if args.reuse_cdp else set()
    today = time.strftime("%Y-%m-%d")

    def claim(kind: str, ident: str, note: str = "") -> bool:
        if not pl:
            return True
        ok, info = pl.lease_claim(kind, ident, owner=owner, note=note or "draw")
        if not ok:
            log(f"   {kind}:{ident} 正被 {info.get('held_by')} 占用"
                f"（心跳 {info.get('heartbeat')}，TTL {info.get('ttl')}s）→ 跳过，不抢别人的浏览器")
        return ok

    def finish(kind: str, ident: str, port, rc: int, provider: str = "chatgpt") -> int:
        """统一的收尾：成功就钉住；额度用尽/不可用就关浏览器 + 记账 + 放租约。

        🔴 走到这里时 rc=RC_QUOTA 已经是「两条通道都画不了」（run_on_browser 判过的），
           所以 mark_exhausted 封掉整个号是对的 —— gemini 那份额度也确实没了。
        """
        record_key(kind if kind != "cdp" else "sunbrowser", ident, port=port, ok=(rc == RC_OK),
                   note="" if rc == RC_OK else f"rc={rc}")
        if rc == RC_OK:
            if pl:
                pl.mark_ok(kind, ident)
                pl.note_event(kind, ident, "drawn", owner=owner,
                              detail=f"port={port or '-'} provider={provider}")
            save_pin(owner, kind, ident, port, provider)
            log(f"✅ 出图成功：{kind}:{ident}（CDP {port or '-'}，通道 {provider}）"
                f"→ 本轮后续图都钉住它")
            return RC_OK
        if rc == RC_QUOTA:
            detail = read_fail(out)
            if pl:
                e = pl.mark_exhausted(kind, ident, raw=str(detail.get("reset") or ""),
                                      message=str(detail.get("message") or ""))
                log(f"   {kind}:{ident} 额度用尽 → 台账记到 {e.get('blocked_until')}"
                    f"（依据 {e.get('reset_basis')}{'，估的' if e.get('reset_estimated') else ''}）")
            state.setdefault("profiles", {}).setdefault(ident, {})["quota_date"] = today
            save_state(state)
            _release_and_maybe_close(fb, pl, owner, kind, ident, port, "quota_exhausted")
            return RC_QUOTA
        if rc == RC_REFUSED:
            # 提示词被拒与账号无关：换号也不会变，收掉自己开的号直接退出
            _release_and_maybe_close(fb, pl, owner, kind, ident, port, "refused")
            return RC_REFUSED
        log(f"   {kind}:{ident} 不可用（rc={rc}，见上面 driver 日志）→ 换下一个号")
        if pl:
            # 🔴 rc=3（页面没出图 / 登录态可疑 / 人机验证）以前只冷却 120 分钟就放回池子。
            #    2026-10-30 复盘：992694856@qq.com 在 10-26、10-28 各出过一次 rc=3，
            #    当时的处理是「两小时后又是一条好汉」，于是继续往一个已经被标记的号上加压。
            #    登录态/风控这类问题不会在两小时内自己好，改成 6 小时（与额度兜底同一口径）。
            mins = 6 * 60 if rc == RC_WARN else 120
            pl.mark_unusable(kind, ident, note=f"rc={rc} @ {today}", cooldown_min=mins)
            log(f"   台账：{kind}:{ident} 冷却 {mins} 分钟（rc={rc}）")
        state.setdefault("profiles", {}).setdefault(ident, {})["note"] = f"rc={rc} @ {today}"
        save_state(state)
        _release_and_maybe_close(fb, pl, owner, kind, ident, port, "unusable")
        return rc

    def ident_of(kind: str, ident: str, port) -> tuple[str, str]:
        """把「cdp:<端口>」归一成「adspower:<user_id>」（认不出来就原样返回）。

        🔴 这是这次封号暴露出来的最大漏洞：换号链 ① 手里只有端口，台账就把它记成
           `cdp:50665` —— 同一个号换个端口就成了「另一个号」，它自己的额度封锁、
           7 天停用标记**一条都读不到**。不归一，「冷却期内不许新建对话」根本无从谈起。
        """
        if kind in ("cdp", "sunbrowser"):
            p = int(port or 0) or (int(ident) if str(ident).isdigit() else 0)
            uid = _profile_for_port(fb, p) if (fb and p) else ""
            if uid:
                return "adspower", uid
        return kind, ident

    # ── ⓪ 本轮钉住的那台 ───────────────────────────────────────────────────
    if pin and pin.get("kind"):
        kind, ident = str(pin["kind"]), str(pin.get("id") or "")
        port = int(pin.get("port") or 0)
        kind, ident = ident_of(kind, ident, port)
        blocked = pl.blocked_until(kind, ident) if pl else None
        if blocked:
            log(f"↩ 钉住的 {kind}:{ident} 台账封锁到 {blocked:%m-%d %H:%M}（"
                f"{pl.human_left(blocked)}）→ 换号")
            clear_pin(owner)
        elif not claim(kind, ident, "pinned"):
            clear_pin(owner)
        else:
            log(f"↩ 换号 ⓪：接着本轮钉住的 {kind}:{ident}（CDP {port or '-'}）")
            if kind == "adspower" and not port:
                status, p2 = fb.adspower_state(ident)
                if status == "active" and p2:
                    port = p2
                else:
                    ok, port, msg = fb.adspower_start(ident)
                    if not ok:
                        log(f"   启动钉住的号失败：{msg} → 换号")
                        if pl:
                            pl.lease_release(kind, ident, owner=owner)
                        clear_pin(owner)
                        port = 0
            if port and wait_cdp(port, time.time() + 30):
                rc, prov = run_on_browser(args, kind, ident, port, image, prompt_file, out, node, pw)
                if rc == RC_OK:
                    return finish(kind, ident, port, rc, prov)
                if rc == RC_REFUSED:
                    return RC_WARN
                finish(kind, ident, port, rc, prov)
            elif port:
                log(f"   CDP {port} 没起来 → 换号")
                if pl:
                    pl.lease_release(kind, ident, owner=owner)
            tried_ports.add(port)

    # ── ① 已经开着的 SunBrowser ────────────────────────────────────────────
    ports = [p for p in find_sunbrowser_ports(exclude=args.port) if p not in tried_ports]
    # 钥匙缓存排前面：上次出过图的端口优先（端口号会变，但同一个号通常连着同一个端口）
    good_ports = [int(x) for x in cached_order("sunbrowser") if x.isdigit()]
    if good_ports:
        ports.sort(key=lambda p: (good_ports.index(p) if p in good_ports else len(good_ports), p))
    for p in ports[:4]:
        if time.time() > deadline:
            log("⚠ 换号预算用完，停止继续尝试")
            return RC_QUOTA
        kind, ident = ident_of("cdp", str(p), p)
        t = pl.blocked_until(kind, ident) if pl else None
        if t:
            log(f"   ⏳ CDP {p} = {kind}:{ident} 台账封锁到 {t:%m-%d %H:%M}"
                f"（还有 {pl.human_left(t)}）→ 不接（冷却期内不许新建对话）")
            continue
        if not claim(kind, ident, "reuse browser"):
            continue
        tried_ports.add(p)
        log(f"↪ 换号 ①／②：接入已开着的 SunBrowser CDP {p}"
            f"（{kind}:{ident}，只连不断）")
        rc, prov = run_on_browser(args, kind, ident, p, image, prompt_file, out, node, pw)
        if rc == RC_OK:
            return finish(kind, ident, p, rc, prov)
        if rc == RC_REFUSED:
            return RC_WARN
        finish(kind, ident, p, rc, prov)
        log(f"   SunBrowser {p} 没成（rc={rc}），继续找下一个号")

    # ── ② 让 AdsPower 现开一个 profile ─────────────────────────────────────
    if not fb.adspower_alive():
        log("⚠ AdsPower 本地 API 不可达（客户端没开/端口不对），无法现开新号")
        return RC_QUOTA
    cands = pick_profiles(args, fb, state)
    if not cands:
        log("⚠ AdsPower 里没有可换的 profile（缓存目录里没有启动过的号）")
        return RC_QUOTA

    # 🔴 台账过滤：还没到恢复时间的号**直接不排队**。
    #    以前这里还有一条「全都被封就按最快恢复的赌一把」的后门，理由是「台账可能是错的」。
    #    2026-10-30 的封号证明这条后门比台账出错贵得多：992694856@qq.com 撞了 5 次额度、
    #    已经被标记，换号链仍然靠它继续开新对话 —— Google 判的正是「被拒绝后换入口绕」。
    #    ⟹ 默认**不赌**：宁可这一轮不出图，也不在冷却期里新建对话。
    #       确要赌，人工显式开：--allow-gamble 或 TSG_ALLOW_GAMBLE=1。
    queue = cands
    if pl and not args.ignore_ledger:
        explicit = [x.strip() for x in (args.adspower_profiles or "").split(",") if x.strip()]
        ordered = pl.order([{"id": c["user_id"], "cookies": int(c.get("cookies") or 0)}
                            for c in cands], "adspower", explicit=explicit, owner=owner)
        by_id = {c["user_id"]: c for c in cands}
        queue = [by_id[r["id"]] for r in ordered]
        blocked, free = [], []
        for c in queue:
            t = pl.blocked_until("adspower", c["user_id"])
            (blocked if t else free).append((c, t))
        if blocked:
            tail = "、".join(f"{c['user_id']}({pl.human_left(t)})" for c, t in blocked)
            log(f"   台账封锁中、本轮不碰：{tail}")
        if free:
            queue = [c for c, _ in free]
        elif blocked:
            fastest = min(blocked, key=lambda ct: ct[1].timestamp() if ct[1] else float("inf"))
            if getattr(args, "allow_gamble", False):
                queue = [fastest[0]]
                log(f"🔴 --allow-gamble：硬试 {fastest[0]['user_id']}"
                    f"（台账说还有 {pl.human_left(fastest[1])}）—— 只在这种人工确认时才允许")
            else:
                queue = []
                log(f"⏳ AdsPower 里所有号都在封锁期，最快的一个是 "
                    f"{fastest[0]['user_id']}（还有 {pl.human_left(fastest[1])}）")
                log("   本轮不画：冷却期里新建对话，就是把「绕过用量限制」这件事做给 Google 看。"
                    "确认台账记错了要硬试，加 --allow-gamble")

    if not queue:
        log("⛔ 没有「未封锁」的号可用 ⇒ 本轮不出图（不是失败，是现在不该画）。")
        log("   等冷却到期；或在 AdsPower 里加一个新号；确要硬试加 --allow-gamble。")
        return RC_QUOTA

    log(f"↪ 换号 ②／②：AdsPower 里现开一个（候选 {', '.join(c['user_id'] for c in queue[:args.adspower_max_profiles])}）")

    for c in queue[:args.adspower_max_profiles]:
        if time.time() > deadline:
            log("⚠ 换号预算用完，停止继续尝试")
            return RC_QUOTA
        uid = c["user_id"]
        # 🔴 抢租约在**启动之前**：不然 A 已经把这台拉起来了，B 又 start 一次拿回同一个端口，
        #    两边就共享同一个 ChatGPT 标签页（串图 + 双份额度提示的根因）。
        if not claim("adspower", uid, "fresh launch"):
            continue
        status, port = fb.adspower_state(uid)
        launched = False
        if status == "missing":
            log(f"   {uid}：AdsPower 不认这个 id（缓存目录残留），跳过")
            if pl:
                pl.set_note("adspower", uid, "ads_missing")
                pl.lease_release("adspower", uid, owner=owner)
            continue
        if status == "active" and port:
            log(f"   {uid}：已经开着（CDP {port}），直接接上")
        else:
            log(f"   {uid}：启动 profile …")
            ok, port, msg = fb.adspower_start(uid)
            if not ok:
                if "does not exist" in msg:
                    # 🔴 API 自相矛盾：active 说 Inactive，start 说「不存在」。
                    #    实测 kuh8m7e 就是这种（缓存目录在、账号里已经没有这个 profile）——
                    #    记进台账排最后，别每次都白等一轮启动。
                    log(f"   {uid}：AdsPower 不认这个 id（缓存目录残留，账号里已无此 profile）")
                    state.setdefault("profiles", {}).setdefault(uid, {})["note"] = "ads_missing"
                    save_state(state)
                    if pl:
                        pl.set_note("adspower", uid, "ads_missing")
                else:
                    log(f"   {uid} 启动失败：{msg}")
                if pl:
                    pl.lease_release("adspower", uid, owner=owner)
                continue
            launched = True
            log(f"   {uid} 已启动（CDP {port}）")
        if port in tried_ports or not port:
            log(f"   {uid} 的端口 {port} 已经试过，跳过")
            if launched:
                fb.adspower_stop(uid)
            if pl:
                pl.lease_release("adspower", uid, owner=owner)
            continue
        tried_ports.add(port)
        if not wait_cdp(port, time.time() + 45):
            log(f"   {uid} 的 CDP {port} 没起来")
            if launched:
                fb.adspower_stop(uid)
            if pl:
                pl.lease_release("adspower", uid, owner=owner)
            continue

        state.setdefault("profiles", {}).setdefault(uid, {})["ok_at"] = today
        state["last_ok_profile"] = uid
        state["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save_state(state)

        rc, prov = run_on_browser(args, "adspower", uid, port, image, prompt_file, out, node, pw)
        out_rc = finish("adspower", uid, port, rc, prov)
        if out_rc == RC_OK:
            if args.adspower_stop_when_done:
                log(f"   --adspower-stop-when-done：关闭 {uid}")
                fb.adspower_stop(uid)
            return RC_OK
        if out_rc == RC_REFUSED:
            return RC_WARN
    return RC_QUOTA



def run_on_port(args, port: int, image: Path, prompt_file: Path, out: Path,
                node: str, pw: str, account: str = "") -> int:
    """把出图跑在指定 CDP 端口上（外部浏览器：只连不断），跑完把 args 还原。"""
    saved = (args.port, args.reuse_cdp)
    args.port, args.reuse_cdp = port, True
    try:
        return run_once(args, image, prompt_file, out, node, pw, account=account)
    finally:
        args.port, args.reuse_cdp = saved


# ---------------------------------------------------------------- 第二出图通道（同一个号不换浏览器）
# 🔴 用户 2026-10-26 定的顺序：**GPT 先画 → 画不了就同一个浏览器换 gemini 画 → 两条都没额度才换号**。
#    以前是「GPT 空了立刻换号」，等于白白扔掉这个号上的 Gemini 额度（Gemini 的额度按 Google
#    账号算，通常比 ChatGPT 那份大得多）。
_SECOND_SCRIPTS = {"gemini": "gen_gemini.py"}
# 🔴 两套退出码不一样，必须翻译：gen_gemini 用 4=额度、5=拒画、3=未登录；
#    本模块 RC_QUOTA=5、RC_REFUSED=6、RC_WARN=3。混用会把「额度」误判成「成功」。
_GEM_RC = {0: RC_OK, 4: RC_QUOTA, 5: RC_REFUSED, 7: RC_WARN}   # 7 = 冷却期内不许新建对话


# ---------------------------------------------------------------- 出图节奏（2026-10-30 账号被封之后）
# 🔴 为什么闸门在这层：gen_chatgpt_web 是所有出图路径的**唯一收口**
#    （restyle_pipeline / batch_restyle / banner_translate / aso_art 最终都调它）。
#    闸门放在收口处，才不会有「哪个入口忘了加限速」这种事。
def _pace(account: str, port: int | None) -> bool:
    """过节奏闸门 + 到点做一次纯文本心跳。返回 False = 现在不该画（不是失败）。

    心跳和闸门都是「尽力而为」：模块缺了、锁超时了都只打一行警告继续跑，
    绝不能让限速把一条正常的出图链卡死。
    """
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import gen_pace as gp
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 节奏闸门不可用（{e}）—— 本轮不限速（风险：又快又密，就是封号那个节奏）")
        return True
    if port:
        try:
            # 🔴 必须显式声明 provider=chatgpt：账号标识（chrome:/adspower:/cdp:）里没有通道信息，
            #    不传就会退回默认的 gemini —— 那正是 2026-11-04 用户报的「GPT 的防封占位发去了 Gemini」。
            gp.maybe_heartbeat(int(port), account=account, provider="chatgpt", logf=log)
        except Exception as e:                                # noqa: BLE001
            log(f"⚠ 保活心跳失败（{e}）—— 不影响出图")
    try:
        rc = gp.gate("chatgpt", account, logf=log)
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 节奏闸门异常（{e}）—— 本轮不限速")
        return True
    return rc != gp.RC_WAIT


def _second_provider(args) -> str:
    v = str(getattr(args, "second_provider", "") or "").strip().lower()
    return "" if v in ("", "none", "off", "0", "false", "no") else v


def _second_script(args) -> Path | None:
    name = _SECOND_SCRIPTS.get(_second_provider(args))
    if not name:
        return None
    p = Path(__file__).resolve().parent / name
    return p if p.is_file() else None


def gen_second(args, port: int, out: Path, ref: Path | None = None,
               account: str = "") -> int:
    """在**同一台浏览器**（同一个 CDP 端口）上换第二通道再画一次。

    🔴 端口必须原样复用：换一台浏览器就等于换号了，而换号是「两条通道都空了」之后的事。
    ref = 本次真正喂给 GPT 的那张参考图（超长条底板时是裁出来的英雄带），
          没给 --second-image 就沿用它 —— 同一张参考图两边对齐，构图才不会漂。
    """
    sp, script = _second_provider(args), _second_script(args)
    if not sp or script is None or not port:
        return RC_FAIL
    # 🔴 `--second-image none` = 纯文生图：**一张图都不许上传**。
    #    以前默认把原图当 i2i 参考图传给 gemini，等于拿旧画当种子（换皮幅度小、旧构图/配色
    #    全被继承），用户明确否决。没给这个参数时仍然沿用 ref/--image 的老行为。
    raw = str(getattr(args, "second_image", "") or "")
    no_ref = raw.strip().lower() in ("none", "-", "no", "off", "0")
    img = None if no_ref else Path(raw or (ref or args.image)).expanduser()
    pf = Path(str(getattr(args, "second_prompt_file", "") or args.prompt_file)).expanduser()
    if img is not None and not img.is_file():
        log(f"   ⚠ 第二通道的参考图不存在（{img}）→ 沿用 {args.image}")
        img = Path(args.image)
    if not pf.is_file():
        log(f"   ⚠ 第二通道的提示词不存在（{pf}）→ 沿用 {args.prompt_file}")
        pf = Path(args.prompt_file)
    # 超长条底板：GPT 那一路只喂顶部英雄带（--crop-height），第二通道按**同一个口径**再裁一份。
    # 不裁就是「两边看的图不一样」，i2i 的构图锁会失效（856x2048 塞进去模型会压成很窄一条）。
    cut = int(getattr(args, "crop_height", 0) or 0)
    if img is not None and cut > 0 and not raw:
        try:
            from PIL import Image
            im = Image.open(img).convert("RGB")
            h = min(cut, im.height)
            if h < im.height:
                band = Path(tempfile.mkdtemp(prefix="gem_ref_")) / "ref_band.png"
                im.crop((0, 0, im.width, h)).save(band)
                img = band
                log(f"     参考图取顶部 {im.width}x{h} 英雄带（与 GPT 那一路同口径）")
        except Exception as e:                                # noqa: BLE001
            log(f"   ⚠ 英雄带裁切失败（{e}）→ 直接用整幅参考图")
    tmo = int(getattr(args, "second_timeout", 300) or 300)
    cmd = [sys.executable, str(script)]
    if img is not None:
        cmd += ["--image", str(img)]
    cmd += ["--prompt-file", str(pf), "--out", str(out),
            "--reuse-cdp", "--port", str(port), "--timeout", str(tmo)]
    # 🔴 账号标识必须透传下去：Gemini 的限速账 / 额度封锁是**按 Google 账号**记的，
    #    传不过去就变成按端口记 —— 换个端口就等于「新号」，限速和封锁一起失效。
    #    `cdp:<端口>` 先反查成 `adspower:<user_id>`，否则第二通道永远只认端口。
    if account.startswith("cdp:"):
        try:
            uid = _profile_for_port(_fb(), int(account.split(":", 1)[1]))
        except Exception:                                     # noqa: BLE001
            uid = ""
        if uid:
            account = f"adspower:{uid}"
    if account:
        cmd += ["--account", account]
    log(f"   ↪ 同一台浏览器换 {sp} 再画一次（端口 {port} 不动，号也不换）")
    log(f"     参考图 {'(无，纯文生图)' if img is None else img.name}   提示词 {pf.name}")
    env = dict(os.environ)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    try:
        p = subprocess.run(cmd, timeout=tmo + 180, env=env)
    except subprocess.TimeoutExpired:
        log(f"   🔴 {sp} 超时（{tmo}s）")
        return RC_WARN
    rc = _GEM_RC.get(p.returncode, RC_WARN)
    if rc == RC_OK and not Path(out).is_file():
        rc = RC_WARN
    return rc


def _gpt_spent(kind: str, ident: str) -> bool:
    """这个号**今天的 GPT 额度**是不是已经空了。

    🔴 两条通道各记各的：GPT 空了不等于这个号废了（gemini 可能还有），所以绝不能
       写进 provider_ledger 的 mark_exhausted —— 那会把整个号封掉，gemini 那份额度也就废了。
    """
    return (load_state().get("gpt_spent") or {}).get(f"{kind}:{ident}") == time.strftime("%Y-%m-%d")


def _mark_gpt_spent(kind: str, ident: str) -> None:
    def fn(st: dict) -> None:
        st.setdefault("gpt_spent", {})[f"{kind}:{ident}"] = time.strftime("%Y-%m-%d")
    update_state(fn)


def run_on_browser(args, kind: str, ident: str, port: int, image: Path, prompt_file: Path,
                   out: Path, node: str, pw: str) -> tuple[int, str]:
    """同一个号（同一台浏览器）上的通道顺序：GPT → 第二通道 → 都不行才算这个号用完。

    返回 (rc, provider)。rc == RC_QUOTA 表示**两条通道都画不了**（=号用完了，该换下一个）。
    """
    sp = _second_provider(args)
    acct = f"{kind}:{ident}"
    if sp and port and _gpt_spent(kind, ident):
        log(f"   {kind}:{ident} 今天 GPT 额度已空 → 直接用 {sp}（不再空跑一次 GPT）")
        return gen_second(args, port, out, ref=image, account=acct), sp
    rc = run_on_port(args, port, image, prompt_file, out, node, pw, account=acct)
    if rc != RC_QUOTA or not sp:
        return rc, "chatgpt"
    _mark_gpt_spent(kind, ident)
    if not port:
        log("   ⚠ 这台没有常驻 CDP 端口（用完即关的本机 Chrome），没法在同一台浏览器上换通道")
        return rc, "chatgpt"
    rc2 = gen_second(args, port, out, ref=image, account=acct)
    if rc2 == RC_OK:
        log(f"   ✅ {sp} 出图成功：同一个号、同一台浏览器（端口 {port}）")
        return RC_OK, sp
    if rc2 == RC_QUOTA:
        log(f"   🔴 {sp} 也额度用尽 → 这个号两条通道都画不了，换下一个号")
    elif rc2 == RC_REFUSED:
        log(f"   ⚠ {sp} 拒绝画这张（提示词层面的事，换号没用）")
        return RC_REFUSED, sp
    else:
        log(f"   ⚠ {sp} 在这台浏览器上用不了（rc={rc2}，多半这个号没登录 Google）"
            f" → 这个号只剩 GPT，而 GPT 已经空了")
    return RC_QUOTA, sp


def pick_profiles(args, fb, state: dict) -> list[dict]:
    """候选号排序：用户显式指定的 > 上次成功的 > 没在额度记录上挂掉的 > cookie 多的。

    🔴 「今天额度用尽」只降权不排除：额度中途会重置，且记录可能是另一个任务留下的。
    """
    rows = fb.adspower_profiles()
    if not rows:
        return []
    by_id = {r["user_id"]: r for r in rows}
    explicit = [x.strip() for x in (args.adspower_profiles or "").split(",") if x.strip()]
    head = [u for u in explicit if u in by_id]
    # 钥匙缓存（成功出过图的号，最近成功的在前）优先于台账里的 last_ok_profile
    for u in cached_order("adspower"):
        if u in by_id and u not in head:
            head.append(u)
    last_ok = str(state.get("last_ok_profile") or "").strip()
    if last_ok in by_id and last_ok not in head:
        head.append(last_ok)
    prof = state.get("profiles") or {}

    def rank(uid: str):
        """越小越先试：AdsPower 不认的 id 最末；今天额度空过的次末；其余按 cookie 数。"""
        p = prof.get(uid) or {}
        missing = p.get("note") == "ads_missing"
        exhausted = bool(p.get("quota_date")) and p.get("quota_date") == time.strftime("%Y-%m-%d")
        return (missing, exhausted, -by_id[uid]["cookies"])

    rest = [r["user_id"] for r in rows if r["user_id"] not in head]
    rest.sort(key=rank)
    out = []
    for uid in head + rest:
        # 用户显式点名 = 明确要用的号，不受 cookie 数为 0 的影响；
        # cookies=-1 是「库读不出来」，别当成没登录（只有真正数到 0 才跳过）
        if not explicit or uid in explicit or by_id[uid]["cookies"] != 0:
            out.append(by_id[uid])
    return out or rows


def _fb():
    """find_browser_cdp 模块（同目录）；导入失败返回 None，换号链降级为「不换」。"""
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import find_browser_cdp as fb
        return fb
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 导入 find_browser_cdp 失败（{e}）")
        return None


# 换号台账：哪个 profile 上次成功 / 哪个号哪天额度空了。放 _output（已 gitignore）。
STATE_FILE = Path(__file__).resolve().parents[2] / "_output/art_restyle/provider_state.json"


# ---------------------------------------------------------------- 并发安全的小文件
# 🔴 2026-10-22：这两个 json 现在会被**并行的几个构建同时改**（一个构建写「ktmrjhu 今天空过」、
#    另一个写「k19wnpan 成功」）。以前是 read_text / write_text 直接写：并发时后写的整体覆盖
#    先写的（丢状态），写到一半被读还会读到半截 JSON。统一改成「拿锁 → 读 → 改 → 原子替换」。

@contextlib.contextmanager
def _locked_file(path: Path, timeout: float = 15.0):
    lock = Path(str(path) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock, "a+")
    t0 = time.time()
    try:
        while True:
            try:
                if fcntl:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() - t0 > timeout:
                    log(f"⚠ 等锁超时（{lock.name}），继续但不保证并发安全")
                    break
                time.sleep(0.05)
        yield
    finally:
        try:
            if fcntl:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:                                         # noqa: BLE001
        return {}


def save_state(state: dict) -> None:
    try:
        with _locked_file(STATE_FILE):
            _atomic_write_json(STATE_FILE, state)
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 换号台账写不进去（{e}），不影响出图")


def update_state(fn) -> dict:
    """在锁内 读-改-写，别整份覆盖掉并行任务刚写进去的内容。"""
    try:
        with _locked_file(STATE_FILE):
            state = load_state()
            fn(state)
            state["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _atomic_write_json(STATE_FILE, state)
            return state
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 换号台账更新失败（{e}），不影响出图")
        return {}


# ---------------------------------------------------------------- 钥匙缓存（成功过的号）
# 🔴 用户 2026-10-21 要求：每次出图成功就把「成功的钥匙」缓存到 table1.json 所在的目录，
#    下次绘制直接从这儿开始试，别再靠 cookie 数瞎猜。
#    为什么不放 _output：那里是产物目录（会被清理），钥匙要跨任务/跨天复用，得跟脚本走。
#    只存「怎么连上哪个号」的标识（端口 / AdsPower user_id / Chrome profile 名），
#    **不存 cookie、不存密码**——登录态始终留在浏览器自己的 profile 里，这里只是路标。
KEY_CACHE_FILE = HERE / "gen_keys_cache.json"


def load_keys() -> dict:
    try:
        data = json.loads(KEY_CACHE_FILE.read_text(encoding="utf-8"))
        if isinstance(data.get("keys"), dict):
            return data
    except Exception:                                         # noqa: BLE001
        pass
    return {
        "_note": "出图成功过的浏览器/账号钥匙（只有路标，没有 cookie）。自动维护，可手删。",
        "keys": {},
    }


def save_keys(data: dict) -> None:
    try:
        with _locked_file(KEY_CACHE_FILE):
            data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _atomic_write_json(KEY_CACHE_FILE, data)
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 钥匙缓存写不进去（{e}），不影响出图")


def record_key(kind: str, ident, port=None, ok: bool = True, note: str = "") -> None:
    """记一次出图结果：成功就把它顶到最前，失败只累加计数。

    🔴 成功后清掉 quota_date：额度是会重置的，别让「昨天空过」永久压着一个好号。
    🔴 读-改-写要在同一把锁里：并行时两份副本互相覆盖会丢掉「今天额度空过」的标记。
    """
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with _locked_file(KEY_CACHE_FILE):
            data = load_keys()
            k = f"{kind}:{ident}"
            row = data["keys"].setdefault(k, {"kind": kind, "id": str(ident)})
            if port:
                row["port"] = int(port)
            row["last_at"] = now
            if ok:
                row["ok_at"] = now
                row["ok_count"] = int(row.get("ok_count") or 0) + 1
                row["fails"] = 0
                row.pop("last_fail", None)
                row.pop("quota_date", None)
            else:
                row["fails"] = int(row.get("fails") or 0) + 1
                row["last_fail"] = note or now
                if note.startswith("rc=4") or "quota" in note:
                    row["quota_date"] = time.strftime("%Y-%m-%d")
            data["updated_at"] = now
            _atomic_write_json(KEY_CACHE_FILE, data)
    except Exception as e:                                    # noqa: BLE001
        log(f"⚠ 钥匙缓存写不进去（{e}），不影响出图")


def cached_order(kind: str) -> list[str]:
    """某类钥匙里「成功过、今天没被判额度空」的 id，最近成功的排前面。"""
    today = time.strftime("%Y-%m-%d")
    rows = [r for r in load_keys()["keys"].values()
            if r.get("kind") == kind and r.get("ok_at") and r.get("quota_date") != today]
    rows.sort(key=lambda r: str(r.get("ok_at") or ""), reverse=True)
    return [str(r.get("id")) for r in rows]


def run_once(args, image: Path, prompt_file: Path, out: Path, node: str, pw: str,
             account: str = "") -> int:
    """一次完整的「复制 profile → 起 Chrome → driver 出图」；失败由 main 决定是否重试。"""
    tmp = Path(tempfile.mkdtemp(prefix="chatgpt_web_"))
    chrome = None
    ref = image
    try:
        # 超长条底板：只把顶部「英雄带」喂给模型（整幅 856x2048 塞进去，模型会把它压成
        # 一张很窄的图，角色和字全糊）。裁切结果落在临时目录，不污染资源。
        if args.crop_height > 0:
            from PIL import Image
            im = Image.open(image).convert("RGB")
            h = min(args.crop_height, im.height)
            if h < im.height:
                ref = tmp / "ref_band.png"
                im.crop((0, 0, im.width, h)).save(ref)
                log(f"参考图取顶部 {im.width}x{h} 英雄带（原图 {im.width}x{im.height}）")

        if args.reuse_cdp:
            log(f"复用已运行的 Chrome（{args.port}）")
            if args.headless:
                log("⚠ --headless 对 --reuse-cdp 不生效：窗口是那台浏览器自己拉起来的，"
                    "这里只连端口（要不弹窗就让本进程自己起 Chrome，去掉 --reuse-cdp 再来）")
            if not wait_cdp(args.port, time.time() + 5):
                log("🔴 该端口上没有 CDP 服务")
                return RC_WARN
        else:
            if not copy_min_profile(tmp, args.profile):
                return RC_WARN
            cmd = [CHROME, f"--remote-debugging-port={args.port}",
                   f"--user-data-dir={tmp}", f"--profile-directory={args.profile}",
                   "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                   "--no-first-run", "--no-default-browser-check",
                   "--window-size=1440,1200"]
            if args.headless:
                # new 模式（不是老的 --headless）：保留完整渲染管线，ChatGPT 的前端与出图预览都正常
                # 🔴 但 chatgpt.com 会把它判成机器人：页面停在「请稍候…」，input[type=file] 数量为 0。
                cmd.append("--headless=new")
                cmd.append("--hide-scrollbars")
            elif args.background:
                # 真窗口、只是摆到屏幕外：反爬与登录态和用户自己开浏览器完全一致
                cmd.append("--window-position=-10000,-10000")
            if args.proxy:
                cmd.append(f"--proxy-server={args.proxy}")
            cmd.append("about:blank")
            log(f"启动 Chrome（profile={args.profile}，proxy={args.proxy or '系统/TUN'}"
                f"{'，headless 后台' if args.headless else ('，后台窗口(屏外)' if args.background else '')}）")
            chrome = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True)
            if not wait_cdp(args.port, time.time() + 30):
                log("🔴 Chrome CDP 没起来（常见原因：--no-sandbox 缺失 / GPU 进程崩）")
                return RC_WARN

        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            out.unlink()
        # ── 出图节奏闸门 + 到点文本心跳（2026-10-30 封号之后加的）─────────────
        # 🔴 位置有讲究：必须在**浏览器已经连上之后**（心跳要连端口），但要在
        #    「切第二通道 / 真正发提示词」之前 —— 等待期间页面上什么都没有，最干净。
        acct = account or (f"cdp:{args.port}" if args.reuse_cdp else f"chrome:{args.profile}")
        if not _pace(acct, args.port):
            log("⏸ 节奏闸门：这个号本小时/今日的节奏已用满 → 本张不画了"
                "（是「现在不该画」，不是失败；等窗口或换号）")
            return RC_WARN
        # 🔴 本机 Chrome 也吃同一条通道链：这个 profile 今天 GPT 已经空过（上一张图的结论），
        #    临时 Chrome 已经起来、端口在手 ⇒ 别再空跑一次 GPT（3~9 分钟），直接走第二通道。
        #    以前只有 --reuse-cdp（AdsPower/SunBrowser）才有这条捷径，本机号每张图都白烧一遍 GPT。
        if (not args.reuse_cdp and chrome is not None
                and _second_provider(args) and _gpt_spent("chrome", args.profile)
                and wait_cdp(args.port, time.time() + 5)):
            log(f"↪ 本机 Chrome「{args.profile}」今天 GPT 额度已空 → "
                f"直接用 {_second_provider(args)}（不空跑 GPT）")
            rc2 = gen_second(args, args.port, out, ref=ref, account=acct)
            if rc2 in (RC_OK, RC_QUOTA, RC_REFUSED):
                return rc2
            log(f"⚠ {_second_provider(args)} 在这台临时 Chrome 上用不了（rc={rc2}，"
                f"多半这个 profile 没登录 Google）→ 交回换号链")
            return RC_QUOTA
        env = dict(os.environ)
        # 🔴 driver 要连 127.0.0.1，绝不能走 HTTP_PROXY（会 502）
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
        if args.reuse_cdp:
            # 复用外部浏览器（AdsPower/SunBrowser 等）时只连不断，别把人家窗口关了
            env["PW_KEEP_BROWSER"] = "1"
        drv_cmd = [node, str(DRIVER), "--cdp", f"http://127.0.0.1:{args.port}",
                   "--image", str(ref), "--prompt-file", str(prompt_file),
                   "--out", str(out), "--timeout", str(args.timeout), "--pw", pw]
        if args.grab_existing:
            drv_cmd.append("--grab-existing")
        drv = subprocess.run(drv_cmd, timeout=args.timeout + 120, env=env)
        if drv.returncode == 0 and out.is_file():
            log(f"✅ 出图：{out}（{out.stat().st_size // 1024} KB）")
            return RC_OK
        if drv.returncode == 4:
            # 🔴 账号级额度用尽：换节点、重试、重开浏览器全都没用 —— 只能换号（或等重置）。
            #    这里不直接判失败，先把「额度用尽」当信号抛给 main，由它决定是否自动接 SunBrowser。
            detail = read_fail(out)
            log("🔴 driver 退出码 4：chatgpt.com 明确返回「出图额度已用尽」")
            log(f"   站点原文：{detail.get('message') or '(未取到)'}")
            if detail.get("reset"):
                log(f"   重置提示：{detail['reset']}")
            # 🔴 2026-10-26（用户要求）：**本机 Chrome 也走同一条通道链**。
            #    这台临时 Chrome 的 CDP 端口在 finally 之前还活着 ⇒ gemini 直接连同一个端口
            #    再画一次（同一个号、同一台浏览器，只换了网站）。以前这里直接 return RC_QUOTA，
            #    本机号那份 Gemini 额度就白扔了。
            if _second_provider(args) and not args.reuse_cdp and chrome and chrome.poll() is None:
                _mark_gpt_spent("chrome", args.profile)
                if wait_cdp(args.port, time.time() + 5):
                    rc2 = gen_second(args, args.port, out, ref=ref, account=acct)
                    if rc2 == RC_OK:
                        log(f"✅ {_second_provider(args)} 在同一台浏览器（本机 Chrome，"
                            f"CDP {args.port}）出图成功")
                        return RC_OK
                    if rc2 == RC_QUOTA:
                        log(f"🔴 {_second_provider(args)} 也额度用尽 → 这个号两条通道都画不了")
                        return RC_QUOTA
                    if rc2 == RC_REFUSED:
                        return RC_REFUSED
                    log(f"⚠ {_second_provider(args)} 在这台浏览器上用不了（rc={rc2}，"
                        f"多半这个 profile 没登录 Google）→ 交回换号链")
            return RC_QUOTA
        if drv.returncode == 5:
            # 🔴 模型安全策略拒绝：同一句提示词再发基本还是拒，换号也没用（同一个模型同一套策略）。
            detail = read_fail(out)
            log("🔴 driver 退出码 5：模型判定这张图违反内容/安全策略，拒绝生成")
            log(f"   站点原文：{detail.get('message') or '(未取到)'}")
            return RC_REFUSED
        # ★ 2026-12-09：其它失败（rc=1）以前只打一行「未拿到图片」，而这一档恰恰是
        #   `composer 等不到` / `页面没加载出来` / `被 CF 挡在验证页` 三种根因的混合体 ——
        #   在控制台里长得一模一样。driver 现在会把页面证据写进 <out>.fail.json，
        #   这里把它打进 Jenkins 日志，免得每修一次都要人去 artifacts 里翻文件。
        detail = read_fail(out)
        if detail.get("message"):
            log(f"   失败原因：{detail.get('message')}")
        if detail.get("counts"):
            log(f"   页面计数：{json.dumps(detail['counts'], ensure_ascii=False)}")
        if detail.get("body_head"):
            log(f"   页面正文：{str(detail['body_head'])[:200]}")
        if detail.get("url"):
            log(f"   当前 URL：{detail['url']}")
        log(f"🔴 driver 退出码 {drv.returncode}，未拿到图片")
        return RC_WARN if drv.returncode == 3 else RC_FAIL
    except subprocess.TimeoutExpired:
        log("🔴 driver 超时")
        return RC_WARN
    finally:
        if chrome and chrome.poll() is None:
            chrome.terminate()
            try:
                chrome.wait(timeout=8)
            except subprocess.TimeoutExpired:
                chrome.kill()
        shutil.rmtree(tmp, ignore_errors=True)     # 🔴 里面是可解密的登录态，必须删


if __name__ == "__main__":
    sys.exit(main())
