"""
GitHub Actions용 서울 25개구·전 법정동 통합 실거래가 수집기
- 지원 유형: 아파트 매매/전세, 빌라(연립·다세대) 매매/전세, 오피스텔 매매/전세, 아파트 분양권전매
- 아직 활용신청하지 않은 API는 오류가 나지 않고 자동으로 건너뛰며, 신청 완료된 API만 모두 수집합니다.
"""
import hashlib
import json
import os
import statistics
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
API_KEY = os.environ.get("DATA_GO_KR_API_KEY", "").strip()
MONTHS_TO_FETCH = int(os.environ.get("MONTHS_TO_FETCH", "2"))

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


def fetch_all_pages(url: str, lawd_cd: str, deal_ymd: str) -> list[dict]:
    all_items = []
    page_no = 1
    num_of_rows = 1000

    while True:
        params = urllib.parse.urlencode({
            "serviceKey": API_KEY,
            "LAWD_CD": lawd_cd,
            "DEAL_YMD": deal_ymd,
            "numOfRows": num_of_rows,
            "pageNo": page_no,
        })
        req = urllib.request.Request(f"{url}?{params}", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        root = ET.fromstring(raw)

        res_code = root.find(".//resultCode")
        if res_code is not None and res_code.text and res_code.text.strip() not in ("00", "000"):
            return []

        batch = [
            {c.tag: (c.text.strip() if c.text else "") for c in node}
            for node in root.findall(".//item")
        ]
        all_items.extend(batch)

        total_el = root.find(".//totalCount")
        total_count = int(total_el.text.strip()) if (total_el is not None and total_el.text and total_el.text.strip().isdigit()) else len(all_items)

        if not batch or len(all_items) >= total_count or page_no >= 15:
            break
        page_no += 1

    return all_items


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


def get_name(r: dict, *keys: str) -> str:
    for k in keys:
        v = r.get(k, "").strip()
        if v:
            return v
    return ""


def collect_category(
    gu_name: str,
    code: str,
    months: list[str],
    trade_url: str,
    rent_url: str | None,
    name_keys: tuple[str, ...],
    type_label: str,
    base_lat: float,
    base_lng: float,
    existing_map: dict,
    start_id: int,
    gu_prices_out: list[float] | None = None,
    gu_pyeong_out: list[float] | None = None,
) -> tuple[list[dict], int]:
    trades = {}
    rents = {}

    for ym in months:
        try:
            for r in fetch_all_pages(trade_url, code, ym):
                name = get_name(r, *name_keys)
                dong = get_name(r, "umdNm", "법정동")
                amt = to_eok(get_name(r, "dealAmount", "거래금액"))
                area_str = get_name(r, "excluUseAr", "전용면적") or "59"
                y = get_name(r, "dealYear") or ym[:4]
                m = (get_name(r, "dealMonth") or ym[4:]).zfill(2)
                d = (get_name(r, "dealDay") or "01").zfill(2)
                if not name or amt <= 0:
                    continue
                if gu_prices_out is not None:
                    gu_prices_out.append(amt)
                if gu_pyeong_out is not None:
                    try:
                        af = float(area_str)
                        if af > 0:
                            gu_pyeong_out.append((amt * 10000.0) / (af / 3.3058))
                    except ValueError:
                        pass
                trades.setdefault((dong, name), []).append((amt, f"{y}-{m}-{d}", area_str))
        except Exception as e:
            print(f"  [건너뜀] {gu_name} {type_label} {ym}: {e}")

        if rent_url:
            try:
                for r in fetch_all_pages(rent_url, code, ym):
                    name = get_name(r, *name_keys)
                    dong = get_name(r, "umdNm", "법정동")
                    monthly = get_name(r, "monthlyRent", "월세금액").replace(",", "")
                    if monthly not in ("", "0"):
                        continue
                    dep = to_eok(get_name(r, "deposit", "보증금액"))
                    if name and dep > 0:
                        rents.setdefault((dong, name), []).append(dep)
            except Exception:
                pass

    results = []
    next_id = start_id
    for (dong, name), deals in sorted(trades.items(), key=lambda kv: len(kv[1]), reverse=True):
        med_price = round(statistics.median([x[0] for x in deals]), 2)
        latest_date = max(x[1] for x in deals)
        rep_area = f"{float(deals[0][2]):.2f}㎡" if deals[0][2].replace(".", "", 1).isdigit() else deals[0][2]
        r_list = rents.get((dong, name), [])
        med_jeonse = round(statistics.median(r_list), 2) if r_list else 0.0

        prev = existing_map.get((gu_name, name))
        if prev:
            lat, lng = prev.get("lat", base_lat), prev.get("lng", base_lng)
            asking = prev.get("asking", med_price)
        else:
            lat, lng = deterministic_offset(f"{type_label}_{gu_name}_{dong}_{name}", base_lat, base_lng)
            asking = med_price

        results.append({
            "id": next_id,
            "gu": gu_name,
            "dong": dong,
            "type": type_label,
            "name": name,
            "area": rep_area,
            "price": med_price,
            "jeonse": med_jeonse,
            "asking": asking,
            "date": latest_date,
            "period": "2026H2",
            "count": len(deals),
            "lat": lat,
            "lng": lng,
        })
        next_id += 1

    return results, next_id


def main():
    if not API_KEY:
        print("DATA_GO_KR_API_KEY가 설정되지 않아 기존 data.json을 유지합니다.")
        return

    with open("data.json", "r", encoding="utf-8") as f:
        data = json.load(f)

    existing_map = {
        (row.get("gu", ""), row.get("name", "")): row
        for row in data.get("seoulBriefing", [])
    }
    gu_centers = {g["gu"]: (g["lat"], g["lng"]) for g in data.get("seoul25Gu", [])}
    months = recent_months(MONTHS_TO_FETCH)
    print(f"서울 25개구 통합 실거래가 수집 시작 (대상 월: {months})")

    new_briefing = []
    next_id = 1
    counts_by_type = {}

    for gu_row in data.get("seoul25Gu", []):
        gu_name = gu_row["gu"]
        code = SEOUL_GU_CODES.get(gu_name)
        if not code:
            continue
        base_lat, base_lng = gu_centers.get(gu_name, (37.5665, 126.9780))

        apt_prices, apt_pyeong = [], []
        # 1. 아파트 매매 + 전세
        items, next_id = collect_category(
            gu_name, code, months, URLS["apt_trade"], URLS["apt_rent"],
            ("aptNm", "아파트"), "아파트 매매", base_lat, base_lng, existing_map, next_id,
            apt_prices, apt_pyeong
        )
        new_briefing.extend(items)
        counts_by_type["아파트"] = counts_by_type.get("아파트", 0) + len(items)

        if len(apt_prices) >= 3:
            gu_row["q2"] = gu_row["q3"]
            gu_row["q3"] = round(statistics.median(apt_prices), 2)
            gu_row["count"] = len(apt_prices)
            if apt_pyeong:
                gu_row["pyeong"] = int(round(statistics.median(apt_pyeong)))

        # 2. 빌라(연립·다세대) 매매 + 전세
        items, next_id = collect_category(
            gu_name, code, months, URLS["rh_trade"], URLS["rh_rent"],
            ("mhouseNm", "연립다세대"), "연립·다세대", base_lat, base_lng, existing_map, next_id
        )
        new_briefing.extend(items)
        counts_by_type["빌라"] = counts_by_type.get("빌라", 0) + len(items)

        # 3. 오피스텔 매매 + 전세
        items, next_id = collect_category(
            gu_name, code, months, URLS["offi_trade"], URLS["offi_rent"],
            ("offiNm", "단지"), "오피스텔", base_lat, base_lng, existing_map, next_id
        )
        new_briefing.extend(items)
        counts_by_type["오피스텔"] = counts_by_type.get("오피스텔", 0) + len(items)

        # 4. 아파트 분양권전매
        items, next_id = collect_category(
            gu_name, code, months, URLS["silv_trade"], None,
            ("aptNm", "단지"), "분양권", base_lat, base_lng, existing_map, next_id
        )
        new_briefing.extend(items)
        counts_by_type["분양권"] = counts_by_type.get("분양권", 0) + len(items)

        print(f"  - {gu_name} 완료")

    if new_briefing:
        data["seoulBriefing"] = new_briefing

    summary_txt = "·".join([k for k, v in counts_by_type.items() if v > 0]) or "아파트"
    data["meta"] = {
        "source": f"국토부 서울 25개구 {summary_txt} ({months[-1]}~{months[0]})",
        "updatedAt": datetime.now(KST).strftime("%Y-%m-%d"),
    }

    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print("전체 갱신 완료:", counts_by_type)


if __name__ == "__main__":
    main()
