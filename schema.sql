-- 永慶分店清單表
CREATE TABLE IF NOT EXISTS branches (
    branch_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    brand TEXT,
    company_name TEXT,
    county TEXT,
    district TEXT,
    address TEXT,
    phone TEXT,
    enabled INTEGER DEFAULT 1,
    last_synced_at TEXT
);

-- 永慶分店在庫物件總表 (多店集中庫存)
CREATE TABLE IF NOT EXISTS yungching_houses (
    case_sid INTEGER PRIMARY KEY,
    branch_id TEXT NOT NULL,
    case_key TEXT,
    show_case_no TEXT,
    case_name TEXT NOT NULL,
    case_type TEXT,
    purpose TEXT,
    county TEXT,
    district TEXT,
    address TEXT,
    community_id INTEGER,
    community_name TEXT,
    price REAL,             -- 總價(萬)
    last_price REAL,        -- 降價前總價(萬)
    reg_area REAL,          -- 總登記坪數
    main_area REAL,         -- 主建物坪數
    land_area REAL,         -- 土地坪數
    from_floor INTEGER,     -- 起始樓層
    to_floor INTEGER,       -- 結束樓層
    up_floor INTEGER,       -- 建物總樓層
    room REAL,              -- 房間數
    living_room REAL,       -- 廳數
    bath_room REAL,         -- 衛數
    parking TEXT,           -- 車位說明
    build_age REAL,         -- 屋齡
    case_feature TEXT,      -- 特色描述
    cover TEXT,             -- 封面圖 URL
    is_exclusive INTEGER,   -- 是否專任 (1/0)
    is_discount INTEGER,    -- 是否降價 (1/0)
    tag TEXT,               -- 標籤 JSON
    status TEXT DEFAULT 'ONLINE', -- 'ONLINE'(在售) / 'OFFLINE'(已下架結案)
    online_at TEXT,         -- 初次上架時間
    offline_at TEXT,        -- 最新下架時間
    updated_at TEXT,
    FOREIGN KEY(branch_id) REFERENCES branches(branch_id)
);

-- 分店歷史下架紀錄表 (保留雙週以上歷史，支援下架後重新在售狀態追蹤)
CREATE TABLE IF NOT EXISTS house_offline_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_sid INTEGER NOT NULL,
    branch_id TEXT NOT NULL,
    branch_name TEXT,
    case_name TEXT,
    county TEXT,
    district TEXT,
    address TEXT,
    community_name TEXT,
    price REAL,             -- 下架前開價
    relisted_price REAL,    -- 重新上架時在售開價 (若有重新上架)
    reg_area REAL,
    from_floor INTEGER,
    to_floor INTEGER,
    up_floor INTEGER,
    cover TEXT,
    offline_at TEXT NOT NULL, -- 下架時間
    relisted_at TEXT,         -- 重新上架時間 (未上架為 NULL)
    relisted_case_sid INTEGER,-- 重新上架時的新案號 (換案重上時記錄)
    relist_type TEXT,         -- 重新上架類型 ('SAME_SID' / 'NEW_SID')
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_offline_case_sid ON house_offline_logs (case_sid);
CREATE INDEX IF NOT EXISTS idx_offline_at ON house_offline_logs (offline_at);

-- 索引優化：加速以縣市、行政區、社區、坪數進行比對查詢
CREATE INDEX IF NOT EXISTS idx_yc_search ON yungching_houses (county, district, community_name, reg_area);
CREATE INDEX IF NOT EXISTS idx_yc_branch ON yungching_houses (branch_id);

-- 系統狀態與鎖定表 (防止同步分店庫存與查詢衝突)
CREATE TABLE IF NOT EXISTS system_locks (
    lock_key TEXT PRIMARY KEY,
    is_locked INTEGER DEFAULT 0,
    locked_at TEXT,
    updated_at TEXT,
    message TEXT
);

-- 591 店鋪表
CREATE TABLE IF NOT EXISTS t591_shops (
    shop_id TEXT PRIMARY KEY,
    agent_name TEXT,
    shop_title TEXT,
    sale_count INTEGER,
    last_checked_at TEXT
);

