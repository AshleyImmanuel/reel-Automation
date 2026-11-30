"""Collect free trend signals and print ~15 one-line candidates for Claude.

    python collect_trends.py > trends.txt
    YOUTUBE_API_KEY=... python collect_trends.py > trends.txt    # adds Shorts data

Sources (all free; each one is skipped with a note on stderr if it fails):
  * YouTube Data API v3   - at most 1 search a day (cached in .trends_cache/)
  * Google Trends RSS     - general rising searches, kept only if on-niche
  * Google News RSS       - news search per niche query, last 7 days
  * Reddit public JSON    - top posts of the week in your subreddits
  * notes.txt             - your own lines (sounds, formats you spotted)
  * evergreen seeds       - 3 "what happens if" questions a day

The code dedupes, drops off-niche and brand-unsafe items, ranks by
engagement, recency and number of sources, and keeps the top lines so Claude
reads ~15 short lines instead of ~90. Settings: trends_config.json.
"""

import datetime as dt
import difflib
import email.utils
import json
import math
import os
import random
import re
import ssl
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(ROOT, "trends_config.json")
CACHE = os.path.join(ROOT, ".trends_cache")
UA = "reel-studio-trends/0.1 (personal research script)"
NOW = dt.datetime.now(dt.timezone.utc)

DEFAULTS = {
    "niche": "3D science explainers: the human body, animals, physics, space, everyday 'what happens if' questions",
    "niche_keywords": ["body", "brain", "heart", "stomach", "sleep", "blood", "bone", "skin", "eye",
                       "animal", "shark", "whale", "insect", "spider", "octopus", "bird", "dinosaur",
                       "space", "planet", "moon", "mars", "sun", "asteroid", "black hole", "nasa", "rocket", "star",
                       "physics", "gravity", "ocean", "volcano", "earthquake", "lightning", "science",
                       "study finds", "scientists", "discovery", "experiment", "what happens", "why do", "how does"],
    "subreddits": ["todayilearned", "space", "askscience", "Damnthatsinteresting", "biology", "explainlikeimfive"],
    "news_queries": ["scientists discover", "NASA", "new species", "study human body"],
    "youtube_query": "what happens if science|space|body|animal",
    "geo": "US",
    "lang": "en-US",
    "max_items": 15,
    "max_age_days": 10,
    "evergreen_per_day": 3,
    "blocklist": ["killed", "dies", "died", "dead", "death", "shooting", "murder", "war", "attack", "terror",
                  "election", "president", "senate", "congress", "trump", "biden", "democrat", "republican",
                  "politic", "lawsuit", "nsfw", "porn", "sex", "suicide", "abuse", "crash", "tragedy",
                  "cure", "vaccine", "cancer treatment", "weight loss", "diet pill", "celebrity", "divorce"],
}

EVERGREEN = [
    "What happens if you swallow gum", "What happens to your body if you stop sleeping",
    "What happens if you fall into a black hole", "What if the Moon disappeared",
    "What happens if you drink too much water", "Why you can't tickle yourself",
    "What happens if you hold your breath too long", "What if you fell into the Mariana Trench",
    "What happens when lightning strikes the ocean", "What happens to your body in space without a suit",
    "What if Earth stopped spinning", "How a shark smells blood from far away",
    "What happens inside your body when you sneeze", "What happens if you get stung by 1000 bees",
    "Why cats always land on their feet", "What happens if you never cut your hair",
    "What if you swallowed a magnet", "What happens to food in your stomach",
    "How an octopus changes colour", "What happens if you touch the Sun",
    "What happens to your brain when you're scared", "What if a tiny asteroid hit your city",
    "Why your stomach growls", "What happens if you crack your knuckles",
    "How a mosquito finds you in the dark", "What if you jumped on Mars",
    "What happens to your blood at high altitude", "How deep can a whale dive",
    "What happens when you get a brain freeze", "What if all the ice on Earth melted",
]

STOP = set("a an the of to in on at for and or is are was were be by with from this that it its as how why "
           "what when you your new after over into than more most about can will just".split())


