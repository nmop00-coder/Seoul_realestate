"""
GitHub Actions용 서울 25개구·전 법정동 통합 실거래가 수집기
- 지원 유형: 아파트 매매/전세, 빌라(연립·다세대) 매매/전세, 오피스텔 매매/전세, 아파트 분양권전매
- 아직 활용신청하지 않은 API는 자동으로 건너뜁니다.
- 실패한 요청은 '거래 0건'으로 취급하지 않습니다: 재시도 → 지난번에 받아 둔 원본(.rtcache) → 기존 data.json 순으로 메우고,
  그래도 없으면 meta.missing 에 적어 앱에서 보이게 합니다.
- 해제된 계약은 제외하고, 직거래는 중개거래가 있을 때 대표가격에서 제외합니다.
- 전체 시간 제한(TIME_BUDGET_MIN)을 넘기면 새 요청을 멈추고 가진 자료로 마무리합니다.
"""
import hashlib
import json
import os
import re
import statistics
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
API_KEY = os.environ.get("DATA_GO_KR_API_KEY", "").strip()
# 아파트는 거래가 드문 단지도 지도에 나오도록 12개월, 빌라·오피스텔·분양권은 파일 크기 때문에 3개월
APT_MONTHS = int(os.environ.get("APT_MONTHS", "12"))
OTHER_MONTHS = int(os.environ.get("OTHER_MONTHS", "3"))
TIME_BUDGET_MIN = float(os.environ.get("TIME_BUDGET_MIN", "45"))
WORKERS = int(os.environ.get("WORKERS", "3"))
TRIES = 3
FRESH_MONTHS = 3          # 최근 3개월은 매일 새로 받음 (신고 기한 30일 + 해제 반영)
CACHE = Path(os.environ.get("RT_CACHE", ".rtcache"))
START = time.time()

URLS = {
    "apt_trade": "https://apis.data.go.kr/1613000/RTMSDataSvcAptTrade/getRTMSDataSvcAptTrade",
    "apt_rent": "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent",
    "rh_trade": "https://apis.data.go.kr/1613000/RTMSDataSvcRHTrade2/getRTMSDataSvcRHTrade2",
    "rh_rent": "https://apis.data.go.kr/1613000/RTMSDataSvcRHRent/getRTMSDataSvcRHRent",
    "offi_trade": "https://apis.data.go.kr/1613000/RTMSDataSvcOffiTrade/getRTMSDataSvcOffiTrade",
    "offi_rent": "https://apis.data.go.kr/1613000/RTMSDataSvcOffiRent/getRTMSDataSvcOffiRent",
    "silv_trade": "https://apis.data.go.kr/1613000/RTMSDataSvcSilvTrade/getRTMSDataSvcSilvTrade",
}

SEOUL_GU_CODES = {
    "강남구": "11680", "강동구": "11740", "강북구": "11305", "강서구": "11500",
    "관악구": "11620", "광진구": "11215", "구로구": "11530", "금천구": "11545",
    "노원구": "11350", "도봉구": "11320", "동대문구": "11230", "동작구": "11590",
    "마포구": "11440", "서대문구": "11410", "서초구": "11650", "성동구": "11200",
    "성북구": "11290", "송파구": "11710", "양천구": "11470", "영등포구": "11560",
    "용산구": "11170", "은평구": "11380", "종로구": "11110", "중구": "11140",
    "중랑구": "11260"
}


class ApiError(Exception):
    """응답이 왔지만 정상 자료가 아님."""


class NotAllowed(ApiError):
    """활용신청 안 됨·키 오류·하루 한도 초과 → 이 API 는 이번 실행에서 더 부르지 않음."""


def out_of_time() -> bool:
    return time.time() - START > TIME_BUDGET_MIN * 60


