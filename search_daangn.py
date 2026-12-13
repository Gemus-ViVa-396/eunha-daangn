from datetime import datetime, timedelta, timezone
import json
import os
import re
import time
from urllib.parse import quote, unquote, urlparse
from bs4 import BeautifulSoup
import requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
}


def normalize_url_key(raw_url: str) -> str:
    """URL 인코딩 차이와 상관없이 동일한 매물을 식별하기 위한 정규화 키를 만듭니다."""
    path = urlparse(raw_url).path
    return unquote(path).rstrip("/")


def extract_slug_id(url_key: str) -> str:
    """매물 URL 끝의 고유 슬러그 ID(예: xsm7qgupufpf)를 추출합니다."""
    last_part = url_key.rstrip("/").split("/")[-1]
    if "-" in last_part:
        return last_part.split("-")[-1]
    return last_part


def resolve_region_param(region_name: str) -> str:
    """동네 이름(예: 빛가람동)으로 당근 지역 파라미터(빛가람동-2850)를 조회합니다."""
    region_name = region_name.strip()
    if not region_name or region_name in ("전국", "전체"):
        return ""
    if "-" in region_name and region_name.split("-")[-1].isdigit():
        return region_name

    api_url = f"https://www.daangn.com/kr/api/v1/regions/keyword?keyword={quote(region_name)}"
    try:
        r = requests.get(api_url, headers=HEADERS, timeout=10)
        r.encoding = "utf-8"
        if r.status_code == 200:
            data = r.json()
            locations = data.get("locations", [])
            if locations:
                first = locations[0]
                reg_id = first.get("id")
                name = first.get("name") or region_name
                if reg_id:
                    return f"{name}-{reg_id}"
    except Exception as e:
        print(f"[경고] 지역 조회 실패 ({region_name}): {e}")
    return ""


def extract_page_signals(soup: BeautifulSoup) -> tuple[dict[str, str], dict[str, bool], str]:
    """
    HTML의 <a> 태그와 스크립트 데이터에서
    1) 매물별 '동네명 · 등록시간'
    2) 매물별 '바로구매' 여부
    3) 전체 __remixContext 텍스트
    를 추출합니다.
    """
    meta_map: dict[str, str] = {}
    instant_map: dict[str, bool] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/kr/buy-sell/" not in href or href.rstrip("/") == "/kr/buy-sell":
            continue
        key = normalize_url_key(href)
        text = " ".join(a.get_text(" ", strip=True).split())

        if "바로구매" in text:
            instant_map[key] = True

        m = re.search(
            r"([가-힣0-9]+(?:동|읍|면|리|가)\s*·\s*(?:끌올\s*)?[0-9]+\s*(?:초|분|시간|일|주|달|개월|년)\s*전)",
            text,
        )
        if m:
            meta_map[key] = m.group(1)
        elif "·" in text:
            parts = [p.strip() for p in text.split("·") if p.strip()]
            if len(parts) >= 2:
                loc_candidate = parts[-2].split()[-1]
                time_candidate = parts[-1]
                meta_map[key] = f"{loc_candidate} · {time_candidate}"

    remix_blob = ""
    for s in soup.find_all("script"):
        if s.string and ("__remixContext" in s.string or "__reactRouterContext" in s.string):
            remix_blob += s.string + "\n"

    return meta_map, instant_map, remix_blob


def check_instant_buy(
    url_key: str,
    title: str,
    description: str,
    instant_map: dict[str, bool],
    remix_blob: str,
) -> bool:
    """HTML 배지, Remix JSON 상태, 본문 문구를 종합해 바로구매 가능 여부를 판별합니다."""
    if instant_map.get(url_key):
        return True
    if "바로구매" in title or "바로구매" in description:
        return True

    slug_id = extract_slug_id(url_key)
    if slug_id and len(slug_id) >= 6 and remix_blob:
        idx = remix_blob.find(slug_id)
        if idx != -1:
            window = remix_blob[max(0, idx - 300) : idx + 700]
            if (
                "바로구매" in window
                or '"instantBuy":true' in window
                or '"isInstantBuy":true' in window
            ):
                return True
    return False


