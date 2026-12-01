import os
import re
import json
import time
import requests
from datetime import datetime, timezone, timedelta
from turso_client import TursoClient
from address_utils import normalize_taiwan_address

TAIWAN_TZ = timezone(timedelta(hours=8))

def get_tw_now_str() -> str:
    """取得標準台灣時間字串 (UTC+8)"""
    return datetime.now(TAIWAN_TZ).strftime("%Y-%m-%d %H:%M:%S")

def parse_taiwan_address(raw_addr: str) -> tuple:
    if not raw_addr:
        return "", "", ""
    m = re.match(r'^(.*?([縣市]))(.*?([區鄉鎮市]))(.*)$', raw_addr)
    if m:
        return m.group(1).strip(), m.group(3).strip(), m.group(5).strip()
    county = raw_addr[:3] if len(raw_addr) >= 3 else ""
    district = raw_addr[3:6] if len(raw_addr) >= 6 else ""
    return county, district, raw_addr[6:]

class YungchingBranchSyncer:
    BASE_DOMAIN = "https://shop.yungching.com.tw"
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Referer": "https://shop.yungching.com.tw/",
        "Accept": "application/json, text/plain, */*",
    }

    def __init__(self, db_client: TursoClient):
        self.db = db_client

    def acquire_sync_lock(self):
        """記錄分店同步啟動 (增量更新架構，不阻擋使用者即時查詢，is_locked=0)"""
        now_str = get_tw_now_str()
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS system_locks (
                lock_key TEXT PRIMARY KEY,
                is_locked INTEGER DEFAULT 0,
                locked_at TEXT,
                updated_at TEXT,
                message TEXT
            );
            """
        )
        self.db.execute(
            """
            INSERT INTO system_locks (lock_key, is_locked, locked_at, updated_at, message)
            VALUES ('branch_sync', 0, ?, ?, '分店庫存同步中 (增量無縫更新，可正常查詢)')
            ON CONFLICT(lock_key) DO UPDATE SET
                is_locked = 0,
                locked_at = excluded.locked_at,
                updated_at = excluded.updated_at,
                message = excluded.message;
            """,
            [now_str, now_str]
        )
        # 確保價格日誌表及樓層欄位存在
        try:
            self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS house_price_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    case_sid INTEGER NOT NULL,
                    branch_id TEXT NOT NULL,
                    branch_name TEXT,
                    case_name TEXT,
                    county TEXT,
                    district TEXT,
                    address TEXT,
                    community_name TEXT,
                    reg_area REAL,
                    from_floor INTEGER,
                    to_floor INTEGER,
                    up_floor INTEGER,
                    cover TEXT,
                    old_price REAL NOT NULL,
                    new_price REAL NOT NULL,
                    price_diff REAL NOT NULL,
                    percent_change REAL,
                    changed_at TEXT NOT NULL
                );
                """
            )
            for col in ["from_floor INTEGER", "to_floor INTEGER", "up_floor INTEGER"]:
                try:
                    self.db.execute(f"ALTER TABLE house_price_logs ADD COLUMN {col};")
                except Exception:
                    pass
        except Exception as e:
            print(f"[Warn] 初始化 house_price_logs 失敗: {e}")

        # 確保下架歷史日誌表存在
        try:
            self.db.execute(
                """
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
                    price REAL,
                    relisted_price REAL,
                    reg_area REAL,
                    from_floor INTEGER,
                    to_floor INTEGER,
                    up_floor INTEGER,
                    cover TEXT,
                    offline_at TEXT NOT NULL,
                    relisted_at TEXT,
                    relisted_case_sid INTEGER,
                    relist_type TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            # 自動補齊舊表缺少的新欄位
            cols_info = self.db.execute("PRAGMA table_info(house_offline_logs);")
            existing_cols = {c.get("name") for c in cols_info}
            if "relisted_case_sid" not in existing_cols:
                self.db.execute("ALTER TABLE house_offline_logs ADD COLUMN relisted_case_sid INTEGER;")
            if "relist_type" not in existing_cols:
                self.db.execute("ALTER TABLE house_offline_logs ADD COLUMN relist_type TEXT;")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_offline_case_sid ON house_offline_logs (case_sid);")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_offline_at ON house_offline_logs (offline_at);")
        except Exception as e:
            print(f"[Warn] 初始化 house_offline_logs 失敗: {e}")

        print(f"🔄 [Sync] 已記錄同步開始時間 @ {now_str} (維持無鎖狀態，允許即時查詢)")

    def release_sync_lock(self, total_active_count: int = 0):
        """解除/更新分店同步完成記錄（順便記錄總在庫筆數供前端輕量讀取）"""
        now_str = get_tw_now_str()
        msg = f"分店庫存同步完成|{total_active_count}" if total_active_count > 0 else "分店庫存同步完成"
        try:
            self.db.execute(
                """
                UPDATE system_locks 
                SET is_locked = 0, updated_at = ?, message = ?
                WHERE lock_key = 'branch_sync';
                """,
                [now_str, msg]
            )
            print(f"✅ [Sync] 同步任務結束 @ {now_str}")
        except Exception as e:
            print(f"[Error] 更新系統鎖定狀態失敗: {e}")

    def fetch_shop_info(self, branch_id: str) -> dict:
        url = f"{self.BASE_DOMAIN}/api/v1/shop/base"
        try:
            res = requests.get(url, params={"index": branch_id}, headers=self.HEADERS, timeout=10)
            res.raise_for_status()
            data = res.json().get("data", {})
            return {
                "branch_id": branch_id,
                "name": f"{data.get('headName', '')} {data.get('shopName', '')}".strip() or branch_id,
                "brand": data.get("headName", ""),
                "company_name": data.get("companyName", ""),
                "county": data.get("county", ""),
                "district": data.get("district", ""),
                "address": data.get("address", ""),
                "phone": data.get("phone", ""),
            }
        except Exception as e:
            print(f"[Warn] 無法取得分店 {branch_id} 基本資料: {e}")
            return {
                "branch_id": branch_id,
                "name": branch_id,
                "brand": "",
                "company_name": "",
                "county": "",
                "district": "",
                "address": "",
                "phone": ""
            }

    def fetch_branch_inventory(self, branch_id: str) -> list:
        url = f"{self.BASE_DOMAIN}/api/v1/house/caselist"
        all_houses = []
        page = 1
        page_size = 100

        while True:
            params = {
                "shop": branch_id,
                "pg": page,
                "ps": page_size,
                "pinType": 0,
                "isAddRoom": "true"
            }
            items = []
            total_pages = 1
            total_item_count = 0
            for attempt in range(1, 4):
                try:
                    res = requests.get(url, params=params, headers=self.HEADERS, timeout=15)
                    res.raise_for_status()
                    data = res.json().get("data", {})
                    items = data.get("list", [])
                    pa = data.get("pa", {})
                    total_pages = pa.get("totalPageCount", 1)
                    total_item_count = pa.get("totalItemCount", 0)
                    break
                except Exception as e:
                    if attempt < 3:
                        print(f"  [分店 {branch_id}] 第 {page} 頁拉取逾時/失敗 ({e})，進行第 {attempt+1} 次重試...")
                        time.sleep(1.5)
                    else:
                        print(f"  [分店 {branch_id}] 第 {page} 頁重試 3 次皆失敗 ({e})，跳過此頁。")

            if not items:
                break

            all_houses.extend(items)
            print(f"  [分店 {branch_id}] 第 {page}/{total_pages} 頁，累積拉取 {len(all_houses)}/{total_item_count} 筆")

            if page >= total_pages:
                break
            page += 1
            time.sleep(0.3)

        return all_houses

    def verify_case_is_offline(self, case_sid: int) -> bool:
        """
        二階段官網終極核實 (Double-Check)：
        直接查詢 https://buy.yungching.com.tw/house/{case_sid}
        回傳 True 表示真下架 (404 或 頁面包含結案/下架提示)；
        回傳 False 表示假警報 (網頁存在且正常在售，或非 404 狀態/連線異常，維持 ONLINE)
        """
        url = f"https://buy.yungching.com.tw/house/{case_sid}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
            "Referer": "https://buy.yungching.com.tw/",
        }
        try:
            res = requests.get(url, headers=headers, timeout=10, allow_redirects=True)
            if res.status_code == 404:
                return True
            text = res.text
            offline_keywords = ["此物件已結案", "此物件已下架", "此物件已售出", "找不到此物件", "物件已下架", "物件不存在"]
            if any(kw in text for kw in offline_keywords):
                return True
            if res.status_code == 200:
                return False
            # 若為 403 / 429 / 500 等其他非 200 且非 404 的狀態碼，保守起見不判定為下架
            print(f"    [Warn] 二次核實物件 {case_sid} 回傳狀態碼 ({res.status_code})，保守起見暫不判定下架")
            return False
        except Exception as e:
            print(f"    [Warn] 二次核實物件 {case_sid} 連線失敗 ({e})，安全起見暫不判定下架")
            return False

    def sync_branch(self, branch_cfg: dict):
        branch_id = branch_cfg["branch_id"]
        now_str = get_tw_now_str()
        print(f"\n================ 開始同步分店: {branch_cfg.get('name', branch_id)} ({branch_id}) ================")

        # 1. 取得並更新分店基本資訊
        info = self.fetch_shop_info(branch_id)
        branch_name = branch_cfg.get("name") or info.get("name") or branch_id
        self.db.execute(
            """
            INSERT INTO branches (branch_id, name, brand, company_name, county, district, address, phone, enabled, last_synced_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(branch_id) DO UPDATE SET
                name=excluded.name,
                brand=excluded.brand,
                company_name=excluded.company_name,
                county=excluded.county,
                district=excluded.district,
                address=excluded.address,
                phone=excluded.phone,
                last_synced_at=excluded.last_synced_at;
            """,
            [branch_id, branch_name, info["brand"], info["company_name"], info["county"], info["district"], info["address"], info["phone"], now_str]
        )

        # 2. 爬取該分店所有最新庫存
        items = self.fetch_branch_inventory(branch_id)
        if not items:
            print(f"  [分店 {branch_id}] 無在售物件資料 (或網路取得為空，跳過下架更新以防誤刪)。")
            return 0

        # 3. 取得目前該分店在資料庫中的所有物件快照 (Per-branch 範圍)
        db_rows = self.db.execute(
            "SELECT * FROM yungching_houses WHERE branch_id = ?;",
            [branch_id]
        )
        db_map = {int(r["case_sid"]): r for r in db_rows if r.get("case_sid") is not None}

        # 4. 比對與分類
        to_insert_stmts = []
        to_update_stmts = []
        price_log_stmts = []
        relisted_log_stmts = []
        offline_log_stmts = []
        incoming_sids = set()
        unchanged_count = 0

        insert_sql = """
            INSERT INTO yungching_houses (
                case_sid, branch_id, case_key, show_case_no, case_name, case_type, purpose,
                county, district, address, community_id, community_name, price, last_price,
                reg_area, main_area, land_area, from_floor, to_floor, up_floor,
                room, living_room, bath_room, parking, build_age, case_feature, cover,
                is_exclusive, is_discount, tag, status, online_at, offline_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, 'ONLINE', ?, NULL, ?
            ) ON CONFLICT(case_sid) DO UPDATE SET
                branch_id=excluded.branch_id,
                case_key=excluded.case_key,
                show_case_no=excluded.show_case_no,
                case_name=excluded.case_name,
                case_type=excluded.case_type,
                purpose=excluded.purpose,
                county=excluded.county,
                district=excluded.district,
                address=excluded.address,
                community_id=excluded.community_id,
                community_name=excluded.community_name,
                price=excluded.price,
                last_price=excluded.last_price,
                reg_area=excluded.reg_area,
                main_area=excluded.main_area,
                land_area=excluded.land_area,
                from_floor=excluded.from_floor,
                to_floor=excluded.to_floor,
                up_floor=excluded.up_floor,
                room=excluded.room,
                living_room=excluded.living_room,
                bath_room=excluded.bath_room,
                parking=excluded.parking,
                build_age=excluded.build_age,
                case_feature=excluded.case_feature,
                cover=excluded.cover,
                is_exclusive=excluded.is_exclusive,
                is_discount=excluded.is_discount,
                tag=excluded.tag,
                status='ONLINE',
                online_at=excluded.online_at,
                offline_at=NULL,
                updated_at=excluded.updated_at;
        """

        update_sql = """
            UPDATE yungching_houses SET
                case_key = ?, show_case_no = ?, case_name = ?, case_type = ?, purpose = ?,
                county = ?, district = ?, address = ?, community_id = ?, community_name = ?,
                price = ?, last_price = ?, reg_area = ?, main_area = ?, land_area = ?,
                from_floor = ?, to_floor = ?, up_floor = ?,
                room = ?, living_room = ?, bath_room = ?, parking = ?, build_age = ?,
                case_feature = ?, cover = ?, is_exclusive = ?, is_discount = ?, tag = ?,
                status = 'ONLINE', offline_at = NULL, updated_at = ?
            WHERE case_sid = ?;
        """

        price_log_sql = """
            INSERT INTO house_price_logs (
                case_sid, branch_id, branch_name, case_name, county, district, address,
                community_name, reg_area, from_floor, to_floor, up_floor, cover,
                old_price, new_price, price_diff, percent_change, changed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """

        relist_log_sql = """
            UPDATE house_offline_logs 
            SET relisted_at = ?, relisted_price = ?, relisted_case_sid = ?, relist_type = ?
            WHERE case_sid = ? AND relisted_at IS NULL;
        """

        relist_log_by_id_sql = """
            UPDATE house_offline_logs 
            SET relisted_at = ?, relisted_price = ?, relisted_case_sid = ?, relist_type = 'NEW_SID'
            WHERE id = ? AND relisted_at IS NULL;
        """

        offline_log_sql = """
            INSERT INTO house_offline_logs (
                case_sid, branch_id, branch_name, case_name, county, district, address,
                community_name, price, relisted_price, reg_area, from_floor, to_floor, up_floor,
                cover, offline_at, relisted_at, relisted_case_sid, relist_type, created_at
            )
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM house_offline_logs WHERE case_sid = ? AND relisted_at IS NULL
            );
        """

        newly_inserted_cases = []

        for h in items:
            case_sid = int(h.get("caseSId"))
            incoming_sids.add(case_sid)

            raw_addr = normalize_taiwan_address((h.get("address") or "").strip())
            county, district, _ = parse_taiwan_address(raw_addr)

            pin = h.get("pinInfo") or {}
            fl = h.get("floorInfo") or {}
            pat = h.get("patternInfo") or {}
            comm = h.get("communityInfo") or {}
            lbl = h.get("labelsInfo") or {}

            price_val = float(h.get("price", 0)) if h.get("price") is not None else 0.0
            last_price_val = float(h.get("lastPrice", 0)) if h.get("lastPrice") is not None else 0.0
            reg_area_val = float(pin.get("regArea", 0)) if pin.get("regArea") is not None else 0.0
            main_area_val = float(pin.get("mainArea", 0)) if pin.get("mainArea") is not None else 0.0
            land_area_val = float(pin.get("landArea", 0)) if pin.get("landArea") is not None else 0.0
            from_floor_val = fl.get("fromFloor")
            to_floor_val = fl.get("toFloor")
            up_floor_val = fl.get("upFloor")
            room_val = pat.get("room")
            living_val = pat.get("livingRoom")
            bath_val = pat.get("bathRoom")
            age_val = float(h.get("buildAge", 0)) if h.get("buildAge") is not None else 0.0
            parking_val = (h.get("parking") or "").strip()
            case_name_val = (h.get("caseName") or "").strip()
            case_type_val = (h.get("caseTypeName") or "").strip()
            purpose_val = (h.get("purposeName") or "").strip()
            comm_name_val = (comm.get("communityName") or "").strip()
            comm_id_val = comm.get("communityId")
            cover_val = (h.get("cover") or "").strip()
            feature_val = (h.get("caseFeature") or "").strip()
            show_case_no_val = (h.get("showCaseNo") or "").strip()
            case_key_val = (h.get("caseKey") or "").strip()
            exclusive_val = 1 if lbl.get("isExclusive") else 0
            discount_val = 1 if h.get("isDiscount") else 0
            tag_val = json.dumps(h.get("tag", []), ensure_ascii=False)

            if case_sid not in db_map:
                # 新增上架
                to_insert_stmts.append((insert_sql, [
                    case_sid, branch_id, case_key_val, show_case_no_val, case_name_val, case_type_val, purpose_val,
                    county, district, raw_addr, comm_id_val, comm_name_val, price_val, last_price_val,
                    reg_area_val, main_area_val, land_area_val, from_floor_val, to_floor_val, up_floor_val,
                    room_val, living_val, bath_val, parking_val, age_val, feature_val, cover_val,
                    exclusive_val, discount_val, tag_val, now_str, now_str
                ]))
                newly_inserted_cases.append({
                    "case_sid": case_sid,
                    "branch_id": branch_id,
                    "case_name": case_name_val,
                    "county": county,
                    "district": district,
                    "address": raw_addr,
                    "community_name": comm_name_val,
                    "price": price_val,
                    "reg_area": reg_area_val,
                    "from_floor": from_floor_val,
                    "to_floor": to_floor_val,
                    "up_floor": up_floor_val,
                })
            else:
                existing = db_map[case_sid]

                # 判斷是否有任何欄位資料更動
                is_diff = False
                old_price = round(float(existing.get("price") or 0.0), 2)
                cur_price = round(price_val, 2)
                if old_price != cur_price:
                    is_diff = True
                elif round(float(existing.get("reg_area") or 0.0), 2) != round(reg_area_val, 2):
                    is_diff = True
                elif round(float(existing.get("main_area") or 0.0), 2) != round(main_area_val, 2):
                    is_diff = True
                elif round(float(existing.get("land_area") or 0.0), 2) != round(land_area_val, 2):
                    is_diff = True
                elif int(existing.get("from_floor") or 0) != int(from_floor_val or 0):
                    is_diff = True
                elif int(existing.get("to_floor") or 0) != int(to_floor_val or 0):
                    is_diff = True
                elif int(existing.get("up_floor") or 0) != int(up_floor_val or 0):
                    is_diff = True
                elif round(float(existing.get("room") or 0.0), 1) != round(float(room_val or 0.0), 1):
                    is_diff = True
                elif round(float(existing.get("living_room") or 0.0), 1) != round(float(living_val or 0.0), 1):
                    is_diff = True
                elif round(float(existing.get("bath_room") or 0.0), 1) != round(float(bath_val or 0.0), 1):
                    is_diff = True
                elif round(float(existing.get("build_age") or 0.0), 2) != round(age_val, 2):
                    is_diff = True
                elif (existing.get("case_name") or "").strip() != case_name_val:
                    is_diff = True
                elif (existing.get("address") or "").strip() != raw_addr:
                    is_diff = True
                elif (existing.get("community_name") or "").strip() != comm_name_val:
                    is_diff = True
                elif (existing.get("parking") or "").strip() != parking_val:
                    is_diff = True
                elif (existing.get("case_type") or "").strip() != case_type_val:
                    is_diff = True
                elif (existing.get("cover") or "").strip() != cover_val:
                    is_diff = True
                elif (existing.get("case_feature") or "").strip() != feature_val:
                    is_diff = True
                elif (existing.get("status") or "") != "ONLINE":
                    is_diff = True

                if is_diff:
                    # 資料有變 -> 整行更新覆蓋
                    to_update_stmts.append((update_sql, [
                        case_key_val, show_case_no_val, case_name_val, case_type_val, purpose_val,
                        county, district, raw_addr, comm_id_val, comm_name_val,
                        price_val, last_price_val, reg_area_val, main_area_val, land_area_val,
                        from_floor_val, to_floor_val, up_floor_val,
                        room_val, living_val, bath_val, parking_val, age_val,
                        feature_val, cover_val, exclusive_val, discount_val, tag_val,
                        now_str, case_sid
                    ]))

                    # 若原為下架狀態，現重新在售 -> 標記下架日誌為重新上架 (原案號復活)
                    if (existing.get("status") or "") == "OFFLINE":
                        relisted_log_stmts.append((relist_log_sql, [now_str, price_val, case_sid, "SAME_SID", case_sid]))

                    # 若開價有變動 -> 記錄至價格歷史日誌表
                    if old_price > 0 and cur_price > 0 and abs(old_price - cur_price) >= 0.01:
                        p_diff = round(cur_price - old_price, 2)
                        p_pct = round((p_diff / old_price) * 100, 2)
                        price_log_stmts.append((price_log_sql, [
                            case_sid, branch_id, branch_name, case_name_val,
                            county, district, raw_addr, comm_name_val,
                            reg_area_val, from_floor_val, to_floor_val, up_floor_val, cover_val,
                            old_price, cur_price,
                            p_diff, p_pct, now_str
                        ]))
                else:
                    unchanged_count += 1

        # 5. 判定本次下架名單 (DB 有且為 ONLINE，但本次爬取未出現 -> 啟動二階段官網終極核實)
        to_deactivate_stmts = []
        newly_offlined_items = []
        deactivate_sql = "UPDATE yungching_houses SET status = 'OFFLINE', offline_at = ? WHERE case_sid = ?;"
        for sid, ex in db_map.items():
            if sid not in incoming_sids:
                if (ex.get("status") or "") != "OFFLINE":
                    # 二階段官網終極核實：先發輕量請求確認該物件是否在官網真下架
                    name_snippet = (ex.get('case_name') or '')[:18]
                    print(f"  🔍 [核實] 案號 {sid} ({name_snippet}) 列表中未出現，執行官網頁面真下架查證...")
                    is_really_offline = self.verify_case_is_offline(sid)
                    if is_really_offline:
                        print(f"    ❌ 確認已成交結案/下架: {sid}")
                        to_deactivate_stmts.append((deactivate_sql, [now_str, sid]))
                        newly_offlined_items.append({
                            "case_sid": sid,
                            "branch_id": branch_id,
                            "branch_name": branch_name,
                            "case_name": (ex.get("case_name") or "").strip(),
                            "county": (ex.get("county") or "").strip(),
                            "district": (ex.get("district") or "").strip(),
                            "address": normalize_taiwan_address((ex.get("address") or "").strip()),
                            "community_name": (ex.get("community_name") or "").strip(),
                            "price": ex.get("price") or 0.0,
                            "reg_area": ex.get("reg_area") or 0.0,
                            "from_floor": ex.get("from_floor"),
                            "to_floor": ex.get("to_floor"),
                            "up_floor": ex.get("up_floor"),
                            "cover": ex.get("cover") or "",
                            "relisted_at": None,
                            "relisted_price": None,
                            "relisted_case_sid": None,
                            "relist_type": None,
                        })
                    else:
                        print(f"    🟢 官網查核仍正常在售 (分頁飄移假警報，維持 ONLINE): {sid}")

        # 5.5 跨案號「換案號重新上架」比對 (針對新上架物件比對本次下架與歷史未重新上架紀錄)
        def _is_same_relisted_property(new_item, off_item) -> bool:
            t1 = (new_item.get("case_name") or "").strip()
            t2 = (off_item.get("case_name") or "").strip()
            if not t1 or t1 != t2:
                return False

            same_branch = (new_item.get("branch_id") or "") == (off_item.get("branch_id") or "")
            c1 = (new_item.get("county") or "").replace("臺", "台").strip()
            c2 = (off_item.get("county") or "").replace("臺", "台").strip()
            d1 = (new_item.get("district") or "").strip()
            d2 = (off_item.get("district") or "").strip()
            if not same_branch and not (c1 and c2 and c1 == c2 and d1 == d2):
                return False

            a1 = normalize_taiwan_address((new_item.get("address") or "").strip()).replace("臺", "台")
            a2 = normalize_taiwan_address((off_item.get("address") or "").strip()).replace("臺", "台")
            cm1 = (new_item.get("community_name") or "").strip()
            cm2 = (off_item.get("community_name") or "").strip()
            loc_match = bool((a1 and a2 and a1 == a2) or (cm1 and cm2 and cm1 == cm2))
            if not loc_match:
                return False

            if (
                int(new_item.get("from_floor") or 0) != int(off_item.get("from_floor") or 0)
                or int(new_item.get("to_floor") or 0) != int(off_item.get("to_floor") or 0)
                or int(new_item.get("up_floor") or 0) != int(off_item.get("up_floor") or 0)
            ):
                return False

            area1 = float(new_item.get("reg_area") or 0.0)
            area2 = float(off_item.get("reg_area") or 0.0)
            if abs(area1 - area2) > 0.1:
                return False
            return True

        if newly_inserted_cases:
            # 先比對本次同步剛下架的物件 (同分店同秒換案號重上)
            for nc in newly_inserted_cases:
                matched_in_batch = False
                for off_it in newly_offlined_items:
                    if off_it["relisted_at"] is None and _is_same_relisted_property(nc, off_it):
                        off_it["relisted_at"] = now_str
                        off_it["relisted_price"] = nc["price"]
                        off_it["relisted_case_sid"] = nc["case_sid"]
                        off_it["relist_type"] = "NEW_SID"
                        matched_in_batch = True
                        print(f"  🔄 [換案重上] 舊案 {off_it['case_sid']} ➔ 新案 {nc['case_sid']} ({nc['case_name'][:18]})")
                        break
                if matched_in_batch:
                    continue

            # 再比對資料庫中尚未重新上架的歷史下架紀錄
            try:
                pending_off_rows = self.db.execute(
                    "SELECT * FROM house_offline_logs WHERE relisted_at IS NULL;"
                )
            except Exception as e:
                print(f"[Warn] 查詢待比對下架日誌失敗: {e}")
                pending_off_rows = []

            matched_log_ids = set()
            for nc in newly_inserted_cases:
                for off_row in pending_off_rows:
                    oid = off_row.get("id")
                    if oid in matched_log_ids:
                        continue
                    if _is_same_relisted_property(nc, off_row):
                        matched_log_ids.add(oid)
                        relisted_log_stmts.append((
                            relist_log_by_id_sql,
                            [now_str, nc["price"], nc["case_sid"], oid]
                        ))
                        print(f"  🔄 [換案重上] 舊案 {off_row.get('case_sid')} ➔ 新案 {nc['case_sid']} ({nc['case_name'][:18]})")
                        break

        for off_it in newly_offlined_items:
            offline_log_stmts.append((offline_log_sql, [
                off_it["case_sid"], off_it["branch_id"], off_it["branch_name"], off_it["case_name"],
                off_it["county"], off_it["district"], off_it["address"],
                off_it["community_name"], off_it["price"], off_it["relisted_price"],
                off_it["reg_area"], off_it["from_floor"], off_it["to_floor"], off_it["up_floor"],
                off_it["cover"], now_str, off_it["relisted_at"], off_it["relisted_case_sid"], off_it["relist_type"], now_str,
                off_it["case_sid"]
            ]))

        # 6. 批次提交變更至 Turso (分段 batch 寫入)
        all_batch = to_insert_stmts + to_update_stmts + to_deactivate_stmts + price_log_stmts + relisted_log_stmts + offline_log_stmts
        if all_batch:
            print(f"  ⚡ [分店 {branch_id}] 執行差分更新：新上架 {len(to_insert_stmts)} 筆，欄位更動 {len(to_update_stmts)} 筆 (其中改價 {len(price_log_stmts)} 筆, 重新上架 {len(relisted_log_stmts)} 筆)，下架 {len(to_deactivate_stmts)} 筆...")
            chunk_size = 50
            for i in range(0, len(all_batch), chunk_size):
                self.db.batch(all_batch[i:i + chunk_size])
        else:
            print(f"  ✨ [分店 {branch_id}] 全數資料皆為最新，無須寫入資料庫。")

        print(f"✅ 分店 {branch_id} 同步完成！在庫: {len(incoming_sids)} 筆 (無變動 {unchanged_count} 筆)")
        return len(incoming_sids)

    def run(self, branches_file="branches.json"):
        cfg_path = os.path.join(os.path.dirname(__file__), branches_file)
        if not os.path.exists(cfg_path):
            raise FileNotFoundError(f"找不到分店設定檔: {cfg_path}")

        with open(cfg_path, "r", encoding="utf-8") as f:
            branches = json.load(f)

        enabled_branches = [b for b in branches if b.get("enabled", True)]
        print(f"載入 {len(branches)} 家分店設定，其中 {len(enabled_branches)} 家啟用同步...")

        # 1. 記錄同步狀態 (增量無鎖)
        self.acquire_sync_lock()

        total_active_count = 0
        try:
            for b in enabled_branches:
                count = self.sync_branch(b)
                total_active_count += (count or 0)

            print(f"\n🎉 所有分店同步作業完成！目前永慶分店在庫總物件數: {total_active_count}")

        finally:
            # 2. 標記同步結束
            self.release_sync_lock(total_active_count)

        # 3. 自動觸發定期資料清理 (保留最近 3 天比對與快照紀錄)
        try:
            from cleanup_task import run_cleanup
            run_cleanup(retention_days=3, db_client=self.db)
        except Exception as e:
            print(f"[Warn] 觸發資料清理失敗: {e}")

if __name__ == "__main__":
    db = TursoClient()
    syncer = YungchingBranchSyncer(db)
    syncer.run()
