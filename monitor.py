"""
高千穂峡 貸しボート 搜票程式
- 打開預約行事曆（週檢視），找出目標日期、指定時段內顯示「残N艇」的時段
- 有票就寄 Email（同一個空位只通知一次）
- LOOP_MINUTES > 0 時會在同一次執行裡每 INTERVAL_SEC 秒搜一次（用來做到每分鐘搜尋）
- 只讀取公開的空位資訊，不會自動下訂、不會碰付款
"""
import json
import os
import re
import smtplib
import sys
import time
import datetime as dt
from email.mime.text import MIMEText
from email.header import Header
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

CAL_URL = "https://eipro.jp/takachiho1/eventCalendars/index"
JST = ZoneInfo("Asia/Tokyo")

# ---- 設定（可用環境變數覆蓋）----
# 每天各自的時段範圍，格式：「日期 開始-結束;日期 開始-結束」（時段開始時間，含頭尾）
SEARCH = os.environ.get("SEARCH", "2026-12-20 11:30-16:00;2026-12-21 08:30-14:00")
WINDOWS = {}
for part in SEARCH.split(";"):
    part = part.strip()
    if not part:
        continue
    d, rng = (part.split() + ["08:30-16:00"])[:2]
    lo_s, hi_s = rng.split("-")
    WINDOWS[dt.date.fromisoformat(d)] = (lo_s, hi_s)
TARGET_DATES = sorted(WINDOWS)
LOOP_MINUTES = float(os.environ.get("LOOP_MINUTES", "0"))   # 0 = 只搜一次
INTERVAL_SEC = int(os.environ.get("INTERVAL_SEC", "60"))
TEST_MODE = os.environ.get("TEST_MODE") == "1"
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
DEBUG_DIR = Path("debug")


def log(*a):
    print(f"[{dt.datetime.now(JST):%m/%d %H:%M:%S}]", *a, flush=True)


