#!/usr/bin/env python3
"""
Viral Content Sync — Facebook edition (Supabase)
-------------------------------------------------
Scrapes the competitors' public Facebook PAGES via Apify (page info for
follower counts, then recent posts), keeps the standout posts, and UPSERTS
into the Supabase `posts` table.

Same logic as the Instagram radar, adapted to Facebook:
  * reactions  -> stored in `likes` (Apify's `likes` = all reactions)
  * comments   -> `comments`
  * shares     -> `shares`   (new: on Facebook a share is the strongest signal)
  * video views-> `views`    (new, shown on the card when Facebook reports it)

A post is kept when it clears a small noise floor AND passes ANY of three
tests:
  1. engagement rate  >= MIN_ER          (reactions+comments+shares / followers)
  2. comments         >= MIN_COMMENTS
  3. engagements      >= OUTLIER_X x that page's OWN median engagements
On top of that, every page always contributes its TOP_N_PER_COMP best posts.

Only public Facebook Pages can be scraped — personal profiles cannot.

Env (required): TRACKER (default "FB"; this script only handles FB), APIFY_TOKEN, SUPABASE_URL,
                SUPABASE_SERVICE_ROLE_KEY
Env (tuning, all optional -- set as GitHub Actions *Variables*):
     MIN_ER (0.01)  MIN_COMMENTS (10)  MIN_ENGAGE (20)  OUTLIER_X (1.5)
     TOP_N_PER_COMP (3)  MAX_PER_COMP (15)  DAYS_BACK (60)
     RESULTS_LIMIT (40)  MAX_ROWS (2500)
"""

import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

TRACKER = (os.environ.get("TRACKER") or "FB").strip().upper()
SUPABASE_URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")

POLL_INTERVAL = 30
POLL_TIMEOUT = 1500          # Facebook scrapes are slower than Instagram
PROTECTED = ("拍摄中", "已处理")

PAGES_ACTOR = "apify~facebook-pages-scraper"
POSTS_ACTOR = "apify~facebook-posts-scraper"


def _envf(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return float(default)


def _envi(name, default):
    try:
        return int(float(os.environ.get(name) or default))
    except ValueError:
        return int(default)


# --- tuning knobs. Facebook pages usually have more followers and a lower
#     engagement rate than IG accounts, so the defaults are a bit looser. ---
MIN_ER         = _envf("MIN_ER", 0.01)
MIN_COMMENTS   = _envi("MIN_COMMENTS", 10)
MIN_ENGAGE     = _envi("MIN_ENGAGE", 20)
OUTLIER_X      = _envf("OUTLIER_X", 1.5)
TOP_N_PER_COMP = _envi("TOP_N_PER_COMP", 3)
MAX_PER_COMP   = _envi("MAX_PER_COMP", 15)
DAYS_BACK      = _envi("DAYS_BACK", 60)
RESULTS_LIMIT  = _envi("RESULTS_LIMIT", 40)   # posts scraped per page (costs $)
MAX_ROWS       = _envi("MAX_ROWS", 2500)

# same weights as the viral_score generated column in schema.sql
W_COMMENT, W_SHARE = 3, 5


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _request(url, method="GET", data=None, headers=None, timeout=60):
    hdrs = headers or {}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                return raw
    except urllib.error.HTTPError as exc:
        print(f"  HTTP {exc.code} for {method} {url[:100]}")
        print(f"  Response: {exc.read().decode('utf-8', errors='replace')[:400]}")
        raise


def sb(path, method="GET", data=None, prefer=None):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key}  # new-style keys are not JWTs: apikey header only
    if prefer:
        headers["Prefer"] = prefer
    return _request(f"{SUPABASE_URL}/rest/v1/{path}", method, data, headers, 60)


# ---------------------------------------------------------------------------
# Facebook page handles
# ---------------------------------------------------------------------------

NON_PAGE = {"share", "watch", "reel", "reels", "story.php", "permalink.php",
            "photo", "photo.php", "photos", "videos", "groups", "events",
            "posts", "hashtag", "people", "login", "l.php"}


def page_handle(value):
    """'@ShirleyWellness', 'facebook.com/ShirleyWellness/', 'm.facebook.com/…',
    'facebook.com/profile.php?id=123' -> 'shirleywellness' / '123'.
    Returns '' for links that are not a page (posts, share links, groups)."""
    n = (value or "").strip()
    if not n:
        return ""
    if "facebook.com" in n or "fb.com" in n or n.startswith("http"):
        if not n.startswith("http"):
            n = "https://" + n
        u = urllib.parse.urlparse(n)
        parts = [p for p in u.path.split("/") if p]
        if parts and parts[0] == "profile.php":
            return (urllib.parse.parse_qs(u.query).get("id") or [""])[0].strip()
        if parts and parts[0] == "people" and len(parts) >= 3:
            return parts[2].strip().lower()           # /people/Name/123/
        if parts and parts[0] == "pg" and len(parts) >= 2:
            parts = parts[1:]                         # /pg/Name/…
        if not parts or parts[0].lower() in NON_PAGE:
            return ""
        return parts[0].strip().lower()
    return n.lstrip("@").strip().lower()


