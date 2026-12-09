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
# 아파트는 거래가 드문 단지도 지도에 나오도록 12개월, 빌라·오피스텔·분양권은 파일 크기 때문에 3개월
APT_MONTHS = int(os.environ.get("APT_MONTHS", "12"))
OTHER_MONTHS = int(os.environ.get("OTHER_MONTHS", "3"))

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
    by_area: bool = False,
    gu_months: list[str] | None = None,
) -> tuple[list[dict], int]:
    """by_area=True: 같은 단지라도 전용면적(정수 ㎡)별로 따로 행을 만들고 가격은 그 평형의 최근 실거래가.
    gu_months: 구 통계(gu_prices_out/gu_pyeong_out)에 넣을 월 (기본: 전체)."""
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
                in_stat = gu_months is None or ym in gu_months
                if gu_prices_out is not None and in_stat:
                    gu_prices_out.append(amt)
                if gu_pyeong_out is not None and in_stat:
                    try:
                        af = float(area_str)
                        if af > 0:
                            gu_pyeong_out.append((amt * 10000.0) / (af / 3.3058))
                    except ValueError:
                        pass
                trades.setdefault(group_key(dong, name, area_str, by_area), []).append((amt, f"{y}-{m}-{d}", area_str))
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
                    r_area = get_name(r, "excluUseAr", "전용면적") or "59"
                    if name and dep > 0:
                        rents.setdefault(group_key(dong, name, r_area, by_area), []).append(dep)
            except Exception:
                pass

    results = []
    next_id = start_id
    for key, deals in sorted(trades.items(), key=lambda kv: len(kv[1]), reverse=True):
        dong, name = key[0], key[1]
        deals.sort(key=lambda x: x[1])
        latest_date = deals[-1][1]
        if by_area:
            # 평형별: 최근 실거래가, 면적은 그 평형에서 가장 많이 거래된 정확한 면적
            price = deals[-1][0]
            areas = [x[2] for x in deals]
            rep_raw = max(set(areas), key=areas.count)
        else:
            price = round(statistics.median([x[0] for x in deals]), 2)
            rep_raw = deals[0][2]
        rep_area = f"{float(rep_raw):.2f}㎡" if rep_raw.replace(".", "", 1).isdigit() else rep_raw
        r_list = rents.get(key, [])
        med_jeonse = round(statistics.median(r_list), 2) if r_list else 0.0

        prev = existing_map.get((gu_name, name))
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
    apt_months = recent_months(APT_MONTHS)
    months = recent_months(OTHER_MONTHS)
    stat_months = recent_months(2)  # 구별 중위가는 기존처럼 최근 2개월 기준
    print(f"서울 25개구 실거래가 수집 시작 (아파트 {apt_months[-1]}~, 기타 {months[-1]}~)")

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
            gu_name, code, apt_months, URLS["apt_trade"], URLS["apt_rent"],
            ("aptNm", "아파트"), "아파트 매매", base_lat, base_lng, existing_map, next_id,
            apt_prices, apt_pyeong, by_area=True, gu_months=stat_months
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
        "source": f"국토부 서울 25개구 {summary_txt} (아파트 {apt_months[-1]}~{apt_months[0]})",
        "updatedAt": datetime.now(KST).strftime("%Y-%m-%d"),
    }

    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))  # 공백 없이 저장 (파일 크기 절약)
    print("전체 갱신 완료:", counts_by_type)


if __name__ == "__main__":
    main()
