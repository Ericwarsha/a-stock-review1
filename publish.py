# -*- coding: utf-8 -*-
"""
发布脚本：抓取 -> 生成 -> 索引 -> 推送 gh-pages。

为什么单独成文件：GitHub Actions 的 `run: |` 里写 heredoc 极易被网页编辑器的
自动缩进破坏，而且报错信息藏在日志深处。本脚本把全部逻辑集中一处，
工作流只保留一行 `python publish.py`，任何问题都会直接打印在本步骤输出里。

设计原则（踩过的坑总结）：
  1. 绝不静默跳过。GitHub Actions 不会自动注入 GITHUB_TOKEN / GITHUB_REPOSITORY，
     必须在 workflow 里用 env: 显式传入，否则任务会"全绿"但什么都没推。
  2. 失败也要推，但**不能顶掉上一次的报告**。2026-10-30 云端因 generate_report.py
     里一个未定义变量（sec2 的 flow_ok）炸了，旧写法把错误页写成 site/latest.html
     再 force push → 线上站点整站被错误页顶掉，昨天能看的报告也没了。
     现在改成：先把上一次的 gh-pages 内容拉下来当基底，失败时把错误页写到
     site/error.html，latest.html 保持上一次的好报告。
  3. 推送段独立于生成段。抓取/生成/索引任何一步炸掉，都不影响最后把 gh-pages 建出来。
  4. 基底顺带让历史报告累积：update_index.py 一直支持"扫描 site/ 下所有
     YYYY-MM-DD.html、保留最近 7 篇"，之前因为 site/ 每天被清空而用不上。
  5. **2026-12-08 起执行「仅保留一周」**：推送前按 7 天窗口剪枝 site/，
     线上不再无限累积（见 prune_site）。剪枝必须排在 update_index.py 之前，
     否则索引会列出随后被删掉的文件，首页留下 404 死链。

环境变量（需在 workflow 中显式传入）：
  GITHUB_TOKEN      推送凭据
  GITHUB_REPOSITORY owner/repo
"""
import json
import os
import re
import shutil
import subprocess
import sys
import traceback
from datetime import datetime, timezone, timedelta
import html as html_mod

CST = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.abspath(__file__))

# 收盘闸门：北京时间 15:05 之后才算当日收盘（15:00 收盘 + 5 分钟数据落定）
CLOSE_TIME = (15, 5)

# ===== 保留窗口：2026-12-08 起执行「仅保留一周」=====
# 线上 gh-pages 只保留最近 7 个自然日的报告页，超出窗口的 dated html
# 在推送前剪掉（prune_site）。用户 2026-12-08 确认口径：
#   · 线上 = 只留一周（老报告链接会失效，这是预期）
#   · 本地归档（Mavis复盘 目录）= **保留全量**，不动
SITE_KEEP_DAYS = 7

# 日期命名的报告页 —— 唯一允许被剪枝的对象（index/latest/market.json 不动）
DATED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.html$")

# 本轮是否成功拉到「上一版站点基底」。
#   None = 本轮没有尝试拉（无 token / repo 等）
#   False = 尝试了但失败（克隆报错 / 网络不通 / 凭证没读权限）
#   True  = 成功拉到并已铺进 site/
# 历史保护闸门用这个**显式信号**判定，而不是靠数 site/ 里有几篇
# （剪枝后 site/ 常态只有 5~7 篇，计数推断已失效）。
_PREV_SITE_OK = None


def sh(cmd, cwd=None, hide=None):
    shown = [hide if hide and hide in c else c for c in cmd]
    print("+ " + " ".join(shown), flush=True)
    return subprocess.run(cmd, cwd=cwd, check=True)