def to_min(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def md(d):
    return f"{d.month}/{d.day}"


# ---------------- 頁面讀取（在瀏覽器裡執行的 JS）----------------
# 找出顯示「2026/12/14～2026/12/20」這種週範圍的那個可見元素（可能是 input，也可能是下拉選單元件裡的文字）
JS_FIND_RANGE = r"""
() => {
  const re = /^\s*\d{4}\/\d{1,2}\/\d{1,2}\s*(～\s*\d{4}\/\d{1,2}\/\d{1,2})?\s*$/;
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  for (const e of document.querySelectorAll('input, [role=textbox], [role=combobox], span, div')) {
    if (!vis(e)) continue;
    const t = e.tagName === 'INPUT' ? (e.value || '') : (e.getAttribute('title') || e.textContent || '');
    if (re.test(t)) { e.setAttribute('data-range-el', '1'); return t.trim(); }
  }
  return '';
}
"""
JS_RANGE_TEXT = JS_FIND_RANGE

JS_CLICK_NAV = r"""
(dir) => {
  let el = document.querySelector('[data-range-el]');
  if (!el) return 'no-range';
  let node = el.parentElement;
  while (node && node !== document.body) {
    const btns = Array.from(node.querySelectorAll('button')).filter(b => !/今日|月|週|日/.test(b.innerText || ''));
    if (btns.length >= 2) {
      (dir === 'next' ? btns[btns.length - 1] : btns[0]).click();
      return 'ok';
    }
    node = node.parentElement;
  }
  return 'no-buttons';
}
"""

JS_EVENTS = r"""
() => {
  let ev = Array.from(document.querySelectorAll('.fc-event'));
  if (!ev.length) ev = Array.from(document.querySelectorAll('a[class*="event"], div[class*="event"]'))
                         .filter(e => getComputedStyle(e).cursor === 'pointer');
  return ev.filter(e => e.offsetParent !== null).length;
}
"""

# 用位置把每個時段方塊對應到「哪一天的欄」和「幾點的列」
JS_SCAN = r"""
() => {
  const heads = [];
  for (const th of document.querySelectorAll('th')) {
    const t = (th.innerText || '').replace(/\s+/g, ' ').trim();
    const m = t.match(/曜日\s*(\d{1,2})\/(\d{1,2})$/);
    if (m) { const r = th.getBoundingClientRect(); heads.push({md: m[1] + '/' + m[2], l: r.left, r: r.right}); }
  }
  const labels = [];
  for (const c of document.querySelectorAll('td, th')) {
    const t = (c.innerText || '').trim();
    if (/^\d{1,2}:\d{2}$/.test(t)) labels.push({t, top: c.getBoundingClientRect().top});
  }
  labels.sort((a, b) => a.top - b.top);
  let ev = Array.from(document.querySelectorAll('.fc-event'));
  if (!ev.length) ev = Array.from(document.querySelectorAll('a[class*="event"], div[class*="event"]'))
                         .filter(e => getComputedStyle(e).cursor === 'pointer');
  const out = [];
  for (const e of ev) {
    if (e.offsetParent === null) continue;
    const r = e.getBoundingClientRect();
    if (r.width < 5 || r.height < 5) continue;
    const cx = (r.left + r.right) / 2;
    const h = heads.find(h => cx >= h.l && cx <= h.r);
    let lab = null;
    for (const L of labels) { if (L.top <= r.top + 6) lab = L; else break; }
    out.push({md: h ? h.md : null, time: lab ? lab.t : null, text: (e.innerText || '').trim()});
  }
  return {heads: heads.map(h => h.md), nlabels: labels.length, events: out};
}
"""


def wait_loaded(page, timeout=25):
    end = time.time() + timeout
    last, stable = -1, 0
    while time.time() < end:
        n = page.evaluate(JS_EVENTS)
        stable = stable + 1 if (n == last and n > 0) else 0
        last = n
        if stable >= 2:
            return n
        time.sleep(0.6)
    return last


def parse_range(text):
    ds = re.findall(r"(\d{4})/(\d{1,2})/(\d{1,2})", text)
    dates = [dt.date(int(y), int(m), int(d)) for y, m, d in ds]
    return (dates[0], dates[-1]) if dates else (None, None)


def nav_next(page):
    page.keyboard.press("Escape")
    page.evaluate(JS_FIND_RANGE)
    before = page.evaluate(JS_SCAN)["heads"]
    r = page.evaluate(JS_CLICK_NAV, "next")
    if r != "ok":
        raise RuntimeError(f"找不到下一週按鈕: {r}")
    for _ in range(40):
        time.sleep(0.4)
        if page.evaluate(JS_SCAN)["heads"] != before:
            break
    time.sleep(0.8)
    wait_loaded(page)


def scan_once(page, dates):
    """回傳 {date: [{'time','remaining'}...]}，只含 dates 裡、指定時段內的時段。"""
    page.goto(CAL_URL, wait_until="domcontentloaded", timeout=60000)
    wait_loaded(page)
    try:
        page.get_by_role("button", name="週", exact=True).click(timeout=5000)
        time.sleep(0.8)
        wait_loaded(page)
    except Exception:
        pass

    want = {md(d): d for d in dates}
    result = {}
    for _ in range(8):
        rng = page.evaluate(JS_RANGE_TEXT)
        data = page.evaluate(JS_SCAN)
        hd = [dt.date(max(dates).year, int(x.split('/')[0]), int(x.split('/')[1])) for x in data["heads"]]
        e = max(hd) if hd else None
        log(f"範圍={rng!r} 欄={data['heads']} 時間列={data['nlabels']} 方塊={len(data['events'])} "
            f"範例={data['events'][:3]}")
        for key, d in want.items():
            if key not in data["heads"] or d in result:
                continue
            lo, hi = (to_min(x) for x in WINDOWS[d])
            slots = []
            for ev in data["events"]:
                if ev["md"] != key or not ev["time"]:
                    continue
                if not (lo <= to_min(ev["time"]) <= hi):
                    continue
                m = re.search(r"残\s*(\d+)\s*艇", ev["text"])
                slots.append({"time": ev["time"], "remaining": int(m[1]) if m else 0})
            if not slots:
                raise RuntimeError(f"{key} 那一欄讀不到任何時段（網站結構可能改了）")
            slots.sort(key=lambda x: to_min(x["time"]))
            result[d] = slots
        if len(result) == len(want):
            break
        if e is None or e >= max(dates):
            break
        nav_next(page)
    missing = [md(d) for d in dates if d not in result]
    if missing:
        try:
            log("頁面文字（前 800 字）:", page.inner_text("body")[:800].replace("\n", " | "))
            log("頁面網址:", page.url, "標題:", page.title())
        except Exception:
            pass
        raise RuntimeError(f"找不到日期 {missing}")
    return result


# ---------------- 通知 ----------------
def send_mail(subject, body):
    user = os.environ.get("GMAIL_USER", "").strip()
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not user or not pw:
        log("⚠ 沒有設定 GMAIL_USER / GMAIL_APP_PASSWORD，無法寄信。信件內容：\n" + subject + "\n" + body)
        return False
    to = os.environ.get("MAIL_TO") or user
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = user
    msg["To"] = to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pw)
        s.sendmail(user, [x.strip() for x in to.split(",")], msg.as_string())
    log("已寄出 Email:", subject)
    return True


