#!/usr/bin/env python3
"""
Chorder — guitar chord viewer.

Live-fetches chords/tabs from three real sources:
  * ultimate-guitar.com  (search + full tab content + tuning metadata)
  * amdm.ru              (search + chord-over-lyrics blocks + diagram library)
  * amdm.one             (search + chord/lyric rows + inline SVG chord diagrams)
Plus a YouTube search endpoint for the "play along" player.

Everything is fetched live over HTTP at request time (with a short in-memory
cache). Nothing is stored, faked or hallucinated: if a source fails or has no
result, the API says so explicitly.

Stdlib only — no third-party dependencies. Run:  python3 server.py [--port 8765] [--host 0.0.0.0]
"""

import gzip
import html as HTML
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# --------------------------------------------------------------------------
# fetch + cache helpers
# --------------------------------------------------------------------------

_cache = {}
_cache_lock = threading.Lock()


def cached(key, ttl, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now, val)
        if len(_cache) > 400:  # crude bound
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:100]:
                del _cache[k]
    return val


class FetchError(Exception):
    status = None


def fetch(url, timeout=25, retries=2):
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            # HTTP errors (404 etc.) won't fix themselves on retry — surface now
            fe = FetchError(f"HTTP {e.code}: {e.reason}")
            fe.status = e.code
            raise fe
        except Exception as e:  # noqa: BLE001 - report honestly to the caller
            last = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise FetchError(f"{type(last).__name__}: {last}")


# --------------------------------------------------------------------------
# Ultimate Guitar
# --------------------------------------------------------------------------

UG_RENDERABLE = {"Chords", "Tabs", "Official", "Power", "Bass Tabs",
                 "Ukulele Chords", "Drum Tabs", "Chord Pro", "Tab Pro"}


def ug_store_json(page):
    m = re.search(r'<div class="js-store" data-content="(.*?)">', page, re.S)
    if not m:
        raise FetchError("Ultimate Guitar page did not contain its data payload "
                         "(possible block or layout change)")
    return json.loads(HTML.unescape(m.group(1)))


def ug_search(q):
    url = ("https://www.ultimate-guitar.com/search.php?search_type=title&value="
           + urllib.parse.quote(q))
    try:
        page = fetch(url)
    except FetchError as e:
        if e.status == 404:
            return []  # UG answers 404 for queries with no matches — honest "no results"
        raise
    data = ug_store_json(page)
    try:
        results = data["store"]["page"]["data"]["results"]
    except (KeyError, TypeError):
        raise FetchError("Ultimate Guitar search payload missing results")
    items = []
    for r in results[:60]:
        tab_url = r.get("tab_url") or ""
        if "pro/?app_utm" in tab_url or not tab_url:
            continue  # marketing/app links, not a real tab page
        typ = r.get("type") or "?"
        items.append({
            "artist": r.get("artist_name", ""),
            "song": r.get("song_name", ""),
            "type": typ,
            "url": tab_url,
            "votes": r.get("votes"),
            "rating": r.get("rating"),
            "difficulty": r.get("difficulty") or "",
            "tonality": r.get("tonality_name") or "",
            "renderable": typ in UG_RENDERABLE,
        })
    return items


_SECTION_WORD = (
    r"(?:verse|chorus|bridge|intro|outro|refrain|pre[- ]?chorus|post[- ]?chorus|"
    r"hook|solo|instrumental|interlude|break|coda|vamp|ending|tag|riff|middle[- ]?8|"
    r"куплет|припев|проигрыш|вступление|концовка|кода|интро|аутро|соло|переход)")
# Strict section-label pattern: keyword + optional number/repeats + optional
# short parenthetical + optional trailing colon. Punctuation alone is NOT
# enough: Russian lyric lines routinely end with a colon ("...пожелай мне:"),
# and a short-colon heuristic turned such lyrics into section badges.
_SECTION_RE = re.compile(
    r"^" + _SECTION_WORD + r"\b(?:\s*[0-9x×х]*)?(?:\s*[\[(][^\])]{0,24}[\])])?\s*:?$",
    re.I)
