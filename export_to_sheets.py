import argparse
import sqlite3
import time
from pathlib import Path

import gspread
from google.oauth2.service_account import Credentials
from gspread.utils import rowcol_to_a1


SHEET_NAME = "DB_ToneTicker"
TARGET_WORKSHEET = "Market"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "toneticker.db"
CREDENTIALS_PATH = BASE_DIR / "credentials.json"

EXPORT_COLUMNS = [
    "거래날짜",
    "거래제목",
    "브랜드",
    "모델",
    "상태",
    "거래금액",
    "작성자",
    "원문URL",
    "수집페이지",
    "DB_ID",
]


def parse_args():
    parser = argparse.ArgumentParser(
        description="SQLite toneticker.db에서 필요한 거래 데이터만 Google Sheets Market 탭으로 업로드합니다."
    )
    parser.add_argument("--db", default=str(DB_PATH), help="SQLite DB 경로")
    parser.add_argument("--credentials", default=str(CREDENTIALS_PATH), help="Google service account credentials.json 경로")
    parser.add_argument("--sheet", default=SHEET_NAME, help="Google Spreadsheet 이름")
    parser.add_argument("--worksheet", default=TARGET_WORKSHEET, help="업로드할 워크시트 이름")
    parser.add_argument(
        "--mode",
        choices=["replace", "append"],
        default="replace",
        help="replace는 대상 범위를 새 데이터로 교체, append는 기존 시트 아래에 추가",
    )
    parser.add_argument("--limit", type=int, default=5000, help="업로드할 최대 행 수")
    parser.add_argument("--offset", type=int, default=0, help="건너뛸 행 수")
    parser.add_argument("--from-date", help="거래날짜 시작값. 예: 2025-01-01")
    parser.add_argument("--to-date", help="거래날짜 종료값. 예: 2026-05-01")
    parser.add_argument("--from-page", type=int, help="수집페이지 시작값")
    parser.add_argument("--to-page", type=int, help="수집페이지 종료값")
    parser.add_argument("--brand", help="특정 브랜드만 업로드")
    parser.add_argument("--model", help="특정 모델만 업로드")
    parser.add_argument(
        "--include-incomplete",
        action="store_true",
        help="브랜드 또는 모델이 비어 있는 데이터도 포함",
    )
    parser.add_argument(
        "--order",
        choices=["date-desc", "date-asc", "id-desc", "id-asc", "page-asc", "page-desc"],
        default="date-desc",
        help="업로드 순서",
    )
    parser.add_argument("--batch-size", type=int, default=1000, help="Google Sheets 업로드 배치 크기")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Google Sheets에 쓰지 않고 대상 건수와 샘플만 출력",
    )
    return parser.parse_args()


def connect_sheet(credentials_path, sheet_name, worksheet_name):
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(credentials_path, scopes=scopes)
    client = gspread.authorize(creds)
    spreadsheet = client.open(sheet_name)
    return spreadsheet.worksheet(worksheet_name)


def build_query(args):
    where = []
    params = []

    if not args.include_incomplete:
        where.extend([
            "brand IS NOT NULL",
            "brand != ''",
            "model IS NOT NULL",
            "model != ''",
        ])
    if args.from_date:
        where.append("trade_date >= ?")
        params.append(args.from_date)
    if args.to_date:
        where.append("trade_date <= ?")
        params.append(args.to_date)
    if args.from_page is not None:
        where.append("source_page >= ?")
        params.append(args.from_page)
    if args.to_page is not None:
        where.append("source_page <= ?")
        params.append(args.to_page)
    if args.brand:
        where.append("brand = ?")
        params.append(args.brand)
    if args.model:
        where.append("model = ?")
        params.append(args.model)

    order_by = {
        "date-desc": "trade_date DESC, id DESC",
        "date-asc": "trade_date ASC, id ASC",
        "id-desc": "id DESC",
        "id-asc": "id ASC",
        "page-asc": "source_page ASC, id ASC",
        "page-desc": "source_page DESC, id DESC",
    }[args.order]

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    sql = f"""
        SELECT
            id,
            trade_date,
            title,
            brand,
            model,
            condition,
            price,
            writer,
            article_url,
            source_page
        FROM market_listings
        {where_sql}
        ORDER BY {order_by}
        LIMIT ? OFFSET ?
    """
    params.extend([args.limit, args.offset])
    return sql, params