def write_error_page(err, detail_lines):
    """把失败原因写成一个页面。

    ⚠️ 2026-10-30 起写到 site/error.html，**不再覆盖 site/latest.html**：
    上一次的好报告要留在 latest.html，失败不能把站点顶掉。
    """
    body = "".join("<li>%s</li>" % html_mod.escape(str(x)) for x in detail_lines)
    with open("site/error.html", "w", encoding="utf-8") as f:
        f.write(
            "<!DOCTYPE html><html lang=zh-CN><meta charset=utf-8>"
            "<title>复盘生成失败</title>"
            "<body style='background:#0d1117;color:#c9d1d9;"
            "font-family:system-ui,-apple-system,Segoe UI,sans-serif;padding:32px'>"
            "<h2 style='color:#f85149;margin:0 0 18px'>复盘生成失败</h2>"
            "<p style='color:#8b949e'>时间 %s ｜ 仓库 %s ｜ "
            "<a style='color:#58a6ff' href='latest.html'>← 回到上一份完好的报告</a></p>"
            "<h3 style='color:#58a6ff;font-size:15px'>现场信息</h3>"
            "<ul style='line-height:1.9'>%s</ul>"
            "<h3 style='color:#58a6ff;font-size:15px'>异常堆栈</h3>"
            "<pre style='white-space:pre-wrap;background:#161b22;padding:16px;"
            "border-radius:8px;border:1px solid #30363d'>%s</pre>"
            "<p style='color:#8b949e'>原始数据：<a style='color:#58a6ff' "
            "href='market.json'>market.json</a> ｜ "
            "抓取日志：<a style='color:#58a6ff' href='fetch.log'>fetch.log</a></p>"
            "</body></html>"
            % (datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
               os.environ.get("GITHUB_REPOSITORY", "?"), body,
               html_mod.escape(err))
        )


def overlay_site(src_dir):
    """把 src_dir 里的站点文件铺到 site/ 下（已存在的不覆盖）。"""
    for name in os.listdir(src_dir):
        if name.startswith("."):
            continue
        src = os.path.join(src_dir, name)
        dst = os.path.join("site", name)
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        elif not os.path.exists(dst):
            shutil.copy2(src, dst)


def fetch_previous_site(token, repo, attempts=2):
    """把上一次的 gh-pages 内容拉下来，作为本次 site/ 的基底。

    目的：
      ① 生成失败时不至于把上一次能看的报告整站顶掉（2026-10-30 真实发生过）
      ② 顺带让历史报告累积 —— update_index.py 一直支持"保留最近 7 篇"
    失败不致命：拿不到就按老路走（site/ 只有本轮内容），但会把
    _PREV_SITE_OK 置为 False，供 push_gh_pages 的历史保护闸门判断。
    克隆最多重试 attempts 次：GitHub 偶发限流/网络抖动，一次失败就放弃
    ＝ 线上这周的报告会被全抹掉，不该因为一次抖动承担这个后果。
    """
    global _PREV_SITE_OK
    if not (token and repo):
        _PREV_SITE_OK = None
        return False
    url = "https://x-access-token:%s@github.com/%s.git" % (token, repo)
    tmp = "_prev_site"
    for i in range(max(1, int(attempts))):
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            sh(["git", "clone", "-q", "--depth", "1", "--branch", "gh-pages",
                url, tmp], hide=token)
        except Exception as e:
            print("!! 上一次站点内容拉取失败（第 %d/%d 次，不影响本次发布）：%s"
                  % (i + 1, attempts, e), flush=True)
            continue
        try:
            overlay_site(tmp)
            _PREV_SITE_OK = True
            return True
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    _PREV_SITE_OK = False
    return False


def site_dated_count(path="site"):
    """目录里日期命名的报告页数量（YYYY-MM-DD.html）。"""
    try:
        names = os.listdir(path)
    except OSError:
        return 0
    return sum(1 for n in names if DATED_RE.match(n))