# Lines that CONTAIN a solo reference anywhere ("Guitar solo", "piano solo
# break", "Here the solo comes in") are section labels too — but only while
# the line stays label-short, so lyrics merely mentioning "solo" are safe.
_SOLO_CONTAIN_RE = re.compile(r"\bsolo\b|\bсоло\b", re.I)
_SOLO_LABEL_MAX = 48


def _classify_line(line):
    """Classify a normalized content line (chord markers already inserted)."""
    s = line.strip()
    if not s:
        return "blank"
    bare = re.sub(r"\x01[^\x02]*\x02", "", s).strip()
    if not bare:
        return "chord"
    if re.match(r"^[eBNadg]\s*\|", bare) or "|-" in bare:
        return "tab"
    if _SECTION_RE.match(bare):
        return "section"
    if _SOLO_CONTAIN_RE.search(bare) and len(bare) <= _SOLO_LABEL_MAX:
        return "section"
    return "lyric"


def parse_ug_content(content):
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    rows = []
    prev_blank = False
    for raw in content.split("\n"):
        line = raw
        line = re.sub(r"\[tab\]|\[/tab\]", "", line)
        line = re.sub(r"\[ch\]\s*([^[]*?)\s*\[/ch\]",
                      lambda m: "\x01" + m.group(1).strip() + "\x02", line)
        sec = re.match(r"^\s*\[([^\]\[]+)\]\s*$", line)
        if sec:
            rows.append({"t": "s", "label": sec.group(1).strip()})
            prev_blank = False
            continue
        kind = _classify_line(line)
        if kind == "blank":
            if not prev_blank and rows:
                rows.append({"t": "blank"})
            prev_blank = True
            continue
        prev_blank = False
        if kind == "chord":
            chords = re.findall(r"\x01([^\x02]+)\x02", line)
            rows.append({"t": "chord", "text": line, "chords": chords})
        elif kind == "tab":
            rows.append({"t": "tab", "text": line})
        elif kind == "section":
            chords = re.findall(r"\x01([^\x02]+)\x02", line)
            rows.append({"t": "s",
                         "label": re.sub(r"\x01[^\x02]*\x02", "", line).strip(),
                         "chords": chords})
        else:
            rows.append({"t": "lyric", "text": line})
    return rows


def ug_tab(url):
    page = fetch(url)
    data = ug_store_json(page)
    d = data["store"]["page"]["data"]
    tab = d.get("tab") or {}
    tv = d.get("tab_view") or {}
    wiki = tv.get("wiki_tab") or {}
    content = wiki.get("content")
    if not content:
        raise FetchError("This Ultimate Guitar tab has no readable text content "
                         "(it may be a Pro/Guitar Pro file or access-restricted)")
    meta = tv.get("meta") or {}
    tuning = meta.get("tuning") or {}
    rows = parse_ug_content(content)
    chords = []
    seen = set()
    for r in rows:
        for c in r.get("chords", []):
            if c not in seen:
                seen.add(c)
                chords.append({"name": c, "diagram": {"kind": "library"}})
    versions = []
    for v in tv.get("versions") or []:
        vurl = v.get("tab_url")
        if vurl and v.get("type") in UG_RENDERABLE:
            versions.append({
                "url": vurl, "type": v.get("type", ""), "votes": v.get("votes"),
                "rating": v.get("rating"), "difficulty": v.get("difficulty") or "",
                "tonality": v.get("tonality_name") or "",
            })
    # capo — only when the tab itself states one (content, description or title).
    # UG formats seen in the wild: "Capo 2", "[Capo Fret 7]", "Капо 2".
    capo = None
    cm = re.search(r"(?:capo(?:\s+fret)?|капо)\s+(\d+)",
                   (content + " " + (tab.get("version_description") or "")
                    + " " + (tab.get("song_name") or "")).lower())
    if cm:
        capo = int(cm.group(1))
    # cover art — UG publishes album/artist covers with tab data
    cover = ""
    ac = tab.get("album_cover") or {}
    if ac.get("has_album_cover"):
        cover = (ac.get("web_album_cover") or {}).get("small") or ""
    if not cover:
        rc = tab.get("artist_cover") or {}
        if rc.get("has_artist_cover"):
            cover = (rc.get("web_artist_cover") or {}).get("small") or ""
    return {
        "source": "ultimate-guitar",
        "url": url,
        "title": tab.get("song_name", ""),
        "artist": tab.get("artist_name", ""),
        "type": tab.get("type", ""),
        "tuning": {"name": tuning.get("name", ""), "value": tuning.get("value", ""),
                   "stated": bool(tuning)},
        "key": meta.get("tonality") or tab.get("tonality_name") or "",
        "rows": rows,
        "chords": chords,
        "meta": {
            "votes": tab.get("votes"), "rating": tab.get("rating"),
            "difficulty": tab.get("difficulty") or "",
            "author": wiki.get("username") or "",
            "views": (tv.get("stats") or {}).get("view_total"),
            "original_url": tab.get("tab_url") or url,
        },
        "capo": capo,
        "cover": cover,
        "versions": versions,
        "youtube_query": f"{tab.get('artist_name','')} {tab.get('song_name','')}".strip(),
    }