def extract_dimensions(text: str) -> list[tuple[float, float]]:
    """텍스트에서 (가로, 세로) 숫자 쌍을 추출합니다."""
    if not text:
        return []
    cleaned = (
        text.replace("×", "x")
        .replace("X", "x")
        .replace("*", "x")
        .replace("＊", "x")
    )
    cleaned = re.sub(r"\s+", " ", cleaned)
    pairs: list[tuple[float, float]] = []

    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)", cleaned, re.IGNORECASE):
        w, h = float(m.group(1)), float(m.group(2))
        if (w, h) not in pairs:
            pairs.append((w, h))
    return pairs


def evaluate_size(
    text: str,
    target_w: float | None,
    target_h: float | None,
    tolerance: float = 5.0,
) -> str:
    if target_w is None or target_h is None:
        return "no_filter"

    pairs = extract_dimensions(text)
    if not pairs:
        return "unspecified"

    candidates = [
        (target_w, target_h, tolerance),
        (target_h, target_w, tolerance),
        (target_w * 10, target_h * 10, tolerance * 10),
        (target_h * 10, target_w * 10, tolerance * 10),
        (target_w / 10, target_h / 10, tolerance / 10),
        (target_h / 10, target_w / 10, tolerance / 10),
    ]

    for w, h in pairs:
        for tw, th, tol in candidates:
            if abs(w - tw) <= tol and abs(h - th) <= tol:
                return "matched"

    return "mismatch"


def parse_float(val: str) -> float | None:
    val = (val or "").strip()
    if not val:
        return None
    try:
        return float(val)
    except ValueError:
        return None


def parse_int(val: str) -> int | None:
    val = (val or "").strip()
    if not val:
        return None
    try:
        return int(float(val))
    except ValueError:
        return None


def fetch_single_query(keyword: str, in_param: str, only_available: bool) -> list[dict]:
    url = f"https://www.daangn.com/kr/buy-sell/?search={quote(keyword)}"
    if only_available:
        url += "&only_on_sale=true"
    if in_param:
        url += f"&in={quote(in_param)}"

    print(f"조회 중: {url}")
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.encoding = "utf-8"

    soup = BeautifulSoup(resp.text, "html.parser")
    link_meta, instant_map, remix_blob = extract_page_signals(soup)
    ld_tag = soup.find("script", type="application/ld+json")
    if not ld_tag or not ld_tag.string:
        return []

    raw_json = json.loads(ld_tag.string)
    if isinstance(raw_json, list):
        raw_json = raw_json[0] if raw_json else {}

    items = raw_json.get("itemListElement", [])
    parsed = []
    for entry in items:
        item = entry.get("item", {})
        offers = item.get("offers", {})
        item_url = item.get("url", "").strip()
        if not item_url:
            continue
        url_key = normalize_url_key(item_url)
        title = item.get("name", "").strip()
        desc = item.get("description", "").strip()
        image = item.get("image", "")
        if isinstance(image, list):
            image = image[0] if image else ""

        is_instant = check_instant_buy(url_key, title, desc, instant_map, remix_blob)

        parsed.append(
            {
                "url_key": url_key,
                "title": title,
                "description": desc,
                "image": image,
                "url": item_url,
                "price": parse_int(str(offers.get("price", ""))),
                "in_stock": "InStock" in offers.get("availability", ""),
                "meta": link_meta.get(url_key, ""),
                "instant_buy": is_instant,
            }
        )
    return parsed


