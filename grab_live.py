#!/usr/bin/env python3

# -*- coding: utf-8 -*-

# grab_live.py - fetch live sports streams from 88zhibo and Guazi Sports,
# and emit combined IPTV lists.

# Site 1: https://www.88zhibo.me/
#   list:   homepage HTML, server-rendered <li class="list-group-item group-game-item">
#           live ones carry a button with text "直播中"; each has data-id + /live/{id}/play
#   source: GET /live/{id}/source (Referer: play page)
#           -> {"data": "<6-char prefix><base64 JSON><2-char suffix>"}
#           -> JSON {links: [{url, name, shareLock}]} ; links may be null
#   lines:  "88player.top/m3u8.html?url=<urlencoded m3u8>" -> unwrap inner m3u8 (usable)
#           "play.sportsteam368.com/..." player pages -> Cloudflare-blocked here, skipped
#   Play URLs may carry time-limited auth_key, so re-run to refresh.

# Site 2: Guazi Sports API https://api.46d5umpk.com
#   list:   POST /gz/live/sports?parameter=key, form body parameter=<AES-CBC base64 JSON>
#           queries: {"frame":"0","hot":"0","tag":"0","type":"1"} football,
#                    {"frame":"0","hot":"0","tag":"0","type":"2"} basketball
#           -> {"code":200,"data":"<AES-CBC base64 JSON>"}; m_status "1" means live
#   detail: POST /gz/live/detail?parameter=key, body {"mid": id}
#           -> live_line: [{name, m3u8, url}]; m3u8 URLs carry time-limited auth_key
#   AES-128-CBC with the fixed key/iv below, PKCS#7 padding, stdlib only
#   (the API key/iv are the app's built-in values, same as the public spider).
#   A Guazi failure must never break the 88zhibo output: the whole section is
#   fail-soft and only ever adds channels.

# Site 3: Kafei live API https://kafeizhibo.cc/api/v1/archor
#   list:   GET, returns {"data": [{title, name, match_id, stream_url}]}
#           stream_url is a direct m3u8; no auth params.

# Site 4: 9580 Kanqiu https://www.9580.cc/
#   list:   GET /api/matches.php?t=<ms> (Referer: homepage)
#           -> {"ok":true,"updated":"...","count":N,"matches":[
#               {id, league, home, away, start, end, sport, score,
#                lines:[{name, url, type}]}]}
#           start/end are Beijing wall-clock times ("YYYY-MM-DD HH:MM",
#           end with seconds). No status field: the site itself treats a
#           match as live when start <= now < end (earlyMinutes is 0 in
#           config.js), so the same window rule is used here.
#   lines:  line 1 is a plain m3u8 on hello.ooo0ooo.top (no params);
#           some matches add a second line on pul-tenm.gkykp.com with
#           txSecret/txTime query params, re-signed on every API call
#           (txTime is about 24h ahead of fetch time), so re-run to refresh.
#   A 9580 failure must never break the other sources: fail-soft, adds only.

# Output: txt (name,url per line, TVBox live format) and m3u.

# Usage:
#   python3 grab_live.py [--out-txt PATH] [--out-m3u PATH] [--verify|--no-verify]
#   [--all-lines|--first-line] [--quality hd|ori|ud|sd|ld]

import argparse
import base64
import calendar
import gzip
import json
import re
import sys
import time
import urllib.parse
import urllib.request

BASE = "https://www.88zhibo.me"

UA = "Mozilla/5.0 (Linux; Android 13; iQOO Z9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"

BASKETBALL_LEAGUES = ("NBA", "CBA", "NCAA", "WNBA", "NBL", "韩篮", "澳篮", "欧篮", "篮")

GUAZI_API = "https://api.46d5umpk.com"
KAFEI_API = "https://kafeizhibo.cc/api/v1/archor"
KX9580_API = "https://www.9580.cc/api/matches.php"
GUAZI_KEY = b"KANGEQIU@8868!~."
GUAZI_IV = b"0200010900030207"
GUAZI_HEADERS = {
    "User-Agent": "okhttp/3.12.0",
    "Content-Type": "application/x-www-form-urlencoded",
    "user-platform": "null",
    "client-version": "3.0.1.1",
    "client-channel": "",
    "token": "",
}


# --- AES-128-CBC, stdlib only (encrypt + decrypt, PKCS#7) ---