# --------------------------------------------------------------------------
# amdm.ru
# --------------------------------------------------------------------------

def amdm_artist_views(slug):
    """amdm.ru artist pages publish a per-song view-count table (Просмотров).
    Returns {song_url: views} for joining onto search results."""
    url = "https://amdm.ru/akkordi/" + urllib.parse.quote(slug) + "/"
    page = fetch(url, timeout=25)
    views = {}
    for row in re.findall(r"<tr>(.*?)</tr>", page, re.S):
        um = re.search(r'href="(https://amdm\.ru/akkordi/[^"]+)"\s+class="g-link"', row)
        if not um:
            continue
        nums = re.findall(r'<td class="number[^"]*">\s*([\d,\s]+)\s*</td>', row)
        if nums:
            try:
                views[um.group(1)] = int(nums[-1].replace(",", "").replace(" ", ""))
            except ValueError:
                pass
    return views


def amdm_search(q):
    url = "https://amdm.ru/search/?q=" + urllib.parse.quote(q)
    page = fetch(url)
    items = []
    pat = re.compile(
        r'<td class="artist_name">\s*'
        r'<a href="[^"]*" class="artist">([^<]+)</a>\s*—\s*'
        r'<a href="([^"]+)"\s*class="artist">([^<]+)</a>', re.S)
    for artist, song_url, song in pat.findall(page):
        items.append({
            "artist": HTML.unescape(artist).strip(),
            "song": HTML.unescape(song).strip(),
            "url": song_url,
            "type": "Chords",
            "renderable": True,
        })
    items = items[:60]
    # Enrich with the view counts amdm.ru publishes on artist pages — one
    # fetch per unique artist (bounded), joined by song URL. Missing counts
    # simply stay absent; nothing is guessed.
    slugs = []
    for it in items:
        m = re.match(r"https://amdm\.ru/akkordi/([^/]+)/", it["url"])
        if m and m.group(1) not in slugs:
            slugs.append(m.group(1))
    for slug in slugs[:8]:
        try:
            views = cached("artistviews:" + slug, 1800,
                           lambda s=slug: amdm_artist_views(s))
        except Exception:  # noqa: BLE001 - counts are optional enrichment
            continue
        for it in items:
            if it["url"] in views:
                it["views"] = views[it["url"]]
    return items