def prune_site(keep_days=SITE_KEEP_DAYS, protect=(), site="site", today=None):
    """**保留窗口剪枝**：删除 site/ 下超出窗口的报告页（2026-12-08 起）。

    规则：
      · 只删 YYYY-MM-DD.html。index.html / latest.html / market.json /
        fetch.log / error.html / .nojekyll 一律不动。
      · protect 里的文件永远保留（传本轮刚生成的报告）—— 否则回补的老日期
        报告刚落地就会被下一次例行跑剪掉。
      · 窗口以**真实当天**为准，不用报告自身的日期：回补 12/03 时若拿
        报告日期当基准，会把 12/04~12/08 误当成超期删掉。
      · 文件名日期解析不了的一律跳过，不删。

    返回被删除的文件名列表。
    """
    import datetime as _dt
    if today is None:
        today = _dt.datetime.now(CST).date()
    cutoff = today - _dt.timedelta(days=max(0, int(keep_days) - 1))
    protected = {os.path.basename(p) for p in protect}
    removed = []
    try:
        names = os.listdir(site)
    except OSError:
        return removed
    for n in names:
        if not DATED_RE.match(n) or n in protected:
            continue
        try:
            d = _dt.date.fromisoformat(n[:-5])
        except ValueError:
            continue
        if d < cutoff:
            try:
                os.remove(os.path.join(site, n))
                removed.append(n)
            except OSError as e:
                print("!! 剪枝删除失败 %s：%s" % (n, e), flush=True)
    if removed:
        print("### 保留窗口剪枝（保留 %d 天 / 起点 %s）：删除 %d 篇超期报告"
              % (keep_days, cutoff.isoformat(), len(removed)), flush=True)
        for n in sorted(removed):
            print("###   - %s" % n, flush=True)
    else:
        print("### 保留窗口剪枝（保留 %d 天 / 起点 %s）：无需删除"
              % (keep_days, cutoff.isoformat()), flush=True)
    return removed


def remote_has_history(url):
    """远端 gh-pages 分支是否已有提交（＝线上已积累历史）。"""
    try:
        r = subprocess.run(["git", "ls-remote", "--heads", url, "gh-pages"],
                           capture_output=True, text=True, timeout=90)
        return bool((r.stdout or "").strip())
    except Exception:
        return False


def push_gh_pages(today):
    """只负责把 site/ 推到 gh-pages。任何异常都向上抛，由调用方决定怎么处理。"""
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not (token and repo):
        # 关键：绝不能静默跳过，否则任务显示"成功"但什么都没推。
        print("!! 缺少 GITHUB_TOKEN / GITHUB_REPOSITORY 环境变量，无法推送 gh-pages")
        print("!! 请在工作流的该步骤加上：")
        print("!!   env:")
        print("!!     GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}")
        print("!!     GITHUB_REPOSITORY: ${{ github.repository }}")
        return False

    url = "https://x-access-token:%s@github.com/%s.git" % (token, repo)

    # ===== 历史保护闸门 =====
    # 本脚本用 **force push** 推送 site/，而 site/ 的历史内容完全来自
    # 「把上一次的 gh-pages 克隆下来当基底」。如果那次克隆失败（网络/限流/凭证问题），
    # site/ 里就只剩本轮这一篇，随后 force push 会**把线上其余报告一起清空**。
    # 现在线上只保留最近 7 天（2026-12-08 起），损失上限是这周另外 6 篇，
    # 但那仍是"该有的报告没了" ⇒ 推送前必须自查。
    # ⚠️ 判定改用**显式信号** _PREV_SITE_OK（fetch_previous_site 的真实结果），
    #    不再用"site/ 里只有 1 篇"反推 —— 剪枝后 site/ 常态只有 5~7 篇，
    #    计数推断已不可靠；下面的 dated <= 1 只作兜底。
    dated = site_dated_count("site")
    if remote_has_history(url):
        if _PREV_SITE_OK is False:
            print("!! 拒绝推送：远端 gh-pages 已有历史，但本轮没能拉取「上一版站点基底」。")
            print("!! 此时 force push 只会保留本轮这一篇，把线上这周的报告全部删掉。")
            print("!! 已中止推送，线上站点保持原样。")
            print("!! 排查：git clone 是否失败、token 是否有读权限、网络是否通畅。")
            return False
        if dated <= 1:
            print("!! 拒绝推送：site/ 里只有 %d 篇报告，但远端 gh-pages 已有提交。" % dated)
            print("!! 说明「上一版站点基底」没拉下来（克隆失败），此时 force push 会把")
            print("!! 线上历史复盘清空。已中止推送，线上站点保持原样。")
            print("!! 排查：fetch_previous_site 的 git clone 是否失败、token 是否有读权限。")
            return False

    if not os.path.isdir(os.path.join("site", ".git")):
        sh(["git", "init", "-q"], cwd="site")
    sh(["git", "config", "user.name", "github-actions[bot]"], cwd="site")
    sh(["git", "config", "user.email",
        "41898282+github-actions[bot]@users.noreply.github.com"], cwd="site")
    sh(["git", "checkout", "-q", "-B", "gh-pages"], cwd="site")
    sh(["git", "add", "-A"], cwd="site")
    # 内容与上次完全一致时 `git commit` 会返回 1 并抛 CalledProcessError，
    # 让任务变红但站点其实没问题。先看有没有变更再决定要不要提交。
    st = subprocess.run(["git", "status", "--porcelain"], cwd="site",
                        capture_output=True, text=True)
    if st.stdout.strip():
        sh(["git", "commit", "-q", "-m", "review %s" % today], cwd="site")
    else:
        print("### 内容与上次一致，跳过提交", flush=True)
    url = "https://x-access-token:%s@github.com/%s.git" % (token, repo)
    sh(["git", "push", "-q", "-f", url, "gh-pages"], cwd="site", hide=token)
    print("### 已推送到 gh-pages")
    print("### 站点地址：https://%s.github.io/%s/" % tuple(repo.split("/")),
          flush=True)
    return True


