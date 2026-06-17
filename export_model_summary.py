import argparse
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import gspread
from google.oauth2.service_account import Credentials
from gspread.utils import rowcol_to_a1


SHEET_NAME = "DB_ToneTicker"
TARGET_WORKSHEET = "ModelSummary"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "toneticker.db"
CREDENTIALS_PATH = BASE_DIR / "credentials.json"
STATIC_JS_PATH = BASE_DIR / "model_summary_data.js"
MIN_RELIABLE_MONTHLY_TRADES = 3

SUMMARY_COLUMNS = [
    "모델키",
    "검색키",
    "모델",
    "브랜드",
    "거래수",
    "최저가",
    "최고가",
    "최신거래날짜",
    "현재가하한",
    "현재가상한",
    "현재가거래수",
    "판매중매물JSON",
    "최근거래JSON",
    "월별평균JSON",
]


def normalize_text(value):
    return re.sub(r"[\s\-_.+/()[\]]+", "", str(value or "").lower())


def subtract_months(date_value, months):
    year = date_value.year
    month = date_value.month - months
    while month <= 0:
        month += 12
        year -= 1
    day = min(date_value.day, 28)
    return date_value.replace(year=year, month=month, day=day)


def middle_80_range(price_points, latest_date):
    if not price_points or not latest_date:
        return None, None, 0

    latest = datetime.strptime(latest_date, "%Y-%m-%d").date()
    start = subtract_months(latest, 3)
    prices = [
        point["price"]
        for point in price_points
        if datetime.strptime(point["date"], "%Y-%m-%d").date() >= start
    ]
    prices.sort()

    if not prices:
        return None, None, 0

    trim = int(len(prices) * 0.1)
    if len(prices) >= 5:
        trim = max(1, trim)
    middle_prices = prices[trim:len(prices) - trim] if trim > 0 else prices
    if not middle_prices:
        middle_prices = prices

    return middle_prices[0], middle_prices[-1], len(prices)


def middle_80_average(prices):
    prices = sorted(int(price) for price in prices if price is not None)
    if not prices:
        return None

    trim = int(len(prices) * 0.1)
    if len(prices) >= 5:
        trim = max(1, trim)
    middle_prices = prices[trim:len(prices) - trim] if trim > 0 else prices
    if not middle_prices:
        middle_prices = prices

    return round(sum(middle_prices) / len(middle_prices))


def parse_args():
    parser = argparse.ArgumentParser(
        description="SQLite 거래 원본에서 모델별 요약 데이터를 만들어 Google Sheets ModelSummary 탭에 업로드합니다."
    )
    parser.add_argument("--db", default=str(DB_PATH), help="SQLite DB 경로")
    parser.add_argument("--credentials", default=str(CREDENTIALS_PATH), help="Google service account credentials.json 경로")
    parser.add_argument("--sheet", default=SHEET_NAME, help="Google Spreadsheet 이름")
    parser.add_argument("--worksheet", default=TARGET_WORKSHEET, help="요약 데이터를 업로드할 워크시트 이름")
    parser.add_argument("--batch-size", type=int, default=500, help="Google Sheets 업로드 배치 크기")
    parser.add_argument("--static-js", default=str(STATIC_JS_PATH), help="프론트엔드 검색용 정적 JS 데이터 파일 경로")
    parser.add_argument("--dry-run", action="store_true", help="Google Sheets에 쓰지 않고 요약 결과만 출력")
    return parser.parse_args()


def fetch_complete_rows(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(market_listings)").fetchall()
        }
        sale_status_expr = "sale_status" if "sale_status" in columns else "'unknown' AS sale_status"
        return conn.execute("""
            SELECT
                id,
                article_url,
                trade_date,
                title,
                brand,
                model,
                condition,
                {sale_status_expr},
                price
            FROM market_listings
            WHERE brand IS NOT NULL AND brand != ''
              AND model IS NOT NULL AND model != ''
              AND trade_date IS NOT NULL AND trade_date != ''
              AND price IS NOT NULL AND price > 1000
            ORDER BY trade_date ASC, id ASC
        """.format(sale_status_expr=sale_status_expr)).fetchall()
    finally:
        conn.close()