def page_url(handle):
    if handle.isdigit():
        return f"https://www.facebook.com/profile.php?id={handle}"
    return f"https://www.facebook.com/{handle}/"


def fetch_competitors():
    rows = sb(f"competitors?select=username&tracker=eq.{TRACKER}&active=is.true")
    handles = []
    for r in rows:
        raw = (r.get("username") or "").strip()
        h = page_handle(raw)
        if not h:
            print(f"  WARNING: skipping — not a Facebook page link: {raw[:60]}")
            continue
        if h not in handles:
            handles.append(h)
    return handles


# ---------------------------------------------------------------------------
# Apify
# ---------------------------------------------------------------------------


def run_actor(token, actor_id, actor_input, label):
    print(f"[{label}] {actor_id}...")
    result = _request(f"https://api.apify.com/v2/acts/{actor_id}/runs?token={token}",
                      "POST", actor_input, timeout=120)
    run_id = result["data"]["id"]
    print(f"  run {run_id}")
    deadline = time.time() + POLL_TIMEOUT
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        st = _request(f"https://api.apify.com/v2/actor-runs/{run_id}?token={token}",
                      timeout=30)["data"]
        print(f"  {st['status']}")
        if st["status"] == "SUCCEEDED":
            items = _request(
                f"https://api.apify.com/v2/datasets/{st['defaultDatasetId']}/items"
                f"?token={token}&clean=true", timeout=180)
            return items if isinstance(items, list) else []
        if st["status"] in ("FAILED", "ABORTED", "TIMED-OUT"):
            raise RuntimeError(f"Apify run ended: {st['status']}")
    try:
        _request(f"https://api.apify.com/v2/actor-runs/{run_id}/abort?token={token}",
                 "POST", timeout=30)
        print(f"  aborted {run_id} to stop billing")
    except Exception as exc:
        print(f"  WARNING: could not abort {run_id}: {exc}")
    raise TimeoutError(f"run {run_id} exceeded {POLL_TIMEOUT}s — fewer competitors "
                       f"or a higher POLL_TIMEOUT needed")


# ---------------------------------------------------------------------------
# Transform
# ---------------------------------------------------------------------------


def _int(v):
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def parse_date(p):
    v = p.get("time") or p.get("timestamp")
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, tz=timezone.utc).date().isoformat()
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
    return None


VIDEO_KEYS = ("browser_native_hd_url", "browser_native_sd_url",
              "playable_url_quality_hd", "playable_url", "hd_url", "sd_url",
              "videoUrl", "video_url", "url_hd", "url_sd")
THUMB_KEYS = ("thumbnail", "thumbnailUrl", "thumbnail_url", "image", "photo_image",
              "preferred_thumbnail", "uri")


def _dig(obj, keys, depth=0):
    """First http(s) string found under any of `keys`, searched breadth-first
    through nested dicts/lists (Apify's media objects vary by post type)."""
    if depth > 4 or obj is None:
        return None
    if isinstance(obj, dict):
        for k in keys:
            v = obj.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v
            if isinstance(v, dict):
                got = _dig(v, keys, depth + 1)
                if got:
                    return got
        for v in obj.values():
            if isinstance(v, (dict, list)):
                got = _dig(v, keys, depth + 1)
                if got:
                    return got
    elif isinstance(obj, list):
        for v in obj:
            got = _dig(v, keys, depth + 1)
            if got:
                return got
    return None


def post_type(p, url):
    media = p.get("media") or []
    if p.get("isVideo"):
        return "Reel" if "/reel" in (url or "") else "Video"
    if isinstance(media, list) and len(media) > 1:
        return "Album"
    if media:
        return "Photo"
    if p.get("link") or p.get("previewTitle"):
        return "Link"
    return "Text"


HASHTAG_RE = re.compile(r"#([\w一-鿿]+)")


def owner_of(p, lookup):
    """Which competitor handle does this post belong to?"""
    for v in (p.get("facebookUrl"), p.get("inputUrl"), p.get("pageUrl"),
              (p.get("user") or {}).get("profileUrl")):
        h = page_handle(v) if isinstance(v, str) else ""
        if h and h in lookup:
            return lookup[h]
    for v in (p.get("pageName"), (p.get("user") or {}).get("name"),
              (p.get("user") or {}).get("id"), p.get("pageId")):
        if isinstance(v, (str, int)) and str(v).strip().lower() in lookup:
            return lookup[str(v).strip().lower()]
    return None