def amdm_tab(url):
    page = fetch(url)
    m = re.search(r'<pre itemprop="chordsBlock"[^>]*>(.*?)</pre>', page, re.S)
    if not m:
        raise FetchError("amdm.ru page has no chordsBlock (chord text) — "
                         "layout may have changed or the page is not a chord page")
    block = HTML.unescape(m.group(1))
    block = re.sub(r"<br\s*/?>", "\n", block)
    # chord markers FIRST, then strip any remaining tags
    block = re.sub(r'<div class="podbor__chord" data-chord="([^"]+)"><span>[^<]*</span></div>',
                   lambda mo: "\x01" + mo.group(1) + "\x02", block)
    block = re.sub(r"<[^>]+>", "", block)
    # diagram file mapping straight from the page itself (exact, no guessing)
    file_map = {}
    for fname, cname in re.findall(
            r'<img class="chord" src="/cs/images/chords/svg/([^"]+)" alt="Аккорд ([^"]+)"', page):
        file_map[cname.strip()] = fname
    rows = []
    prev_blank = False
    for raw in block.split("\n"):
        line = raw.rstrip()
        s = line.strip()
        if not s:
            if not prev_blank and rows:
                rows.append({"t": "blank"})
            prev_blank = True
            continue
        prev_blank = False
        kind = _classify_line(line)
        if kind == "chord":
            chords = re.findall(r"\x01([^\x02]+)\x02", line)
            rows.append({"t": "chord", "text": line, "chords": chords})
        elif kind == "tab":
            rows.append({"t": "tab", "text": line})
        elif kind == "section":
            chords = re.findall(r"\x01([^\x02]+)\x02", line)
            rows.append({"t": "s",
                         "label": re.sub(r"\x01[^\x02]*\x02", "", s).strip(),
                         "chords": chords})
        else:
            rows.append({"t": "lyric", "text": line})
    chords, seen = [], set()
    for r in rows:
        for c in r.get("chords", []):
            if c not in seen:
                seen.add(c)
                dia = {"kind": "library"}
                if c in file_map:
                    dia["file"] = file_map[c]
                chords.append({"name": c, "diagram": dia})
    title = re.search(r"<title>([^<]+)</title>", page)
    ttext = HTML.unescape(title.group(1)) if title else ""
    # "Artist - Song, аккорды песни для гитары"
    tm = re.match(r"^(.*?)\s*-\s*(.*?),\s*аккорды", ttext)
    artist, song = (tm.group(1).strip(), tm.group(2).strip()) if tm else ("", ttext)
    return {
        "source": "amdm.ru",
        "url": url,
        "title": song or ttext,
        "artist": artist,
        "type": "Chords",
        "tuning": {"name": "", "value": "", "stated": False},
        "key": "",
        "rows": rows,
        "chords": chords,
        "meta": {"note": "amdm.ru does not state a tuning on the page; "
                         "standard E A D G B E assumed"},
        "versions": [],
        "youtube_query": f"{artist} {song}".strip(),
    }


# --------------------------------------------------------------------------
# amdm.one
# --------------------------------------------------------------------------

def amdmone_search(q):
    url = ("https://amdm.one/?s=" + urllib.parse.quote(q)
           + "&ct_post_type=post:page")
    page = fetch(url)
    items = []
    pat = re.compile(r'<li><a href="([^"]+)"><span>(.*?)\s*<span class="amdm-index__note">([^<]*)</span>', re.S)
    for href, song_html, artist in pat.findall(page):
        song = re.sub(r"<[^>]+>", "", song_html)
        items.append({
            "artist": HTML.unescape(artist).strip(),
            "song": HTML.unescape(song).strip(),
            "url": href,
            "type": "Chords",
            "renderable": True,
        })
    return items[:60]


def _balanced_g(page, gid):
    """Extract <g id="gid">...</g> with depth counting (handles nested g)."""
    start = page.find(f'<g id="{gid}"')
    if start < 0:
        return None
    open_end = page.find(">", start)
    if open_end < 0:
        return None
    depth = 1
    i = open_end + 1
    while depth > 0 and i < len(page):
        ng = page.find("<g", i)
        nclose = page.find("</g>", i)
        if nclose < 0:
            return None
        if 0 <= ng < nclose:
            depth += 1
            i = ng + 2
        else:
            depth -= 1
            i = nclose + 4
    return page[start:i]


