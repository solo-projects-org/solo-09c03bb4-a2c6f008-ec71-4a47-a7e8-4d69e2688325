#!/usr/bin/env python3
"""采购复核：同一标包投标方最终控股核查。

- 开标台账、控股历史两张表存 SQLite，均可整表换报（CSV 上传）。
- 控股表换报前校验：同一企业同一日期至多一个控股方（区间含首不含尾，
  跨年记录同样按区间校验）；任一日期形成控股环也整单退回。
  校验失败注明日期和企业，旧表继续生效。
- 核查页在同一读事务内取两张表的当前版本，保证开标信息、控股链与版号
  来自核查期间同时生效的两张表；控股换报后重查旧标包即使用更正后的历史。
- 控股历史可按登记机关补录的交割流水重建：填起算日、上传自当天起的全量
  交割 CSV（唯一交割号、交割日、子公司、交割前后控股方，空白=无控股方）。
  起算日前历史照原表保留，自前一日控股状态接续；同一子公司一天至多 8 笔，
  当日交割须从交割前状态串成唯一顺序，仅最后一笔结果从当天生效；无法确定
  唯一顺序时指出企业和日期。重建生成含首不含尾区间并沿用控股表校验，
  先存草稿供经办人核对，发布才换版；发布时若所据控股版已换下则拒绝并提示
  重新生成。生成、核对期间照常换报、查标包；重建或发布失败，核查仍用现行表。
"""
import csv
import io
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   send_from_directory, url_for)

sys.setrecursionlimit(10000)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.environ.get("SAMPLE_DIR", os.path.join(BASE_DIR, "samples"))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

INF = date(9999, 12, 31)  # 生效止为空（至今）时的上界

SCHEMA = """
CREATE TABLE IF NOT EXISTS versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT NOT NULL,          -- ledger / control
  version INTEGER,                   -- 退回的换报不占版号，记 NULL
  uploaded_at TEXT NOT NULL,
  filename TEXT,
  rows INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,              -- applied / rejected
  message TEXT
);
CREATE TABLE IF NOT EXISTS current_version(
  table_name TEXT PRIMARY KEY,
  version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_rows(
  version INTEGER NOT NULL,
  package_no TEXT NOT NULL,
  open_date TEXT NOT NULL,           -- ISO 日期字符串
  bidder_code TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS control_rows(
  version INTEGER NOT NULL,
  subsidiary TEXT NOT NULL,
  controller TEXT NOT NULL,
  start_date TEXT NOT NULL,          -- 含首
  end_date TEXT                      -- 不含尾；NULL = 至今
);
CREATE TABLE IF NOT EXISTS rebuilds(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  start_date TEXT NOT NULL,          -- 起算日
  base_version INTEGER,              -- 所据控股版号；NULL = 基于空表
  filename TEXT,
  delivery_rows INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,              -- pending / published / failed
  message TEXT,
  detail TEXT                        -- 交割串接明细 JSON
);
CREATE TABLE IF NOT EXISTS rebuild_rows(
  rebuild_id INTEGER NOT NULL,
  subsidiary TEXT NOT NULL,
  controller TEXT NOT NULL,
  start_date TEXT NOT NULL,          -- 含首
  end_date TEXT,                     -- 不含尾；NULL = 至今
  origin TEXT NOT NULL               -- 保留 / 截断 / 生成
);
"""

TABLES = {
    "ledger": {
        "label": "开标台账",
        "aliases": {
            "package_no": ["标包号", "包号", "标包", "package_no", "package"],
            "open_date": ["开标日", "开标日期", "open_date"],
            "bidder_code": ["投标企业码", "投标企业", "企业码", "bidder_code", "bidder"],
        },
    },
    "control": {
        "label": "控股历史",
        "aliases": {
            "subsidiary": ["子公司", "子企业", "subsidiary"],
            "controller": ["控股方", "母公司", "controller"],
            "start_date": ["生效起", "生效起始日", "生效自", "start_date", "start"],
            "end_date": ["生效止", "生效截止日", "生效至", "end_date", "end"],
        },
    },
}