def to_rows(posts, followers_map, lookup, today):
    by_comp, nofol, broken, orphan = {}, 0, 0, 0
    seen = set()
    for p in posts:
        if p.get("error") or not (p.get("postId") or p.get("url")):
            broken += 1
            continue
        u = owner_of(p, lookup)
        if not u:
            orphan += 1
            continue
        fol = followers_map.get(u, 0)
        if not fol:
            nofol += 1
            continue
        url = p.get("url") or p.get("topLevelUrl") or ""
        pid = str(p.get("postId") or "").strip() or re.sub(r"\W+", "_", url)[-80:]
        if pid in seen:
            continue
        seen.add(pid)
        likes = _int(p.get("likes") or p.get("reactionsCount") or p.get("topReactionsCount"))
        comments = _int(p.get("comments") or p.get("commentsCount"))
        shares = _int(p.get("shares") or p.get("sharesCount"))
        views = _int(p.get("viewsCount") or p.get("videoPostViewCount") or p.get("videoViewCount"))
        text = p.get("text") or p.get("postText") or ""
        pt = post_type(p, url)
        media = p.get("media") or []
        is_video = bool(p.get("isVideo")) or pt in ("Video", "Reel")
        eng = likes + comments + shares
        by_comp.setdefault(u, []).append({
            "row": {
                "post_id": pid,
                "tracker": TRACKER,
                "competitor": u,
                "caption": text[:5000],
                "post_type": pt,
                "likes": likes,
                "comments": comments,
                "shares": shares,
                "views": views,
                "followers": fol,
                "post_date": parse_date(p),
                "post_url": url or page_url(u),
                "thumbnail_url": _dig(media, THUMB_KEYS),
                "video_url": _dig(media, VIDEO_KEYS) if is_video else None,
                "hashtags": ", ".join(dict.fromkeys(HASHTAG_RE.findall(text))),
                "is_video": is_video,
                "last_synced": today,
            },
            "eng": eng,
            "er": eng / fol,
            "comments": comments,
            "score": (likes + comments * W_COMMENT + shares * W_SHARE) / fol * 100,
        })

    rows, below_total, rescued_total = [], 0, 0
    print(f"  {'专页':<24}{'抓到':>5}{'入选':>5}{'补位':>5}  基准/中位互动")
    for u in sorted(by_comp):
        recs = by_comp[u]
        engs = [r["eng"] for r in recs]
        med = statistics.median(engs) if len(engs) >= 3 else 0
        keep_ids, kept = set(), []
        for r in recs:
            if r["eng"] < MIN_ENGAGE:
                continue
            if (r["er"] >= MIN_ER
                    or r["comments"] >= MIN_COMMENTS
                    or (med > 0 and r["eng"] >= OUTLIER_X * med)):
                keep_ids.add(r["row"]["post_id"])
                kept.append(r)
        passed = len(kept)
        rescued = 0
        if passed < TOP_N_PER_COMP:
            for r in sorted(recs, key=lambda r: -r["score"]):
                if r["row"]["post_id"] in keep_ids:
                    continue
                keep_ids.add(r["row"]["post_id"])
                kept.append(r)
                rescued += 1
                if len(kept) >= TOP_N_PER_COMP:
                    break
        capped = 0
        if len(kept) > MAX_PER_COMP:
            kept.sort(key=lambda r: -r["score"])
            capped = len(kept) - MAX_PER_COMP
            kept = kept[:MAX_PER_COMP]
        below_total += len(recs) - passed
        rescued_total += rescued
        rows.extend(r["row"] for r in kept)
        note = f" · 超额截掉 {capped}" if capped else ""
        print(f"  {u:<24}{len(recs):>5}{len(kept):>5}{rescued:>5}  "
              f"中位 {int(med)} 互动 · {recs[0]['row']['followers']:,} 粉{note}")

    print(f"  ── 合计 {len(rows)} 条入库 "
          f"({len(rows) - rescued_total} 达标 + {rescued_total} 补位) | "
          f"{below_total} 条未达标 | {nofol} 条缺粉丝数 | "
          f"{orphan} 条认不出是哪个专页 | {broken} 条抓取失败")
    if orphan:
        print("  提示: 有帖子认不出专页 —— 多半是 competitors 表里写的是专页显示名,")
        print("        请改成专页网址最后那段(facebook.com/ 后面那一串)。")
    if len(rows) < 20:
        print("  提示: 内容偏少。到仓库 Settings → Variables 调松阈值，例如")
        print("        MIN_ER=0.005  MIN_COMMENTS=5  OUTLIER_X=1.2  TOP_N_PER_COMP=5")
        print("        或在 Supabase 的 competitors 表多加几个竞对专页。")
    return rows


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


