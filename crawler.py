import time
import random
import re
import sqlite3
import pandas as pd
import gspread
from datetime import datetime
from pathlib import Path
from google.oauth2.service_account import Credentials
from gspread.utils import rowcol_to_a1
from urllib.parse import parse_qs, urljoin, urlparse

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from webdriver_manager.chrome import ChromeDriverManager
from bs4 import BeautifulSoup

# [수정 금지] 시트 이름 고정
SHEET_NAME = "DB_ToneTicker"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "toneticker.db"
SKIP_COMPLETED_PAGES = False
START_PAGE = 101
END_PAGE = 700

EXCLUDE_KEYWORDS = ['페달보드', '일괄', '알리', '자작', '각종', '복각', '급매', ',']

CONDITION_KEYWORDS = ["신품", "민트", "박풀", "풀박", "미개봉"]

def normalize_lookup_text(value):
    """매칭 비교용으로 공백만 제거하고 소문자화한다."""
    return re.sub(r'\s+', '', str(value).lower())

def unique_preserve_order(values):
    seen = set()
    result = []
    for value in values:
        value = str(value).strip()
        if not value:
            continue
        key = normalize_lookup_text(value)
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result

def alias_matches(title, alias):
    """짧은 영문 alias는 단어 경계를 확인하고, 나머지는 공백 무시 포함 매칭한다."""
    alias_norm = normalize_lookup_text(alias)
    if not alias_norm:
        return False

    title_lower = str(title).lower()
    title_norm = normalize_lookup_text(title)
    if alias_norm.isascii() and len(alias_norm) <= 3:
        pattern = rf'(?<![a-z0-9]){re.escape(alias_norm)}(?![a-z0-9])'
        spaced_pattern = r'(?<![a-z0-9])' + r'[\W_]*'.join(map(re.escape, alias_norm)) + r'(?![a-z0-9])'
        return (
            re.search(pattern, title_norm) is not None
            or re.search(pattern, title_lower) is not None
            or re.search(spaced_pattern, title_lower) is not None
        )

    return alias_norm in title_norm

def sort_aliases_for_match(aliases):
    return sorted(unique_preserve_order(aliases), key=lambda alias: len(normalize_lookup_text(alias)), reverse=True)

def setup_driver():
    chrome_options = Options()
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
    chrome_options.add_experimental_option('useAutomationExtension', False)
    # chrome_options.add_argument("--headless") # 필요 시 주석 해제
    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=chrome_options)
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
        "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    })
    return driver