SAMPLES = {
    "ledger_v1": ("ledger", "ledger_v1.csv"),
    "control_v1": ("control", "control_v1.csv"),
}
SAMPLE_FILES = {
    "ledger_v1.csv", "ledger_v2.csv",
    "control_v1.csv", "control_v2.csv", "control_bad.csv",
    "deliveries_v1.csv", "deliveries_bad.csv",
}

# 交割流水 CSV 列别名（空白交割前/后控股方 = 无控股方）
DELIVERY_ALIASES = {
    "delivery_no": ["交割号", "交割编号", "交割单号", "delivery_no", "delivery_id"],
    "delivery_date": ["交割日", "交割日期", "日期", "delivery_date", "date"],
    "subsidiary": ["子公司", "子企业", "subsidiary"],
    "before": ["交割前控股方", "原控股方", "before_controller", "prev_controller"],
    "after": ["交割后控股方", "新控股方", "after_controller", "new_controller"],
}
REBUILD_SAMPLES = {"deliveries_v1": "deliveries_v1.csv"}
MAX_DELIVERIES_PER_DAY = 8


def db_path():
    return os.environ.get("APP_DB", os.path.join(BASE_DIR, "data", "app.db"))


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(db_path(), isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    path = db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    conn.close()


# ---------------------------------------------------------------- CSV 解析

def parse_csv(text, aliases):
    """按表头别名定位列，返回 [{field: value, _lineno: n}, ...]。"""
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        raise ValueError("CSV 为空")
    header = [h.strip() for h in rows[0]]
    colmap = {}
    for field, names in aliases.items():
        idx = [i for i, h in enumerate(header)
               if h.lower() in {n.lower() for n in names}]
        if not idx:
            raise ValueError(f"缺少列：{names[0]}（可用名：{'、'.join(names)}）")
        if len(idx) > 1:
            raise ValueError(f"列重复：{names[0]}")
        colmap[field] = idx[0]
    out = []
    for lineno, r in enumerate(rows[1:], start=2):
        rec = {f: (r[i].strip() if i < len(r) else "") for f, i in colmap.items()}
        rec["_lineno"] = lineno
        out.append(rec)
    return out


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


# ---------------------------------------------------------------- 校验

def validate_ledger(recs):
    rows, errors = [], []
    for r in recs:
        if not r["package_no"] or not r["bidder_code"]:
            errors.append(f"第{r['_lineno']}行：标包号或投标企业码为空")
            continue
        try:
            d = parse_date(r["open_date"])
        except ValueError:
            errors.append(f"第{r['_lineno']}行：开标日格式无效（{r['open_date']}），应为 YYYY-MM-DD")
            continue
        rows.append((r["package_no"], d.isoformat(), r["bidder_code"]))
    return rows, errors


def find_cycle(edges):
    """在有向图（子公司 -> 控股方，可能一对多）中找环，返回环上节点列表。"""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = defaultdict(int)
    stack = []

    def dfs(u):
        color[u] = GRAY
        stack.append(u)
        for v in edges.get(u, []):
            if color[v] == GRAY:
                return stack[stack.index(v):] + [v]
            if color[v] == WHITE:
                r = dfs(v)
                if r:
                    return r
        stack.pop()
        color[u] = BLACK
        return None

    for n in list(edges):
        if color[n] == WHITE:
            r = dfs(n)
            if r:
                return r
    return None


def validate_control(recs):
    """返回 (rows, errors)。rows 为 dict 列表；有任何错误则整体退回。"""
    rows, errors = [], []
    for r in recs:
        sub, ctl = r["subsidiary"], r["controller"]
        if not sub or not ctl:
            errors.append(f"第{r['_lineno']}行：子公司或控股方为空")
            continue
        try:
            s = parse_date(r["start_date"])
        except ValueError:
            errors.append(f"第{r['_lineno']}行：生效起格式无效（{r['start_date']}），应为 YYYY-MM-DD")
            continue
        e = None
        if r["end_date"]:
            try:
                e = parse_date(r["end_date"])
            except ValueError:
                errors.append(f"第{r['_lineno']}行：生效止格式无效（{r['end_date']}），应为 YYYY-MM-DD")
                continue
            if e <= s:
                errors.append(f"第{r['_lineno']}行：企业 {sub} 生效止（{e}）须晚于生效起（{s}）")
                continue
        rows.append({"sub": sub, "ctl": ctl, "start": s, "end": e})
    if errors:
        return None, errors
    errors = check_control_rows(rows)
    return (rows if not errors else None), errors


def check_control_rows(rows):
    """控股表整体校验（换报与重建共用）：同一企业同一日期至多一个控股方
    （区间含首不含尾，跨年按区间判定）；任一日期不得形成控股环。
    rows: [{"sub", "ctl", "start"(date), "end"(date|None)}]，返回错误列表。"""
    errors = []

    # 1) 同一企业同一日期至多一个控股方（区间含首不含尾，跨年按区间判定）
    by_sub = defaultdict(list)
    for row in rows:
        by_sub[row["sub"]].append(row)
    for sub, ivs in by_sub.items():
        ivs.sort(key=lambda x: (x["start"], x["end"] or INF))
        max_end, max_ctl = None, None
        for iv in ivs:
            if max_end is not None and iv["start"] < max_end:
                errors.append(
                    f"{iv['start'].isoformat()}：企业 {sub} 在该日同时受 "
                    f"{max_ctl}、{iv['ctl']} 控股（同一企业同日至多一个控股方）")
            if max_end is None or (iv["end"] or INF) > max_end:
                max_end, max_ctl = iv["end"] or INF, iv["ctl"]

    # 2) 任一日期不得形成控股环：以全部区间端点切分日期，逐段查环
    bounds = sorted({x["start"] for x in rows} | {x["end"] for x in rows if x["end"]})
    checkpoints = list(bounds)
    checkpoints.append((bounds[-1] + timedelta(days=1)) if bounds else date.today())
    seen_cycles = set()
    for d in checkpoints:
        edges = defaultdict(list)
        for x in rows:
            if x["start"] <= d and (x["end"] is None or d < x["end"]):
                edges[x["sub"]].append(x["ctl"])
        cyc = find_cycle(edges)
        if cyc:
            key = tuple(sorted(set(cyc)))
            if key not in seen_cycles:
                seen_cycles.add(key)
                errors.append(f"{d.isoformat()}：控股环 {' → '.join(cyc)}（任一日期形成控股环均须退回）")
    return errors


# ---------------------------------------------------------------- 交割重建

def parse_deliveries(recs):
    """交割流水行级校验。返回 (deliveries, errors)；空白交割前/后控股方记为 None。"""
    deliveries, errors = [], []
    seen = {}
    for r in recs:
        no, sub = r["delivery_no"], r["subsidiary"]
        if not no:
            errors.append(f"第{r['_lineno']}行：交割号为空")
            continue
        if no in seen:
            errors.append(f"第{r['_lineno']}行：交割号 {no} 与第{seen[no]}行重复")
            continue
        if not sub:
            errors.append(f"第{r['_lineno']}行：子公司为空")
            continue
        try:
            d = parse_date(r["delivery_date"])
        except ValueError:
            errors.append(f"第{r['_lineno']}行：交割日格式无效（{r['delivery_date']}），应为 YYYY-MM-DD")
            continue
        seen[no] = r["_lineno"]
        deliveries.append({"no": no, "day": d, "sub": sub,
                           "before": r["before"] or None,
                           "after": r["after"] or None,
                           "lineno": r["_lineno"]})
    return deliveries, errors


def find_chains(deliveries, pre):
    """枚举某日某子公司全部交割的串接顺序：首笔的交割前控股方须等于 pre
    （前一日的控股状态），之后每笔的交割前控股方须等于前一笔的交割后控股方。
    返回按「交割前→后值序列」去重后的顺序（至多记录 2 条即够判定）：
    [(值序列, 交割号序列), ...]。0 条 = 无法串接；>1 条 = 顺序不唯一。"""
    found, seen = [], set()

    def dfs(state, remaining, vals, ids):
        if len(found) > 1:
            return
        if not remaining:
            if vals not in seen:
                seen.add(vals)
                found.append((vals, tuple(ids)))
            return
        for i, d in enumerate(remaining):
            if d["before"] == state:
                dfs(d["after"], remaining[:i] + remaining[i + 1:],
                    vals + ((d["before"], d["after"]),), ids + [d["no"]])

    dfs(pre, list(deliveries), (), [])
    return found


def merge_adjacent(rows):
    """合并同一子公司首尾相接且控股方相同的相邻区间。"""
    by_sub = defaultdict(list)
    for r in rows:
        by_sub[r["sub"]].append(dict(r))
    out = []
    for sub in sorted(by_sub):
        ivs = sorted(by_sub[sub], key=lambda x: (x["start"], x["end"] or INF))
        for iv in ivs:
            if (out and out[-1]["sub"] == sub and out[-1]["ctl"] == iv["ctl"]
                    and out[-1]["end"] is not None and out[-1]["end"] == iv["start"]):
                out[-1]["end"] = iv["end"]
            else:
                out.append(iv)
    return out


def tag_origins(rows, base_rows, start):
    """标注每条区间来源：与基版完全相同的为「保留」；起于起算日前但结束
    被改动的为「截断」；其余（起于起算日及以后）为「生成」。"""
    base_keys = {(b["sub"], b["ctl"], b["start"], b["end"]) for b in base_rows}
    for r in rows:
        if (r["sub"], r["ctl"], r["start"], r["end"]) in base_keys:
            r["origin"] = "保留"
        elif r["start"] < start:
            r["origin"] = "截断"
        else:
            r["origin"] = "生成"


def rebuild_control(start, deliveries, base_rows):
    """按交割流水重建控股历史。

    start: 起算日（date）；deliveries: parse_deliveries 的结果；
    base_rows: 现行控股表 [{"sub","ctl","start","end"}]。
    返回 (new_rows, chain_log, errors)。new_rows 为含 origin 标注的区间；
    chain_log 为逐日逐子公司的串接明细（供经办人核对）。"""
    errors = []
    for d in deliveries:
        if d["day"] < start:
            errors.append(f"交割 {d['no']}（第{d['lineno']}行）：交割日 "
                          f"{d['day'].isoformat()} 早于起算日 {start.isoformat()}")
    if errors:
        return None, [], errors

    by_pair = defaultdict(list)
    for d in deliveries:
        by_pair[(d["sub"], d["day"])].append(d)
    for (sub, day), ds in sorted(by_pair.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if len(ds) > MAX_DELIVERIES_PER_DAY:
            errors.append(f"{day.isoformat()}：企业 {sub} 当日交割 {len(ds)} 笔，"
                          f"超过每日 {MAX_DELIVERIES_PER_DAY} 笔上限")
    if errors:
        return None, [], errors

    # 起算日前一日的控股状态（现行表已经校验，同一企业同日至多一条）
    prev_day = start - timedelta(days=1)
    init_state = {}
    for r in base_rows:
        if r["start"] <= prev_day and (r["end"] is None or prev_day < r["end"]):
            init_state[r["sub"]] = r["ctl"]

    # 逐日从交割前状态出发串接；仅最后一笔的交割后控股方从当天生效
    state = dict(init_state)
    changes = defaultdict(list)  # sub -> [(day, 新控股方)]，仅记结果有变化的日子
    chain_log = []
    by_day = defaultdict(list)
    for d in deliveries:
        by_day[d["day"]].append(d)
    for day in sorted(by_day):
        subs = defaultdict(list)
        for d in by_day[day]:
            subs[d["sub"]].append(d)
        for sub in sorted(subs):
            ds = subs[sub]
            pre = state.get(sub)
            nos = "、".join(sorted(d["no"] for d in ds))
            chains = find_chains(ds, pre)
            if not chains:
                errors.append(f"{day.isoformat()}：企业 {sub} 当日交割无法从交割前状态"
                              f"（{pre or '无控股方'}）串成完整顺序（交割号：{nos}）")
                continue
            if len(chains) > 1:
                errors.append(f"{day.isoformat()}：企业 {sub} 当日交割顺序不唯一，"
                              f"无法确定唯一顺序（交割号：{nos}）")
                continue
            ids = chains[0][1]
            by_no = {d["no"]: d for d in ds}
            steps = [{"no": no, "before": by_no[no]["before"], "after": by_no[no]["after"]}
                     for no in ids]
            result = steps[-1]["after"] if steps else pre
            chain_log.append({"day": day.isoformat(), "sub": sub,
                              "pre": pre, "steps": steps, "result": result})
            if result != pre:
                changes[sub].append((day, result))
            state[sub] = result
    if errors:
        return None, chain_log, errors

    # 起算日前的历史照原表保留（跨过起算日的区间截断到起算日）；
    # 起算日及以后的旧区间由重建取代
    new_rows = []
    for r in base_rows:
        if r["end"] is not None and r["end"] <= start:
            new_rows.append(dict(r))
        elif r["start"] < start:
            new_rows.append({"sub": r["sub"], "ctl": r["ctl"],
                             "start": r["start"], "end": start})
    # 自前一日状态接续，按交割结果分段生成区间（含首不含尾；无控股方不出行）
    for sub in sorted(set(init_state) | {d["sub"] for d in deliveries}):
        cur, seg_start = init_state.get(sub), start
        for day, newc in sorted(changes.get(sub, [])):
            if cur is not None and seg_start < day:
                new_rows.append({"sub": sub, "ctl": cur, "start": seg_start, "end": day})
            seg_start, cur = day, newc
        if cur is not None:
            new_rows.append({"sub": sub, "ctl": cur, "start": seg_start, "end": None})

    new_rows = merge_adjacent(new_rows)
    tag_origins(new_rows, base_rows, start)
    errors = check_control_rows(new_rows)  # 沿用控股表校验
    if errors:
        return None, chain_log, errors
    return new_rows, chain_log, []


def do_rebuild(start, text, filename):
    """生成重建草稿。返回 (rebuild_id, errors)；失败也留记录，现行表不受影响。"""
    try:
        recs = parse_csv(text, DELIVERY_ALIASES)
    except ValueError as e:
        return None, [f"交割 CSV 解析失败：{e}"]
    deliveries, errors = parse_deliveries(recs)

    db = get_db()
    now = datetime.now().isoformat(timespec="seconds")
    db.execute("BEGIN IMMEDIATE")
    try:
        cur = db.execute(
            "SELECT version FROM current_version WHERE table_name='control'").fetchone()
        base_version = cur["version"] if cur else None
        base_rows = []
        if base_version is not None:
            base_rows = [{"sub": r["subsidiary"], "ctl": r["controller"],
                          "start": parse_date(r["start_date"]),
                          "end": parse_date(r["end_date"]) if r["end_date"] else None}
                         for r in db.execute(
                             "SELECT subsidiary, controller, start_date, end_date"
                             " FROM control_rows WHERE version=?", (base_version,))]
        chain_log, new_rows = [], None
        if not errors:
            new_rows, chain_log, errors = rebuild_control(start, deliveries, base_rows)
        detail = json.dumps(chain_log, ensure_ascii=False)
        if errors:
            db.execute(
                "INSERT INTO rebuilds(created_at,start_date,base_version,filename,"
                "delivery_rows,status,message,detail) VALUES(?,?,?,?,?,'failed',?,?)",
                (now, start.isoformat(), base_version, filename, len(deliveries),
                 "\n".join(errors)[:4000], detail))
            db.execute("COMMIT")
            return None, errors
        cur = db.execute(
            "INSERT INTO rebuilds(created_at,start_date,base_version,filename,"
            "delivery_rows,status,message,detail) VALUES(?,?,?,?,?,'pending','',?)",
            (now, start.isoformat(), base_version, filename, len(deliveries), detail))
        rid = cur.lastrowid
        db.executemany(
            "INSERT INTO rebuild_rows VALUES(?,?,?,?,?,?)",
            [(rid, r["sub"], r["ctl"], r["start"].isoformat(),
              r["end"].isoformat() if r["end"] else None, r["origin"])
             for r in new_rows])
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return rid, []


# ---------------------------------------------------------------- 换报

def replace_table(table, text, filename):
    """校验并整表替换。返回 (ok, errors, version, n_rows)；失败不改库，旧表继续生效。"""
    label = TABLES[table]["label"]
    try:
        recs = parse_csv(text, TABLES[table]["aliases"])
    except ValueError as e:
        return False, [f"{label} CSV 解析失败：{e}"], None, 0
    if table == "ledger":
        rows, errors = validate_ledger(recs)
    else:
        rows, errors = validate_control(recs)

    db = get_db()
    now = datetime.now().isoformat(timespec="seconds")
    if errors:
        db.execute(
            "INSERT INTO versions(table_name,version,uploaded_at,filename,rows,status,message)"
            " VALUES(?,?,?,?,?,?,?)",
            (table, None, now, filename, 0, "rejected", "\n".join(errors)[:2000]))
        return False, errors, None, 0

    db.execute("BEGIN IMMEDIATE")
    try:
        cur = db.execute("SELECT version FROM current_version WHERE table_name=?",
                         (table,)).fetchone()
        version = (cur["version"] + 1) if cur else 1
        if table == "ledger":
            db.executemany("INSERT INTO ledger_rows VALUES(?,?,?,?)",
                           [(version, p, d, b) for p, d, b in rows])
        else:
            db.executemany(
                "INSERT INTO control_rows VALUES(?,?,?,?,?)",
                [(version, r["sub"], r["ctl"], r["start"].isoformat(),
                  r["end"].isoformat() if r["end"] else None) for r in rows])
        db.execute(
            "INSERT INTO current_version(table_name,version) VALUES(?,?)"
            " ON CONFLICT(table_name) DO UPDATE SET version=excluded.version",
            (table, version))
        db.execute(
            "INSERT INTO versions(table_name,version,uploaded_at,filename,rows,status,message)"
            " VALUES(?,?,?,?,?,?,?)",
            (table, version, now, filename, len(rows), "applied", ""))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return True, [], version, len(rows)


def do_replace_and_flash(table, text, filename):
    label = TABLES[table]["label"]
    ok, errors, version, n_rows = replace_table(table, text, filename)
    if ok:
        flash(f"{label}换报成功：v{version}（{n_rows} 行数据）", "ok")
    else:
        for e in errors:
            flash(e, "error")
        flash(f"{label}换报被退回，旧表继续生效", "error")
    return ok


# ---------------------------------------------------------------- 核查

def build_chain(control_rows, bidder, day):
    """沿开标日生效的控股关系逐级追到无上级的企业。day 为 ISO 字符串。"""
    chain, seen, cur, status = [bidder], {bidder}, bidder, "ok"
    while True:
        ups = [r for r in control_rows
               if r["subsidiary"] == cur and r["start_date"] <= day
               and (r["end_date"] is None or day < r["end_date"])]
        if not ups:
            break
        if len(ups) > 1:  # 已通过校验，理论不出现；兜底标注
            status = "conflict"
            break
        nxt = ups[0]["controller"]
        chain.append(nxt)
        if nxt in seen:
            status = "cycle"
            break
        seen.add(nxt)
        cur = nxt
    return chain, status


# ---------------------------------------------------------------- 路由

@app.route("/")
def index():
    db = get_db()
    current = {}
    for t in TABLES:
        current[t] = db.execute(
            "SELECT v.* FROM current_version c"
            " JOIN versions v ON v.table_name=c.table_name AND v.version=c.version"
            " WHERE c.table_name=?", (t,)).fetchone()
    packages = []
    if current["ledger"]:
        packages = db.execute(
            "SELECT package_no, GROUP_CONCAT(DISTINCT open_date) AS dates,"
            " COUNT(DISTINCT bidder_code) AS n"
            " FROM ledger_rows WHERE version=?"
            " GROUP BY package_no ORDER BY package_no",
            (current["ledger"]["version"],)).fetchall()
    history = db.execute("SELECT * FROM versions ORDER BY id DESC LIMIT 30").fetchall()
    return render_template("index.html", tables=TABLES, current=current,
                           packages=packages, history=history)


@app.route("/upload/<table>", methods=["POST"])
def upload(table):
    if table not in TABLES:
        abort(404)
    f = request.files.get("file")
    if not f or not f.filename:
        flash("请选择 CSV 文件", "error")
        return redirect(url_for("index"))
    try:
        text = f.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        flash("文件须为 UTF-8 编码的 CSV", "error")
        return redirect(url_for("index"))
    do_replace_and_flash(table, text, f.filename)
    return redirect(url_for("index"))


@app.route("/load_sample/<name>", methods=["POST"])
def load_sample(name):
    if name not in SAMPLES:
        abort(404)
    table, fname = SAMPLES[name]
    with open(os.path.join(SAMPLE_DIR, fname), encoding="utf-8-sig") as f:
        do_replace_and_flash(table, f.read(), fname)
    return redirect(url_for("index"))


@app.route("/samples/<path:filename>")
def download_sample(filename):
    if filename not in SAMPLE_FILES:
        abort(404)
    return send_from_directory(SAMPLE_DIR, filename, as_attachment=True)


@app.route("/package/<package_no>")
def review(package_no):
    db = get_db()
    # 同一读事务内取两张表的当前版本与数据：开标信息、控股链、版号
    # 均来自核查期间同时生效的两张表；核查期间他人换报不影响本快照。
    db.execute("BEGIN")
    try:
        vers = {r["table_name"]: r["version"]
                for r in db.execute("SELECT table_name, version FROM current_version")}
        if "ledger" not in vers or "control" not in vers:
            db.execute("COMMIT")
            flash("请先换报开标台账和控股历史两张表", "error")
            return redirect(url_for("index"))
        meta = {r["table_name"]: r for r in db.execute(
            "SELECT * FROM versions WHERE (table_name='ledger' AND version=?)"
            " OR (table_name='control' AND version=?)",
            (vers["ledger"], vers["control"]))}
        led = db.execute(
            "SELECT open_date, bidder_code FROM ledger_rows"
            " WHERE version=? AND package_no=? ORDER BY open_date, bidder_code",
            (vers["ledger"], package_no)).fetchall()
        ctl = db.execute(
            "SELECT subsidiary, controller, start_date, end_date"
            " FROM control_rows WHERE version=?", (vers["control"],)).fetchall()
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise

    if not led:
        abort(404)

    by_date = defaultdict(list)
    for r in led:
        if r["bidder_code"] not in by_date[r["open_date"]]:
            by_date[r["open_date"]].append(r["bidder_code"])

    sections = []
    for day in sorted(by_date):
        items, groups = [], defaultdict(list)
        for b in sorted(by_date[day]):
            chain, status = build_chain(ctl, b, day)
            items.append({"bidder": b, "chain": chain,
                          "ultimate": chain[-1], "status": status})
            groups[chain[-1]].append(b)
        shared = {u: bs for u, bs in groups.items() if len(bs) > 1}
        sections.append({"open_date": day, "rows": items, "shared": shared})

    return render_template("review.html", package_no=package_no, sections=sections,
                           ledger_version=vers["ledger"], control_version=vers["control"],
                           lmeta=meta["ledger"], cmeta=meta["control"])


# ---------------------------------------------------------------- 重建路由

def current_control_version(db):
    cur = db.execute(
        "SELECT version FROM current_version WHERE table_name='control'").fetchone()
    return cur["version"] if cur else None


@app.route("/rebuild")
def rebuild_home():
    db = get_db()
    rebuilds = db.execute("SELECT * FROM rebuilds ORDER BY id DESC LIMIT 30").fetchall()
    return render_template("rebuild.html", rebuilds=rebuilds,
                           control_version=current_control_version(db))


def finish_rebuild(rid, errors):
    if rid is None:
        for e in errors:
            flash(e, "error")
        flash("重建失败，核查仍用现行控股表", "error")
        return redirect(url_for("rebuild_home"))
    flash(f"重建草稿 #{rid} 已生成，请核对交割串接与生成区间后发布", "ok")
    return redirect(url_for("show_rebuild", rid=rid))


@app.route("/rebuild", methods=["POST"])
def rebuild_generate():
    try:
        start = parse_date(request.form.get("start_date", "").strip())
    except ValueError:
        flash("起算日格式无效，应为 YYYY-MM-DD", "error")
        return redirect(url_for("rebuild_home"))
    f = request.files.get("file")
    if not f or not f.filename:
        flash("请选择交割 CSV 文件", "error")
        return redirect(url_for("rebuild_home"))
    try:
        text = f.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        flash("文件须为 UTF-8 编码的 CSV", "error")
        return redirect(url_for("rebuild_home"))
    return finish_rebuild(*do_rebuild(start, text, f.filename))


@app.route("/rebuild/sample/<name>", methods=["POST"])
def rebuild_sample(name):
    if name not in REBUILD_SAMPLES:
        abort(404)
    try:
        start = parse_date(request.form.get("start_date", "").strip())
    except ValueError:
        flash("起算日格式无效，应为 YYYY-MM-DD", "error")
        return redirect(url_for("rebuild_home"))
    fname = REBUILD_SAMPLES[name]
    with open(os.path.join(SAMPLE_DIR, fname), encoding="utf-8-sig") as f:
        text = f.read()
    return finish_rebuild(*do_rebuild(start, text, fname))


@app.route("/rebuild/<int:rid>")
def show_rebuild(rid):
    db = get_db()
    rb = db.execute("SELECT * FROM rebuilds WHERE id=?", (rid,)).fetchone()
    if rb is None:
        abort(404)
    rows = db.execute(
        "SELECT * FROM rebuild_rows WHERE rebuild_id=?"
        " ORDER BY subsidiary, start_date", (rid,)).fetchall()
    cur_v = current_control_version(db)
    stale = rb["status"] == "pending" and cur_v != rb["base_version"]
    chain_log = json.loads(rb["detail"]) if rb["detail"] else []
    return render_template("rebuild_detail.html", rb=rb, rows=rows,
                           chain_log=chain_log, stale=stale, current_version=cur_v)


@app.route("/rebuild/<int:rid>/publish", methods=["POST"])
def publish_rebuild(rid):
    db = get_db()
    now = datetime.now().isoformat(timespec="seconds")
    db.execute("BEGIN IMMEDIATE")
    try:
        rb = db.execute("SELECT * FROM rebuilds WHERE id=?", (rid,)).fetchone()
        if rb is None:
            db.execute("COMMIT")
            abort(404)
        if rb["status"] != "pending":
            db.execute("COMMIT")
            flash("该重建不是待核对状态，不能发布", "error")
            return redirect(url_for("show_rebuild", rid=rid))
        cur_v = current_control_version(db)
        if cur_v != rb["base_version"]:
            db.execute("COMMIT")
            base_txt = f"v{rb['base_version']}" if rb["base_version"] is not None else "空表"
            cur_txt = f"v{cur_v}" if cur_v is not None else "空表"
            flash(f"发布被拒绝：该重建基于控股 {base_txt}，现行为 {cur_txt}，"
                  "所据控股版已换下，请重新生成后再发布；核查仍用现行表", "error")
            return redirect(url_for("show_rebuild", rid=rid))
        rows = db.execute(
            "SELECT subsidiary, controller, start_date, end_date"
            " FROM rebuild_rows WHERE rebuild_id=?", (rid,)).fetchall()
        version = (cur_v or 0) + 1
        db.executemany(
            "INSERT INTO control_rows VALUES(?,?,?,?,?)",
            [(version, r["subsidiary"], r["controller"], r["start_date"], r["end_date"])
             for r in rows])
        db.execute(
            "INSERT INTO current_version(table_name,version) VALUES('control',?)"
            " ON CONFLICT(table_name) DO UPDATE SET version=excluded.version",
            (version,))
        base_txt = f"v{rb['base_version']}" if rb["base_version"] is not None else "空表"
        db.execute(
            "INSERT INTO versions(table_name,version,uploaded_at,filename,rows,status,message)"
            " VALUES('control',?,?,?,?,'applied',?)",
            (version, now, rb["filename"], len(rows),
             f"由重建 #{rid} 发布（基于控股 {base_txt}，起算日 {rb['start_date']}，"
             f"交割 {rb['delivery_rows']} 笔）"))
        db.execute("UPDATE rebuilds SET status='published', message=? WHERE id=?",
                   (f"已发布为控股 v{version}", rid))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    flash(f"重建 #{rid} 已发布：控股历史升为 v{version}（{len(rows)} 行）", "ok")
    return redirect(url_for("index"))


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), threaded=True)