def cleanup():
    rows = sb("posts?select=post_id,status,last_synced&order=last_synced.asc.nullsfirst")
    if len(rows) <= MAX_ROWS:
        print(f"[Cleanup] {len(rows)} rows <= {MAX_ROWS}, nothing removed")
        return
    overflow = len(rows) - MAX_ROWS
    victims = [r["post_id"] for r in rows if r.get("status") not in PROTECTED][:overflow]
    if not victims:
        print(f"[Cleanup] WARNING: {overflow} over cap but all rows carry work")
        return
    for i in range(0, len(victims), 100):
        chunk = ",".join('"' + v.replace('"', "") + '"' for v in victims[i:i+100])
        sb(f"posts?post_id=in.({urllib.parse.quote(chunk, safe=',')})",
           method="DELETE", prefer="return=minimal")
    print(f"[Cleanup] removed {len(victims)} oldest unworked rows")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    token = (os.environ.get("APIFY_TOKEN") or "").strip()
    if not token or not SUPABASE_URL or not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("ERROR: APIFY_TOKEN / SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY required")
        sys.exit(1)

    handles = fetch_competitors()
    if not handles:
        print(f"No active {TRACKER} competitors in Supabase — nothing to do.")
        return
    print(f"[{TRACKER}] {len(handles)} pages: {', '.join(handles[:8])}"
          + (" ..." if len(handles) > 8 else ""))
    print(f"  filter: ER>={MIN_ER:.1%} OR comments>={MIN_COMMENTS} OR "
          f"engagements>={OUTLIER_X}x own median | floor {MIN_ENGAGE} | "
          f"keep {TOP_N_PER_COMP}-{MAX_PER_COMP} per page")

    start_urls = [{"url": page_url(h)} for h in handles]

    # lookup: every way a post/page may name a competitor -> its handle
    lookup = {h: h for h in handles}

    # Step 1 — page info (followers)
    pages = run_actor(token, PAGES_ACTOR, {"startUrls": start_urls}, "Step 1 pages")
    followers = {}
    for pg in pages:
        h = None
        for v in (pg.get("facebookUrl"), pg.get("pageUrl"), pg.get("inputUrl"), pg.get("url")):
            c = page_handle(v) if isinstance(v, str) else ""
            if c in lookup:
                h = lookup[c]
                break
        if not h:
            continue
        for alias in (pg.get("title"), pg.get("pageName"), pg.get("pageId"),
                      pg.get("facebookId"), page_handle(pg.get("pageUrl") or "")):
            if isinstance(alias, (str, int)) and str(alias).strip():
                lookup.setdefault(str(alias).strip().lower(), h)
        c = _int(pg.get("followers")) or _int(pg.get("likes"))
        if c:
            followers[h] = c
    print(f"  followers for {len(followers)}/{len(handles)}")
    missing = [h for h in handles if h not in followers]
    if missing:
        print(f"  WARNING: no follower count for {', '.join(missing)} — "
              "their posts are skipped (personal profile? typo? page removed?)")

    # Step 2 — recent posts
    posts = run_actor(token, POSTS_ACTOR,
                      {"startUrls": start_urls, "resultsLimit": RESULTS_LIMIT,
                       "onlyPostsNewerThan": f"{DAYS_BACK} days"}, "Step 2 posts")
    print(f"  scraped {len(posts)} posts (last {DAYS_BACK} days, "
          f"<= {RESULTS_LIMIT}/page)")

    today = datetime.now(timezone.utc).date().isoformat()
    rows = to_rows(posts, followers, lookup, today)
    if rows:
        for i in range(0, len(rows), 100):
            sb("posts?on_conflict=post_id", method="POST", data=rows[i:i+100],
               prefer="resolution=merge-duplicates,return=minimal")
        print(f"[Upsert] {len(rows)} rows written")
        mark = urllib.parse.quote("(转录失败)")
        sb(f"posts?transcript=eq.{mark}&last_synced=eq.{today}",
           method="PATCH", data={"transcript": None}, prefer="return=minimal")
        print("[Upsert] reopened previously-failed transcripts with fresh URLs")
    else:
        print("[Upsert] nothing passed the filter — check the per-page table "
              "above, then loosen the Variables or add more competitors")

    try:
        cleanup()
    except Exception as exc:
        print(f"[Cleanup] skipped ({exc})")

    print("Done.")


if __name__ == "__main__":
    main()