def amdmone_tab(url):
    page = fetch(url)
    if "amdm-part" not in page:
        raise FetchError("amdm.one page has no chord sheet markup (amdm-part) — "
                         "layout may have changed or the page is not a chord page")
    # chord diagrams: popover -> aria-label (frets) + inline <g> SVG
    diagrams = {}
    for mo in re.finditer(
            r'id="amdm-diagram-(\d+)"[^>]*>.*?aria-label="([^"]*)"', page, re.S):
        diagrams.setdefault(mo.group(1), mo.group(2))
    inline_svgs = {}
    for mo in re.finditer(r'<g id="amdm-dg-(\d+)">', page):
        g = _balanced_g(page, "amdm-dg-" + mo.group(1))
        if g:
            inline_svgs[mo.group(1)] = g

    def parse_aria(label):
        # "Схема аккорда F#m7: x 9 11 9 10 9, баррэ на 9-м ладу"
        m = re.match(r"Схема аккорда (.+?):\s*([0-9x ]+?)(?:,\s*(.+))?$", label or "")
        if m:
            return m.group(2).strip(), (m.group(3) or "").strip()
        return "", ""

    # content region: from first amdm-sheet/amdm-part onward
    start = page.find('class="amdm-sheet"')
    region = page[start:] if start >= 0 else page

    rows = []
    chords, seen = [], set()
    chord_diagrams = {}  # name -> diagram id

    def add_chord(name, dia_id=None):
        name = name.strip()
        if not name:
            return
        if name not in seen:
            seen.add(name)
            dia = {"kind": "library"}
            if dia_id and dia_id in inline_svgs:
                frets, barre = parse_aria(diagrams.get(dia_id, ""))
                dia = {"kind": "inline", "svg": inline_svgs[dia_id],
                       "viewBox": "-2 0 242 289", "frets": frets, "barre": barre}
            chords.append({"name": name, "diagram": dia})
            if dia_id:
                chord_diagrams[name] = dia_id

    # walk parts in document order
    for part in re.split(r'<div class="amdm-part">', region)[1:]:
        # intro / progression line: <div class="amdm-prog"><b class="amdm-tag">X:</b> ...
        pm = re.match(r'\s*<div class="amdm-prog">(.*?)(?=<div class="amdm-line"|<div class="amdm-label"|$)',
                      part, re.S)
        seg = pm.group(1) if pm else ""
        if seg:
            tagm = re.search(r'<b class="amdm-tag">([^<]+)</b>', seg)
            if tagm:
                rows.append({"t": "s", "label": HTML.unescape(tagm.group(1)).strip()})
            seq = re.sub(r'<b class="amdm-tag">[^<]*</b>', "", seg)
            seq = re.sub(r'<button[^>]*popovertarget="amdm-diagram-(\d+)"[^>]*>([^<]*)</button>',
                         lambda mo: (chord_diagrams.setdefault(mo.group(2).strip(), mo.group(1)),
                                     "\x01" + mo.group(2).strip() + "\x02")[1], seq)
            seq = HTML.unescape(re.sub(r"<[^>]+>", "", seq)).strip()
            if seq:
                found = re.findall(r"\x01([^\x02]+)\x02", seq)
                for c in found:
                    add_chord(c, chord_diagrams.get(c))
                rows.append({"t": "chord", "text": seq, "chords": found})
        # section label
        for lm in re.finditer(r'<div class="amdm-label">([^<]+)</div>', part):
            rows.append({"t": "s", "label": HTML.unescape(lm.group(1)).strip()})
        # chord+words lines
        for line in re.finditer(
                r'<div class="amdm-line"><div class="amdm-row">(.*?)</div>'
                r'(?:<div class="amdm-words">(.*?)</div>)?</div>', part, re.S):
            row_html, words = line.group(1), line.group(2) or ""
            row_txt = re.sub(
                r'<button[^>]*popovertarget="amdm-diagram-(\d+)"[^>]*>([^<]*)</button>',
                lambda mo: (add_chord(mo.group(2), mo.group(1)),
                            "\x01" + mo.group(2).strip() + "\x02")[1], row_html)
            row_txt = HTML.unescape(re.sub(r"<[^>]+>", "", row_txt)).strip()
            if row_txt:
                found = re.findall(r"\x01([^\x02]+)\x02", row_txt)
                rows.append({"t": "chord", "text": row_txt, "chords": found})
            words = HTML.unescape(re.sub(r"<br\s*/?>", " ", re.sub(r"<[^>]+>", "", words))).strip()
            if words:
                rows.append({"t": "lyric", "text": words})
        # standalone rows outside amdm-line (e.g. solos)
        stray = re.sub(r'<div class="amdm-line">.*?</div>\s*</div>', "", part, flags=re.S)
        for sm in re.finditer(r'<div class="amdm-row">(.*?)</div>', stray, re.S):
            row_txt = re.sub(
                r'<button[^>]*popovertarget="amdm-diagram-(\d+)"[^>]*>([^<]*)</button>',
                lambda mo: (add_chord(mo.group(2), mo.group(1)),
                            "\x01" + mo.group(2).strip() + "\x02")[1], sm.group(1))
            row_txt = HTML.unescape(re.sub(r"<[^>]+>", "", row_txt)).strip()
            if row_txt:
                found = re.findall(r"\x01([^\x02]+)\x02", row_txt)
                rows.append({"t": "chord", "text": row_txt, "chords": found})

    if not rows:
        raise FetchError("amdm.one page parsed to an empty sheet — layout may have changed")

    title = re.search(r"<title>([^<]+)</title>", page)
    ttext = HTML.unescape(title.group(1)) if title else ""
    tm = re.match(r"^(.*?):\s*аккорды", ttext)
    song = tm.group(1).strip() if tm else ttext
    artist = ""
    desc = ""
    dmeta = re.search(r'<meta name="description" content="([^"]*)"', page)
    if dmeta:
        desc = HTML.unescape(dmeta.group(1))
    dm = re.search(r"песню\s*«[^»]*»\s*(.+?)(?=\s*:|$)", desc)
    if dm:
        phrase = dm.group(1).strip()
        bm = re.search(r"группы\s*«([^»]+)»", phrase)   # prefer the band name
        if bm:
            artist = bm.group(1)
        else:
            artist = re.sub(r"^группы\s+", "", phrase).strip()
    if not artist:
        dm = re.search(r"текст песни\s+(.+?),", ttext)
        if dm:
            artist = re.sub(r"^группы\s+", "", dm.group(1).strip()).strip()
    return {
        "source": "amdm.one",
        "url": url,
        "title": song,
        "artist": artist,
        "type": "Chords",
        "tuning": {"name": "", "value": "", "stated": False},
        "key": "",
        "rows": rows,
        "chords": chords,
        "meta": {"note": "amdm.one does not state a tuning on the page; "
                         "standard E A D G B E assumed"},
        "versions": [],
        "youtube_query": f"{artist} {song}".strip(),
    }