def _gf_mul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = ((a << 1) ^ (0x1B if a & 0x80 else 0)) & 0xFF
        b >>= 1
    return r


def _gf_pow(a, e):
    r = 1
    while e:
        if e & 1:
            r = _gf_mul(r, a)
        a = _gf_mul(a, a)
        e >>= 1
    return r


def _build_sboxes():
    sbox = [0] * 256
    inv = [0] * 256
    for i in range(256):
        inv_i = 0 if i == 0 else _gf_pow(i, 254)
        s = inv_i ^ ((inv_i << 1) | (inv_i >> 7)) ^ ((inv_i << 2) | (inv_i >> 6)) \
            ^ ((inv_i << 3) | (inv_i >> 5)) ^ ((inv_i << 4) | (inv_i >> 4)) ^ 0x63
        sbox[i] = s & 0xFF
        inv[sbox[i]] = i
    return sbox, inv


_SBOX, _INV_SBOX = _build_sboxes()
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _expand_key(key):
    w = [list(key[i * 4:(i + 1) * 4]) for i in range(4)]
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = [_SBOX[t[1]] ^ _RCON[i // 4 - 1], _SBOX[t[2]], _SBOX[t[3]], _SBOX[t[0]]]
        w.append([w[i - 4][j] ^ t[j] for j in range(4)])
    return w


def _add_rk(s, w, rnd):
    for c in range(4):
        for r in range(4):
            s[r][c] ^= w[rnd * 4 + c][r]


def _sub(s, box):
    for r in range(4):
        for c in range(4):
            s[r][c] = box[s[r][c]]


def _shift_rows(s):
    for r in range(1, 4):
        s[r] = s[r][r:] + s[r][:r]


def _inv_shift_rows(s):
    for r in range(1, 4):
        s[r] = s[r][-r:] + s[r][:-r]


def _mix(s):
    for c in range(4):
        a = [s[r][c] for r in range(4)]
        s[0][c] = _gf_mul(a[0], 2) ^ _gf_mul(a[1], 3) ^ a[2] ^ a[3]
        s[1][c] = a[0] ^ _gf_mul(a[1], 2) ^ _gf_mul(a[2], 3) ^ a[3]
        s[2][c] = a[0] ^ a[1] ^ _gf_mul(a[2], 2) ^ _gf_mul(a[3], 3)
        s[3][c] = _gf_mul(a[0], 3) ^ a[1] ^ a[2] ^ _gf_mul(a[3], 2)


def _inv_mix(s):
    for c in range(4):
        a = [s[r][c] for r in range(4)]
        s[0][c] = _gf_mul(a[0], 14) ^ _gf_mul(a[1], 11) ^ _gf_mul(a[2], 13) ^ _gf_mul(a[3], 9)
        s[1][c] = _gf_mul(a[0], 9) ^ _gf_mul(a[1], 14) ^ _gf_mul(a[2], 11) ^ _gf_mul(a[3], 13)
        s[2][c] = _gf_mul(a[0], 13) ^ _gf_mul(a[1], 9) ^ _gf_mul(a[2], 14) ^ _gf_mul(a[3], 11)
        s[3][c] = _gf_mul(a[0], 11) ^ _gf_mul(a[1], 13) ^ _gf_mul(a[2], 9) ^ _gf_mul(a[3], 14)


def _enc_block(block, w):
    s = [[block[4 * c + r] for c in range(4)] for r in range(4)]
    _add_rk(s, w, 0)
    for rnd in range(1, 10):
        _sub(s, _SBOX)
        _shift_rows(s)
        _mix(s)
        _add_rk(s, w, rnd)
    _sub(s, _SBOX)
    _shift_rows(s)
    _add_rk(s, w, 10)
    return bytes(s[r][c] for c in range(4) for r in range(4))


def _dec_block(block, w):
    s = [[block[4 * c + r] for c in range(4)] for r in range(4)]
    _add_rk(s, w, 10)
    for rnd in range(9, 0, -1):
        _inv_shift_rows(s)
        _sub(s, _INV_SBOX)
        _add_rk(s, w, rnd)
        _inv_mix(s)
    _inv_shift_rows(s)
    _sub(s, _INV_SBOX)
    _add_rk(s, w, 0)
    return bytes(s[r][c] for c in range(4) for r in range(4))


def aes_cbc_encrypt(key, iv, data):
    w = _expand_key(key)
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    out = b""
    prev = iv
    for i in range(0, len(data), 16):
        blk = bytes(a ^ b for a, b in zip(data[i:i + 16], prev))
        prev = _enc_block(blk, w)
        out += prev
    return out


def aes_cbc_decrypt(key, iv, data):
    w = _expand_key(key)
    out = b""
    prev = iv
    for i in range(0, len(data), 16):
        blk = data[i:i + 16]
        out += bytes(a ^ b for a, b in zip(_dec_block(blk, w), prev))
        prev = blk
    pad = out[-1] if out else 0
    return out[:-pad] if 0 < pad <= 16 else out


# --- shared HTTP helpers ---

def http_get(url, timeout=20, referer=None, retries=5):
    # gzip: the site truncates uncompressed chunked responses around 65-81KB;
    # asking for gzip gets the full ~157KB page. Retry on IncompleteRead etc.
    headers = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    if referer:
        headers["Referer"] = referer
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
            if data:
                return data
            raise ValueError("empty response")
        except Exception as e:
            last_exc = e
            print("http_get attempt %d/%d failed: %s: %s" % (attempt, retries, url, e), file=sys.stderr)
            if attempt < retries:
                time.sleep(5 * attempt)
    raise last_exc


def decode_source(raw):
    data = raw.get("data") or ""
    for cand in (data[6:-2], data[6:]):
        try:
            obj = json.loads(base64.b64decode(cand).decode("utf-8"))
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return {}


def unwrap_link(url):
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        for v in q.get("url", []):
            if v.startswith("http") and ".m3u8" in v:
                return v
    except Exception:
        pass
    if ".m3u8" in url and url.startswith("http"):
        return url
    return None


def verify_m3u8(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            head = r.read(512).decode("utf-8", "replace")
            return r.status == 200 and "#EXTM3U" in head
    except Exception:
        return False


def clean_name(s):
    return " ".join(str(s or "").split()).replace(",", "，")


def sport_of(league):
    for k in BASKETBALL_LEAGUES:
        if k in league:
            return "篮球"
    return "足球"


def parse_homepage(html):
    parts = html.split('<li class="list-group-item group-game-item')
    matches = []
    for it in parts[1:]:
        m = re.search(r"/live/(\d+)/play", it)
        if not m:
            continue
        if "直播中" not in it:
            continue
        league = re.search(r'class="game-type">([^<]+)<', it)
        if not league:
            league = re.search(r'<span class="center-block">([^<]{1,12})</span>', it)
        tm = re.search(r'category-game-time">\s*(\d{2}:\d{2})', it)
        if not tm:
            tm = re.search(r'game-time">(\d{2}:\d{2})', it)
        teams = re.findall(r'class="team-name"[^>]*>\s*([^<]+)', it)
        teams = [t.strip() for t in teams if t.strip()]
        if len(teams) < 2:
            continue
        matches.append({
            "id": m.group(1),
            "league": clean_name(league.group(1)) if league else "",
            "time": tm.group(1) if tm else "",
            "home": teams[0],
            "away": teams[1],
        })
    return matches


# --- Guazi Sports ---

def gz_call(path, payload, timeout=20, retries=5):
    body = "parameter=" + urllib.parse.quote(
        base64.b64encode(aes_cbc_encrypt(GUAZI_KEY, GUAZI_IV, json.dumps(payload).encode("utf-8"))).decode("ascii"))
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                GUAZI_API + "/gz/live/" + path + "?parameter=key",
                data=body.encode("ascii"), headers=dict(GUAZI_HEADERS))
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = json.loads(r.read().decode("utf-8", "replace"))
            if raw.get("code") != 200:
                raise ValueError("api code %s" % raw.get("code"))
            data = (raw.get("data") or "").replace("\\", "")
            plain = aes_cbc_decrypt(GUAZI_KEY, GUAZI_IV, base64.b64decode(data))
            return json.loads(plain.decode("utf-8"))
        except Exception as e:
            last_exc = e
            print("gz_call attempt %d/%d failed: %s: %s" % (attempt, retries, path, e), file=sys.stderr)
            if attempt < retries:
                time.sleep(3 * attempt)
    raise last_exc


def gz_fetch_live(all_lines):
    """Return (live_match_count, [(sport, name, url), ...]) for live matches."""
    seen = {}
    for qtype in ("1", "2"):
        try:
            arr = gz_call("sports", {"frame": "0", "hot": "0", "tag": "0", "type": qtype})
        except Exception as e:
            print("guazi sports type=%s failed: %s" % (qtype, e), file=sys.stderr)
            continue
        if not isinstance(arr, list):
            continue
        for m in arr:
            mid = str(m.get("mid") or "")
            if mid and mid not in seen:
                seen[mid] = m
    live = []
    for mid, m in seen.items():
        if str(m.get("m_status")) != "1":
            continue
        home = (m.get("home") or {}).get("name") or ""
        away = (m.get("visiting") or {}).get("name") or ""
        if not home or not away:
            continue
        sport = "足球" if str(m.get("ball_type")) == "1" else "篮球"
        title = clean_name("%s %s vs %s" % (m.get("event_name") or "", home, away))
        live.append((mid, sport, title))
    print("guazi live matches: %d" % len(live))
    channels = []
    for mid, sport, title in live:
        try:
            obj = gz_call("detail", {"mid": int(mid)})
        except Exception as e:
            print("guazi detail mid=%s failed: %s" % (mid, e), file=sys.stderr)
            continue
        lines = obj.get("live_line") or []
        cands = []
        for ln in lines:
            url = ln.get("m3u8") or ""
            if url.startswith("http") and ".m3u8" in url:
                cands.append((clean_name(ln.get("name") or "线路"), url))
        if not cands:
            print("guazi no lines mid=%s (%s)" % (mid, title), file=sys.stderr)
            continue
        use = cands if all_lines else cands[:1]
        for lname, url in use:
            channels.append((sport, "【%s】%s|瓜子·%s" % (sport, title, lname), url))
        time.sleep(0.2)
    return len(live), channels


def kf_fetch_live():
    raw = http_get(KAFEI_API, referer="https://kafeizhibo.cc/live/all")
    data = json.loads(raw.decode("utf-8", "replace"))
    items = data.get("data") or []
    matches = set()
    channels = []
    seen_urls = set()
    for it in items:
        url = (it.get("stream_url") or "").strip()
        if not url.startswith("http") or ".m3u8" not in url or url in seen_urls:
            continue
        seen_urls.add(url)
        title = clean_name(it.get("title") or "")
        if not title:
            continue
        matches.add(it.get("match_id") or title)
        sport = sport_of(title)
        name = clean_name(it.get("name") or "线路")
        channels.append((sport, "【%s】%s|咖啡·%s" % (sport, title, name), url))
    print("kafei live matches: %d, channels: %d" % (len(matches), len(channels)))
    return len(matches), channels


def kx9580_fetch_live(all_lines):
    """Return (live_match_count, [(sport, name, url), ...]) for live matches."""
    raw = http_get(KX9580_API + "?t=%d" % int(time.time() * 1000),
                   referer="https://www.9580.cc/")
    data = json.loads(raw.decode("utf-8", "replace"))
    if not data.get("ok"):
        raise ValueError("9580 api ok=%s" % data.get("ok"))
    items = data.get("matches") or []
    now_bj = time.time() + 8 * 3600
    live = []
    for m in items:
        start = _bj_epoch(m.get("start"))
        end = _bj_epoch(m.get("end"))
        if start is None:
            continue
        if end is None:
            end = start + 150 * 60
        if not (start <= now_bj < end):
            continue
        home = clean_name(m.get("home"))
        away = clean_name(m.get("away"))
        if not home or not away:
            continue
        sport = "篮球" if m.get("sport") == "basketball" else "足球"
        title = clean_name("%s %s vs %s" % (m.get("league") or "", home, away))
        live.append((sport, title, m.get("lines") or []))
    print("9580 live matches: %d (of %d listed)" % (len(live), len(items)))
    channels = []
    for sport, title, lines in live:
        cands = []
        seen_urls = set()
        for ln in lines:
            url = (ln.get("url") or "").strip()
            if not url.startswith("http") or ".m3u8" not in url:
                continue
            if url in seen_urls:
                continue
            seen_urls.add(url)
            cands.append((clean_name(ln.get("name") or "线路"), url))
        if not cands:
            print("9580 no lines (%s)" % title, file=sys.stderr)
            continue
        use = cands if all_lines else cands[:1]
        for lname, url in use:
            channels.append((sport, "【%s】%s|9580·%s" % (sport, title, lname), url))
    return len(live), channels


def _bj_epoch(s):
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return calendar.timegm(time.strptime(s, fmt))
        except Exception:
            continue
    return None


# --- main ---

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-txt", default="")
    ap.add_argument("--out-m3u", default="")
    ap.add_argument("--quality", default="hd", choices=["hd", "ori", "ud", "sd", "ld"])
    ap.add_argument("--all-lines", action="store_true")
    ap.add_argument("--verify", dest="verify", action="store_true", default=False)
    ap.add_argument("--no-verify", dest="verify", action="store_false")
    args = ap.parse_args()

    matches = []
    channels = []
    skipped_steam = 0
    try:
        html = http_get(BASE + "/").decode("utf-8", "replace")
        if "</html>" not in html:
            raise ValueError("incomplete page (no </html>)")
        matches = parse_homepage(html)
    except Exception as e:
        print("homepage failed: %s" % e, file=sys.stderr)
        matches = []
    print("live matches on homepage: %d" % len(matches))

    for m in matches:
        mid = m["id"]
        sport = sport_of(m["league"])
        title = clean_name("%s %s vs %s" % (m["league"], m["home"], m["away"]))
        try:
            raw = json.loads(http_get(
                BASE + "/live/%s/source" % mid,
                referer=BASE + "/live/%s/play" % mid).decode("utf-8", "replace"))
        except Exception as e:
            print("source id=%s failed: %s" % (mid, e), file=sys.stderr)
            continue
        obj = decode_source(raw)
        links = obj.get("links") or []
        if not links:
            print("no lines id=%s (%s)" % (mid, title), file=sys.stderr)
            continue
        cands = []
        seen_urls = set()
        for ln in links:
            url = ln.get("url") or ""
            name = clean_name(ln.get("name") or "线路")
            if "sportsteam368.com" in url:
                skipped_steam += 1
                continue
            inner = unwrap_link(url)
            if inner:
                key = (name, inner.split("?", 1)[0])
                if key not in seen_urls:
                    seen_urls.add(key)
                    cands.append((name, inner))
        if not cands:
            print("no usable m3u8 id=%s (%s)" % (mid, title), file=sys.stderr)
            continue
        use = cands if args.all_lines else cands[:1]
        for lname, url in use:
            name = "【%s】%s|%s" % (sport, title, lname)
            channels.append((sport, name, url))
        time.sleep(0.2)

    gz_count = 0
    try:
        gz_count, gz_channels = gz_fetch_live(args.all_lines)
        channels.extend(gz_channels)
    except Exception as e:
        print("guazi section failed, keeping 88zhibo only: %s" % e, file=sys.stderr)

    kf_count = 0
    try:
        kf_count, kf_channels = kf_fetch_live()
        for sport, name, url in kf_channels:
            channels.append((sport, name, url))
    except Exception as e:
        print("kafei section failed: %s" % e, file=sys.stderr)

    kx_count = 0
    try:
        kx_count, kx_channels = kx9580_fetch_live(args.all_lines)
        for sport, name, url in kx_channels:
            channels.append((sport, name, url))
    except Exception as e:
        print("9580 section failed: %s" % e, file=sys.stderr)

    ok = 0
    verified = {}
    if args.verify:
        for _g, name, url in channels:
            good = verify_m3u8(url)
            verified[url] = good
            ok += 1 if good else 0
            print(("OK  " if good else "FAIL") + " " + name)
    else:
        ok = len(channels)

    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    if args.verify:
        keep = [(g, n, u) for g, n, u in channels if verified.get(u)]
    else:
        keep = list(channels)
    total_matches = len(matches) + gz_count + kf_count + kx_count
    if args.out_txt:
        with open(args.out_txt, "w", encoding="utf-8") as f:
            f.write("# 88zhibo+guazi+kafei+9580 live, updated %s, %d matches, %d channels\n" % (stamp, total_matches, len(keep)))
            for _g, name, url in keep:
                f.write("%s,%s\n" % (name, url))
    if args.out_m3u:
        with open(args.out_m3u, "w", encoding="utf-8") as f:
            f.write('#EXTM3U x-tvg-url=""\n')
            for g, name, url in keep:
                f.write('#EXTINF:-1 group-title="%s",%s\n%s\n' % (g, name, url))

    print("matches: %d (88zhibo %d + guazi %d + kafei %d + 9580 %d), channels: %d, verified OK: %d/%d, steam368 skipped: %d"
          % (total_matches, len(matches), gz_count, kf_count, kx_count, len(channels), ok, len(channels), skipped_steam))
    return 0 if channels else 1


if __name__ == "__main__":
    sys.exit(main())
