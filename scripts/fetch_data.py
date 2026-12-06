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
MONTHS_TO_FETCH = int(os.environ.get("MONTHS_TO_FETCH", "3"))

APT_TRADE_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTrade/getRTMSDataSvcAptTrade"
APT_RENT_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"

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
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        root = ET.fromstring(raw)

        batch = [
            {c.tag: (c.text.strip() if c.text else "") for c in node}
            for node in root.findall(".//item")
        ]
        all_items.extend(batch)

        total_el = root.find(".//totalCount")
        total_count = int(total_el.text.strip()) if (total_el is not None and total_el.text and total_el.text.strip().isdigit()) else len(all_items)

        if not batch or len(all_items) >= total_count or page_no >= 20:
            break
        page_no += 1

    return all_items


def to_eok(raw_manwon: str) -> float:
    cleaned = raw_manwon.replace(",", "").strip()
    if not cleaned.isdigit():
        return 0.0
    return round(int(cleaned) / 10000.0, 2)


def recent_months(count: int = 3) -> list[str]:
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


def main():
    if not API_KEY:
        print("DATA_GO_KR_API_KEY가 설정되지 않아 기존 data.json을 유지합니다.")
        return

    with open("data.json", "r", encoding="utf-8") as f:
        data = json.load(f)

    existing_map = {}
    for row in data.get("seoulBriefing", []):
        existing_map[(row.get("gu", ""), row.get("name", ""))] = row

    gu_centers = {g["gu"]: (g["lat"], g["lng"]) for g in data.get("seoul25Gu", [])}
    months = recent_months(MONTHS_TO_FETCH)
    print(f"서울 25개구·전 법정동·전체 아파트 수집 시작 (대상 월: {months})")

    new_briefing = []
    next_id = 1

    for gu_row in data.get("seoul25Gu", []):
        gu_name = gu_row["gu"]
        code = SEOUL_GU_CODES.get(gu_name)
        if not code:
            continue

        all_gu_prices = []
        all_gu_pyeong = []
        trade_by_complex = {}
        rent_by_complex = {}

        for ym in months:
            try:
                for r in fetch_all_pages(APT_TRADE_URL, code, ym):
                    apt = (r.get("aptNm") or r.get("아파트", "")).strip()
                    dong = (r.get("umdNm") or r.get("법정동", "")).strip()
                    amt = to_eok(r.get("dealAmount") or r.get("거래금액", "0"))
                    area_str = (r.get("excluUseAr") or r.get("전용면적", "84")).strip()
                    y = r.get("dealYear") or ym[:4]
                    m = (r.get("dealMonth") or ym[4:]).zfill(2)
                    d = (r.get("dealDay") or "01").zfill(2)
                    if not apt or amt <= 0:
                        continue
                    all_gu_prices.append(amt)
                    try:
                        area_f = float(area_str)
                        if area_f > 0:
                            all_gu_pyeong.append((amt * 10000.0) / (area_f / 3.3058))
                    except ValueError:
                        pass
                    trade_by_complex.setdefault((dong, apt), []).append((amt, f"{y}-{m}-{d}", area_str))
            except Exception as e:
                print(f"[경고] {gu_name} {ym} 매매 수집 실패: {e}")

            try:
                for r in fetch_all_pages(APT_RENT_URL, code, ym):
                    apt = (r.get("aptNm") or r.get("아파트", "")).strip()
                    dong = (r.get("umdNm") or r.get("법정동", "")).strip()
                    monthly = (r.get("monthlyRent") or r.get("월세금액", "0")).replace(",", "").strip()
                    if monthly not in ("", "0"):
                        continue
                    dep = to_eok(r.get("deposit") or r.get("보증금액", "0"))
                    if apt and dep > 0:
                        rent_by_complex.setdefault((dong, apt), []).append(dep)
            except Exception as e:
                print(f"[경고] {gu_name} {ym} 전세 수집 실패: {e}")

        if len(all_gu_prices) >= 3:
            gu_row["q2"] = gu_row["q3"]
            gu_row["q3"] = round(statistics.median(all_gu_prices), 2)
            gu_row["count"] = len(all_gu_prices)
            if all_gu_pyeong:
                gu_row["pyeong"] = int(round(statistics.median(all_gu_pyeong)))

        ranked = sorted(trade_by_complex.items(), key=lambda kv: len(kv[1]), reverse=True)
        base_lat, base_lng = gu_centers.get(gu_name, (37.5665, 126.9780))

        for (dong, apt), deals in ranked:
            med_price = round(statistics.median([x[0] for x in deals]), 2)
            latest_date = max(x[1] for x in deals)
            rep_area = f"{float(deals[0][2]):.2f}㎡" if deals[0][2].replace(".", "", 1).isdigit() else deals[0][2]
            rents = rent_by_complex.get((dong, apt), [])
            med_jeonse = round(statistics.median(rents), 2) if rents else 0.0

            prev = existing_map.get((gu_name, apt))
            if prev:
                lat, lng = prev.get("lat", base_lat), prev.get("lng", base_lng)
                asking = prev.get("asking", med_price)
            else:
                lat, lng = deterministic_offset(f"{gu_name}_{dong}_{apt}", base_lat, base_lng)
                asking = med_price

            new_briefing.append({
                "id": next_id,
                "gu": gu_name,
                "dong": dong,
                "type": "아파트 매매",
                "name": apt,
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

        print(f"  - {gu_name}: {len(ranked)}개 단지 수집 완료")

    if new_briefing:
        data["seoulBriefing"] = new_briefing

    data["meta"] = {
        "source": f"국토교통부 서울 25개구 전체 실거래가 ({months[-1]}~{months[0]})",
        "updatedAt": datetime.now(KST).strftime("%Y-%m-%d"),
    }

    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"전체 갱신 완료: 총 {len(data['seoulBriefing'])}개 단지, 25개구 ({data['meta']['updatedAt']})")


if __name__ == "__main__":
    main()
