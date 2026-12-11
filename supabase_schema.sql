-- 在 Supabase SQL Editor 貼上並執行此腳本即可建立所有資料表

CREATE TABLE IF NOT EXISTS watchlist (
    title TEXT PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS price_snapshots (
    id BIGSERIAL PRIMARY KEY,
    query_title TEXT NOT NULL,
    matched_title TEXT NOT NULL,
    store TEXT NOT NULL,
    current_price_usd DOUBLE PRECISION NOT NULL,
    normal_price_usd DOUBLE PRECISION NOT NULL,
    historical_low_usd DOUBLE PRECISION,
    discount_pct INTEGER NOT NULL DEFAULT 0,
    deal_url TEXT,
    thumb_url TEXT,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_price_snapshots_query_time
    ON price_snapshots (query_title, store, fetched_at DESC);

CREATE TABLE IF NOT EXISTS epic_free_games (
    title TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    store_url TEXT,
    thumb_url TEXT,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 啟用 Row Level Security (RLS) 並回收匿名/前端角色寫入權限
-- 所有讀寫均透過 FastAPI 後端（使用 Secret Key）存取
ALTER TABLE watchlist ENABLE ROW LEVEL SECURITY;
ALTER TABLE price_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE epic_free_games ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE watchlist, price_snapshots, epic_free_games FROM anon, authenticated;

-- 預設種子遊戲（可自行增刪）
INSERT INTO watchlist (title, enabled) VALUES
    ('Elden Ring', TRUE),
    ('Cyberpunk 2077', TRUE),
    ('Hollow Knight', TRUE)
ON CONFLICT (title) DO NOTHING;