def close_gate():
    """**收盘闸门**：定时任务在北京时间 15:05 之前触发 → 直接跳过，不抓不推。

    为什么必须有这个闸门（2026-12-04 真实事故）：
      GitHub 的 schedule 派发延迟在 5.4~10.5 小时之间乱跳，**而且不是固定的**。
      同一个 '30 2' 槽：12/03 派发在北京 08:49，12/04 只延迟了 55 分钟 →
      北京 11:25 开跑 → 11:44 出报告，抓到的是 11:30 午盘的快照，
      用户看到的是一份「行情口径：盘中实时快照（未收盘）」的复盘。
      所以「cron 写某个小时 + 经验延迟 ≈ 16:30」这种推算**永远不可靠**，
      唯一稳的做法是不看派发时间，只看当下是否已经收盘。

    只拦定时任务（schedule）；手动触发（workflow_dispatch）与本地手动跑不受影响，
    需要强行盘中出稿时可用环境变量 FORCE_PUBLISH=1 绕过。
    """
    if os.environ.get("FORCE_PUBLISH") == "1":
        print("### FORCE_PUBLISH=1，跳过收盘闸门", flush=True)
        return True
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if event != "schedule":
        print("### 非定时触发（%s），跳过收盘闸门" % (event or "本地手动"),
              flush=True)
        return True
    n = datetime.now(CST)
    if (n.hour, n.minute) >= CLOSE_TIME:
        print("### 收盘闸门放行：北京时间 %s，已过 %02d:%02d"
              % (n.strftime("%Y-%m-%d %H:%M:%S"), *CLOSE_TIME), flush=True)
        return True
    print("### 收盘闸门拦下：北京时间 %s 尚未收盘（< %02d:%02d），"
          "本次定时任务不抓取、不生成、不推送 —— "
          "盘中快照不是收盘复盘，绝不能发布成当天的正式复盘。"
          % (n.strftime("%Y-%m-%d %H:%M:%S"), *CLOSE_TIME), flush=True)
    return False


def existing_is_closed(path):
    """已有的同名报告是不是**收盘口径**的成品。

    True  → 已经是收盘版，禁止被后来的 run 覆盖（哪怕后来那份也是收盘版，
            生成时间会更晚，但先到的那份才是当天收盘后第一份）。
    False → 要么不存在，要么是盘中/残次品，可以被新报告替换。
    """
    if not os.path.exists(path):
        return False
    try:
        with open(path, encoding="utf-8") as f:
            head = f.read(6000)
    except Exception:
        return False
    if "盘中" in head:          # 盘中快照 → 可被收盘版替换
        return False
    return "收盘" in head


