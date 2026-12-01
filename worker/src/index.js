const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Authorization, Content-Type",
};

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...CORS_HEADERS,
    },
  });
}

function isPublicSqlAllowed(sql) {
  const cleaned = String(sql || "").trim().replace(/\s+/g, " ");
  const upper = cleaned.toUpperCase();

  if (upper.startsWith("SELECT ")) return true;
  if (upper.startsWith("INSERT INTO INTERNAL_ACTIVE_HOUSES ")) return true;
  if (upper.startsWith("UPDATE INTERNAL_ACTIVE_HOUSES ")) return true;
  if (upper.startsWith("UPDATE COMPARE_ITEMS ")) return true;
  if (upper.startsWith("UPDATE COMPARE_REPORTS SET NOT_FOUND_COUNT")) return true;

  return false;
}

function decodeArg(arg) {
  if (!arg || arg.type === "null" || arg.value === null || arg.value === undefined) {
    return null;
  }
  if (arg.type === "integer") {
    const n = Number(arg.value);
    return Number.isSafeInteger(n) ? n : String(arg.value);
  }
  if (arg.type === "float") {
    return Number(arg.value);
  }
  return String(arg.value);
}

function encodeCell(val) {
  if (val === null || val === undefined) {
    return { type: "null", value: null };
  }
  if (typeof val === "number") {
    if (Number.isInteger(val)) {
      return { type: "integer", value: String(val) };
    }
    return { type: "float", value: val };
  }
  if (typeof val === "boolean") {
    return { type: "integer", value: val ? "1" : "0" };
  }
  return { type: "text", value: String(val) };
}

function formatD1Result(d1Res) {
  const rawRows = Array.isArray(d1Res?.results) ? d1Res.results : [];
  if (rawRows.length === 0) {
    return { cols: [], rows: [] };
  }
  const colNames = Object.keys(rawRows[0]);
  const cols = colNames.map((name) => ({ name }));
  const rows = rawRows.map((rowObj) => colNames.map((col) => encodeCell(rowObj[col])));
  return { cols, rows };
}

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }

    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/ping") {
      return jsonResponse({ status: "ok", db: "cloudflare-d1" });
    }

    if (request.method !== "POST" || url.pathname !== "/v2/pipeline") {
      return jsonResponse({ error: "Not Found" }, 404);
    }

    const authHeader = request.headers.get("Authorization") || "";
    const token = authHeader.startsWith("Bearer ") ? authHeader.slice(7).trim() : "";

    const isAdmin = Boolean(env.ADMIN_TOKEN && token === env.ADMIN_TOKEN);
    const isPublic = Boolean(env.PUBLIC_TOKEN && token === env.PUBLIC_TOKEN);

    if (!isAdmin && !isPublic) {
      return jsonResponse({ error: "Unauthorized" }, 401);
    }

    let body;
    try {
      body = await request.json();
    } catch {
      return jsonResponse({ error: "Invalid JSON body" }, 400);
    }

    const reqList = Array.isArray(body?.requests) ? body.requests : [];
    const execItems = [];
    const stmts = [];

    for (let i = 0; i < reqList.length; i++) {
      const item = reqList[i];
      if (item?.type !== "execute") continue;
      const sql = item?.stmt?.sql || "";
      if (!isAdmin && !isPublicSqlAllowed(sql)) {
        return jsonResponse(
          {
            results: [
              {
                type: "error",
                error: { message: "Forbidden SQL operation for public token" },
              },
            ],
          },
          403
        );
      }
      const args = Array.isArray(item?.stmt?.args) ? item.stmt.args.map(decodeArg) : [];
      const prepared = args.length > 0 ? env.DB.prepare(sql).bind(...args) : env.DB.prepare(sql);
      execItems.push(i);
      stmts.push(prepared);
    }

    try {
      const batchResults = stmts.length > 0 ? await env.DB.batch(stmts) : [];
      const results = [];
      let execIdx = 0;

      for (let i = 0; i < reqList.length; i++) {
        const item = reqList[i];
        if (item?.type === "execute") {
          const d1Res = batchResults[execIdx++];
          results.push({
            type: "ok",
            response: {
              type: "execute",
              result: formatD1Result(d1Res),
            },
          });
        } else if (item?.type === "close") {
          results.push({
            type: "ok",
            response: { type: "close" },
          });
        }
      }

      return jsonResponse({ results });
    } catch (err) {
      const msg = err?.message || String(err);
      return jsonResponse({
        results: [
          {
            type: "error",
            error: { message: msg },
          },
        ],
      });
    }
  },
};
