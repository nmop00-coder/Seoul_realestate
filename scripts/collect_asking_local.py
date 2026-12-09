"""로컬 호가 수집기 (직방 API).

- watchlist.json 의 단지만 수집 (상한: limits.total_max / limits.fast_max)
- fast=true  : 매 실행마다 수집
- 실행 주기 30분, 1회 20분 이내: 단지당 최대 ~25초(휴식 10~20초+요청) x (fast 20 + slow 20) ≈ 17분
- fast=false : 실행당 SLOW_PER_RUN 개씩, 가장 오래된 것부터 순환
- zigbangId 가 비어 있으면 구·동·단지명으로 직방 검색 → 찾으면 watchlist.json 에 저장
- 호가 기준값 asking = 해당 면적 매매 매물의 하위 3개 중앙값, low = 최저 호가, listings = 매물 수
- 급매 알림(텔레그램): asking 이 실거래가 대비 -3% 이하이거나 직전 asking 보다 내려갔을 때
- 단지 사이 10~20초 랜덤 대기, 차단 응답(429/403/빈 응답/JSON 아님) 2회 연속이면 그 실행 중단
- git pull/commit/push 는 --push 를 줄 때만 수행 (기본: 로컬 파일만 갱신)

usage: python scripts/collect_asking_local.py [--push] [--only <watchlist id 일부>]
"""
import argparse, json, os, random, re, statistics, subprocess, sys, time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
WATCH = ROOT / "watchlist.json"
ASKING = ROOT / "asking.json"
DATA = ROOT / "data.json"
LOCK = ROOT / ".collect.lock"
KST = timezone(timedelta(hours=9))
SLOW_PER_RUN = 20  # fast_max(20) + 20 = 실행당 40개 → 20분 안에 끝나도록
HEARTBEAT_MIN = 60
ALERT_GAP = -3.0  # %
GAP_SEC = (10, 20)  # 단지 사이 대기
BLOCK_LIMIT = 2     # 연속 차단 응답 허용 횟수
API = "https://apis.zigbang.com"
PAGE = 50           # 매물 목록 한 번에 받을 개수 (대부분 단지는 1회 요청으로 끝남)

load_dotenv(ROOT / ".env")
SESSION = requests.Session()  # 헤더는 requests 기본값 그대로


class Blocked(Exception):
    """429/403/빈 응답/JSON 아닌 응답(캡차 등)."""


def now():
    return datetime.now(KST).isoformat(timespec="seconds")


