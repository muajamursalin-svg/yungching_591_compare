import os
import requests
from typing import List, Dict, Any, Optional

class TursoClient:
    """
    Turso HTTP Pipeline Client
    透過 Turso 的 /v2/pipeline API 直接執行 SQL，無需任何 C/SQLite 底層編譯依賴。
    """
    def __init__(self, db_url: Optional[str] = None, auth_token: Optional[str] = None):
        # 1. 優先從傳入參數或環境變數讀取 (優先使用 D1 Worker API，其次相容 Turso)
        db_url = db_url or os.environ.get("D1_API_URL") or os.environ.get("TURSO_DATABASE_URL")
        auth_token = auth_token or os.environ.get("D1_AUTH_TOKEN") or os.environ.get("TURSO_AUTH_TOKEN")

        # 2. 若仍沒有，嘗試從本地 .env 檔案讀取
        if not db_url or not auth_token:
            env_file = os.path.join(os.path.dirname(__file__), ".env")
            if os.path.exists(env_file):
                env_map = {}
                with open(env_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            env_map[k.strip()] = v.strip()
                db_url = db_url or env_map.get("D1_API_URL") or env_map.get("TURSO_DATABASE_URL")
                auth_token = auth_token or env_map.get("D1_AUTH_TOKEN") or env_map.get("TURSO_AUTH_TOKEN")

        if not db_url or not auth_token:
            raise ValueError("缺少 D1_API_URL / D1_AUTH_TOKEN 或 TURSO_DATABASE_URL / TURSO_AUTH_TOKEN")

        self.base_url = db_url.replace("libsql://", "https://").rstrip("/")
        self.auth_token = auth_token
        self.pipeline_url = self.base_url if self.base_url.endswith("/v2/pipeline") else f"{self.base_url}/v2/pipeline"
        self.headers = {
            "Authorization": f"Bearer {self.auth_token}",
            "Content-Type": "application/json"
        }
        self.session = requests.Session()
        self.session.headers.update(self.headers)

    def _format_arg(self, val: Any) -> Dict[str, Any]:
        """將 Python 變數格式化為 LibSQL 參數格式"""
        if val is None:
            return {"type": "null"}
        elif isinstance(val, bool):
            return {"type": "integer", "value": "1" if val else "0"}
        elif isinstance(val, int):
            return {"type": "integer", "value": str(val)}
        elif isinstance(val, float):
            return {"type": "float", "value": val}
        else:
            return {"type": "text", "value": str(val)}

    def execute(self, sql: str, params: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
        """執行單一 SQL 查詢或命令，並回傳格式化後的字典陣列"""
        stmt = {"sql": sql}
        if params:
            stmt["args"] = [self._format_arg(p) for p in params]

        payload = {
            "requests": [
                {"type": "execute", "stmt": stmt},
                {"type": "close"}
            ]
        }

        import time
        for attempt in range(3):
            try:
                res = self.session.post(self.pipeline_url, json=payload, timeout=35)
                res.raise_for_status()
                data = res.json()
                break
            except Exception as e:
                if attempt == 2:
                    raise
                time.sleep(2)

        first_res = data.get("results", [])[0]
        if first_res.get("type") == "error":
            raise RuntimeError(f"Turso SQL Error: {first_res.get('error', {}).get('message')}")

        result_payload = first_res.get("response", {}).get("result", {})
        cols = [c.get("name") for c in result_payload.get("cols", [])]
        rows = result_payload.get("rows", [])

        parsed_rows = []
        for r in rows:
            row_dict = {}
            for col_name, cell in zip(cols, r):
                c_type = cell.get("type")
                c_val = cell.get("value")
                if c_type == "null":
                    row_dict[col_name] = None
                elif c_type == "integer":
                    row_dict[col_name] = int(c_val)
                elif c_type == "float":
                    row_dict[col_name] = float(c_val)
                else:
                    row_dict[col_name] = c_val
            parsed_rows.append(row_dict)

        return parsed_rows

    def batch(self, statements: List[tuple]) -> None:
        """批次執行多條 SQL 語句 (stmts: [(sql, params), ...])"""
        requests_list = []
        for item in statements:
            if isinstance(item, str):
                sql, params = item, None
            else:
                sql, params = item
            stmt = {"sql": sql}
            if params:
                stmt["args"] = [self._format_arg(p) for p in params]
            requests_list.append({"type": "execute", "stmt": stmt})

        requests_list.append({"type": "close"})
        payload = {"requests": requests_list}

        import time
        for attempt in range(3):
            try:
                res = self.session.post(self.pipeline_url, json=payload, timeout=60)
                res.raise_for_status()
                data = res.json()
                break
            except Exception as e:
                if attempt == 2:
                    raise
                time.sleep(2)

        for idx, r in enumerate(data.get("results", [])):
            if r.get("type") == "error":
                raise RuntimeError(f"Turso Batch Error in stmt #{idx}: {r.get('error', {}).get('message')}")


def _values_equal(old_val: Any, new_val: Any) -> bool:
    """比對資料庫舊值與新值是否一致 (容許浮點數微小誤差)"""
    if old_val is None and new_val is None:
        return True
    if old_val is None or new_val is None:
        return str(old_val or "") == str(new_val or "")
    if isinstance(new_val, float) or isinstance(old_val, float):
        try:
            return abs(float(old_val) - float(new_val)) < 1e-4
        except (TypeError, ValueError):
            pass
    if isinstance(new_val, int) and not isinstance(new_val, bool):
        try:
            return int(old_val) == new_val
        except (TypeError, ValueError):
            pass
    return str(old_val) == str(new_val)


def diff_sync_shop_snapshot(
    db_client: TursoClient,
    table_name: str,
    shop_col: str,
    shop_val: str,
    incoming_items: List[tuple],
    upsert_sql: str,
    compare_cols: List[str],
    allow_delete: bool = True,
) -> None:
    """
    以 house_id 鎖定進行店鋪快照差分更新：
    - incoming_items: [(house_id, params_list, compare_dict), ...]
    - 僅對新增或欄位有異動的物件執行 UPSERT，無變動者直接跳過
    - 僅在 allow_delete=True 時針對已消失的 house_id 分批精準刪除 (每批 <= 50 筆以符合 D1 參數上限)
    """
    col_sql = ", ".join(["house_id"] + compare_cols)
    existing_rows = db_client.execute(
        f"SELECT {col_sql} FROM {table_name} WHERE {shop_col} = ?;",
        [shop_val],
    )
    existing_map = {str(r["house_id"]): r for r in existing_rows}

    upsert_stmts = []
    incoming_ids = set()
    unchanged_count = 0

    for hid, params, cmp_dict in incoming_items:
        hid_str = str(hid)
        incoming_ids.add(hid_str)
        old_row = existing_map.get(hid_str)

        if old_row is None:
            upsert_stmts.append((upsert_sql, params))
        else:
            changed = any(not _values_equal(old_row.get(col), cmp_dict.get(col)) for col in compare_cols)
            if changed:
                upsert_stmts.append((upsert_sql, params))
            else:
                unchanged_count += 1

    delete_stmts = []
    removed_ids = [hid for hid in existing_map.keys() if hid not in incoming_ids]
    if allow_delete and removed_ids:
        for i in range(0, len(removed_ids), 50):
            chunk = removed_ids[i:i + 50]
            placeholders = ", ".join(["?"] * len(chunk))
            del_sql = f"DELETE FROM {table_name} WHERE {shop_col} = ? AND house_id IN ({placeholders});"
            delete_stmts.append((del_sql, [shop_val] + chunk))
    elif removed_ids and not allow_delete:
        print(f"  [Warn] {table_name} 本次抓取可能不完整，跳過刪除 {len(removed_ids)} 筆疑似下架物件以防誤刪。")

    all_stmts = upsert_stmts + delete_stmts
    for i in range(0, len(all_stmts), 50):
        db_client.batch(all_stmts[i:i + 50])

    del_cnt = len(removed_ids) if allow_delete else 0
    print(f"  ✨ [{table_name}] 差分更新完成：寫入/異動 {len(upsert_stmts)} 筆、下架移除 {del_cnt} 筆、無變動跳過 {unchanged_count} 筆")