def load_alias_lookup(credentials_path, sheet_name):
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(credentials_path, scopes=scopes)
    client = gspread.authorize(creds)
    rows = client.open(sheet_name).worksheet("MappingPedals").get_all_records()

    alias_lookup = defaultdict(set)
    for row in rows:
        model_name = str(row.get("Standard_Model", "")).strip()
        if not model_name:
            continue

        model_key = normalize_text(model_name)
        alias_lookup[model_key].add(model_key)
        alias_lookup[model_key].add(normalize_text(model_name))

        aliases = str(row.get("Aliases", "")).split(",")
        for alias in aliases:
            alias_key = normalize_text(alias)
            if alias_key:
                alias_lookup[model_key].add(alias_key)

    return alias_lookup


def build_summary_rows(source_rows, alias_lookup):
    groups = {}

    for row in source_rows:
        model_key = normalize_text(row["model"])
        if not model_key:
            continue

        group = groups.setdefault(model_key, {
            "models": Counter(),
            "brands": Counter(),
            "count": 0,
            "min_price": None,
            "max_price": None,
            "latest_date": "",
            "recent": [],
            "active": [],
            "price_points": [],
            "monthly": defaultdict(lambda: {"prices": []}),
        })

        price = int(row["price"])
        trade_date = row["trade_date"]
        month = trade_date[:7]
        sale_status = row["sale_status"] or "unknown"

        group["models"][row["model"]] += 1
        group["brands"][row["brand"]] += 1
        group["count"] += 1
        group["min_price"] = price if group["min_price"] is None else min(group["min_price"], price)
        group["max_price"] = price if group["max_price"] is None else max(group["max_price"], price)
        group["latest_date"] = max(group["latest_date"], trade_date)
        listing = {
            "date": trade_date,
            "condition": row["condition"] or "중고",
            "price": price,
            "title": row["title"] or "",
            "url": row["article_url"] or "",
            "saleStatus": sale_status,
        }
        if sale_status == "판매중":
            group["active"].append(listing)
        else:
            group["monthly"][month]["prices"].append(price)
            group["recent"].append(listing)
            group["price_points"].append({
                "date": trade_date,
                "price": price,
            })

    summary_rows = []
    for model_key, group in groups.items():
        recent = sorted(group["recent"], key=lambda item: item["date"], reverse=True)[:12]
        active = sorted(group["active"], key=lambda item: item["date"], reverse=True)[:12]
        monthly = []
        for month in sorted(group["monthly"]):
            stat = group["monthly"][month]
            prices = stat["prices"]
            average = middle_80_average(prices)
            if average is None:
                continue
            monthly.append({
                "month": month,
                "total": average * len(prices),
                "count": len(prices),
                "average": average,
                "isLowSample": len(prices) < MIN_RELIABLE_MONTHLY_TRADES,
            })

        model_name = group["models"].most_common(1)[0][0]
        brand_name = group["brands"].most_common(1)[0][0]
        search_keys = set(alias_lookup.get(model_key, set()))
        search_keys.add(model_key)
        search_keys.add(normalize_text(model_name))
        brand_key = normalize_text(brand_name)
        if brand_key:
            base_keys = set(search_keys)
            search_keys.add(brand_key)
            for key in base_keys:
                search_keys.add(f"{brand_key}{key}")
        current_min, current_max, current_count = middle_80_range(group["price_points"], group["latest_date"])
        summary_rows.append([
            model_key,
            " ".join(sorted(search_keys)),
            model_name,
            brand_name,
            group["count"],
            group["min_price"],
            group["max_price"],
            group["latest_date"],
            current_min or "",
            current_max or "",
            current_count,
            json.dumps(active, ensure_ascii=False, separators=(",", ":")),
            json.dumps(recent, ensure_ascii=False, separators=(",", ":")),
            json.dumps(monthly, ensure_ascii=False, separators=(",", ":")),
        ])

    return sorted(summary_rows, key=lambda row: (-int(row[4]), row[0]))