def run_backfill(date):
    """回补一个历史交易日的复盘（**云端专用**）。

    为什么只能在云端跑：`fetch_market_daily.py` 全靠东方财富 push2his 的历史日K，
    而本机到 push2his 的连接会被代理掐断（2026-12-06 实测：5 个主机全部
    「连接被意外关闭」）。腾讯日K备源只有 OHLCV、**没有成交额**，
    缺额就生成不出合格的复盘（成交额、量能对比都会变成「数据暂未获取」）。

    触发方式：workflow_dispatch 填 backfill_date = 2026-12-03，跑完直接推到 gh-pages。
    """
    os.makedirs("data", exist_ok=True)
    os.makedirs("site", exist_ok=True)

    _tok = os.environ.get("GITHUB_TOKEN")
    _repo = os.environ.get("GITHUB_REPOSITORY")
    if _tok and _repo and fetch_previous_site(_tok, _repo):
        print("### 已把上一次的站点内容作为基底（历史报告保留）", flush=True)

    print("=== 回补 %s ===" % date, flush=True)
    sh([sys.executable, "fetch_market_daily.py", date, "data"])

    mp = "data/market_%s.json" % date
    if not os.path.exists(mp):
        raise RuntimeError("回补抓取没有产出 %s" % mp)

    out = "site/%s.html" % date
    tmp = "site/_tmp_report.html"
    sh([sys.executable, "generate_report.py", mp, tmp])
    if existing_is_closed(out):
        print("### site/%s.html 已是收盘口径成品，保留旧版不被覆盖" % date,
              flush=True)
        os.remove(tmp)
    else:
        if os.path.exists(out):
            os.remove(out)
        shutil.move(tmp, out)
        print("### 已写入 site/%s.html" % date, flush=True)

    shutil.copy(out, "site/latest.html")
    # 回补的报告同样受保留窗口约束，但它本轮必须留下（protect）
    prune_site(protect=[out])
    try:
        sh([sys.executable, "update_index.py", "site"])
    except Exception as e:
        print("!! 索引更新失败（不影响发布）：", e, flush=True)

    print("=== 推送 gh-pages ===", flush=True)
    return 1 if not push_gh_pages(date) else 0