def setup_database(db_path=DB_PATH):
    """크롤링 결과와 페이지 진행 상태를 저장할 SQLite DB를 준비한다."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS market_listings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            duplicate_key TEXT NOT NULL UNIQUE,
            article_url TEXT,
            trade_date TEXT NOT NULL,
            brand TEXT,
            model TEXT,
            condition TEXT,
            sale_status TEXT NOT NULL DEFAULT 'unknown',
            title TEXT NOT NULL,
            price INTEGER NOT NULL,
            writer TEXT,
            source_page INTEGER,
            raw_price TEXT,
            raw_date TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    existing_columns = {
        row[1]
        for row in conn.execute("PRAGMA table_info(market_listings)").fetchall()
    }
    if "sale_status" not in existing_columns:
        conn.execute("ALTER TABLE market_listings ADD COLUMN sale_status TEXT NOT NULL DEFAULT 'unknown'")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS crawl_pages (
            page INTEGER PRIMARY KEY,
            status TEXT NOT NULL,
            row_count INTEGER NOT NULL DEFAULT 0,
            saved_count INTEGER NOT NULL DEFAULT 0,
            skipped_count INTEGER NOT NULL DEFAULT 0,
            crawled_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_market_trade_date ON market_listings(trade_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_market_brand_model ON market_listings(brand, model)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_market_source_page ON market_listings(source_page)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_market_sale_status ON market_listings(sale_status)")
    conn.commit()
    dedupe_existing_article_rows(conn)
    return conn

def extract_article_id(article_url):
    if not article_url:
        return ""
    query = parse_qs(urlparse(article_url).query)
    return query.get("idx", [""])[0].strip()

def make_duplicate_key(article_url, trade_date, brand, model, title, price):
    """Mule 게시글 고유번호 기준으로 중복을 잡는다."""
    article_id = extract_article_id(article_url)
    if article_id:
        return f"idx:{article_id}"
    if article_url:
        parsed = urlparse(article_url)
        return f"url:{parsed.scheme}://{parsed.netloc}{parsed.path}"
    return f"fallback:{trade_date}|{brand}|{model}|{title}|{price}"

def dedupe_existing_article_rows(conn):
    """기존 DB에 page 값이 다른 같은 idx 글이 있으면 하나만 남기고 중복키를 보정한다."""
    rows = conn.execute("""
        SELECT id, article_url
        FROM market_listings
        WHERE article_url IS NOT NULL AND article_url != ''
        ORDER BY id
    """).fetchall()

    ids_by_article = {}
    for row_id, article_url in rows:
        article_id = extract_article_id(article_url)
        if not article_id:
            continue
        ids_by_article.setdefault(article_id, []).append(row_id)

    delete_ids = []
    keep_pairs = []
    for article_id, row_ids in ids_by_article.items():
        keep_pairs.append((f"idx:{article_id}", row_ids[0]))
        delete_ids.extend(row_ids[1:])

    if delete_ids:
        conn.executemany("DELETE FROM market_listings WHERE id = ?", [(row_id,) for row_id in delete_ids])

    for duplicate_key, row_id in keep_pairs:
        conn.execute(
            "UPDATE market_listings SET duplicate_key = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (duplicate_key, row_id),
        )

    conn.commit()
    if delete_ids:
        print(f"🧹 기존 DB의 같은 idx 중복 {len(delete_ids)}건을 정리했습니다.")

def is_premium_row(row):
    no_cell = row.select_one("td.no")
    if not no_cell:
        return False
    return "프리미엄" in no_cell.get_text(" ", strip=True)

def is_page_completed(conn, page):
    row = conn.execute(
        "SELECT status FROM crawl_pages WHERE page = ?",
        (page,)
    ).fetchone()
    return bool(row and row[0] == "done")

def save_listings_to_db(conn, listings):
    """수집한 행을 SQLite에 저장하고 신규/중복 건수를 반환한다."""
    if not listings:
        return 0, 0

    saved_count = 0
    skipped_count = 0
    for item in listings:
        before_changes = conn.total_changes
        conn.execute("""
            INSERT INTO market_listings (
                duplicate_key, article_url, trade_date, brand, model, condition, sale_status,
                title, price, writer, source_page, raw_price, raw_date
            )
            VALUES (
                :duplicate_key, :article_url, :trade_date, :brand, :model, :condition, :sale_status,
                :title, :price, :writer, :source_page, :raw_price, :raw_date
            )
            ON CONFLICT(duplicate_key) DO UPDATE SET
                article_url = excluded.article_url,
                trade_date = excluded.trade_date,
                brand = excluded.brand,
                model = excluded.model,
                condition = excluded.condition,
                sale_status = excluded.sale_status,
                title = excluded.title,
                price = excluded.price,
                writer = excluded.writer,
                source_page = excluded.source_page,
                raw_price = excluded.raw_price,
                raw_date = excluded.raw_date,
                updated_at = CURRENT_TIMESTAMP
        """, item)
        if conn.total_changes > before_changes:
            saved_count += 1
        else:
            skipped_count += 1

    conn.commit()
    return saved_count, skipped_count

def mark_page_done(conn, page, row_count, saved_count, skipped_count):
    conn.execute("""
        INSERT INTO crawl_pages (page, status, row_count, saved_count, skipped_count, crawled_at)
        VALUES (?, 'done', ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(page) DO UPDATE SET
            status = excluded.status,
            row_count = excluded.row_count,
            saved_count = excluded.saved_count,
            skipped_count = excluded.skipped_count,
            crawled_at = CURRENT_TIMESTAMP
    """, (page, row_count, saved_count, skipped_count))
    conn.commit()

def load_pedal_db_from_sheets(client, sheet_name):
    """구글 시트의 MappingBrands, MappingPedals 탭에서 데이터를 읽어와 딕셔너리로 변환"""
    print(f"📂 '{sheet_name}' 시트에서 매핑 데이터를 불러오는 중...")
    try:
        sh = client.open(sheet_name)
        
        # 1. 브랜드 매핑 데이터 로드 (Standard_Name, Aliases)
        brand_ws = sh.worksheet("MappingBrands")
        brand_rows = brand_ws.get_all_records()
        
        # 2. 모델 매핑 데이터 로드 (Brand_Link, Standard_Model, Aliases)
        model_ws = sh.worksheet("MappingPedals")
        model_rows = model_ws.get_all_records()
        
        pedal_db = {}
        
        brand_lookup = {}
        for b in brand_rows:
            s_name = b.get('Standard_Name')
            if not s_name: continue
            aliases = [a.strip() for a in str(b.get('Aliases', '')).split(',') if a.strip()]
            aliases = sort_aliases_for_match([s_name] + aliases)
            pedal_db[s_name] = {"aliases": aliases, "models": {}}
            brand_lookup[normalize_lookup_text(s_name)] = s_name
            
        for m in model_rows:
            brand_link = m.get('Brand_Link')
            model_name = m.get('Standard_Model')
            if not brand_link or not model_name: continue

            brand_link = str(brand_link).strip()
            model_name = str(model_name).strip()
            brand_name = brand_lookup.get(normalize_lookup_text(brand_link), brand_link)
            
            m_aliases = [a.strip() for a in str(m.get('Aliases', '')).split(',') if a.strip()]
            m_aliases = sort_aliases_for_match([model_name] + m_aliases)
            
            if brand_name not in pedal_db:
                pedal_db[brand_name] = {"aliases": sort_aliases_for_match([brand_name]), "models": {}}
                brand_lookup[normalize_lookup_text(brand_name)] = brand_name

            existing_aliases = pedal_db[brand_name]["models"].get(model_name, [])
            pedal_db[brand_name]["models"][model_name] = sort_aliases_for_match(existing_aliases + m_aliases)
                
        print(f"✅ 브랜드 {len(pedal_db)}개 및 관련 모델 로드 완료")
        return pedal_db
    except Exception as e:
        print(f"❌ 매핑 데이터 로드 실패: {e}")
        return {}

def extract_condition(title):
    """제목에서 상태 관련 키워드를 추출하여 반환"""
    found_conditions = [kw for kw in CONDITION_KEYWORDS if kw in title]
    return ", ".join(found_conditions) if found_conditions else ""

def parse_post_date(raw_date, now=None):
    """장터 날짜 표기를 datetime으로 변환한다."""
    now = now or datetime.now()
    raw_date = raw_date.strip()

    if ':' in raw_date:
        return now

    if len(raw_date.split('.')) == 2:
        post_date = datetime.strptime(f"{now.year}.{raw_date}", "%Y.%m.%d")
        if post_date.date() > now.date():
            post_date = post_date.replace(year=post_date.year - 1)
        return post_date

    return datetime.strptime(raw_date, "%Y-%m-%d")

def parse_price(raw_price):
    """만원/원 단위가 섞인 가격 표기를 정수 원화 금액으로 변환한다."""
    price_text = raw_price.strip().replace(",", "").replace(" ", "")
    if not price_text or any(word in price_text for word in ["협의", "무료", "나눔"]):
        return 0

    manwon_match = re.search(r'(\d+(?:\.\d+)?)만원', price_text)
    if manwon_match:
        return int(float(manwon_match.group(1)) * 10000)

    won_match = re.search(r'(\d+)원?', price_text)
    if won_match:
        price = int(won_match.group(1))
        return price * 10000 if price < 1000 and "원" not in price_text else price

    return 0

def extract_brand_and_model(title, pedal_db):
    """공백을 무시하고 브랜드와 모델명을 병렬로 추출"""
    extracted_brand = ""
    extracted_model = ""

    # 1. 브랜드 확인 (공백 무시 비교)
    for brand_name, info in pedal_db.items():
        if any(alias_matches(title, alias) for alias in info.get("aliases", [])):
            extracted_brand = brand_name
            break

    # 2. 브랜드가 잡혔으면 해당 브랜드 모델을 먼저 확인해 clone/동명이인 모델 오탐을 줄인다.
    brand_items = []
    if extracted_brand and extracted_brand in pedal_db:
        brand_items.append((extracted_brand, pedal_db[extracted_brand]))
    brand_items.extend((brand_name, info) for brand_name, info in pedal_db.items() if brand_name != extracted_brand)

    model_candidates = []
    for brand_name, info in brand_items:
        for model_name, model_aliases in info.get("models", {}).items():
            for m_alias in model_aliases:
                if alias_matches(title, m_alias):
                    score = len(normalize_lookup_text(m_alias))
                    if extracted_brand and brand_name == extracted_brand:
                        score += 1000
                    model_candidates.append((score, brand_name, model_name))
                    break

    if model_candidates:
        model_candidates.sort(reverse=True)
        best_score, best_brand, best_model = model_candidates[0]
        tied_targets = {
            (brand_name, model_name)
            for score, brand_name, model_name in model_candidates
            if score == best_score
        }
        if extracted_brand or len(tied_targets) == 1:
            extracted_model = best_model
            has_same_brand_candidate = any(
                brand_name == extracted_brand
                for _, brand_name, _ in model_candidates
            )
            if not extracted_brand or not has_same_brand_candidate:
                extracted_brand = best_brand

    return extracted_brand, extracted_model

def save_to_market_sheet(df, client, sheet_name):
    """최종 결과 데이터를 'Market' 탭에 저장"""
    print(f"\n📊 '{sheet_name}'의 'Market' 시트 저장을 시작합니다...")
    try:
        sh = client.open(sheet_name)
        worksheet = sh.worksheet("Market")

        data_list = [df.columns.values.tolist()] + df.fillna("").astype(str).values.tolist()
        worksheet.update(values=data_list, range_name='A1')

        current_rows = worksheet.row_count
        current_cols = worksheet.col_count
        used_rows = len(data_list)
        used_cols = len(data_list[0]) if data_list else 0
        if current_rows > used_rows:
            worksheet.batch_clear([f"A{used_rows + 1}:{rowcol_to_a1(current_rows, current_cols)}"])
        if current_cols > used_cols:
            worksheet.batch_clear([f"{rowcol_to_a1(1, used_cols + 1)}:{rowcol_to_a1(current_rows, current_cols)}"])

        print(f"✅ 'Market' 시트 업데이트 완료! (총 {len(df)}행)")
    except Exception as e:
        print(f"❌ 데이터 저장 중 오류 발생: {e}")

def run_toneticker_crawler():
    scopes = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive']
    creds = Credentials.from_service_account_file(BASE_DIR / 'credentials.json', scopes=scopes)
    client = gspread.authorize(creds)
    
    pedal_db = load_pedal_db_from_sheets(client, SHEET_NAME)
    if not pedal_db: return

    db_conn = setup_database()
    print(f"🗄️ SQLite 저장소 준비 완료: {DB_PATH}")

    driver = setup_driver()
    total_pages = END_PAGE - START_PAGE + 1

    try:
        for page in range(START_PAGE, END_PAGE + 1):
            if SKIP_COMPLETED_PAGES and is_page_completed(db_conn, page):
                print(f"⏭️ {page} 페이지는 이미 완료되어 건너뜁니다.")
                continue

            url = (f"https://www.mule.co.kr/bbs/market/sell?page={page}&map=list&mode=list&region="
                   f"&qf=title&qs=&category=&ct1=%EC%9D%B4%ED%8E%99%ED%84%B0"
                   f"&ct2=%EA%B8%B0%ED%83%80%EC%9D%B4%ED%8E%99%ED%84%B0&period=6&of=wdate&od=desc&v=l")
            
            driver.get(url)
            time.sleep(random.uniform(2.5, 3.5))
            soup = BeautifulSoup(driver.page_source, 'html.parser')
            rows = soup.select('table tr')
            if not rows or len(rows) <= 1: break

            page_data = []
            
            for row in rows:
                if 'notice' in row.get('class', []) or not row.select_one('td.no'): continue
                if is_premium_row(row): continue
                
                title_el = row.select_one('td.title a')
                price_el = row.select_one('td.price')
                date_el = row.select_one('td.regdt')
                writer_el = row.select_one('td.writer a')
                
                if title_el and price_el and date_el:
                    # 1. 원본에서 제품명 파트만 추출
                    raw_full_text = title_el.get_text().strip()
                    title_part = raw_full_text.split('|')[0].strip()
                    sale_status = "판매완료" if "판매완료" in raw_full_text else "판매중"
                    
                    # 2. 제목 정제 (공백 제거, 판매완료 제거, [1] 같은 댓글수 제거)
                    clean_title = re.sub(r'\s+', ' ', title_part).replace("판매완료", "").strip()
                    clean_title = re.sub(r'\[\d+\]', '', clean_title).strip()

                    # 3. 날짜 처리
                    raw_date = date_el.text.strip()
                    try:
                        post_date = parse_post_date(raw_date)
                    except: continue

                    # 4. 가격 처리 및 필터링
                    raw_price = price_el.text.strip()
                    price = parse_price(raw_price)
                    if price <= 1000: continue
                    
                    # 5. 제외 키워드 체크
                    if any(kw in clean_title for kw in EXCLUDE_KEYWORDS):
                        continue

                    # 6. 정제된 제목으로 브랜드/모델/상태 추출
                    brand, model = extract_brand_and_model(clean_title, pedal_db)
                    condition = extract_condition(clean_title)
                    article_url = urljoin("https://www.mule.co.kr", title_el.get('href', ''))
                    trade_date = post_date.strftime("%Y-%m-%d")
                    duplicate_key = make_duplicate_key(article_url, trade_date, brand, model, clean_title, price)

                    page_data.append({
                        'duplicate_key': duplicate_key,
                        'article_url': article_url,
                        'trade_date': trade_date,
                        'brand': brand,
                        'model': model,
                        'condition': condition,
                        'sale_status': sale_status,
                        'title': clean_title,
                        'price': price,
                        'writer': writer_el.text.strip() if writer_el else "Unknown",
                        'source_page': page,
                        'raw_price': raw_price,
                        'raw_date': raw_date
                    })

            saved_count, skipped_count = save_listings_to_db(db_conn, page_data)
            mark_page_done(db_conn, page, len(page_data), saved_count, skipped_count)
            total_count = db_conn.execute("SELECT COUNT(*) FROM market_listings").fetchone()[0]
            print(
                f"✅ {page} 페이지 저장 완료 ({page - START_PAGE + 1}/{total_pages}) "
                f"(페이지 {len(page_data)}건, 저장/갱신 {saved_count}건, DB 누적 {total_count}건)"
            )
            if page % 10 == 0: time.sleep(3)
            
    finally:
        driver.quit()
        db_conn.close()
            
if __name__ == "__main__":
    run_toneticker_crawler()
