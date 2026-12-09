"""로컬 호가 수집기 (10분 주기 실행용).

- watchlist.json 의 단지만 수집 (상한: limits.total_max / limits.fast_max)
- fast=true  : 매 실행마다 수집
- fast=false : 실행당 SLOW_PER_RUN 개씩, 가장 오래된 것부터 순환
- 호가가 바뀌었거나 마지막 push 후 60분이 지나면 asking.json 을 commit/push
- 급매(실거래가 대비 -3% 이하 또는 직전 호가 대비 하락) 시 텔레그램 알림

주의: fetch_asking() 의 네이버 파싱부는 실제 화면/응답에 맞춰 PC에서 검증·보정이 필요합니다.
"""
import json, os, random, re, statistics, subprocess, sys, time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
WATCH = ROOT / "watchlist.json"
ASKING = ROOT / "asking.json"
DATA = ROOT / "data.json"
LOCK = ROOT / ".collect.lock"
KST = timezone(timedelta(hours=9))
SLOW_PER_RUN = 20
HEARTBEAT_MIN = 60
ALERT_GAP = -3.0  # %

load_dotenv(ROOT / ".env")


def now():
    return datetime.now(KST).isoformat(timespec="seconds")


def load(p, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def parse_price(s):
    """'12억 5,000' -> 12.5 (억원)"""
    m = re.match(r"\s*(?:(\d+)억)?\s*([\d,]+)?", s or "")
    if not m or not (m.group(1) or m.group(2)):
        return None
    eok = int(m.group(1) or 0)
    man = int((m.group(2) or "0").replace(",", ""))
    return round(eok + man / 10000, 2)


def fetch_asking(page, item):
    """단지의 해당 면적대 최저 매매 호가(억원) 반환. 못 찾으면 None."""
    no = item.get("naverComplexNo")
    if not no:
        return None
    captured = []
    page.on("response", lambda r: captured.append(r) if "/api/articles/complex/" in r.url else None)
    page.goto(f"https://new.land.naver.com/complexes/{no}?tradeTypes=A1", wait_until="networkidle")
    target = float(re.match(r"[\d.]+", item.get("areaExact") or item["area"]).group())
    prices = []
    for r in captured:
        try:
            for a in r.json().get("articleList", []):
                if a.get("tradeTypeCode") != "A1":
                    continue
                if abs(float(a.get("area2", 0)) - target) > 1.0:
                    continue
                p = parse_price(a.get("dealOrWarrantPrc"))
                if p:
                    prices.append(p)
        except Exception:
            pass
    if not prices:
        return None
    prices.sort()
    # asking=최저 호가, med3=하위 3개 중앙값(미끼 매물 완화), listings=매물 수
    return {"asking": prices[0], "med3": statistics.median(prices[:3]), "listings": len(prices)}


def notify(text):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if tok and chat:
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": text}, timeout=10)


def area_key(s):
    return int(float(re.match(r"[\d.]+", s).group()))


def last_trade_price(data, item):
    for d in data.get("seoulBriefing", []):
        if d["gu"] == item["gu"] and d["dong"] == item["dong"] and d["name"] == item["name"] \
                and d["type"] == "아파트 매매" and area_key(d["area"]) == area_key(item["area"]):
            return d["price"]
    return None


def main():
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 20 * 60:
        print("이전 실행이 아직 진행 중 — 건너뜀")
        return
    LOCK.write_text(now())
    try:
        git("pull", "--rebase", "--autostash")
        wl = load(WATCH, {"limits": {}, "items": []})
        lim = wl.get("limits", {})
        items = wl["items"][: lim.get("total_max", 200)]
        fast = [i for i in items if i.get("fast")][: lim.get("fast_max", 30)]
        slow = [i for i in items if not i.get("fast")]
        state = load(ASKING, {"meta": {}, "items": {}})
        slow.sort(key=lambda i: state["items"].get(i["id"], {}).get("checkedAt", ""))
        todo = fast + slow[:SLOW_PER_RUN]
        data = load(DATA, {})

        changed = False
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(locale="ko-KR")
            for it in todo:
                page = ctx.new_page()
                try:
                    res = fetch_asking(page, it)
                except Exception as e:
                    print("실패", it["id"], e)
                    res = None
                finally:
                    page.close()
                if res is not None:
                    ask = res["asking"]
                    prev = state["items"].get(it["id"], {}).get("asking")
                    if prev != ask:
                        changed = True
                        trade = last_trade_price(data, it)
                        gap = round((ask - trade) / trade * 100, 1) if trade else None
                        if (gap is not None and gap <= ALERT_GAP) or (prev and ask < prev):
                            notify(f"[급매] {it['gu']} {it['dong']} {it['name']} {it['area']}\n"
                                   f"호가 {ask}억 (직전 {prev}억 / 실거래 {trade}억 / 괴리 {gap}%)")
                    state["items"][it["id"]] = {"asking": ask, "prev": prev,
                                                "med3": res["med3"], "listings": res["listings"],
                                                "checkedAt": now()}
                time.sleep(random.uniform(3, 5))
            browser.close()

        meta = state.setdefault("meta", {})
        meta["updatedAt"] = now()
        if changed:
            meta["lastChangeAt"] = meta["updatedAt"]
        last_push = meta.get("lastPushAt")
        stale = (not last_push) or (datetime.now(KST) - datetime.fromisoformat(last_push)
                                    > timedelta(minutes=HEARTBEAT_MIN))
        if changed or stale:
            meta["lastPushAt"] = meta["updatedAt"]
            ASKING.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
            git("add", "asking.json")
            git("commit", "-m", f"asking {meta['updatedAt']}")
            r = git("push")
            print("push:", r.returncode, r.stderr.strip()[:200])
        else:
            ASKING.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
            print("변경 없음 — push 생략")
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
