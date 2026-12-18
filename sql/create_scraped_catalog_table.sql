CREATE TABLE IF NOT EXISTS stg_scraped_drug_catalog (
    sku_code             VARCHAR(20) PRIMARY KEY,
    drug_name            VARCHAR(120) NOT NULL,
    therapeutic_area     VARCHAR(50) NOT NULL,
    dosage_form          VARCHAR(50) NOT NULL,
    unit_price_usd       NUMERIC(10, 2) NOT NULL,
    requires_cold_chain  BOOLEAN NOT NULL,
    stock_status         VARCHAR(30) NOT NULL,
    manufacturer         VARCHAR(80) NOT NULL,
    source_page          VARCHAR(40) NOT NULL,
    scraped_at           TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