def main() -> None:
    keywords_raw = os.getenv("KEYWORDS", "매트").strip() or "매트"
    keywords = [k.strip() for k in keywords_raw.split(",") if k.strip()]

    regions_raw = os.getenv("REGIONS", "").strip()
    region_names = [
        r.strip()
        for r in regions_raw.split(",")
        if r.strip() and r.strip() not in ("전국", "전체")
    ]

    target_w = parse_float(os.getenv("TARGET_W", ""))
    target_h = parse_float(os.getenv("TARGET_H", ""))
    tolerance = parse_float(os.getenv("TOLERANCE", "5"))
    if tolerance is None:
        tolerance = 5.0
    min_price = parse_int(os.getenv("MIN_PRICE", ""))
    max_price = parse_int(os.getenv("MAX_PRICE", ""))
    exclude_raw = os.getenv("EXCLUDE_WORDS", "")
    exclude_words = [w.strip().lower() for w in exclude_raw.split(",") if w.strip()]
    only_available = os.getenv("ONLY_AVAILABLE", "true").lower() == "true"
    include_unspecified = os.getenv("INCLUDE_UNSPECIFIED", "true").lower() == "true"
    only_instant_buy = os.getenv("ONLY_INSTANT_BUY", "false").lower() == "true"

    resolved_regions: list[tuple[str, str]] = []
    if region_names:
        for r_name in region_names:
            in_param = resolve_region_param(r_name)
            resolved_regions.append((r_name, in_param))
    else:
        resolved_regions.append(("전국", ""))

    seen_keys: set[str] = set()
    results: list[dict] = []
    fetch_errors = 0
    total_calls = 0

    for r_name, in_param in resolved_regions:
        for kw in keywords:
            if total_calls > 0:
                time.sleep(0.6)
            total_calls += 1
            try:
                raw_items = fetch_single_query(kw, in_param, only_available)
            except Exception as e:
                print(f"[오류] 조회 실패 ({r_name} / {kw}): {e}")
                fetch_errors += 1
                continue

            for item in raw_items:
                if item["url_key"] in seen_keys:
                    continue
                seen_keys.add(item["url_key"])

                if only_available and not item["in_stock"]:
                    continue

                if only_instant_buy and not item["instant_buy"]:
                    continue

                price_val = item["price"]
                if min_price is not None and (price_val is None or price_val < min_price):
                    continue
                if max_price is not None and (price_val is None or price_val > max_price):
                    continue

                combined_text = f"{item['title']}\n{item['description']}"
                lower_text = combined_text.lower()
                if any(ex in lower_text for ex in exclude_words):
                    continue

                size_status = evaluate_size(combined_text, target_w, target_h, tolerance)
                if size_status == "mismatch":
                    continue
                if size_status == "unspecified" and not include_unspecified:
                    continue

                meta_text = item["meta"] or (in_param.split("-")[0] if in_param else "전국 매물")

                results.append(
                    {
                        "title": item["title"],
                        "price": price_val,
                        "description": item["description"],
                        "image": item["image"],
                        "url": item["url"],
                        "meta": meta_text,
                        "matched_keyword": kw,
                        "size_status": size_status,
                        "instant_buy": item["instant_buy"],
                    }
                )

    priority = {"matched": 0, "no_filter": 1, "unspecified": 2}
    results.sort(key=lambda x: priority.get(x["size_status"], 9))

    status_msg = "정상 조회 완료"
    if not results and fetch_errors == total_calls:
        status_msg = "당근 페이지 구조 변경 또는 일시적 접근 제한으로 데이터를 읽지 못했습니다."

    kst = timezone(timedelta(hours=9))
    output = {
        "updated_at": datetime.now(kst).strftime("%Y-%m-%d %H:%M:%S KST"),
        "status": status_msg,
        "query": {
            "keywords": keywords,
            "regions": [in_param or r_name for r_name, in_param in resolved_regions],
            "target_w": target_w,
            "target_h": target_h,
            "tolerance": tolerance,
            "min_price": min_price,
            "max_price": max_price,
            "exclude_words": exclude_words,
            "only_instant_buy": only_instant_buy,
        },
        "count": len(results),
        "items": results,
    }

    os.makedirs("docs", exist_ok=True)
    with open("docs/results.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"저장 완료: 총 {len(results)}건")


if __name__ == "__main__":
    main()