-- 591 房屋物件快照表
CREATE TABLE IF NOT EXISTS t591_houses (
    house_id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL,
    title TEXT NOT NULL,
    price REAL,             -- 總價(萬，已轉換為數值)
    price_str TEXT,         -- 原始總價文字 (例如 '2,480萬元')
    per_area_price REAL,    -- 單價(萬/坪)
    reg_area REAL,          -- 總坪數
    main_area REAL,         -- 主建物坪數
    ground_area REAL,       -- 地坪
    floor INTEGER,          -- 樓層 (99為整棟)
    all_floor INTEGER,      -- 總樓層
    room INTEGER,           -- 房數
    layout TEXT,            -- 格局 (例如 '5房3廳6衛')
    county TEXT,            -- 縣市 (例如 '台中市')
    district TEXT,          -- 行政區 (例如 '太平區')
    street TEXT,            -- 路街名 (例如 '大源五街')
    community_name TEXT,    -- 社區名稱
    kind_name TEXT,         -- 種類名稱 (住宅、店面...)
    shape INTEGER,          -- 建築形態代碼 (0:地, 1:公, 2:大樓, 3:透, 4:別)
    house_age REAL,         -- 屋齡 (年)
    cover TEXT,             -- 圖片 URL
    updated_at TEXT,
    FOREIGN KEY(shop_id) REFERENCES t591_shops(shop_id)
);

CREATE INDEX IF NOT EXISTS idx_591_shop ON t591_houses (shop_id);

-- 5168 店鋪表
CREATE TABLE IF NOT EXISTS t5168_shops (
    account TEXT PRIMARY KEY,
    shop_type TEXT,
    agent_name TEXT,
    shop_title TEXT,
    sale_count INTEGER,
    last_checked_at TEXT
);

-- 5168 房屋物件快照表
CREATE TABLE IF NOT EXISTS t5168_houses (
    house_id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    title TEXT NOT NULL,
    price REAL,             -- 總價(萬)
    reg_area REAL,          -- 總坪數
    main_area REAL,         -- 主建物坪數
    floor INTEGER,          -- 樓層 (99為整棟)
    all_floor INTEGER,      -- 總樓層
    room INTEGER,           -- 房數
    county TEXT,            -- 縣市
    district TEXT,          -- 行政區
    street TEXT,            -- 路名
    community_name TEXT,    -- 社區名稱
    kind_name TEXT,         -- 用途
    case_type TEXT,         -- 建物型態
    house_age REAL,         -- 屋齡 (年)
    cover TEXT,             -- 圖片 URL
    url TEXT,               -- 物件網址
    updated_at TEXT,
    FOREIGN KEY(account) REFERENCES t5168_shops(account)
);

CREATE INDEX IF NOT EXISTS idx_5168_account ON t5168_houses (account);

-- 比對報告主表
CREATE TABLE IF NOT EXISTS compare_reports (
    report_id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL,
    shop_url TEXT,              -- 店鋪完整網址
    user_id TEXT,               -- LINE 使用者 ID (選填)
    total_591_count INTEGER,    -- 平台在庫總數
    matched_count INTEGER,
    price_diff_count INTEGER,
    not_found_count INTEGER,
    spec_diff_count INTEGER,
    internal_active_count INTEGER DEFAULT 0,
    created_at TEXT,
    platform TEXT DEFAULT '591', -- 平台代碼 ('591', '5168', 'rakuya')
    yc_inventory_count INTEGER,  -- 永慶分店在庫總數
    yc_synced_at TEXT            -- 永慶分店最新刷新時間
);

CREATE INDEX IF NOT EXISTS idx_compare_cache ON compare_reports (user_id, shop_id, created_at);
CREATE INDEX IF NOT EXISTS idx_compare_shop_platform ON compare_reports (shop_id, platform, created_at DESC);