# --------------------------------------------------------------------------
# chord diagram library (amdm.ru static SVGs) — proxied for the frontend
# --------------------------------------------------------------------------

def chord_svg_filename(name):
    # amdm.ru filename encoding (verified against the SVGs' own printed labels):
    # '#' -> 'w' (F#m7 -> Fwm7_0.svg), '/' -> 's' (G/B -> GsB_0.svg,
    # A/G# -> AsGw_0.svg) and '+' -> 'p' (E+ -> Ep_0.svg, A+ -> Ap_0.svg).
    # Apply substitutions BEFORE the character filter — dropped characters
    # silently resolve to a DIFFERENT chord's diagram (wrong chord, 200 OK).
    name = name.replace("#", "w").replace("/", "s").replace("+", "p")
    return re.sub(r"[^A-Za-z0-9bw+\-() ]", "", name) + "_0.svg"


def chordsvg(name):
    fname = chord_svg_filename(name)
    url = "https://amdm.ru/cs/images/chords/svg/" + urllib.parse.quote(fname)
    return fetch(url, timeout=15, retries=1)


# --------------------------------------------------------------------------
# YouTube search (for the play-along player)
# --------------------------------------------------------------------------

def _walk_video_renderers(obj, out):
    if isinstance(obj, dict):
        if "videoRenderer" in obj and isinstance(obj["videoRenderer"], dict):
            out.append(obj["videoRenderer"])
        for v in obj.values():
            _walk_video_renderers(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_video_renderers(v, out)


def youtube_search(q):
    url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(q)
    page = fetch(url, timeout=25)
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", page, re.S)
    if not m:
        raise FetchError("YouTube returned no parseable data (block or layout change)")
    data = json.loads(m.group(1))
    renderers = []
    _walk_video_renderers(data, renderers)
    videos = []
    for vr in renderers:
        vid = vr.get("videoId")
        if not vid:
            continue
        title = (vr.get("title") or {}).get("runs", [{}])[0].get("text", "")
        channel = "?"
        if "ownerText" in vr:
            channel = (vr["ownerText"].get("runs") or [{}])[0].get("text", "?")
        elif "longBylineText" in vr:
            channel = (vr["longBylineText"].get("runs") or [{}])[0].get("text", "?")
        blob = json.dumps(vr)
        dur = ""
        dm = re.search(r'"lengthText"\s*:\s*\{.{0,300}?"simpleText"\s*:\s*"([\d:]+)"', blob, re.S)
        if dm:
            dur = dm.group(1)
        videos.append({"id": vid, "title": title, "channel": channel, "duration": dur})
        if len(videos) >= 8:
            break
    return videos


# --------------------------------------------------------------------------
# Synced lyrics (LRCLIB) — timing source for the karaoke follow-along bar.
# Coverage is best-effort (popular songs yes, deep catalog no); the client
# falls back to a paced highlight when no timing exists, so nothing here is
# load-bearing for songs without synced lyrics.
# --------------------------------------------------------------------------

_LRC_TIME_RE = re.compile(r"\[(\d{1,2}):(\d{2}(?:\.\d{1,3})?)\]")


def parse_lrc(synced):
    """LRC -> [{t: seconds, text}] in time order. Metadata tags ([ar:..]) skipped."""
    if not synced:
        return []
    out = []
    for line in synced.splitlines():
        times = _LRC_TIME_RE.findall(line)
        if not times:
            continue
        text = _LRC_TIME_RE.sub("", line).strip()
        for mm, ss in times:
            out.append({"t": int(mm) * 60 + float(ss), "text": text})
    out.sort(key=lambda x: x["t"])
    return out


def lrclib_lyrics(artist, title):
    """LRCLIB lyrics: prefer synced, fall back to plain. Never fabricates."""
    base = "https://lrclib.net/api"
    data = None
    if artist and title:
        try:
            data = json.loads(fetch(base + "/get?" + urllib.parse.urlencode(
                {"artist_name": artist, "track_name": title}), timeout=20))
        except Exception:
            data = None
    if (not isinstance(data, dict)
            or (not data.get("syncedLyrics") and not data.get("plainLyrics"))) and title:
        try:
            res = json.loads(fetch(base + "/search?" + urllib.parse.urlencode(
                {"q": f"{artist} {title}".strip()}), timeout=20))
            if isinstance(res, list) and res:
                data = res[0]
        except Exception:
            pass
    if not isinstance(data, dict):
        return {"synced": [], "plain": None, "source": None, "matched": ""}
    synced = parse_lrc(data.get("syncedLyrics"))
    plain = data.get("plainLyrics") or None
    return {
        "synced": synced,
        "plain": plain,
        "source": "lrclib" if (synced or plain) else None,
        "matched": f"{data.get('artist') or ''} - {data.get('name') or ''}".strip(" -"),
    }


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

SOURCES = {
    "ug": ("ultimate-guitar", ug_search, ug_tab),
    "amdm": ("amdm.ru", amdm_search, amdm_tab),
    "amdmone": ("amdm.one", amdmone_search, amdmone_tab),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "Chorder/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, body, ctype="application/json; charset=utf-8", raw=False):
        data = body if raw else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json_error(self, code, msg):
        self._send(code, {"error": msg})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path

        try:
            if path in ("/", "/index.html"):
                with open(os_path("index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8", raw=True)
                return

            if path == "/favicon.png":
                with open(os_path("favicon.png"), "rb") as f:
                    self._send(200, f.read(), "image/png", raw=True)
                return

            if path == "/api/search":
                q = (qs.get("q", [""])[0]).strip()
                if not q:
                    return self._json_error(400, "missing q parameter")
                want = [s for s in (qs.get("sources", ["ug", "amdm", "amdmone"])[0]).split(",") if s]
                out = {"query": q, "results": {}}
                for s in want:
                    if s not in SOURCES:
                        continue
                    label, search_fn, _ = SOURCES[s]
                    try:
                        items = cached("search:" + s + ":" + q.lower(), 600,
                                       lambda: search_fn(q))
                        out["results"][s] = {"status": "ok", "items": items}
                    except FetchError as e:
                        out["results"][s] = {"status": "error", "error": str(e), "items": []}
                    except Exception as e:  # noqa: BLE001
                        out["results"][s] = {"status": "error",
                                             "error": f"{type(e).__name__}: {e}", "items": []}
                return self._send(200, out)

            if path == "/api/tab":
                source = qs.get("source", [""])[0]
                url = qs.get("url", [""])[0]
                if source not in SOURCES or not url:
                    return self._json_error(400, "source and url parameters required")
                label, _, tab_fn = SOURCES[source]
                # only allow fetching from the source's own domains
                host = urllib.parse.urlparse(url).hostname or ""
                allowed = {"ultimate-guitar": ("ultimate-guitar.com",),
                           "amdm.ru": ("amdm.ru",),
                           "amdm.one": ("amdm.one",)}[label]
                if not any(host == a or host.endswith("." + a) for a in allowed):
                    return self._json_error(400, "url host not allowed for this source")
                try:
                    data = cached("tab:" + url, 1800, lambda: tab_fn(url))
                    return self._send(200, data)
                except FetchError as e:
                    return self._json_error(424, str(e))
                except Exception as e:  # noqa: BLE001
                    return self._json_error(500, f"{type(e).__name__}: {e}")

            if path == "/api/chordsvg":
                name = qs.get("name", [""])[0].strip()
                if not name or len(name) > 20:
                    return self._json_error(400, "name parameter required (<=20 chars)")
                try:
                    svg = cached("svg:" + name, 7 * 86400, lambda: chordsvg(name))
                    if "<svg" not in svg:
                        raise FetchError("not an SVG")
                    self._send(200, svg.encode("utf-8"), "image/svg+xml", raw=True)
                    return
                except FetchError:
                    return self._json_error(404, f"no diagram in the amdm.ru library for '{name}'")

            if path == "/api/youtube":
                q = (qs.get("q", [""])[0]).strip()
                if not q:
                    return self._json_error(400, "missing q parameter")
                try:
                    videos = cached("yt:" + q.lower(), 1800, lambda: youtube_search(q))
                    return self._send(200, {"query": q, "videos": videos})
                except FetchError as e:
                    return self._json_error(424, str(e))
                except Exception as e:  # noqa: BLE001
                    return self._json_error(500, f"{type(e).__name__}: {e}")

            if path == "/api/lyrics":
                artist = (qs.get("artist", [""])[0]).strip()
                title = (qs.get("title", [""])[0]).strip()
                if not title and not artist:
                    return self._json_error(400, "artist or title parameter required")
                try:
                    lyrics = cached("lyr:" + (artist + " " + title).lower(), 86400,
                                    lambda: lrclib_lyrics(artist, title))
                    return self._send(200, lyrics)
                except Exception as e:  # noqa: BLE001
                    return self._json_error(500, f"{type(e).__name__}: {e}")

            return self._json_error(404, "not found")
        except Exception as e:  # noqa: BLE001 - never crash the server silently
            self._json_error(500, f"{type(e).__name__}: {e}")


import os  # noqa: E402  (used by os_path below)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def os_path(name):
    return os.path.join(BASE_DIR, name)


def main():
    port = 8765
    host = "0.0.0.0"
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--port" and i + 1 < len(args):
            port = int(args[i + 1])
        elif a == "--host" and i + 1 < len(args):
            host = args[i + 1]
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"Chorder serving on http://{host}:{port}  (ctrl-c to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()