def fetch_page(url: str, lawd_cd: str, deal_ymd: str, page_no: int) -> tuple[list[dict], int]:
    params = urllib.parse.urlencode({
        "serviceKey": API_KEY, "LAWD_CD": lawd_cd, "DEAL_YMD": deal_ymd, "numOfRows": 1000, "pageNo": page_no,
    })
    req = urllib.request.Request(f"{url}?{params}", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        root = ET.fromstring(resp.read().decode("utf-8", errors="replace"))
    code = (root.findtext(".//resultCode") or "").strip()
    if code not in ("00", "000"):
        # 게이트웨이 오류는 resultCode 없이 returnReasonCode 로 옴 (예전 코드는 이것을 '0건'으로 봤음)
        reason = (root.findtext(".//returnReasonCode") or code or "?").strip()
        text = (root.findtext(".//returnAuthMsg") or root.findtext(".//resultMsg") or "").strip()
        raise (NotAllowed if reason in ("20", "22", "30", "31") else ApiError)(f"코드 {reason} {text}")
    items = [{c.tag: (c.text.strip() if c.text else "") for c in node} for node in root.findall(".//item")]
    total = (root.findtext(".//totalCount") or "").strip()
    return items, int(total) if total.isdigit() else len(items)


def fetch_all_pages(url: str, lawd_cd: str, deal_ymd: str) -> list[dict]:
    """한 구·한 달 전체. 일부 페이지만 받은 상태로 끝내지 않음 (실패하면 예외)."""
    rows, page_no = [], 1
    while True:
        batch, total = fetch_page(url, lawd_cd, deal_ymd, page_no)
        rows.extend(batch)
        if len(rows) >= total:
            return rows
        if not batch or page_no >= 15:
            raise ApiError(f"{total}건 중 {len(rows)}건만 받음")
        page_no += 1


def to_eok(raw_manwon: str) -> float:
    cleaned = raw_manwon.replace(",", "").strip()
    if not cleaned.isdigit():
        return 0.0
    return round(int(cleaned) / 10000.0, 2)


def recent_months(count: int = 2) -> list[str]:
    now = datetime.now(KST)
    y, m = now.year, now.month
    out = []
    for _ in range(count):
        out.append(f"{y}{m:02d}")
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    return out


def deterministic_offset(seed_text: str, base_lat: float, base_lng: float) -> tuple[float, float]:
    h = int(hashlib.md5(seed_text.encode("utf-8")).hexdigest()[:8], 16)
    dlat = ((h % 1000) / 1000.0 - 0.5) * 0.028
    dlng = (((h // 1000) % 1000) / 1000.0 - 0.5) * 0.034
    return round(base_lat + dlat, 5), round(base_lng + dlng, 5)


def group_key(dong: str, name: str, area_str: str, by_area: bool) -> tuple:
    if not by_area:
        return (dong, name)
    try:
        return (dong, name, int(float(area_str)))
    except ValueError:
        return (dong, name, 0)


def get_name(r: dict, *keys: str) -> str:
    for k in keys:
        v = r.get(k, "").strip()
        if v:
            return v
    return ""


def slim(kind: str, r: dict, ym: str) -> list | None:
    """필요한 값만 남김. 매매: [이름,동,억,날짜,면적,층,직거래,해제] / 전세: [이름,동,보증금억,면적]"""
    name = get_name(r, "aptNm", "mhouseNm", "offiNm", "아파트", "연립다세대", "단지")
    dong = get_name(r, "umdNm", "법정동")
    area = get_name(r, "excluUseAr", "전용면적") or "59"
    if not name:
        return None
    if kind.endswith("_rent"):
        if get_name(r, "monthlyRent", "월세금액").replace(",", "") not in ("", "0"):
            return None
        dep = to_eok(get_name(r, "deposit", "보증금액"))
        return [name, dong, dep, area] if dep > 0 else None
    amt = to_eok(get_name(r, "dealAmount", "거래금액"))
    if amt <= 0:
        return None
    y = get_name(r, "dealYear") or ym[:4]
    m = (get_name(r, "dealMonth") or ym[4:]).zfill(2)
    d = (get_name(r, "dealDay") or "01").zfill(2)
    return [name, dong, amt, f"{y}-{m}-{d}", area, get_name(r, "floor", "층"),
            1 if "직거래" in get_name(r, "dealingGbn", "거래유형") else 0,
            1 if get_name(r, "cdealType", "cdealDay", "해제여부", "해제사유발생일") else 0]


class Store:
    """구·달·종류별 원본을 받아 옴. 실패하면 지난번 원본, 그것도 없으면 None(=모름)."""

    def __init__(self):
        self.fresh = set(recent_months(FRESH_MONTHS))
        self.blocked = {}
        self.new_apt = 0  # 최근 2개월 아파트 매매를 이번에 새로 받은 구·달 수
        self.stat = {"new": 0, "cache": 0, "old": 0, "missing": 0}
        self.lock = threading.Lock()

    def count(self, key):
        with self.lock:
            self.stat[key] += 1

    def get(self, kind: str, code: str, ym: str) -> list | None:
        path = CACHE / f"{kind}_{code}_{ym}.json"
        old = None
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        if old and ym not in self.fresh:
            # 지난 달들은 10~19일마다 한 번만 다시 확인 (파일마다 날짜를 흩어 하루에 몰리지 않게)
            keep = 10 + int(hashlib.md5(path.name.encode()).hexdigest()[:4], 16) % 10
            if time.time() - old["at"] < keep * 86400:
                self.count("cache")
                return old["rows"]
        why = "시간 초과"
        for n in range(TRIES):
            if kind in self.blocked or out_of_time():
                break
            try:
                raw = fetch_all_pages(URLS[kind], code, ym)
                if not raw and kind.startswith("apt_") and ym != recent_months(1)[0]:
                    raise ApiError("지난 달 아파트 거래가 0건 (비정상으로 봄)")
                rows = [x for x in (slim(kind, r, ym) for r in raw) if x]
                CACHE.mkdir(exist_ok=True)
                path.write_text(json.dumps({"at": time.time(), "rows": rows}, ensure_ascii=False), encoding="utf-8")
                self.count("new")
                if kind == "apt_trade" and ym in recent_months(2):
                    with self.lock:
                        self.new_apt += 1
                return rows
            except NotAllowed as e:
                self.blocked[kind] = str(e)
                print(f"  [중단] {kind}: {e}")
            except Exception as e:  # noqa: BLE001 - 어떤 오류든 '실패'로 기록
                # 오류 문구에 요청 주소(인증키 포함)가 섞이지 않게 종류만 남김
                why = str(e) if isinstance(e, ApiError) else type(e).__name__
                time.sleep(2 * (n + 1))
        self.count("old" if old else "missing")
        print(f"  [{'지난 자료 사용' if old else '누락'}] {kind} {code} {ym}: {self.blocked.get(kind, why)}")
        return old["rows"] if old else None


def collect_category(
    gu_name: str,
    raw: dict,
    months: list[str],
    trade_kind: str,
    rent_kind: str | None,
    type_label: str,
    base_lat: float,
    base_lng: float,
    existing_map: dict,
    start_id: int,
    old_rows: list[dict],
    by_area: bool = False,
) -> tuple[list[dict], int, list[str]]:
    """by_area=True: 같은 단지라도 전용면적(정수 ㎡)별로 따로 행을 만들고 가격은 그 평형의 최근 실거래가.
    raw[(kind, ym)] 이 None 이면 못 받은 달. 돌려주는 세 번째 값 = 못 받은 매매 달."""
    trades, rents = {}, {}
    missing = [ym for ym in months if raw.get((trade_kind, ym)) is None]
    for ym in months:
        for name, dong, amt, date, area, floor, direct, cancelled in raw.get((trade_kind, ym)) or []:
            if not cancelled:
                trades.setdefault(group_key(dong, name, area, by_area), []).append((amt, date, area, floor, direct))
        for name, dong, dep, area in (raw.get((rent_kind, ym)) or []) if rent_kind else []:
            rents.setdefault(group_key(dong, name, area, by_area), []).append(dep)

    results = []
    next_id = start_id
    for key, deals in sorted(trades.items(), key=lambda kv: len(kv[1]), reverse=True):
        dong, name = key[0], key[1]
        deals.sort(key=lambda x: x[1])
        normal = [x for x in deals if not x[4]] or deals  # 중개거래 우선, 직거래뿐이면 직거래
        latest_date = normal[-1][1]
        if by_area:
            # 평형별: 최근 실거래가, 면적은 그 평형에서 가장 많이 거래된 정확한 면적
            price = normal[-1][0]
            areas = [x[2] for x in deals]
            rep_raw = max(set(areas), key=areas.count)
        else:
            price = round(statistics.median([x[0] for x in deals]), 2)
            rep_raw = deals[0][2]
        rep_area = f"{float(rep_raw):.2f}㎡" if rep_raw.replace(".", "", 1).isdigit() else rep_raw
        r_list = rents.get(key, [])
        med_jeonse = round(statistics.median(r_list), 2) if r_list else 0.0

        prev = existing_map.get((gu_name, dong, name))
        if prev:
            lat, lng = prev.get("lat", base_lat), prev.get("lng", base_lng)
        else:  # 대략 위치 (앱이 카카오 장소 검색으로 실제 위치를 찾음)
            lat, lng = deterministic_offset(f"{type_label}_{gu_name}_{dong}_{name}", base_lat, base_lng)
        yy, mm = int(latest_date[:4]), int(latest_date[5:7])

        results.append({
            "id": next_id,
            "gu": gu_name,
            "dong": dong,
            "type": type_label,
            "name": name,
            "area": rep_area,
            "price": price,
            "jeonse": med_jeonse,
            "date": latest_date,
            "period": f"{yy}H{1 if mm <= 6 else 2}",
            "count": len(deals),
            "lat": lat,
            "lng": lng,
        })
        if by_area:  # 최근 거래 5건: [날짜, 억, 층, (직거래면 1)]
            results[-1]["recent"] = [[x[1], x[0], x[3]] + ([1] if x[4] else []) for x in reversed(deals[-5:])]
            if normal[-1][4]:
                results[-1]["direct"] = 1
        next_id += 1

    # 못 받은 달의 거래가 기존 data.json 에 있으면 버리지 않음
    lost = {f"{ym[:4]}-{ym[4:]}" for ym in missing}
    if lost:
        key_of = lambda r: group_key(r["dong"], r["name"], re.sub(r"[^0-9.]", "", r["area"]), by_area)
        have = {key_of(r): r for r in results}
        for o in old_rows:
            if o["date"][:7] not in lost:
                continue
            cur = have.get(key_of(o))
            if cur is None:
                results.append({k: v for k, v in o.items() if k != "asking"} | {"id": next_id})
                next_id += 1
            elif o["date"] > cur["date"]:
                cur.update(price=o["price"], date=o["date"], period=o["period"])
                if by_area:
                    cur["recent"] = ([[o["date"], o["price"], ""]] + cur["recent"])[:5]
    return results, next_id, missing


def quarter_of(date: str) -> str:
    return f"{date[:4]}Q{(int(date[5:7]) + 2) // 3}"


def gu_stats(raw: dict, months: list[str], quarters: list[str], recent2: list[str]) -> dict:
    """구별 아파트 통계 (해제·직거래 제외): 최근 2개월 중위가·평당가·건수, 분기별 중위가."""
    recent, pyeong, byq = [], [], {q: [] for q in quarters}
    for ym in months:
        for _, _, amt, date, area, _, direct, cancelled in raw.get(("apt_trade", ym)) or []:
            if direct or cancelled:
                continue
            byq.get(quarter_of(date), []).append(amt)
            if ym in recent2:
                recent.append(amt)
                try:
                    if float(area) > 0:
                        pyeong.append(amt * 10000 / (float(area) / 3.3058))
                except ValueError:
                    pass
    # 빠진 달이 있는 분기는 비교가 틀어지므로 값을 비움
    bad = {quarter_of(f"{ym[:4]}-{ym[4:]}") for ym in months if raw.get(("apt_trade", ym)) is None}
    return {
        "recent": round(statistics.median(recent), 2) if len(recent) >= 3 else None,
        "pyeong": int(round(statistics.median(pyeong))) if len(pyeong) >= 3 else None,
        "count": len(recent),
        "partial": any(raw.get(("apt_trade", ym)) is None for ym in recent2),
        "quarters": {q: ([round(statistics.median(v), 2), len(v)] if len(v) >= 10 and q not in bad else None)
                     for q, v in byq.items()},
    }


PLAN = [  # (매매, 전세, 앱에 보이는 종류, 요약 이름, 평형별 여부)
    ("apt_trade", "apt_rent", "아파트 매매", "아파트", True),
    ("rh_trade", "rh_rent", "연립·다세대", "빌라", False),
    ("offi_trade", "offi_rent", "오피스텔", "오피스텔", False),
    ("silv_trade", None, "분양권", "분양권", False),
]


def main():
    if not API_KEY:
        print("DATA_GO_KR_API_KEY가 설정되지 않아 기존 data.json을 유지합니다.")
        return 0
    with open("data.json", "r", encoding="utf-8") as f:
        data = json.load(f)
    old_all = data.get("seoulBriefing", [])
    existing_map = {(r.get("gu", ""), r.get("dong", ""), r.get("name", "")): r for r in old_all}
    apt_months, other_months, recent2 = recent_months(APT_MONTHS), recent_months(OTHER_MONTHS), recent_months(2)
    # 12개월 안에 세 달이 모두 들어오는 분기 + 진행 중인 분기
    qs = sorted({quarter_of(f"{m[:4]}-{m[4:]}") for m in apt_months})
    cur_q = quarter_of(f"{apt_months[0][:4]}-{apt_months[0][4:]}")
    quarters = [q for q in qs if q == cur_q or sum(quarter_of(f"{m[:4]}-{m[4:]}") == q for m in apt_months) == 3]
    store = Store()
    print(f"서울 25개구 실거래가 수집 시작 (아파트 {apt_months[-1]}~, 기타 {other_months[-1]}~, 동시 {WORKERS}개)")

    gus = [g for g in data.get("seoul25Gu", []) if g["gu"] in SEOUL_GU_CODES]
    jobs = []
    for trade, rent, *_ in PLAN:
        for i, ym in enumerate(apt_months if trade == "apt_trade" else other_months):
            jobs += [(i, kind, g["gu"], ym) for g in gus for kind in (trade, rent) if kind]
    # 시간이 모자랄 때 최근 달·아파트부터 채워지도록 정렬
    jobs.sort(key=lambda j: (j[0] >= FRESH_MONTHS, not j[1].startswith("apt_"), j[0]))
    with ThreadPoolExecutor(WORKERS) as ex:
        got = list(ex.map(lambda j: store.get(j[1], SEOUL_GU_CODES[j[2]], j[3]), jobs))
    # 연결이 끊겨 실패한 것은 잠시 쉬었다가 한 번 더 (바로 재시도하면 또 끊기는 경우가 많음)
    failed = [i for i, rows in enumerate(got) if rows is None and jobs[i][1] not in store.blocked]
    if failed and len(failed) < len(jobs) * 0.3 and not out_of_time():
        print(f"실패한 {len(failed)}건 다시 받기")
        time.sleep(60)
        for i in failed:
            got[i] = store.get(jobs[i][1], SEOUL_GU_CODES[jobs[i][2]], jobs[i][3])
            store.stat["missing"] -= 1  # 같은 칸을 두 번 세지 않음
    raw = {g["gu"]: {} for g in gus}
    for (_, kind, gu, ym), rows in zip(jobs, got):
        raw[gu][(kind, ym)] = rows
    print("요청 결과:", store.stat, f"{(time.time() - START) / 60:.1f}분")

    apt_total = len(gus) * len(apt_months)
    apt_missing = sum(raw[g["gu"]][("apt_trade", ym)] is None for g in gus for ym in apt_months)
    if apt_missing > apt_total * 0.5:
        # 절반 넘게 못 받았으면 멀쩡한 기존 자료를 덮어쓰지 않고 실패로 끝냄 (GitHub 가 메일로 알림)
        print(f"아파트 매매 {apt_total}칸 중 {apt_missing}칸 실패 → data.json 을 바꾸지 않음")
        return 1

    if store.new_apt < len(gus):
        # 최근 2개월 자료를 절반도 새로 못 받았으면 '오늘 갱신'으로 표시하지 않음
        print(f"최근 2개월 아파트 매매 {len(gus) * 2}칸 중 {store.new_apt}칸만 새로 받음 → data.json 을 바꾸지 않음")
        return 1

    new_rows, next_id, counts, missing = [], 1, {}, {}
    cancelled = direct = 0
    for g in gus:
        gu, r = g["gu"], raw[g["gu"]]
        for trade, rent, label, short, by_area in PLAN:
            months = apt_months if trade == "apt_trade" else other_months
            old_rows = [o for o in old_all if o.get("gu") == gu and o.get("type") == label]
            rows, next_id, miss = collect_category(gu, r, months, trade, rent, label, g["lat"], g["lng"],
                                                   existing_map, next_id, old_rows, by_area)
            new_rows += rows
            counts[short] = counts.get(short, 0) + len(rows)
            if miss and trade == "apt_trade":
                missing[gu] = miss
        for ym in apt_months:
            cancelled += sum(x[7] for x in r[("apt_trade", ym)] or [])
            direct += sum(x[6] for x in r[("apt_trade", ym)] or [])
        st = gu_stats(r, apt_months, quarters, recent2)
        if st["recent"] is not None and not st["partial"]:
            g.update(q3=st["recent"], pyeong=st["pyeong"], count=st["count"])
        g["quarters"] = st["quarters"]

    data["seoulBriefing"] = new_rows
    names = "·".join(k for k, v in counts.items() if v)
    data["meta"] = {
        "source": f"국토부 서울 25개구 {names} (아파트 {apt_months[-1]}~{apt_months[0]})",
        "updatedAt": datetime.now(KST).strftime("%Y-%m-%d"),
        "quarters": quarters,
        "missing": missing,
        "excluded": {"cancelled": cancelled, "direct": direct},
    }
    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))  # 공백 없이 저장 (파일 크기 절약)
    print("전체 갱신 완료:", counts, "| 해제", cancelled, "직거래", direct, "| 누락", missing or "없음")
    return 0


if __name__ == "__main__":
    sys.exit(main())