def connect_worksheet(credentials_path, sheet_name, worksheet_name):
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(credentials_path, scopes=scopes)
    client = gspread.authorize(creds)
    spreadsheet = client.open(sheet_name)
    try:
        return spreadsheet.worksheet(worksheet_name)
    except gspread.WorksheetNotFound:
        return spreadsheet.add_worksheet(title=worksheet_name, rows=1000, cols=len(SUMMARY_COLUMNS))


def ensure_grid_size(worksheet, required_rows, required_cols):
    current_rows = worksheet.row_count
    current_cols = worksheet.col_count
    target_rows = max(current_rows, required_rows)
    target_cols = max(current_cols, required_cols)
    if target_rows != current_rows or target_cols != current_cols:
        worksheet.resize(rows=target_rows, cols=target_cols)
        print(f"  - 시트 크기 조정: {current_rows}x{current_cols} -> {target_rows}x{target_cols}")


def clear_extra_cells(worksheet, used_rows, used_cols):
    current_rows = worksheet.row_count
    current_cols = worksheet.col_count
    ranges = []
    if current_rows > used_rows:
        ranges.append(f"A{used_rows + 1}:{rowcol_to_a1(current_rows, current_cols)}")
    if current_cols > used_cols:
        ranges.append(f"{rowcol_to_a1(1, used_cols + 1)}:{rowcol_to_a1(current_rows, current_cols)}")
    if ranges:
        worksheet.batch_clear(ranges)


def upload_summary(worksheet, rows, batch_size):
    data_rows = [SUMMARY_COLUMNS] + rows
    ensure_grid_size(worksheet, len(data_rows), len(SUMMARY_COLUMNS))
    worksheet.update(values=[SUMMARY_COLUMNS], range_name="A1")

    for start in range(0, len(rows), batch_size):
        chunk = rows[start:start + batch_size]
        start_row = start + 2
        end_row = start_row + len(chunk) - 1
        worksheet.update(
            values=chunk,
            range_name=f"A{start_row}:{rowcol_to_a1(end_row, len(SUMMARY_COLUMNS))}",
        )
        print(f"  - {start_row}~{end_row}행 업로드")
        time.sleep(0.4)

    clear_extra_cells(worksheet, len(data_rows), len(SUMMARY_COLUMNS))


def write_static_js(rows, output_path):
    if not output_path:
        return

    records = [
        {column: row[index] for index, column in enumerate(SUMMARY_COLUMNS)}
        for row in rows
    ]
    payload = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
    content = (
        "window.TONETICKER_MODEL_SUMMARY="
        + payload
        + ";\n"
    )
    Path(output_path).write_text(content, encoding="utf-8")
    print(f"⚡ 정적 검색 데이터 생성 완료: {output_path} ({len(records):,}건)")


def main():
    args = parse_args()
    source_rows = fetch_complete_rows(args.db)
    alias_lookup = load_alias_lookup(args.credentials, args.sheet)
    summary_rows = build_summary_rows(source_rows, alias_lookup)

    print(f"📦 원본 거래 {len(source_rows):,}건에서 모델 요약 {len(summary_rows):,}건을 만들었습니다.")
    if summary_rows:
        print("샘플:", dict(zip(SUMMARY_COLUMNS, summary_rows[0])))

    write_static_js(summary_rows, args.static_js)

    if args.dry_run:
        print("🧪 dry-run 모드라 Google Sheets에는 업로드하지 않았습니다.")
        return

    worksheet = connect_worksheet(args.credentials, args.sheet, args.worksheet)
    print(f"📊 '{args.sheet}' / '{args.worksheet}' 시트를 요약 데이터로 교체합니다.")
    upload_summary(worksheet, summary_rows, args.batch_size)
    print(f"✅ ModelSummary 업로드 완료: {len(summary_rows):,}건")


if __name__ == "__main__":
    main()