-- 比對報告明細表 (LIFF 前端主要查詢來源)
CREATE TABLE IF NOT EXISTS compare_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id TEXT NOT NULL,
    shop_id TEXT NOT NULL,
    t591_id TEXT NOT NULL,      -- 目標平台物件編號 (通用鍵)
    t591_title TEXT,            -- 目標平台物件標題
    t591_price REAL,            -- 目標平台總價 (萬)
    t591_area REAL,             -- 目標平台建坪
    t591_floor TEXT,            -- 目標平台樓層
    t591_community TEXT,        -- 目標平台社區名稱
    t591_cover TEXT,            -- 目標平台封面照片
    t591_url TEXT,              -- 目標平台物件連結
    matched_case_sid INTEGER,
    matched_branch_id TEXT,
    matched_branch_name TEXT,
    matched_price REAL,
    matched_url TEXT,
    status TEXT NOT NULL,       -- 'NORMAL', 'PRICE_MISMATCH', 'NOT_FOUND', 'SPEC_MISMATCH'
    diff_reason TEXT,           -- 詳細原因說明
    confidence_score REAL,      -- 匹配信心度 (0 ~ 100)
    created_at TEXT,
    platform TEXT DEFAULT '591',-- 平台代碼 ('591', '5168', 'rakuya')
    t591_address TEXT,          -- 目標平台縣市區域路名 (完整地址)
    FOREIGN KEY(report_id) REFERENCES compare_reports(report_id)
);

CREATE INDEX IF NOT EXISTS idx_compare_items_report ON compare_items (report_id, status);

-- 使用者常用店鋪網址記憶表 (提供 LINE Bot 一鍵快捷查詢與累積次數統計)
CREATE TABLE IF NOT EXISTS user_saved_shops (
    user_id TEXT PRIMARY KEY,          -- LINE 使用者唯一 ID (Uxxxxxxxx...)
    user_name TEXT DEFAULT NULL,       -- LINE 使用者名稱 / 同仁姓名 (例如 楊忠諺)
    url_591 TEXT DEFAULT NULL,          -- 591 店鋪完整網址
    count_591 INTEGER DEFAULT 0,       -- 591 累積查詢次數
    url_5168 TEXT DEFAULT NULL,         -- 5168 店鋪完整網址
    count_5168 INTEGER DEFAULT 0,      -- 5168 累積查詢次數
    url_rakuya TEXT DEFAULT NULL,       -- 樂屋網 店鋪完整網址
    count_rakuya INTEGER DEFAULT 0,    -- 樂屋網 累積查詢次數
    updated_at TEXT NOT NULL           -- 最新更新時間 (台灣時間)
);

-- 使用者比對任務執行鎖定表 (確保使用者一次只能執行一個比對任務，防止重複點擊併發)
CREATE TABLE IF NOT EXISTS user_query_locks (
    user_id TEXT PRIMARY KEY,          -- LINE 使用者 ID
    is_running INTEGER DEFAULT 0,      -- 是否正在執行中 (1: 執行中, 0: 空閒)
    platform TEXT,                     -- 當前執行平台 ('591', '5168', 'rakuya')
    shop_id TEXT,                      -- 當前執行店鋪代號
    locked_at TEXT                     -- 鎖定時間 (台灣時間)
);

-- 店頭同仁手動回報「內部網頁已上架」資料表 (全員共享、跨平台比對、外網上架自動畢業清理)
CREATE TABLE IF NOT EXISTS internal_active_houses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    property_fingerprint TEXT UNIQUE NOT NULL, -- 物業唯一指紋 (跨平台共享)
    source_platform TEXT,                      -- 回報來源平台 (591/5168/rakuya)
    source_house_id TEXT,                      -- 原廣告編號
    case_name TEXT,                            -- 案名 / 標題
    county TEXT,                               -- 縣市 (台中市)
    district TEXT,                             -- 區域 (西屯區)
    street TEXT,                               -- 路名 (福星北三街)
    floor INTEGER,                             -- 樓層 (0 或 99 為整棟)
    to_floor INTEGER,                          -- 樓層區間
    all_floor INTEGER,                         -- 總樓高
    price REAL,                                -- 開價
    reg_area REAL,                             -- 建坪
    reported_by TEXT,                          -- 回報者 (LINE User ID 或店鋪)
    internal_case_no TEXT,                     -- 店頭內網案號 (如 7476024)
    status TEXT DEFAULT 'ACTIVE',              -- 'ACTIVE'(內網在庫) / 'GRADUATED'(外網已上架畢業) / 'REMOVED'(手動下架)
    notes TEXT,                                -- 備註說明
    created_at TEXT NOT NULL,                  -- 回報上架時間
    updated_at TEXT NOT NULL                   -- 最後異動時間
);

CREATE INDEX IF NOT EXISTS idx_internal_active_fingerprint ON internal_active_houses(property_fingerprint);
CREATE INDEX IF NOT EXISTS idx_internal_active_lookup ON internal_active_houses(county, district, street, price);
