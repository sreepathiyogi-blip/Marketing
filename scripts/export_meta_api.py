#!/usr/bin/env python3
"""
Export Meta Ads data straight from the Meta Marketing API to static JSON files
for the Kenaz Ad Studio dashboard (no Snowflake, no Metabase).

Writes (same format as the Snowflake version, so the dashboard loader is identical):
  data/ads_daily.json  - one row per ad per day, compact column/row format
  data/ads.json        - one record per ad: name, account, status, image, permalink

Run by GitHub Actions every morning (see .github/workflows/daily-meta-api-export.yml).

Required env var:
  META_ACCESS_TOKEN   long-lived token with ads_read (System User token recommended)
Optional:
  META_ACCOUNT_IDS    default "1820431671907314,24539675529051798"  (with or without "act_")
  META_API_VERSION    default "v25.0"
  HISTORY_START       e.g. 2025-10-01  first day to keep (use this once the brand has more history than EXPORT_DAYS).
                                    If the file already starts later, ONLY the missing older days are pulled and
                                    merged in; nothing already saved is re-pulled or lost.
  EXPORT_DAYS         default 180   days of history kept in the file (ignored when HISTORY_START is set)
  REFRESH_DAYS        default 30    days re-pulled on every normal run (Meta restates recent
                                    conversions for weeks, older days are kept from last run)
  CHUNK_DAYS          default 3     size of each insights request (auto-splits further if Meta says it is too big)
  PAGE_LIMIT          default 250   rows per page (auto-shrinks if Meta struggles)
  IMAGE_KEEP_DAYS     default 45    image URLs kept only for ads that spent in this window
  FULL_REFRESH        set to 1 to re-pull all EXPORT_DAYS (first run does this automatically)
  KEEP_HISTORY        default 1     never drop old days from ads_daily.json (its "since" stays fixed,
                                    so older history can live in data/archive/ without a gap)
  OUT_DIR             default "data"
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

API_VERSION = os.getenv("META_API_VERSION", "v25.0")
BASE = f"https://graph.facebook.com/{API_VERSION}"
EXPORT_DAYS = int(os.getenv("EXPORT_DAYS", "180"))
REFRESH_DAYS = int(os.getenv("REFRESH_DAYS", "30"))
CHUNK_DAYS = max(1, int(os.getenv("CHUNK_DAYS", "3")))
PAGE_LIMIT = max(25, int(os.getenv("PAGE_LIMIT", "250")))
IMAGE_KEEP_DAYS = int(os.getenv("IMAGE_KEEP_DAYS", "45"))
FULL_REFRESH = os.getenv("FULL_REFRESH", "").strip().lower() in ("1", "true", "yes")
HISTORY_START = os.getenv("HISTORY_START", "").strip()
KEEP_HISTORY = os.getenv("KEEP_HISTORY", "1").strip().lower() in ("1", "true", "yes")
OUT_DIR = Path(os.getenv("OUT_DIR", "data"))

ACCOUNTS = [
    a.strip().replace("act_", "")
    for a in os.getenv("META_ACCOUNT_IDS", "1820431671907314,24539675529051798").split(",")
    if a.strip()
]
for _a in ACCOUNTS:
    if not re.fullmatch(r"\d+", _a):
        sys.exit(f"Invalid account id: {_a!r}")

COLS = ["ad_id", "date", "spend", "imp", "clicks", "reach", "purchases", "rev",
        "lpv", "atc", "ci", "v3", "tp", "p100"]

INSIGHT_FIELDS = ",".join([
    "ad_id", "ad_name", "adset_id", "adset_name", "campaign_id", "campaign_name", "account_id",
    "spend", "impressions", "reach", "inline_link_clicks",
    "actions", "action_values",
    "video_thruplay_watched_actions", "video_p100_watched_actions",
])
CREATIVE_FIELDS = (
    "name,account_id,effective_status,adset{name},campaign{name},"
    "creative{id,image_url,thumbnail_url,instagram_permalink_url,"
    "effective_object_story_id,object_story_id,video_id,object_type}"
)
STATUS_FIELDS = "name,account_id,effective_status,adset{name},campaign{name}"

PURCHASE_TYPES = ["purchase", "offsite_conversion.fb_pixel_purchase"]
RATE_LIMIT_CODES = {4, 17, 32, 613, 80000, 80001, 80002, 80003, 80004, 80005, 80006, 80008, 80009, 80014}

SESSION = requests.Session()


class MetaError(Exception):
    def __init__(self, err: dict):
        self.err = err or {}
        self.code = self.err.get("code")
        super().__init__(self.err.get("message", "Meta API error"))


# --------------------------------------------------------------------------- API helpers
def api_get(path: str, params: dict | None = None, tries: int = 6) -> dict:
    """GET with retries for rate limits / transient errors. The token travels in a header,
    never in the URL, so it cannot leak through logs or paging links."""
    url = f"{BASE}/{path.lstrip('/')}"
    for attempt in range(1, tries + 1):
        try:
            resp = SESSION.get(url, params=params, timeout=180)
        except requests.RequestException as exc:
            if attempt == tries:
                raise
            print(f"    network error ({type(exc).__name__}), retry {attempt}/{tries - 1}")
            time.sleep(min(15 * attempt, 90))
            continue
        try:
            body = resp.json()
        except ValueError:
            body = {}
        err = body.get("error") if isinstance(body, dict) else None
        if err:
            if err.get("code") == 190:
                sys.exit(
                    "Meta rejected the access token (expired, revoked or missing permission).\n"
                    "Create a new token and update the META_ACCESS_TOKEN secret in GitHub."
                )
            code = err.get("code")
            rate_limited = code in RATE_LIMIT_CODES
            # code 1 = "reduce the amount of data": retrying cannot help, the caller splits the request instead
            transient = code != 1 and (bool(err.get("is_transient")) or code == 2 or resp.status_code in (429, 500, 502, 503, 504))
            if (rate_limited or transient) and attempt < tries:
                wait = min(60 * attempt, 300) if rate_limited else min(15 * attempt, 60)
                print(f"    Meta says slow down/transient (code {code}), waiting {wait}s")
                time.sleep(wait)
                continue
            raise MetaError(err)
        if resp.status_code >= 400:
            if attempt < tries and resp.status_code >= 500:
                time.sleep(min(15 * attempt, 90))
                continue
            raise MetaError({"message": f"HTTP {resp.status_code}", "code": resp.status_code})
        return body
    raise RuntimeError("unreachable")


def paged(path: str, params: dict, tries: int = 6):
    params = dict(params)
    while True:
        body = api_get(path, params, tries)
        yield from body.get("data", [])
        paging = body.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            break
        params["after"] = after


# --------------------------------------------------------------------------- number helpers
def num(v) -> int | float:
    f = float(v or 0)
    return int(f) if f.is_integer() else round(f, 2)


def pick(lst, types) -> int | float:
    """First action type in `types` that has a value > 0 (avoids double counting purchase aliases)."""
    if not isinstance(lst, list):
        return 0
    by_type = {}
    for item in lst:
        try:
            by_type[item.get("action_type")] = float(item.get("value") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
    for t in types:
        if by_type.get(t, 0) > 0:
            return num(by_type[t])
    return 0


def to_row(rec: dict) -> list:
    actions = rec.get("actions")
    values = rec.get("action_values")
    return [
        str(rec["ad_id"]),
        rec["date_start"],
        round(float(rec.get("spend") or 0), 2),
        int(float(rec.get("impressions") or 0)),
        int(float(rec.get("inline_link_clicks") or 0)),
        int(float(rec.get("reach") or 0)),
        pick(actions, PURCHASE_TYPES),
        pick(values, PURCHASE_TYPES),
        pick(actions, ["landing_page_view"]),
        pick(actions, ["add_to_cart"]),
        pick(actions, ["initiate_checkout"]),
        pick(actions, ["video_view"]),                              # 3-second views
        pick(rec.get("video_thruplay_watched_actions"), ["video_view"]),
        pick(rec.get("video_p100_watched_actions"), ["video_view"]),
    ]


# --------------------------------------------------------------------------- fetching
def fetch_insights(acc: str, start: dt.date, end: dt.date, limit: int = PAGE_LIMIT) -> list[dict]:
    params = {
        "level": "ad",
        "time_increment": 1,
        "time_range": json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
        "fields": INSIGHT_FIELDS,
        "limit": limit,
        "filtering": json.dumps([{"field": "impressions", "operator": "GREATER_THAN", "value": 0}]),
    }
    try:
        return list(paged(f"act_{acc}/insights", params, tries=2))   # one quick retry, then split
    except MetaError as exc:
        heavy = exc.code in (1, 2) or "reduce" in str(exc).lower() or "temporarily" in str(exc).lower()
        if not heavy:
            raise
        if start < end:                                   # 1) ask for fewer days at once
            mid = start + (end - start) // 2
            print(f"    {acc} {start}..{end}: too heavy for Meta, splitting")
            return (fetch_insights(acc, start, mid, limit)
                    + fetch_insights(acc, mid + dt.timedelta(days=1), end, limit))
        if limit > 25:                                    # 2) single day: ask for smaller pages
            smaller = max(25, limit // 4)
            print(f"    {acc} {start}: retrying with page size {smaller}")
            return fetch_insights(acc, start, end, smaller)
        raise


def fetch_objects(ids: list[str], fields: str, batch: int) -> dict:
    """Read many ads at once via ?ids=a,b,c. If a batch fails, split it; unreadable ads are skipped."""
    out: dict = {}

    def go(chunk: list[str]):
        try:
            out.update(api_get("", {"ids": ",".join(chunk), "fields": fields}))
        except MetaError:
            if len(chunk) == 1:
                return
            half = len(chunk) // 2
            go(chunk[:half])
            go(chunk[half:])

    for i in range(0, len(ids), batch):
        go(ids[i:i + batch])
    return out


# --------------------------------------------------------------------------- files
def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------- main
def main() -> None:
    token = os.getenv("META_ACCESS_TOKEN", "").strip()
    if not token:
        sys.exit("META_ACCESS_TOKEN is not set. Add it in GitHub: Settings > Secrets and variables > Actions.")
    SESSION.headers["Authorization"] = f"Bearer {token}"

    started = time.time()
    today = dt.date.today()
    if HISTORY_START:
        try:
            full_since = dt.date.fromisoformat(HISTORY_START)
        except ValueError:
            sys.exit(f"HISTORY_START must look like 2025-10-01 (got {HISTORY_START!r})")
    else:
        full_since = today - dt.timedelta(days=EXPORT_DAYS)
    wanted_accounts = sorted(f"act_{a}" for a in ACCOUNTS)

    existing = load_json(OUT_DIR / "ads_daily.json") or {}
    prev_ads = (load_json(OUT_DIR / "ads.json") or {}).get("ads", {})

    compatible = bool(
        not FULL_REFRESH
        and existing.get("rows")
        and existing.get("cols") == COLS
        and existing.get("source") == "meta_api"
        and sorted(existing.get("accounts", [])) == wanted_accounts
    )
    existing_since = None
    if compatible:
        try:
            existing_since = dt.date.fromisoformat(str(existing.get("since")))
        except ValueError:
            compatible = False
    incremental = compatible and existing_since <= full_since      # file already reaches back far enough
    extend = compatible and existing_since > full_since            # file starts too late: add the older days

    recent_start = max(full_since, today - dt.timedelta(days=REFRESH_DAYS))
    if incremental:
        windows = [(recent_start, today)]
        mode = f"incremental (re-pulling last {(today - recent_start).days + 1} days)"
    elif extend and recent_start > existing_since:
        windows = [(full_since, existing_since - dt.timedelta(days=1)), (recent_start, today)]
        mode = (f"EXTEND BACK to {full_since}: pulling only {full_since} .. {existing_since - dt.timedelta(days=1)} "
                f"+ the last {(today - recent_start).days + 1} days; days already saved are kept")
    else:
        windows = [(full_since, today)]
        mode = "FULL backfill"
        compatible = incremental = extend = False
    fetch_since = windows[-1][0]                       # rows from here on are replaced by the fresh pull
    # first day kept in the file: never moves forward once set (nothing is ever dropped)
    window_since = full_since
    if incremental and KEEP_HISTORY:
        window_since = min(existing_since, full_since)
    print(f"Meta API {API_VERSION}: {len(ACCOUNTS)} account(s), {mode}")

    # 1) daily insights for the windows
    fetched: dict[tuple, list] = {}
    info: dict[str, dict] = {}
    for acc in ACCOUNTS:
        n_acc = 0
        for w_start, w_end in windows:
            cur = w_start
            while cur <= w_end:
                stop = min(cur + dt.timedelta(days=CHUNK_DAYS - 1), w_end)
                chunk = fetch_insights(acc, cur, stop)
                print(f"    act_{acc} {cur}..{stop}: {len(chunk):,} rows")
                for rec in chunk:
                    if not rec.get("ad_id") or not rec.get("date_start"):
                        continue
                    row = to_row(rec)
                    fetched[(row[0], row[1])] = row
                    info[row[0]] = {
                        "n": rec.get("ad_name") or "",
                        "acc": f"act_{rec.get('account_id') or acc}",
                        "camp": rec.get("campaign_name") or "",
                        "adset": rec.get("adset_name") or "",
                    }
                    n_acc += 1
                cur = stop + dt.timedelta(days=1)
        print(f"  act_{acc}: {n_acc:,} ad-day rows")

    if not fetched:
        sys.exit("Meta returned no insight rows - refusing to overwrite the existing data files.")

    # 2) merge with the days we keep from the previous run
    rows_by_key = dict(fetched)
    if incremental or extend:
        for row in existing["rows"]:
            if window_since.isoformat() <= row[1] < fetch_since.isoformat():
                rows_by_key.setdefault((row[0], row[1]), row)
    rows = sorted(rows_by_key.values(), key=lambda r: (r[1], r[0]))
    rows = [r for r in rows if r[2] > 0 or r[3] > 0]
    total_spend = sum(r[2] for r in rows)
    print(f"  total: {len(rows):,} rows, {len({r[0] for r in rows}):,} ads, spend {total_spend:,.0f}")
    if total_spend <= 0:
        sys.exit("Total spend is 0 - something is wrong, not writing files.")

    # 3) ad records: names, status, creative
    last_spend: dict[str, str] = {}
    for r in rows:
        if r[2] > 0 and r[1] > last_spend.get(r[0], ""):
            last_spend[r[0]] = r[1]
    ads: dict[str, dict] = {}
    for ad_id in {r[0] for r in rows}:
        rec = {"n": "", "acc": "", "camp": "", "adset": ""}
        rec.update(prev_ads.get(ad_id, {}))
        rec.update(info.get(ad_id, {}))
        rec["last"] = last_spend.get(ad_id, "")
        ads[ad_id] = rec

    cutoff = (today - dt.timedelta(days=IMAGE_KEEP_DAYS)).isoformat()
    recent_ids = sorted(i for i, rec in ads.items() if rec["last"] >= cutoff)
    other_ids = sorted(i for i, rec in ads.items() if rec["last"] < cutoff and (not rec.get("st") or not rec.get("n") or not rec.get("acc")))
    print(f"  fetching creatives for {len(recent_ids):,} recent ads, status for {len(other_ids):,} older ads")

    details = fetch_objects(recent_ids, CREATIVE_FIELDS, batch=25)
    details.update(fetch_objects(other_ids, CREATIVE_FIELDS, batch=25))
    for ad_id, obj in details.items():
        rec = ads.get(ad_id)
        if rec is None:
            continue
        rec["st"] = obj.get("effective_status") or rec.get("st", "")
        rec["n"] = rec.get("n") or obj.get("name") or ""
        if not rec.get("acc") and obj.get("account_id"):
            rec["acc"] = f"act_{obj['account_id']}"
        rec["camp"] = rec.get("camp") or (obj.get("campaign") or {}).get("name", "")
        rec["adset"] = rec.get("adset") or (obj.get("adset") or {}).get("name", "")
        if "creative" in obj:
            cr = obj.get("creative") or {}
            rec["img"] = cr.get("image_url") or cr.get("thumbnail_url") or ""
            rec["ig"] = cr.get("instagram_permalink_url") or ""
            rec["story"] = cr.get("effective_object_story_id") or cr.get("object_story_id") or ""
            rec["vid"] = cr.get("video_id") or ""
            rec["type"] = cr.get("object_type") or ""
    for rec in ads.values():          # signed image links expire; keep them only for recent ads
        if rec["last"] < cutoff:
            rec["img"] = ""

    # 4) write
    generated = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    write_json(OUT_DIR / "ads_daily.json", {
        "generated_at": generated,
        "source": "meta_api",
        "since": window_since.isoformat(),
        "until": today.isoformat(),
        "accounts": wanted_accounts,
        "cols": COLS,
        "rows": rows,
    })
    write_json(OUT_DIR / "ads.json", {"generated_at": generated, "ads": ads})
    for name in ("ads_daily.json", "ads.json"):
        print(f"  wrote {OUT_DIR / name}  ({(OUT_DIR / name).stat().st_size / 1024:,.0f} KB)")
    print(f"Done in {time.time() - started:,.0f}s")


if __name__ == "__main__":
    main()