def main():
    os.chdir(ROOT)
    today = datetime.now(CST).date().isoformat()
    os.makedirs("data", exist_ok=True)
    os.makedirs("site", exist_ok=True)
    gen_ok = True
    info = []
    name = today          # 报告文件名用的行情日；抓取成功后会被真实 trade_date 覆盖

    # 手动回补分支：指定历史交易日，走历史日K链路（不受收盘闸门约束）
    backfill = os.environ.get("BACKFILL_DATE", "").strip()
    if backfill:
        try:
            return run_backfill(backfill)
        except Exception:
            print("!! 回补失败：\n" % traceback.format_exc(), flush=True)
            return 1

    if not close_gate():
        return 0

    # 先把上一次的站点内容拉下来当基底：
    #   · 生成失败时 latest.html 仍是上一次的好报告（不再整站被错误页顶掉）
    #   · 历史报告自然累积，index.html 能列出多天
    _tok = os.environ.get("GITHUB_TOKEN")
    _repo = os.environ.get("GITHUB_REPOSITORY")
    if _tok and _repo and fetch_previous_site(_tok, _repo):
        print("### 已把上一次的站点内容作为基底（历史报告保留）", flush=True)

    try:
        print("=== 1/4 抓取行情 ===", flush=True)
        try:
            sh([sys.executable, "fetch_market.py", "data"])
        except subprocess.CalledProcessError:
            print("!! 抓取脚本非零退出，仍尝试生成（数据可能不完整）", flush=True)

        mp = "data/market.json"
        if not os.path.exists(mp):
            raise RuntimeError("抓取结束后没有产出 data/market.json")

        with open(mp, encoding="utf-8") as f:
            d = json.load(f)
        trade = d.get("trade_date")
        ix = d.get("indexes") or {}
        pf = d.get("portfolio") or {}
        info = ["北京时间：%s" % today,
                "行情日期：%s ｜ is_trading_day=%s"
                % (trade, d.get("is_trading_day")),
                "指数数量：%d ｜ 上证收盘=%s"
                % (len(ix), (ix.get("000001") or {}).get("close")),
                "持仓数量：%d"
                % len([v for v in pf.values() if v.get("close")]),
                "触发预警：%s / %s"
                % (d.get("triggered_count"), d.get("trigger_total"))]
        for line in info:
            print("### " + line, flush=True)

        print("=== 2/4 生成 HTML ===", flush=True)
        name = trade or today
        out = "site/%s.html" % name
        tmp = "site/_tmp_report.html"          # 固定临时名：不会被索引当成 dated 页
        try:
            sh([sys.executable, "generate_report.py", mp, tmp])
        except Exception as e:
            gen_ok = False
            raise RuntimeError("生成报告失败：%s: %s" % (type(e).__name__, e))

        # 同名文件已是收盘口径成品 → 保留先到的那份，不被后来的 run 覆盖。
        # （12/04 事故的另一半：12/03 早上那次 run 把线上的 2026-12-02.html
        #   覆盖成了「12-03 09:11 生成」的次晨版本，线上归档被改写。）
        if existing_is_closed(out):
            print("### site/%s.html 已是收盘口径成品，保留旧版不被覆盖" % name,
                  flush=True)
        else:
            if os.path.exists(out):
                os.remove(out)
            shutil.move(tmp, out)
            print("### 已写入 site/%s.html" % name, flush=True)
        if os.path.exists(tmp):
            os.remove(tmp)

        print("=== 3/4 更新索引 ===", flush=True)
        shutil.copy(out, "site/latest.html")
        shutil.copy(mp, "site/market.json")
        if os.path.exists("fetch.log"):
            shutil.copy("fetch.log", "site/fetch.log")
        # 本轮成功了 → 清掉上一轮遗留的失败错误页，别让它一直挂在站点上
        if os.path.exists("site/error.html"):
            os.remove("site/error.html")
            print("### 已清理上一轮遗留的 site/error.html", flush=True)
        # ===== 保留窗口剪枝（必须排在更新索引之前）=====
        # 先剪枝再重建索引，否则索引会列出随后被删掉的文件，首页留下 404 死链。
        # 本轮刚生成的报告用 protect 保住 —— 回补的老日期报告刚落地就被剪掉
        # 等于白跑一趟。
        prune_site(protect=[out])
        try:
            sh([sys.executable, "update_index.py", "site"])
        except Exception as e:
            print("!! 索引更新失败（不影响发布）：", e, flush=True)

    except Exception:
        gen_ok = False
        err = traceback.format_exc()
        print("!! 流水线异常：\n" + err, flush=True)
        try:
            write_error_page(err, info or ["流水线在抓取/生成阶段中断"])
        except Exception as e2:
            print("!! 错误页写入也失败了：", e2, flush=True)
        # 诊断数据也一并带上（错误页里链向它们）
        for src, dst in (("data/market.json", "site/market.json"),
                         ("fetch.log", "site/fetch.log")):
            try:
                if os.path.exists(src):
                    shutil.copy(src, dst)
            except Exception:
                pass
        # 清掉半成品临时文件，别让残页留在站点上
        try:
            if os.path.exists("site/_tmp_report.html"):
                os.remove("site/_tmp_report.html")
        except Exception:
            pass
        try:
            sh([sys.executable, "update_index.py", "site"])
        except Exception as e:
            print("!! 索引更新失败（不影响发布）：", e, flush=True)

    print("=== 4/4 推送 gh-pages ===", flush=True)
    # 提交信息用**行情日**而不是运行日：早盘/隔日补跑的 run 也能一眼看出这版
    # 报告对应哪一天（12/04 事故后 git log 里全是 review <运行日>，对不上内容）。
    try:
        pushed = push_gh_pages(name)
    except Exception:
        # 推送本身失败是唯一必须让任务变红的情况：站点根本没更新。
        print("!! 推送失败：\n" + traceback.format_exc(), flush=True)
        return 1
    if not pushed:
        return 1
    if not gen_ok:
        print("!! 注意：本次报告生成失败，错误详情已推送到站点 /error.html"
              "（latest.html 保留上一次的好报告）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())