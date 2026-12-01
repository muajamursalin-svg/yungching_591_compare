from __future__ import annotations
import re
import json
import time
import requests
import urllib.request
import ssl
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional, Tuple
from turso_client import TursoClient, diff_sync_shop_snapshot
from address_utils import normalize_road_name, normalize_taiwan_address

TAIWAN_TZ = timezone(timedelta(hours=8))

def get_tw_now_str() -> str:
    return datetime.now(TAIWAN_TZ).strftime("%Y-%m-%d %H:%M:%S")

class T591ShopCrawler:
    BASE_URL = "https://bff-house.591.com.tw/v2/web/shop/house/list"
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Referer": "https://www.591.com.tw/",
        "Accept": "application/json, text/plain, */*",
    }

    def __init__(self, db_client: Optional[TursoClient] = None):
        self.db = db_client or TursoClient()

    @staticmethod
    def extract_shop_id(input_str: str) -> str:
        """從使用者輸入的網址或字串提取 591 店鋪 ID (如 broker12017 -> 12017)"""
        match = re.search(r'broker(\d+)', input_str)
        if match:
            return match.group(1)
        digit_match = re.search(r'(\d+)', input_str)
        if digit_match:
            return digit_match.group(1)
        raise ValueError(f"無法解析 591 店鋪 ID: {input_str}")

    @staticmethod
    def parse_price(price_str: str) -> float:
        """將 '2,480萬元' 或 '2500萬' 轉換為浮點數 2480.0"""
        if not price_str:
            return 0.0
        cleaned = price_str.replace(",", "").replace("萬元", "").replace("萬", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return 0.0

    @staticmethod
    def fetch_land_section(hid: str) -> str:
        """
        針對 591 土地案件，店鋪列表 API 缺失段名欄位時，向 591 內部詳細頁底層結構化資料再次查詢
        嚴格由底層結構化資料 (Schema.org / Nuxt 地段欄位) 獲取段名，絕對不能從標題猜測判斷
        """
        if not hid:
            return ""
        url = f"https://sale.591.com.tw/home/house/detail/2/{hid}.html"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        try:
            req = urllib.request.Request(url, headers=headers)
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(req, context=ctx, timeout=5) as resp:
                chunk = resp.read(35000).decode("utf-8", errors="ignore")
                # 1. 優先從 Schema.org streetAddress 結構化欄位萃取段名
                m = re.search(r'"streetAddress":\s*"([^"]+)"', chunk)
                if m:
                    s = m.group(1).replace('臺', '台').strip()
                    sec_m = re.search(r'([\u4e00-\u9fa50-9一二三四五六七八九十]+段)', s)
                    if sec_m:
                        return sec_m.group(1).strip()
                # 2. 次選從內嵌資料之地段屬性取得
                m_sec = re.search(r'"name":\s*"(?:地段|段名)",\s*"value":\s*"([^"]+)"', chunk)
                if m_sec:
                    sec = m_sec.group(1).strip()
                    return sec if sec.endswith("段") else f"{sec}段"
                # 3. 備選 segment 屬性標籤
                m_seg = re.search(r'segment="([^"]+)"', chunk)
                if m_seg:
                    seg = m_seg.group(1).strip()
                    return seg if seg.endswith("段") else f"{seg}段"
        except Exception as e:
            print(f"[Warn] 查詢 591 土地案件 {hid} 內部段名失敗: {e}")
        return ""

    def fetch_all_houses(self, shop_id: str) -> List[Dict[str, Any]]:
        all_houses = []
        seen_ids = set()
        first_row = 0
        agent_name = ""
        expected_total = 0
        self.last_crawl_complete = True

        while True:
            params = {
                "module": "shop",
                "action": "house",
                "respType": "json",
                "shop_id": shop_id,
                "type": "2", # 2: 出售
                "firstRow": first_row,
                "device": "pc",
                "timestamp": int(time.time() * 1000)
            }
            data = None
            for attempt in range(1, 4):
                try:
                    res = requests.get(self.BASE_URL, params=params, headers=self.HEADERS, timeout=15)
                    res.raise_for_status()
                    data = res.json()
                    break
                except Exception as e:
                    print(f"  [!] 591 抓取 firstRow={first_row} 異常 (嘗試 {attempt}/3): {e}")
                    if attempt < 3:
                        time.sleep(1.2 * attempt)

            if data is None:
                self.last_crawl_complete = False
                break

            if not expected_total:
                raw_tot = data.get("records") or data.get("total") or 0
                try:
                    expected_total = int(str(raw_tot).replace(",", ""))
                except (TypeError, ValueError):
                    expected_total = 0

            items = data.get("data", [])
            if not items:
                break

            for it in items:
                hid = str(it.get("id") or it.get("houseid") or "")
                if hid and hid in seen_ids:
                    continue
                if hid:
                    seen_ids.add(hid)
                all_houses.append(it)

            if not agent_name and items:
                agent_name = items[0].get("linkman", "")

            print(f"  [591 店鋪 {shop_id}] 已抓取 {len(all_houses)} 筆物件...")
            first_row += len(items)
            time.sleep(0.3)

        if expected_total > 0 and len(all_houses) < expected_total * 0.8:
            print(f"  [Warn] 591 預期 {expected_total} 筆，實際僅抓取 {len(all_houses)} 筆，標記為不完整抓取。")
            self.last_crawl_complete = False

        # 針對土地物件 (shape == 0 或 kind_name == '土地')，若 street_name 缺失段名，統一透過輕量查詢內部結構化資料補齊
        land_items = [
            h for h in all_houses 
            if (int(h.get("shape") or 0) == 0 or h.get("kind_name") == "土地")
            and not (h.get("street_name") and "段" in str(h.get("street_name")))
        ]
        if land_items:
            print(f"  [591 土地段名補齊] 偵測到 {len(land_items)} 筆土地物件，從底層結構化資料獲取段名...")
            from concurrent.futures import ThreadPoolExecutor
            def _enrich_land(h_dict):
                hid = str(h_dict.get("id") or h_dict.get("houseid"))
                sec = T591ShopCrawler.fetch_land_section(hid)
                if sec:
                    h_dict["street_name"] = sec
            with ThreadPoolExecutor(max_workers=min(5, len(land_items))) as executor:
                list(executor.map(_enrich_land, land_items))

        return all_houses

    def save_to_turso(self, shop_id: str, houses: List[Dict[str, Any]]):
        now_str = get_tw_now_str()
        agent_name = houses[0].get("linkman", "") if houses else ""
        shop_title = houses[0].get("nick_name", "") if houses else ""

        # 更新店鋪資訊
        self.db.execute(
            """
            INSERT INTO t591_shops (shop_id, agent_name, shop_title, sale_count, last_checked_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(shop_id) DO UPDATE SET
                agent_name=excluded.agent_name,
                shop_title=excluded.shop_title,
                sale_count=excluded.sale_count,
                last_checked_at=excluded.last_checked_at;
            """,
            [shop_id, agent_name, shop_title, len(houses), now_str]
        )

        # 批次更新物件快照
        batch_stmts = []
        upsert_sql = """
            INSERT INTO t591_houses (
                house_id, shop_id, title, price, price_str, per_area_price,
                reg_area, main_area, ground_area, floor, all_floor, room, layout,
                county, district, street, community_name, kind_name, shape, house_age, cover, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(house_id) DO UPDATE SET
                shop_id=excluded.shop_id,
                title=excluded.title,
                price=excluded.price,
                price_str=excluded.price_str,
                per_area_price=excluded.per_area_price,
                reg_area=excluded.reg_area,
                main_area=excluded.main_area,
                ground_area=excluded.ground_area,
                floor=excluded.floor,
                all_floor=excluded.all_floor,
                room=excluded.room,
                layout=excluded.layout,
                county=excluded.county,
                district=excluded.district,
                street=excluded.street,
                community_name=excluded.community_name,
                kind_name=excluded.kind_name,
                shape=excluded.shape,
                house_age=excluded.house_age,
                cover=excluded.cover,
                updated_at=excluded.updated_at;
        """

        # 1.5 僅在有成功獲取到物件時進行差分同步，避免抓取異常時誤刪
        if not houses:
            print(f"[Warn] 591 本次未抓取到物件，保留現有快照不作刪除。")
            return

        incoming_items = []
        compare_cols = ["title", "price", "reg_area", "floor", "all_floor", "room", "county", "district", "street", "community_name"]
        for h in houses:
            hid = str(h.get("id"))
            p_val = self.parse_price(h.get("price", ""))

            per_area_str = h.get("perarea_str", "")
            per_val = 0.0
            per_m = re.search(r'([\d.]+)', per_area_str)
            if per_m:
                try:
                    per_val = float(per_m.group(1))
                except ValueError:
                    pass

            fl, to_fl, allfl = T591ShopCrawler.parse_floor_range(h)
            room = int(h.get("room")) if str(h.get("room", "")).isdigit() else 0
            shape = int(h.get("shape")) if str(h.get("shape", "")).isdigit() else 0

            # 屋齡
            raw_age = str(h.get("houseage", "")).strip()
            age_val = float(raw_age) if raw_age.replace(".", "").isdigit() else 0.0

            title_val = h.get("fulladdress") or h.get("address") or ""
            reg_area_val = float(h.get("area") or 0.0)
            county_val = h.get("regionname") or ""
            district_val = h.get("sectionname") or ""
            street_val = normalize_road_name(h.get("street_name") or "")
            comm_val = re.sub(r'<[^>]+>', '', h.get("cases_name") or "").strip()
            cover_val = h.get("cover") or ""

            params = [
                hid,
                shop_id,
                title_val,
                p_val,
                h.get("price") or "",
                per_val,
                reg_area_val,
                float(h.get("mainarea") or 0.0),
                float(h.get("groundarea") or 0.0),
                fl,
                allfl,
                room,
                h.get("layout") or "",
                county_val,
                district_val,
                street_val,
                comm_val,
                h.get("kind_name") or "",
                shape,
                age_val,
                cover_val,
                now_str
            ]
            cmp_dict = {
                "title": title_val,
                "price": p_val,
                "reg_area": reg_area_val,
                "floor": fl,
                "all_floor": allfl,
                "room": room,
                "county": county_val,
                "district": district_val,
                "street": street_val,
                "community_name": comm_val,
                "cover": cover_val,
            }
            incoming_items.append((hid, params, cmp_dict))

        diff_sync_shop_snapshot(
            db_client=self.db,
            table_name="t591_houses",
            shop_col="shop_id",
            shop_val=shop_id,
            incoming_items=incoming_items,
            upsert_sql=upsert_sql,
            compare_cols=compare_cols,
            allow_delete=getattr(self, "last_crawl_complete", True),
        )

    @staticmethod
    def parse_floor_range(h: Dict[str, Any]):
        """解析 591 樓層與樓中樓區間 (floor, floor2, floorInfo, allfloor) -> (fl, to_fl, allfl)"""
        fl = int(h.get("floor")) if str(h.get("floor", "")).isdigit() else 0
        to_fl = int(h.get("floor2")) if str(h.get("floor2", "")).strip().isdigit() else 0
        allfl = int(h.get("allfloor")) if str(h.get("allfloor", "")).isdigit() else 0
        floor_info = str(h.get("floorInfo") or "")
        if floor_info:
            f_range_m = re.search(r'(\d+)\s*[-~～]\s*(\d+)', floor_info)
            if f_range_m:
                if fl == 0:
                    fl = int(f_range_m.group(1))
                if to_fl == 0:
                    to_fl = int(f_range_m.group(2))
        if to_fl <= fl:
            to_fl = 0
        return fl, to_fl, allfl

    @staticmethod
    def to_standard_houses(houses: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        將 591 原始案件資料轉換為跨平台通用 StandardHouse 規格
        """
        standard_list = []
        for h in houses:
            hid = str(h.get("id"))
            p_val = T591ShopCrawler.parse_price(h.get("price", ""))
            fl, to_fl, allfl = T591ShopCrawler.parse_floor_range(h)
            room = int(h.get("room")) if str(h.get("room", "")).isdigit() else 0
            raw_age = str(h.get("houseage", "")).strip()
            age_val = float(raw_age) if raw_age.replace(".", "").isdigit() else 0.0

            # 若為透天或整棟，樓層標記為 99
            kind = h.get("kind_name") or ""
            shape = int(h.get("shape") or 0)
            if shape in [3, 4] or any(k in kind for k in ["透天", "別墅", "整棟"]):
                if fl in [0, 1, 99]:
                    fl = 99

            # 判斷是否為土地 (依 591 底層 API 結構化欄位判斷：shape == 0 或 kind_name == '土地')
            # 若 shape in [1, 2, 3, 4, 8] 或 kind_name in ['住宅', '店面', '辦公', '廠房']，絕對不可因標題行銷詞而誤判為土地
            is_land = (shape == 0) or (kind == "土地")
            g_area = float(h.get("groundarea") or 0.0)
            reg_area_val = float(h.get("area") or 0.0)
            area_val = g_area if (is_land and g_area > 0) else reg_area_val
            case_type_val = "土地" if is_land else (kind or ("透天/別墅" if shape in [3, 4] else "大樓/華廈"))

            st_name = normalize_road_name((h.get("street_name") or "").strip())
            if is_land and not (st_name and "段" in st_name):
                sec = T591ShopCrawler.fetch_land_section(hid)
                if sec:
                    st_name = normalize_road_name(sec)

            std_item = {
                "platform": "591",
                "house_id": hid,
                "title": normalize_taiwan_address(h.get("fulladdress") or h.get("address") or ""),
                "url": f"https://sale.591.com.tw/sale-detail-{hid}.html",
                "county": (h.get("regionname") or "").strip(),
                "district": (h.get("sectionname") or "").strip(),
                "street": st_name,
                "community_name": re.sub(r'<[^>]+>', '', h.get("cases_name") or "").strip(),
                "price": p_val,
                "reg_area": area_val,
                "land_area": g_area if g_area > 0 else area_val,
                "is_land": is_land,
                "main_area": float(h.get("mainarea") or 0.0) if h.get("mainarea") else None,
                "floor": fl,
                "to_floor": to_fl,
                "all_floor": allfl,
                "house_age": age_val,
                "room": room,
                "layout": h.get("layout") or "",
                "case_type": case_type_val,
                "cover": h.get("cover") or "",
                "agent_name": h.get("linkman") or ""
            }
            standard_list.append(std_item)
        return standard_list

    def crawl_and_get_standard_houses(self, shop_input: str) -> Tuple[str, str, List[Dict[str, Any]]]:
        """
        爬取 591 店鋪，持久化至 Turso，並回傳 (shop_id, full_shop_url, standard_houses)
        """
        shop_id = self.extract_shop_id(shop_input)
        full_shop_url = f"https://www.591.com.tw/broker{shop_id}"
        print(f"\n================ 開始抓取 591 店鋪 {shop_id} ================")
        houses = self.fetch_all_houses(shop_id)
        print(f"共抓取 {len(houses)} 筆 591 在售庫存，正在儲存至 Turso...")
        self.save_to_turso(shop_id, houses)
        print(f"✅ 591 店鋪 {shop_id} 快照儲存完成！")
        std_houses = self.to_standard_houses(houses)
        return shop_id, full_shop_url, std_houses

    def crawl_and_save(self, shop_input: str) -> str:
        shop_id = self.extract_shop_id(shop_input)
        print(f"\n================ 開始抓取 591 店鋪 {shop_id} ================")
        houses = self.fetch_all_houses(shop_id)
        print(f"共抓取 {len(houses)} 筆 591 在售庫存，正在儲存至 Turso...")
        self.save_to_turso(shop_id, houses)
        print(f"✅ 591 店鋪 {shop_id} 快照儲存完成！")
        return shop_id

if __name__ == "__main__":
    crawler = T591ShopCrawler()
    crawler.crawl_and_save("https://www.591.com.tw/broker12017")
