"""Scrape a specialty drug wholesale catalog and load it into PostgreSQL."""

import configparser
import logging
import re
import sys
from pathlib import Path

import pandas as pd
import requests
from bs4 import BeautifulSoup
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = PROJECT_ROOT / "config" / "settings.ini"
TABLE_NAME = "stg_scraped_drug_catalog"

logger = logging.getLogger("web_scraper")


# ---------------------------------------------------------------
# Part A: configuration, logging, schema verification
# ---------------------------------------------------------------
def load_config(config_path=CONFIG_FILE):
    """Read settings.ini and return the ConfigParser object."""
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    config = configparser.ConfigParser()
    config.read(config_path, encoding="utf-8")
    return config


def setup_logging(log_path):
    """Send all log messages to the console and to the log file."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)


def build_engine(config):
    """Create a PostgreSQL engine; fall back to SQLite if it is unreachable."""
    db = config["database"]
    url = URL.create(
        drivername="postgresql+psycopg2",
        username=db["user"],
        password=db["password"],
        host=db["host"],
        port=int(db["port"]),
        database=db["dbname"],
    )
    try:
        engine = create_engine(url)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        logger.info("Connected to PostgreSQL database '%s'", db["dbname"])
        return engine
    except SQLAlchemyError as exc:
        logger.warning("PostgreSQL unavailable (%s). Falling back to SQLite.",
                       str(exc).splitlines()[0])
        sqlite_path = PROJECT_ROOT / "pharma_catalog.db"
        return create_engine(f"sqlite:///{sqlite_path}")


def init_schema(engine, sql_file):
    """Run the CREATE TABLE IF NOT EXISTS script before processing data."""
    sql_text = sql_file.read_text(encoding="utf-8")
    with engine.begin() as conn:
        conn.execute(text(sql_text))
    logger.info("Verified table '%s' exists", TABLE_NAME)


# ---------------------------------------------------------------
# Part B: multi-page HTML fetching
# ---------------------------------------------------------------
def fetch_page_html(filename, scraping_cfg):
    """Return the raw HTML of one page, from disk or over HTTP.

    Returns None if the page could not be retrieved.
    """
    try:
        if scraping_cfg.getboolean("use_local_files"):
            html_dir = Path(scraping_cfg["local_html_dir"])
            if not html_dir.is_absolute():
                html_dir = PROJECT_ROOT / html_dir
            return (html_dir / filename).read_text(encoding="utf-8")

        url = f"{scraping_cfg['base_url']}/{filename}"
        timeout = int(scraping_cfg["request_timeout_sec"])
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        return response.text
    except requests.RequestException as exc:
        logger.error("HTTP error while fetching %s: %s", filename, exc)
    except OSError as exc:
        logger.error("Could not read local file %s: %s", filename, exc)
    return None


# ---------------------------------------------------------------
# Part C: DOM parsing, cleansing and normalization
# ---------------------------------------------------------------
def get_text_or_default(card, selector, default=""):
    """Return the trimmed text of the first match, or a default if missing."""
    tag = card.select_one(selector)
    return tag.get_text(strip=True) if tag else default


def parse_page(html_content, page_name):
    """Extract one normalized record per div.drug-card on the page."""
    soup = BeautifulSoup(html_content, "html.parser")
    cards = soup.select("div.drug-card")
    records = []

    for card in cards:
        sku_code = (card.get("data-sku") or "").strip().upper()
        if not sku_code:
            logger.warning("Card without data-sku on %s skipped", page_name)
            continue

        raw_price = get_text_or_default(card, "span.unit-price")
        cleaned_price = re.sub(r"[^0-9.]", "", raw_price)
        if not cleaned_price:
            logger.warning("No usable price for %s on %s; card skipped", sku_code, page_name)
            continue

        storage_text = get_text_or_default(card, "span.storage-tag")
        manufacturer = get_text_or_default(card, "span.manufacturer", default="UNKNOWN")
        if manufacturer == "UNKNOWN":
            logger.warning("Manufacturer missing for %s; using 'UNKNOWN'", sku_code)

        records.append({
            "sku_code": sku_code,
            "drug_name": get_text_or_default(card, "h2.drug-name"),
            "therapeutic_area": get_text_or_default(card, "span.therapeutic-area"),
            "dosage_form": get_text_or_default(card, "span.dosage-form"),
            "unit_price_usd": round(float(cleaned_price), 2),
            "requires_cold_chain": "cold-chain" in storage_text.lower(),
            "stock_status": get_text_or_default(card, "span.stock-status").upper(),
            "manufacturer": manufacturer,
            "source_page": page_name,
        })

    logger.info("Parsed %d drug cards from %s", len(records), page_name)
    return records


# ---------------------------------------------------------------
# Part D: DataFrame, CSV backup, idempotent load
# ---------------------------------------------------------------
def build_dataframe(records):
    """Create a DataFrame and drop duplicate SKUs (keep the first)."""
    df = pd.DataFrame(records)
    before = len(df)
    df = df.drop_duplicates(subset=["sku_code"], keep="first").reset_index(drop=True)
    if len(df) < before:
        logger.info("Removed %d duplicate SKU rows", before - len(df))
    return df


def export_csv(df, csv_path):
    """Write the normalized catalog to a CSV backup."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(csv_path, index=False)
    logger.info("Exported %d records to %s", len(df), csv_path)


def load_to_database(df, engine):
    """Empty the table and reload all rows inside one transaction."""
    with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            conn.execute(text(f"DELETE FROM {TABLE_NAME}"))
        else:
            conn.execute(text(f"TRUNCATE TABLE {TABLE_NAME}"))
        df.to_sql(TABLE_NAME, con=conn, if_exists="append", index=False)
    logger.info("Loaded %d records into %s", len(df), TABLE_NAME)


def verify_load(engine):
    """Count the rows now stored in the table."""
    with engine.connect() as conn:
        total = conn.execute(text(f"SELECT COUNT(*) FROM {TABLE_NAME}")).scalar()
    logger.info("Verification: %d rows present in %s", total, TABLE_NAME)


def main():
    config = load_config()
    paths = config["paths"]
    scraping_cfg = config["scraping"]
    setup_logging(PROJECT_ROOT / paths["log_file"])
    logger.info("Web scraping pipeline started")

    engine = build_engine(config)
    init_schema(engine, PROJECT_ROOT / paths["sql_init_file"])

    page_files = [p.strip() for p in scraping_cfg["page_files"].split(",") if p.strip()]
    mode = "local files" if scraping_cfg.getboolean("use_local_files") else "HTTP"
    logger.info("Fetching %d pages using %s", len(page_files), mode)

    pages = {}
    for filename in page_files:
        html = fetch_page_html(filename, scraping_cfg)
        if html is None:
            logger.warning("Skipping %s (not retrieved)", filename)
            continue
        pages[filename] = html
        logger.info("Fetched %s (%d characters)", filename, len(html))
    logger.info("Fetched %d of %d pages", len(pages), len(page_files))

    all_records = []
    for filename, html in pages.items():
        all_records.extend(parse_page(html, filename))

    if not all_records:
        logger.error("No records extracted; nothing to load")
        return

    df = build_dataframe(all_records)
    export_csv(df, PROJECT_ROOT / paths["output_csv"])
    load_to_database(df, engine)
    verify_load(engine)

    cold_chain_count = int(df["requires_cold_chain"].sum())
    logger.info("SUMMARY | HTML files parsed: %d | Records loaded: %d | Cold-chain items: %d",
                len(pages), len(df), cold_chain_count)


if __name__ == "__main__":
    main()
