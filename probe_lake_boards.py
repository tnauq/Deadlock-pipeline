#!/usr/bin/env python3
"""
probe_lake_boards.py: is the v2 lake's leaderboard data better for the ceiling
cross-reference than the live API boards? (2026-12-21)

Today the pipeline reads /v1/leaderboard/{region} (general) and
/v1/leaderboard/{region}/{hero_id} (hero) from api.deadlock-api.com, and joins
them on DISPLAY NAME. That join is the weak link: names collide (duplicates
are dropped), and each name maps to a list of possible_account_ids, not one id.

The v2 lake publishes `leaderboard` (~21M rows) and `hero_leaderboard` (~83M
rows). This probe answers, with no SQL quota (the lake has none):

  Q1  What columns do they have? Is there a real account_id per row?
  Q2  Are they snapshots over time? How many, how fresh is the newest?
  Q3  Does the newest lake snapshot match the live API board (same names,
      same order) for each region, general and a few heroes?
  Q4  Can the general<->hero join be done on account_id instead of name, and
      how many more hero-board rows does that locate on the general board?
  Q5  Which other tables and views does the lake carry (assets.*, *_latest)?

Writes output/probe_lake_boards.json and prints a summary.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request

import lake

BASE = "https://api.deadlock-api.com"
REGIONS = [r.strip() for r in (os.environ.get("REGIONS") or "NAmerica,Europe").split(",") if r.strip()]
HEROES = [int(h) for h in (os.environ.get("PROBE_HEROES") or "1,7,13").split(",") if h.strip()]
OUT = "output"
report = {"generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def say(msg):
    print(msg, flush=True)


def api(path):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "deadlock-pipeline-probe/1.0"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
            return data.get("entries", []) if isinstance(data, dict) else data
        except Exception as e:
            if attempt == 3:
                say("  [api] %s failed: %s" % (path, e))
                return None
            time.sleep(2 ** attempt)


def q(sql, label):
    try:
        return lake.query(sql, label)
    except Exception as e:
        say("  [sql] %s failed: %s" % (label, lake.first_line(e)))
        report.setdefault("errors", []).append({"label": label, "error": lake.first_line(e)})
        return None


def norm(s):
    return " ".join(str(s or "").split()).casefold()


def pick(cols, *cands, types=None):
    """First column whose name contains one of cands (and has a type in types)."""
    for c in cands:
        for name, typ in cols:
            if c in name.lower() and (types is None or any(t in typ for t in types)):
                return name
    return None


def describe(table):
    rows = q("SELECT column_name, data_type FROM duckdb_columns() "
             "WHERE database_name = 'lake' AND table_name = '%s' "
             "ORDER BY column_index" % table, "describe " + table) or []
    return [(r["column_name"], str(r["data_type"]).upper()) for r in rows]


def main():
    os.makedirs(OUT, exist_ok=True)
    lake.connect()
    I = lake.ident

    # ---- Q5: what the lake carries -----------------------------------------
    objs = q("SELECT schema_name, table_name, 'table' AS kind FROM duckdb_tables() "
             "WHERE database_name = 'lake' UNION ALL "
             "SELECT schema_name, view_name, 'view' FROM duckdb_views() "
             "WHERE database_name = 'lake' AND NOT internal ORDER BY 1, 2", "objects") or []
    report["objects"] = objs
    say("\n== Q5 lake objects (%d)" % len(objs))
    for o in objs:
        say("  %-6s %s.%s" % (o["kind"], o["schema_name"], o["table_name"]))

    boards = {}
    for table in ("leaderboard", "hero_leaderboard"):
        cols = describe(table)
        say("\n== Q1 %s columns" % table)
        for c, t in cols:
            say("  %-32s %s" % (c, t))
        if not cols:
            continue
        info = {"columns": cols}
        info["time"] = pick(cols, "snapshot", "fetched", "captured", "created", "updated",
                            "time", "date", types=("TIMESTAMP", "DATE"))
        info["region"] = pick(cols, "region")
        info["hero"] = pick(cols, "hero_id", "hero")
        info["name"] = pick(cols, "account_name", "name", types=("VARCHAR",))
        info["account"] = pick(cols, "account_id", "steam_id", types=("INT", "BIGINT", "UBIGINT"))
        info["possible"] = pick(cols, "possible_account")
        info["rank"] = pick(cols, "rank", "position", "pos")
        info["season"] = pick(cols, "leaderboard_id", "season")
        say("  picked: " + ", ".join("%s=%s" % (k, info[k]) for k in
                                      ("time", "region", "hero", "name", "account",
                                       "possible", "rank", "season")))
        boards[table] = info

        # ---- Q2: snapshots -------------------------------------------------
        t = info["time"]
        if t:
            r = q("SELECT count(*) AS n, count(DISTINCT %s) AS snaps, "
                  "CAST(min(%s) AS VARCHAR) AS first, CAST(max(%s) AS VARCHAR) AS last "
                  "FROM %s" % (I(t), I(t), I(t), table), table + " snapshots")
            if r:
                info["snapshots"] = r[0]
                say("  Q2 %s rows, %s distinct %s, %s .. %s"
                    % (r[0]["n"], r[0]["snaps"], t, r[0]["first"], r[0]["last"]))
        else:
            r = q("SELECT count(*) AS n FROM %s" % table, table + " count")
            info["snapshots"] = r[0] if r else None
            say("  Q2 no time column; rows: %s" % (r[0]["n"] if r else "?"))
        if info["region"]:
            r = q("SELECT CAST(%s AS VARCHAR) AS region, count(*) AS n FROM %s "
                  "GROUP BY 1 ORDER BY 2 DESC" % (I(info["region"]), table), table + " regions")
            info["regions"] = r
            say("  regions: %s" % ", ".join("%s=%s" % (x["region"], x["n"]) for x in (r or [])))
        r = q("SELECT * FROM %s LIMIT 3" % table, table + " sample")
        info["sample"] = [{k: str(v)[:120] for k, v in row.items()} for row in (r or [])]
        say("  sample: %s" % json.dumps(info["sample"])[:1200])

    # ---- Q3/Q4: newest snapshot vs live API --------------------------------
    report["boards"] = boards
    report["compare"] = []

    def latest(table, region, hero=None):
        b = boards.get(table)
        if not b or not b["name"]:
            return None
        where = []
        if b["region"]:
            where.append("CAST(%s AS VARCHAR) = '%s'" % (I(b["region"]), region))
        if hero is not None and b["hero"]:
            where.append("%s = %d" % (I(b["hero"]), hero))
        w = (" WHERE " + " AND ".join(where)) if where else ""
        if b["time"]:
            w2 = (w + " AND " if w else " WHERE ") + "%s = (SELECT max(%s) FROM %s%s)" % (
                I(b["time"]), I(b["time"]), table, w)
        else:
            w2 = w
        sel = [I(b["name"]) + " AS name"]
        if b["account"]:
            sel.append(I(b["account"]) + " AS account_id")
        if b["rank"]:
            sel.append(I(b["rank"]) + " AS rank")
        order = (" ORDER BY %s" % I(b["rank"])) if b["rank"] else ""
        return q("SELECT %s FROM %s%s%s LIMIT 1000" % (", ".join(sel), table, w2, order),
                 "latest %s %s %s" % (table, region, hero))

    for region in REGIONS:
        live_gen = api("/v1/leaderboard/%s" % urllib.parse.quote(region)) or []
        lake_gen = latest("leaderboard", region) or []
        gen_names = {norm(e.get("account_name")) for e in live_gen}
        lake_gen_ids = {r.get("account_id") for r in lake_gen if r.get("account_id") is not None}
        for hero in [None] + HEROES:
            if hero is None:
                live, lk, label = live_gen, lake_gen, "general"
            else:
                live = api("/v1/leaderboard/%s/%d" % (urllib.parse.quote(region), hero)) or []
                lk = latest("hero_leaderboard", region, hero) or []
                label = "hero %d" % hero
            ln = [norm(e.get("account_name")) for e in live]
            kn = [norm(r.get("name")) for r in lk]
            top = min(len(ln), len(kn), 100)
            row = {"region": region, "board": label, "live_rows": len(ln), "lake_rows": len(kn),
                   "name_overlap_top100": len(set(ln[:100]) & set(kn[:100])),
                   "same_order_top%d" % top: sum(1 for i in range(top) if ln[i] == kn[i])}
            if hero is not None:
                # Q4: how many hero-board players does each join locate on the general board?
                row["located_by_name_live"] = sum(1 for n in ln[:100] if n in gen_names)
                if lk and "account_id" in lk[0]:
                    row["located_by_account_id_lake"] = sum(
                        1 for r in lk[:100] if r.get("account_id") in lake_gen_ids)
                    row["lake_rows_with_account_id"] = sum(
                        1 for r in lk[:100] if r.get("account_id") is not None)
            report["compare"].append(row)
            say("  Q3/Q4 %s" % json.dumps(row))

    with open(os.path.join(OUT, "probe_lake_boards.json"), "w") as f:
        json.dump(report, f, indent=1, default=str)
    say("\nwrote %s/probe_lake_boards.json" % OUT)
    lake.close()


if __name__ == "__main__":
    sys.exit(main())