def log(*a):
    print(*a, file=sys.stderr)


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG):
        with open(CONFIG, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def ssl_context():
    """python.org builds ship without CA certificates; fall back to certifi or macOS's bundle."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    for path in ("/etc/ssl/cert.pem", "/opt/homebrew/etc/ca-certificates/cert.pem"):
        if os.path.exists(path):
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


SSL = ssl_context()


def fetch(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL) as r:
        return r.read()


def age_days(when):
    if when is None:
        return None
    return max(0.0, (NOW - when).total_seconds() / 86400)


def parse_rfc822(s):
    try:
        return email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError):
        return None


def local(tag):
    return tag.rsplit("}", 1)[-1]


def rss_items(xml_bytes):
    root = ET.fromstring(xml_bytes)
    for item in root.iter():
        if local(item.tag) != "item":
            continue
        yield {local(ch.tag): (ch.text or "").strip() for ch in item}


def parse_traffic(s):
    m = re.match(r"([\d,.]+)\s*([KMB]?)", (s or "").replace("+", ""))
    if not m:
        return 0
    n = float(m.group(1).replace(",", ""))
    return int(n * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)])


# --- sources -------------------------------------------------------------------
# each returns a list of {"title", "source", "eng" (raw engagement), "unit", "age"}

def src_youtube(cfg):
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        log("youtube: no YOUTUBE_API_KEY set, skipped (free key: console.cloud.google.com)")
        return []
    os.makedirs(CACHE, exist_ok=True)
    cache = os.path.join(CACHE, f"youtube-{NOW.date()}.json")
    if os.path.exists(cache):
        with open(cache) as f:
            return json.load(f)
    after = (NOW - dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    q = urllib.parse.urlencode({"part": "snippet", "type": "video", "videoDuration": "short", "order": "viewCount",
                                "publishedAfter": after, "maxResults": 25, "q": cfg["youtube_query"],
                                "relevanceLanguage": cfg["lang"][:2], "key": key})
    data = json.loads(fetch("https://www.googleapis.com/youtube/v3/search?" + q))
    ids = [it["id"]["videoId"] for it in data.get("items", []) if it.get("id", {}).get("videoId")]
    out = []
    if ids:
        q2 = urllib.parse.urlencode({"part": "statistics,snippet", "id": ",".join(ids), "key": key})
        stats = json.loads(fetch("https://www.googleapis.com/youtube/v3/videos?" + q2))
        for v in stats.get("items", []):
            sn, st = v["snippet"], v.get("statistics", {})
            when = dt.datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00"))
            out.append({"title": sn["title"], "source": "yt", "eng": int(st.get("viewCount", 0)),
                        "unit": "views", "age": age_days(when)})
    with open(cache, "w") as f:
        json.dump(out, f)
    return out


def src_google_trends(cfg):
    out = []
    for it in rss_items(fetch(f"https://trends.google.com/trending/rss?geo={cfg['geo']}")):
        title = it.get("title", "")
        context = " ".join(v for k, v in it.items() if k.startswith("news_item_title"))
        out.append({"title": title, "source": "gtrends", "eng": parse_traffic(it.get("approx_traffic")),
                    "unit": "searches", "age": age_days(parse_rfc822(it.get("pubDate"))),
                    "context": context, "needs_niche": True})
    return out


def src_google_news(cfg):
    out = []
    hl, gl = cfg["lang"], cfg["geo"]
    for q in cfg["news_queries"]:
        url = ("https://news.google.com/rss/search?" +
               urllib.parse.urlencode({"q": f"{q} when:7d", "hl": hl, "gl": gl, "ceid": f"{gl}:{hl[:2]}"}))
        for it in list(rss_items(fetch(url)))[:12]:
            title = re.sub(r"\s+-\s+[^-]+$", "", it.get("title", ""))   # drop " - Publisher"
            out.append({"title": title, "source": "news", "eng": 0, "unit": "",
                        "age": age_days(parse_rfc822(it.get("pubDate"))), "needs_niche": True})
    return out


def src_reddit(cfg):
    out = []
    for sub in cfg["subreddits"]:
        try:
            data = json.loads(fetch(f"https://www.reddit.com/r/{sub}/top.json?t=week&limit=15"))
        except Exception as e:
            log(f"reddit r/{sub}: skipped ({e.__class__.__name__}: {e})")
            continue
        for ch in data.get("data", {}).get("children", []):
            d = ch.get("data", {})
            if d.get("over_18") or d.get("stickied"):
                continue
            title = re.sub(r"^(TIL|ELI5)[:\s,-]*(that\s+)?", "", d.get("title", ""), flags=re.I)
            when = dt.datetime.fromtimestamp(d.get("created_utc", 0), dt.timezone.utc)
            out.append({"title": title[:140], "source": "reddit", "eng": int(d.get("ups", 0)),
                        "unit": "upvotes", "age": age_days(when)})
    return out


def src_notes(cfg):
    path = os.path.join(ROOT, "notes.txt")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    return [{"title": ln, "source": "notes", "eng": 0, "unit": "", "age": 0.0, "keep": True} for ln in lines]


# --- filtering and ranking -------------------------------------------------------

def tokens(s):
    return {w for w in re.findall(r"[a-z0-9']+", s.lower()) if w not in STOP and len(w) > 2}


def on_niche(item, kws):
    text = (item["title"] + " " + item.get("context", "")).lower()
    return any(k.lower() in text for k in kws)


def unsafe(item, block):
    text = (item["title"] + " " + item.get("context", "")).lower()
    return any(re.search(r"\b" + re.escape(b.lower()), text) for b in block)


def similar(a, b):
    ta, tb = tokens(a), tokens(b)
    if ta and tb and len(ta & tb) / len(ta | tb) >= 0.5:
        return True
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio() >= 0.75


def merge(items):
    groups = []
    for it in items:
        for g in groups:
            if similar(g["title"], it["title"]):
                g["sources"].add(it["source"])
                g["eng"].setdefault(it["unit"], 0)
                g["eng"][it["unit"]] = max(g["eng"][it["unit"]], it["eng"])
                if it["age"] is not None:
                    g["age"] = it["age"] if g["age"] is None else min(g["age"], it["age"])
                g["keep"] = g["keep"] or it.get("keep", False)
                break
        else:
            groups.append({"title": it["title"], "sources": {it["source"]}, "eng": {it["unit"]: it["eng"]},
                           "age": it["age"], "keep": it.get("keep", False)})
    return groups


def score(g, max_age):
    # engagement: log scale, normalised so ~1M views / 50k upvotes / 500k searches ~ 1.0
    ref = {"views": 1e6, "upvotes": 5e4, "searches": 5e5, "": 1}
    eng = max([min(1.0, math.log10(1 + v) / math.log10(1 + ref.get(u, 1))) for u, v in g["eng"].items() if u] or [0])
    rec = 1 - min(1.0, (g["age"] or 0) / max_age)
    multi = min(1.0, (len(g["sources"]) - 1) / 2)
    return 0.5 * eng + 0.3 * rec + 0.2 * multi + (0.3 if g["keep"] else 0)


def human(n):
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if n >= div:
            return f"{n / div:.1f}".rstrip("0").rstrip(".") + suf
    return str(int(n))


def recent_reels(days=5):
    jobs = os.path.join(ROOT, "jobs")
    if not os.path.isdir(jobs):
        return []
    out = []
    for name in sorted(os.listdir(jobs)):
        m = re.match(r"(\d{4}-\d{2}-\d{2})-(.+)", name)
        if m:
            d = dt.date.fromisoformat(m.group(1))
            if (NOW.date() - d).days <= days:
                out.append(m.group(2).replace("-", " "))
    return out


def main():
    cfg = load_config()
    raw = []
    for name, fn in (("youtube", src_youtube), ("google trends", src_google_trends),
                     ("google news", src_google_news), ("reddit", src_reddit), ("notes", src_notes)):
        try:
            got = fn(cfg)
            log(f"{name}: {len(got)} items")
            raw += got
        except Exception as e:
            log(f"{name}: skipped ({e.__class__.__name__}: {e})")

    kept = []
    for it in raw:
        if not it["title"]:
            continue
        if unsafe(it, cfg["blocklist"]):
            continue
        if it.get("age") is not None and it["age"] > cfg["max_age_days"] and not it.get("keep"):
            continue
        if it.get("needs_niche") and not on_niche(it, cfg["niche_keywords"]):
            continue
        kept.append(it)
    groups = merge(kept)
    groups.sort(key=lambda g: score(g, cfg["max_age_days"]), reverse=True)
    n_ever = cfg["evergreen_per_day"]
    top = groups[: max(0, cfg["max_items"] - n_ever)]
    log(f"kept {len(top)} of {len(raw)} raw items")

    rnd = random.Random(str(NOW.date()))
    done = {t.lower() for t in recent_reels(30)}
    ever = [e for e in EVERGREEN if not any(w in e.lower() for w in done)]
    ever = rnd.sample(ever, min(n_ever, len(ever)))

    print(f"TRENDS {NOW.date()} | niche: {cfg['niche']}")
    for g in top:
        bits = []
        if g["age"] is not None:
            bits.append(f"{g['age']:.0f}d")
        bits += [f"{human(v)} {u}" for u, v in g["eng"].items() if u and v]
        print(f"- [{'+'.join(sorted(g['sources']))}] {g['title']} ({', '.join(bits)})")
    for e in ever:
        print(f"- [evergreen] {e}")
    rr = recent_reels(5)
    if rr:
        print("RECENT REELS (last 5 days, do not repeat): " + "; ".join(rr))


if __name__ == "__main__":
    main()