def fetch_rows(db_path, args):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        sql, params = build_query(args)
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    return [
        [
            row["trade_date"] or "",
            row["title"] or "",
            row["brand"] or "",
            row["model"] or "",
            row["condition"] or "중고",
            row["price"] or "",
            row["writer"] or "",
            row["article_url"] or "",
            row["source_page"] or "",
            row["id"],
        ]
        for row in rows
    ]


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


def ensure_grid_size(worksheet, required_rows, required_cols):
    current_rows = worksheet.row_count
    current_cols = worksheet.col_count
    target_rows = max(current_rows, required_rows)
    target_cols = max(current_cols, required_cols)

    if target_rows != current_rows or target_cols != current_cols:
        worksheet.resize(rows=target_rows, cols=target_cols)
        print(f"  - 시트 크기 조정: {current_rows}x{current_cols} -> {target_rows}x{target_cols}")


def upload_replace(worksheet, rows, batch_size):
    data = [EXPORT_COLUMNS] + rows
    if not data:
        return

    ensure_grid_size(worksheet, len(data), len(EXPORT_COLUMNS))
    worksheet.update(values=[EXPORT_COLUMNS], range_name="A1")
    for start in range(0, len(rows), batch_size):
        chunk = rows[start:start + batch_size]
        start_row = start + 2
        end_row = start_row + len(chunk) - 1
        worksheet.update(
            values=chunk,
            range_name=f"A{start_row}:{rowcol_to_a1(end_row, len(EXPORT_COLUMNS))}",
        )
        print(f"  - {start_row}~{end_row}행 업로드")
        time.sleep(0.4)

    clear_extra_cells(worksheet, len(data), len(EXPORT_COLUMNS))


def upload_append(worksheet, rows, batch_size):
    existing_values = worksheet.get_all_values()
    if not existing_values:
        ensure_grid_size(worksheet, len(rows) + 1, len(EXPORT_COLUMNS))
        worksheet.update(values=[EXPORT_COLUMNS], range_name="A1")
        next_row = 2
    else:
        next_row = len(existing_values) + 1
        ensure_grid_size(worksheet, next_row + len(rows) - 1, len(EXPORT_COLUMNS))

    for start in range(0, len(rows), batch_size):
        chunk = rows[start:start + batch_size]
        start_row = next_row + start
        end_row = start_row + len(chunk) - 1
        worksheet.update(
            values=chunk,
            range_name=f"A{start_row}:{rowcol_to_a1(end_row, len(EXPORT_COLUMNS))}",
        )
        print(f"  - {start_row}~{end_row}행 추가")
        time.sleep(0.4)


def main():
    args = parse_args()
    rows = fetch_rows(args.db, args)

    print(f"📦 SQLite에서 {len(rows):,}건을 선택했습니다.")
    if rows:
        print("샘플:", dict(zip(EXPORT_COLUMNS, rows[0])))

    if args.dry_run:
        print("🧪 dry-run 모드라 Google Sheets에는 업로드하지 않았습니다.")
        return

    if not rows:
        print("업로드할 데이터가 없습니다.")
        return

    worksheet = connect_sheet(args.credentials, args.sheet, args.worksheet)

    if args.mode == "replace":
        print(f"📊 '{args.sheet}' / '{args.worksheet}' 시트를 선택 데이터로 교체합니다.")
        upload_replace(worksheet, rows, args.batch_size)
    else:
        print(f"📊 '{args.sheet}' / '{args.worksheet}' 시트 아래에 선택 데이터를 추가합니다.")
        upload_append(worksheet, rows, args.batch_size)

    print(f"✅ Google Sheets 업로드 완료: {len(rows):,}건")


if __name__ == "__main__":
    main()