def load(p, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save(p, obj):
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def get_json(path, **params):
    """직방 API GET 1회. 차단 징후면 Blocked, 그 외 HTTP 오류는 HTTPError."""
    r = SESSION.get(API + path, params=params, timeout=20)
    if r.status_code in (429, 403):
        raise Blocked(f"HTTP {r.status_code} {r.url} {r.text[:200]!r}")
    r.raise_for_status()
    if not r.content.strip():
        raise Blocked(f"빈 응답 {r.url}")
    try:
        return r.json()
    except ValueError:
        raise Blocked(f"JSON 아님(캡차/차단 페이지 가능) {r.url} {r.text[:200]!r}")


def norm_name(s):
    """단지명 비교용: 공백 제거 + 끝의 '아파트'/'단지' 제거 ('신트리1단지' == '신트리1')."""
    s = re.sub(r"\s+", "", s or "")
    s = re.sub(r"아파트$", "", s)
    return re.sub(r"단지$", "", s)


def area_key(s):
    return int(float(re.match(r"[\d.]+", str(s)).group()))


def find_zigbang_id(item):
    """구·동·단지명으로 직방 단지번호 검색. 못 찾으면 None."""
    j = get_json("/common/v2/search", serviceType="아파트", q=item["name"], os="web")
    cands = [x for x in (j.get("data") or {}).get("items", []) if x.get("type") == "apartment"]
    want = norm_name(item["name"])
    for x in cands:
        src = x.get("_source") or {}
        if src.get("local2") == item["gu"] and src.get("local3") == item["dong"] \
                and norm_name(x.get("name")) == want:
            return x["id"]
    return None


def fetch_asking(item):
    """직방 단지 매물 목록에서 해당 면적(전용 ㎡ 정수부 일치) 매매 호가 통계. 매물 없으면 None."""
    zid = item["zigbangId"]
    rows, offset = [], 0
    while True:
        j = get_json(f"/apt/danjis/{zid}/item-catalogs", offset=offset, limit=PAGE)
        page = j.get("list") or []
        rows += page
        offset += len(page)
        if not page or offset >= (j.get("totalCount") or 0):
            break
        time.sleep(random.uniform(3, 6))  # 매물이 PAGE 개를 넘는 단지만 추가 요청
    key = area_key(item["area"])
    # itemCount>1 은 같은 호수를 여러 중개사가 올린 묶음 → 매물 1건으로 셈
    prices = sorted(x["depositMin"] / 10000 for x in rows
                    if x.get("tranType") == "trade" and x.get("depositMin")
                    and x.get("sizeM2") and int(x["sizeM2"]) == key)
    if not prices:
        return None
    return {"asking": round(statistics.median(prices[:3]), 2),  # 하위 3개 중앙값
            "low": round(prices[0], 2), "listings": len(prices)}


def notify(text):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if tok and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": text}, timeout=10)
        except requests.RequestException as e:
            print("텔레그램 실패:", e)


def last_trade_price(data, item):
    name = norm_name(item["name"])
    for d in data.get("seoulBriefing", []):
        if d["gu"] == item["gu"] and d["dong"] == item["dong"] and norm_name(d["name"]) == name \
                and d["type"] == "아파트 매매" and area_key(d["area"]) == area_key(item["area"]):
            return d["price"]
    return None


def collect(todo, wl, state, data):
    """todo 단지들을 순서대로 수집. 반환: (호가 변경 여부, watchlist 변경 여부)."""
    changed = wl_changed = False
    strikes = 0  # 연속 차단 응답 수
    first = True
    for it in todo:
        try:
            if not it.get("zigbangId"):
                if not first:
                    time.sleep(random.uniform(*GAP_SEC))
                first = False
                zid = find_zigbang_id(it)
                strikes = 0
                if not zid:
                    print("직방 단지 못 찾음:", it["id"])
                    continue
                it["zigbangId"] = zid
                wl_changed = True
                print("직방 단지번호:", it["id"], "->", zid)
            if not first:
                time.sleep(random.uniform(*GAP_SEC))
            first = False
            res = fetch_asking(it)
            strikes = 0
        except Blocked as e:
            strikes += 1
            print(f"차단 응답 ({strikes}/{BLOCK_LIMIT}):", it["id"], e)
            if strikes >= BLOCK_LIMIT:
                print("연속 차단 — 이번 실행 중단")
                notify(f"[호가 수집 중단] 직방 차단 응답 {strikes}회 연속\n{e}")
                break
            continue
        except (requests.RequestException, KeyError, ValueError) as e:
            print("실패", it["id"], type(e).__name__, e)
            continue

        if res is None:
            print("해당 면적 매매 매물 없음:", it["id"])
            state["items"][it["id"]] = {**state["items"].get(it["id"], {}),
                                        "listings": 0, "checkedAt": now()}
            continue
        ask = res["asking"]
        prev = state["items"].get(it["id"], {}).get("asking")
        if prev != ask:
            changed = True
            trade = last_trade_price(data, it)
            gap = round((ask - trade) / trade * 100, 1) if trade else None
            if (gap is not None and gap <= ALERT_GAP) or (prev and ask < prev):
                notify(f"[급매] {it['gu']} {it['dong']} {it['name']} {it['area']}\n"
                       f"호가(하위3 중앙값) {ask}억 · 최저 {res['low']}억 · {res['listings']}건\n"
                       f"직전 {prev}억 / 실거래 {trade}억 / 괴리 {gap}%")
        state["items"][it["id"]] = {"asking": ask, "prev": prev, "low": res["low"],
                                    "listings": res["listings"], "source": "zigbang",
                                    "checkedAt": now()}
        print(f"{it['id']}: 중앙값 {ask}억 / 최저 {res['low']}억 / {res['listings']}건")
    return changed, wl_changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", action="store_true", help="git pull/commit/push 수행")
    ap.add_argument("--only", help="id 에 이 문자열이 들어간 단지만 수집 (수동 테스트용)")
    args = ap.parse_args()

    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 20 * 60:
        print("이전 실행이 아직 진행 중 — 건너뜀")
        return
    LOCK.write_text(now())
    try:
        if args.push:
            git("pull", "--rebase", "--autostash")
        wl = load(WATCH, {"limits": {}, "items": []})
        lim = wl.get("limits", {})
        items = wl["items"][: lim.get("total_max", 200)]
        state = load(ASKING, {"meta": {}, "items": {}})
        if args.only:
            todo = [i for i in items if args.only in i["id"]]
        else:
            fast = [i for i in items if i.get("fast")][: lim.get("fast_max", 20)]
            slow = [i for i in items if not i.get("fast")]
            slow.sort(key=lambda i: state["items"].get(i["id"], {}).get("checkedAt", ""))
            todo = fast + slow[:SLOW_PER_RUN]
        data = load(DATA, {})

        changed, wl_changed = collect(todo, wl, state, data)

        if wl_changed:
            save(WATCH, wl)
        meta = state.setdefault("meta", {})
        meta["updatedAt"] = now()
        meta["source"] = "zigbang"
        if changed:
            meta["lastChangeAt"] = meta["updatedAt"]
        last_push = meta.get("lastPushAt")
        stale = (not last_push) or (datetime.now(KST) - datetime.fromisoformat(last_push)
                                    > timedelta(minutes=HEARTBEAT_MIN))
        if args.push and (changed or stale or wl_changed):
            meta["lastPushAt"] = meta["updatedAt"]
            save(ASKING, state)
            git("add", "asking.json", "watchlist.json")
            git("commit", "-m", f"asking {meta['updatedAt']}")
            r = git("push")
            print("push:", r.returncode, r.stderr.strip()[:200])
        else:
            save(ASKING, state)
            print("asking.json 저장" + ("" if args.push else " (--push 없음: git 생략)"))
    finally:
        if LOCK.exists():  # Python 3.7: unlink(missing_ok=) 없음
            LOCK.unlink()


if __name__ == "__main__":
    sys.exit(main())
