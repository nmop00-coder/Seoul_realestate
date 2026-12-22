"""로컬 호가 수집기 (직방 API).

- watchlist.json 의 단지만 수집 (상한: limits.total_max / limits.fast_max)
- fast=true  : 매 실행마다 수집
- 실행 주기 30분, 1회 20분 이내: 단지당 최대 ~25초(휴식 10~20초+요청) x (fast 20 + slow 20) ≈ 17분
- fast=false : 실행당 SLOW_PER_RUN 개씩, 가장 오래된 것부터 순환
- zigbangId 가 비어 있으면 구·동·단지명으로 직방 검색 → 찾으면 watchlist.json 에 저장
- 호가 기준값 asking = 해당 면적 매매 매물의 하위 3개 중앙값, low = 최저 호가, listings = 매물 수
- 텔레그램 알림(관심단지): 새 매물 등록 · 호가(중앙값) 변동 · 최저가 하락 · 새 실거래 신고
  (처음 수집한 단지는 기준만 저장하고 알리지 않음. 실거래 -3% 이하 호가는 [급매] 표시)
- 단지 사이 10~20초 랜덤 대기, 차단 응답(429/403/빈 응답/JSON 아님) 2회 연속이면 그 실행 중단
- git pull/commit/push 는 --push 를 줄 때만 수행 (기본: 로컬 파일만 갱신)

usage: python scripts/collect_asking_local.py [--push] [--only <watchlist id 일부>] [--test-alert]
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
OUTBOX = ROOT / ".alerts_pending.json"  # 보내지 못한 알림 (이 PC 에만 있고 GitHub 에는 안 올라감)
DATA_STALE_DAYS = 2   # 실거래가 자료가 이만큼 안 바뀌면 알림
KST = timezone(timedelta(hours=9))
SLOW_PER_RUN = 20  # fast_max(20) + 20 = 실행당 40개 → 20분 안에 끝나도록
HEARTBEAT_MIN = 60
ALERT_GAP = -3.0  # %
GAP_SEC = (10, 20)  # 단지 사이 대기
BLOCK_LIMIT = 2     # 연속 차단 응답 허용 횟수
API = "https://apis.zigbang.com"
APP_URL = "https://nmop00-coder.github.io/Seoul_realestate/"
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
    # pythonw(창 없음)로 돌 때 git 이 검은 콘솔 창을 띄우지 않도록 CREATE_NO_WINDOW
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, creationflags=flags)


def sync():
    """원격 최신을 받아 옴. 충돌로 멈추면 되돌려서 다음 실행까지 막히지 않게 함."""
    r = git("pull", "--rebase", "--autostash")
    if r.returncode:
        print("pull 실패:", r.stderr.strip()[:200])
        git("rebase", "--abort")
    return r.returncode == 0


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


def clean_name(s):
    """'독립문극동(200-0)' → '독립문극동' (국토부 이름의 괄호 부분 제거)."""
    return re.sub(r"\(.*?\)", "", s or "").strip()


def name_core(name, dong_base):
    """동 이름·차수의 위치가 달라도 같은 단지로 보기 위한 비교값.
    '양평현대6차'(국토부) 와 '양평동6차현대'(직방) → 둘 다 ('현대', '6차')."""
    n = norm_name(clean_name(name))
    for d in (dong_base, re.sub(r"동$", "", dong_base)):
        if len(d) >= 2 and n.startswith(d) and len(n) > len(d):
            n = n[len(d):]
            break
    nums = "".join(re.findall(r"\d+차", n))
    return re.sub(r"\d+차", "", n), nums


def find_zigbang_id(item):
    """구·동·단지명으로 직방 단지번호 검색. 이름은 정확히 같으면 우선, 아니면 서로 포함되는 것. 못 찾으면 None."""
    name = clean_name(item["name"])
    want = norm_name(name)
    dong_base = re.sub(r"\d+가$", "", item["dong"])  # '양평동3가' → '양평동'
    core = name_core(name, dong_base)
    for q in dict.fromkeys([name, f"{item['dong']} {name}", f"{dong_base} {core[0]}".strip()]):
        j = get_json("/common/v2/search", serviceType="아파트", q=q, os="web")
        cands = []
        for x in (j.get("data") or {}).get("items", []):
            src = x.get("_source") or {}
            if x.get("type") != "apartment" or src.get("local2") != item["gu"]:
                continue
            l3 = src.get("local3") or ""
            if not (l3 == item["dong"] or l3.startswith(dong_base)):
                continue
            n = norm_name(clean_name(x.get("name")))
            c = name_core(x.get("name"), dong_base)
            if c[1] != core[1]:  # 3차와 6차는 다른 단지
                continue
            score = 3 if n == want else 2.5 if c == core else 2 if (want in n or n in want) else 0
            if score:
                cands.append((score + (l3 == item["dong"]), x["id"], x.get("name")))
        if cands:
            cands.sort(reverse=True)
            print("직방 후보:", item["id"], "->", cands[0][2])
            return cands[0][1]
        time.sleep(random.uniform(3, 6))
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
    sale = [x for x in rows if x.get("tranType") == "trade" and x.get("depositMin")
            and x.get("sizeM2") and int(x["sizeM2"]) == key]
    prices = sorted(x["depositMin"] / 10000 for x in sale)
    if not prices:
        return None
    return {"asking": round(statistics.median(prices[:3]), 2),  # 하위 3개 중앙값
            "low": round(prices[0], 2), "listings": len(prices),
            "sigs": {listing_sig(x): round(x["depositMin"] / 10000, 2) for x in sale}}


def listing_sig(x):
    """매물 식별자: 직방 매물 id 가 있으면 그것, 없으면 층·면적·가격 조합."""
    for k in ("itemId", "item_id", "id"):
        if x.get(k):
            return str(x[k])
    floor = x.get("floor") or x.get("floorString") or x.get("itemFloor") or ""
    return f"{floor}|{x.get('sizeM2')}|{x.get('depositMin')}"


def notify(text):
    """보내기 실패(인터넷 끊김 등)하면 파일에 적어 두고 다음 실행 때 다시 보냄."""
    ok = send(text)
    if not ok and os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"):
        save(OUTBOX, (load(OUTBOX, []) + [text])[-30:])
    return ok


def flush_outbox():
    if not OUTBOX.exists():
        return
    left = load(OUTBOX, [])
    while left and send(left[0]):
        left.pop(0)
    if left:
        save(OUTBOX, left)
    else:
        OUTBOX.unlink()


def check_data_age(state, data):
    """실거래가 자동 갱신(GitHub)이 멈췄으면 하루 한 번 알림."""
    try:
        d = datetime.strptime((data.get("meta") or {}).get("updatedAt", ""), "%Y-%m-%d").date()
    except ValueError:
        return
    today = datetime.now(KST).date()
    meta = state.setdefault("meta", {})
    if (today - d).days >= DATA_STALE_DAYS and meta.get("staleAlert") != str(today):
        meta["staleAlert"] = str(today)
        notify(f"[점검 필요] 실거래가 자료가 {d}에 멈춰 있어요 ({(today - d).days}일 전).\n"
               "GitHub Actions 에서 Run workflow 를 눌러 주세요.")


def send(text):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    print("[알림]", text.replace("\n", " | "))
    if tok and chat:
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                              data={"chat_id": chat, "text": text, "disable_web_page_preview": "true"}, timeout=10)
            return r.ok
        except requests.RequestException as e:
            print("텔레그램 실패:", type(e).__name__)  # 오류 문구에는 토큰이 든 주소가 섞일 수 있음
    return False


def trade_row(data, item):
    name = norm_name(item["name"])
    for d in data.get("seoulBriefing", []):
        if d["gu"] == item["gu"] and d["dong"] == item["dong"] and norm_name(d["name"]) == name \
                and d["type"] == "아파트 매매" and area_key(d["area"]) == area_key(item["area"]):
            return d
    return None


def last_trade_price(data, item):
    d = trade_row(data, item)
    return d["price"] if d else None


def title(it):
    return f"[관심단지] {it['gu']} {it['dong']} {it['name']} {it['area']}"


def check_trades(items, state, data):
    """data.json(매일 국토부 갱신)에 관심단지의 새 실거래가 올라왔는지 확인 → 알림."""
    for it in items:
        d = trade_row(data, it)
        if not d:
            continue
        # 최신 거래의 날짜·가격만 비교 (거래 건수는 지연 신고·수집 기간 변화로도 바뀌므로 제외)
        key = f"{d.get('date')}|{d.get('price')}"
        cur = state["items"].setdefault(it["id"], {})
        old = cur.get("trade")
        seen = cur.get("tradeSeen") or []
        if old:
            old = "|".join(old.split("|")[:2])  # 예전 형식(날짜|가격|건수) 호환
            if old not in seen:
                seen.append(old)
        last_date = max((k.split("|")[0] for k in seen), default="")
        cur["trade"] = key
        if old and key not in seen and str(d.get("date")) >= last_date:
            notify(f"{title(it)}\n• 새 실거래 신고: {d['price']}억 ({d.get('date')})\n{APP_URL}")
        if key not in seen:
            seen.append(key)
        cur["tradeSeen"] = seen[-12:]  # 최근 알린/본 거래만 기억


def collect(todo, wl, state, data):
    """todo 단지들을 순서대로 수집. 반환: (호가 변경 여부, watchlist 변경 여부)."""
    changed = wl_changed = False
    strikes = 0  # 연속 차단 응답 수
    first = True
    for it in todo:
        try:
            if not it.get("zigbangId"):
                miss = state["items"].get(it["id"], {}).get("notFoundAt", "")
                if miss[:10] == now()[:10]:  # 못 찾은 단지는 하루 한 번만 다시 검색
                    continue
                if not first:
                    time.sleep(random.uniform(*GAP_SEC))
                first = False
                zid = find_zigbang_id(it)
                strikes = 0
                if not zid:
                    print("직방 단지 못 찾음:", it["id"])
                    state["items"].setdefault(it["id"], {})["notFoundAt"] = now()
                    continue
                it["zigbangId"] = zid
                state["items"].get(it["id"], {}).pop("notFoundAt", None)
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
            old = state["items"].get(it["id"], {})
            # 매물이 사라졌는데 예전 호가가 '현재 호가'로 남지 않게 지움
            if old.get("asking") is not None:
                changed = True
                old = {**old, "lastAsking": old["asking"]}
            state["items"][it["id"]] = {**old, "asking": None, "prev": None, "low": None, "sigs": {},
                                        "listings": 0, "checkedAt": now()}
            continue
        ask = res["asking"]
        old = state["items"].get(it["id"], {})
        prev = old.get("asking")
        old_sigs = old.get("sigs")  # None 이면 첫 수집 → 기준만 저장
        trade = last_trade_price(data, it)
        gap = round((ask - trade) / trade * 100, 1) if trade else None
        lines = []
        if old_sigs is not None:
            new = sorted(p for k, p in res["sigs"].items() if k not in old_sigs)
            if new:
                lines.append(f"• 새 매물 {len(new)}건: " + ", ".join(f"{p}억" for p in new[:5]))
        if prev is not None and prev != ask:
            lines.append(f"• 호가 {prev}억 → {ask}억" + (f" (실거래 대비 {gap:+}%)" if gap is not None else ""))
        if old.get("low") and res["low"] < old["low"]:
            lines.append(f"• 최저가 하락 {old['low']}억 → {res['low']}억")
        if lines:
            tag = "[급매] " if gap is not None and gap <= ALERT_GAP else ""
            notify(f"{tag}{title(it)}\n" + "\n".join(lines) +
                   f"\n현재 {res['listings']}건 · 최저 {res['low']}억\n{APP_URL}")
        if prev != ask:
            changed = True
        state["items"][it["id"]] = {**old, "asking": ask, "prev": prev, "low": res["low"],
                                    "listings": res["listings"], "source": "zigbang",
                                    "sigs": res["sigs"], "checkedAt": now()}
        print(f"{it['id']}: 중앙값 {ask}억 / 최저 {res['low']}억 / {res['listings']}건")
    return changed, wl_changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", action="store_true", help="git pull/commit/push 수행")
    ap.add_argument("--only", help="id 에 이 문자열이 들어간 단지만 수집 (수동 테스트용)")
    ap.add_argument("--test-alert", action="store_true", help="텔레그램 연결 테스트 메시지만 보내고 종료")
    args = ap.parse_args()
    if args.test_alert:
        ok = notify(f"서울부동산 AI 알림 연결 완료 ✅\n관심단지의 새 매물·호가 변동·새 실거래를 여기로 알려드려요.\n{APP_URL}")
        print("전송 성공" if ok else "전송 실패: .env 의 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 를 확인하세요")
        return

    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 20 * 60:
        print("이전 실행이 아직 진행 중 — 건너뜀")
        return
    LOCK.write_text(now())
    try:
        if args.push:
            sync()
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
        flush_outbox()
        check_data_age(state, data)
        check_trades(items, state, data)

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
            if r.returncode and sync():  # 그사이 다른 커밋이 올라왔으면 받아서 한 번 더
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