def fmt(result):
    lines = []
    for d, slots in sorted(result.items()):
        lines.append(f"{d:%Y/%m/%d}（{WINDOWS[d][0]}～{WINDOWS[d][1]}）")
        for s in slots:
            lines.append(f"  {s['time']:>5}  " + (f"有票：剩 {s['remaining']} 艘" if s["remaining"] else "無票"))
    return "\n".join(lines)


def load_state():
    try:
        return set(json.loads(STATE_FILE.read_text()).get("notified", []))
    except Exception:
        return set()


def save_state(notified):
    data = {"notified": sorted(notified)}
    try:
        if json.loads(STATE_FILE.read_text()) == data:
            return
    except Exception:
        pass
    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def handle(result, notified):
    """有新的票就寄信。回傳更新後的 notified。"""
    avail = {f"{d:%m/%d} {s['time']}": s["remaining"]
             for d, slots in result.items() for s in slots if s["remaining"] > 0}
    new = [k for k in avail if k not in notified]
    if new:
        days = sorted({k.split()[0] for k in avail})
        body = (
            f"有票了！（{', '.join(days)}）\n\n"
            f"{fmt(result)}\n\n"
            f"新出現：{', '.join(new)}\n\n"
            f"馬上去訂：{CAL_URL}\n"
            "→「週」→ 翻到該日期 → 點有「残N艇」的時段 →「予約」\n\n"
            "提醒：\n"
            "・1 次只能訂 1 艘，2 艘要分別下訂，代表人要不同人。\n"
            "・剩 1 艘的時段只夠訂 1 艘。\n"
            "・填寫頁有 15 分鐘倒數，最後按「予約する」並看到予約番号才算完成。\n"
        )
        if not send_mail(f"[高千穂ボート] 有票！{', '.join(new)}", body):
            return set(notified) & set(avail)   # 沒寄出去就不算通知過，設定好 Gmail 後會再寄
    # 只記住目前還有票的時段：票被訂走後又出現，會再通知
    return set(avail)


def main():
    today = dt.datetime.now(JST).date()
    # 官方規定乘船日 2 天前截止
    dates = [d for d in TARGET_DATES if TEST_MODE or today <= d - dt.timedelta(days=2)]
    if not dates:
        log("所有日期都已過預約截止日，結束。")
        return

    DEBUG_DIR.mkdir(exist_ok=True)
    notified = load_state()
    end_at = time.time() + LOOP_MINUTES * 60
    fails = 0

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="ja-JP", timezone_id="Asia/Tokyo",
                                  viewport={"width": 1280, "height": 1800})
        page = ctx.new_page()
        try:
            while True:
                t0 = time.time()
                try:
                    result = scan_once(page, dates)
                    fails = 0
                    log("搜尋結果\n" + fmt(result))
                    if TEST_MODE:
                        send_mail("[高千穂ボート] 測試成功：目前票況",
                                  f"程式正常運作。目前票況：\n\n{fmt(result)}\n\n有票時會再寄信通知你。")
                        break
                    notified = handle(result, notified)
                    save_state(notified)
                except Exception as ex:
                    fails += 1
                    log(f"搜尋失敗（連續第 {fails} 次）：{ex}")
                    try:
                        page.screenshot(path=str(DEBUG_DIR / "error.png"), full_page=True)
                    except Exception:
                        pass
                    if fails >= 5 or TEST_MODE:
                        if TEST_MODE:
                            send_mail("[高千穂ボート] 測試失敗", f"錯誤：{ex}\n請把這封信或 GitHub Actions 的錯誤訊息給 Claude 看。")
                        raise
                if time.time() + INTERVAL_SEC > end_at:
                    break
                time.sleep(max(5, INTERVAL_SEC - (time.time() - t0)))
        finally:
            browser.close()


if __name__ == "__main__":
    main()
