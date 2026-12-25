#!/usr/bin/env python3
"""Validate The Atlas Files RSS 2.0 feed locally and/or live over HTTPS."""

from __future__ import annotations

import argparse
import email.utils
import re
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

NS = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "atom": "http://www.w3.org/2005/Atom",
    "podcast": "https://podcastindex.org/namespace/1.0",
}
DURATION_HMS_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")
BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
SAMPLE_RATES_V1 = (44100, 48000, 32000, 0)
EXPECTED_EMAIL = "tsabin10@gmail.com"
MAX_COVER_BYTES = 512 * 1024


def http_req(url: str, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    hdrs = {"User-Agent": "AtlasFilesFeedValidator/1.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read() if method != "HEAD" else b""
        return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, data


def check_jpeg(path: Path) -> tuple[bool, str]:
    size = path.stat().st_size
    data = path.read_bytes()
    if data[:2] != b"\xff\xd8":
        return False, f"{path.name}: not a JPEG"
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        m = data[i + 1]
        if m in (0xC0, 0xC1, 0xC2):
            _l, _p, h, w, comps = struct.unpack(">HBHHB", data[i + 2 : i + 10])
            ok = (w == h) and (1400 <= w <= 3000) and (comps == 3) and (size <= MAX_COVER_BYTES)
            return ok, f"{path.name}: {w}x{h} RGB={comps==3} {size/1024:.1f}KB (req 1400-3000 sq RGB <=512KB)"
        if m in (0xD9, 0xDA):
            break
        i += 2 + struct.unpack(">H", data[i + 2 : i + 4])[0]
    return False, f"{path.name}: SOF marker missing"


def check_mp3(path: Path, expected_bytes: int) -> tuple[bool, str]:
    size = path.stat().st_size
    if size != expected_bytes:
        return False, f"{path.name}: byte mismatch local={size} vs rss={expected_bytes}"
    data = path.read_bytes()
    pos = 0
    if size >= 10 and data[:3] == b"ID3":
        flags = data[5]
        tag_sz = ((data[6] & 0x7F) << 21) | ((data[7] & 0x7F) << 14) | ((data[8] & 0x7F) << 7) | (data[9] & 0x7F)
        pos = 10 + tag_sz + (10 if (flags & 0x10) else 0)
    end = size - 128 if size >= 128 and data[-128:-125] == b"TAG" else size

    while pos + 4 <= end:
        if data[pos] == 0xFF and (data[pos + 1] & 0xE0) == 0xE0:
            b1, b2 = data[pos + 1], data[pos + 2]
            ver_id, layer = (b1 >> 3) & 3, (b1 >> 1) & 3
            br_idx, sr_idx = (b2 >> 4) & 15, (b2 >> 2) & 3
            if ver_id == 3 and layer == 1 and br_idx not in (0, 15) and sr_idx != 3:
                br = BITRATES_V1_L3[br_idx]
                sr = SAMPLE_RATES_V1[sr_idx]
                ok = (sr >= 44100) and (br >= 95)
                return ok, f"{path.name}: MPEG-1 L3 {sr}Hz {br}kbps {size}B"
        pos += 1
    return False, f"{path.name}: no valid MPEG-1 Layer III frame found"


def rel_from_url(url: str, base_url: str) -> str:
    b = base_url.rstrip("/") + "/"
    if not url.startswith(b):
        raise ValueError(f"URL {url} does not start with base {b}")
    return urllib.parse.unquote(url[len(b):])


def validate_local(feed_path: Path) -> tuple[list[str], dict[str, Any]]:
    errors: list[str] = []
    root = ET.fromstring(feed_path.read_text(encoding="utf-8"))
    ch = root.find("channel")
    if ch is None:
        return ["Missing <channel>"], {}

    site_dir = feed_path.parent
    link = (ch.findtext("link") or "").strip()
    email_val = (ch.findtext("itunes:owner/itunes:email", namespaces=NS) or "").strip()
    if email_val != EXPECTED_EMAIL:
        errors.append(f"itunes:email={email_val!r} (expected {EXPECTED_EMAIL!r})")
    for tag in ("title", "description", "language", "link"):
        if not (ch.findtext(tag) or "").strip():
            errors.append(f"Missing channel <{tag}>")
    if ch.find("atom:link", NS) is None:
        errors.append("Missing <atom:link>")
    if ch.find("itunes:category", NS) is None:
        errors.append("Missing <itunes:category>")
    if ch.findtext("itunes:explicit", namespaces=NS) not in ("false", "true"):
        errors.append("Invalid <itunes:explicit>")

    show_img_el = ch.find("itunes:image", NS)
    if show_img_el is None or not show_img_el.attrib.get("href"):
        errors.append("Missing channel <itunes:image>")
    else:
        rel = rel_from_url(show_img_el.attrib["href"], link)
        ok, msg = check_jpeg(site_dir / rel)
        print(("PASS" if ok else "FAIL") + f" [LOCAL show cover] {msg}")
        if not ok:
            errors.append(msg)

    items = ch.findall("item")
    if not items:
        errors.append("No <item> entries in feed")

    guids = set()
    ep_urls: list[tuple[str, int]] = []
    cov_urls: list[str] = []
    for idx, item in enumerate(items, 1):
        title = (item.findtext("title") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        dur = (item.findtext("itunes:duration", namespaces=NS) or "").strip()
        if not guid or guid in guids:
            errors.append(f"Item {idx} duplicate/empty guid: {guid!r}")
        guids.add(guid)
        try:
            email.utils.parsedate_to_datetime(pub)
        except Exception:
            errors.append(f"Item {idx} invalid pubDate: {pub!r}")
        if not DURATION_HMS_RE.match(dur):
            errors.append(f"Item {idx} invalid itunes:duration: {dur!r}")

        enc = item.find("enclosure")
        if enc is None:
            errors.append(f"Item {idx} missing <enclosure>")
            continue
        enc_url = enc.attrib.get("url", "")
        enc_len = int(enc.attrib.get("length", "0"))
        ep_urls.append((enc_url, enc_len))
        ok, msg = check_mp3(site_dir / rel_from_url(enc_url, link), enc_len)
        print(("PASS" if ok else "FAIL") + f" [LOCAL mp3] {title} -> {msg}")
        if not ok:
            errors.append(msg)

        cov_el = item.find("itunes:image", NS)
        if cov_el is not None and cov_el.attrib.get("href"):
            cu = cov_el.attrib["href"]
            cov_urls.append(cu)
            ok_c, msg_c = check_jpeg(site_dir / rel_from_url(cu, link))
            print(("PASS" if ok_c else "FAIL") + f" [LOCAL ep cover] {msg_c}")
            if not ok_c:
                errors.append(msg_c)

    info = {
        "base_url": link,
        "item_count": len(items),
        "show_cover_url": show_img_el.attrib["href"] if show_img_el is not None else "",
        "ep_urls": ep_urls,
        "cov_urls": cov_urls,
    }
    return errors, info


def validate_live(live_feed_url: str, local_info: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    # Feed XML
    status, hdrs, body = http_req(live_feed_url)
    ok = status == 200 and b"<rss" in body
    print(("PASS" if ok else "FAIL") + f" [LIVE feed] HTTP {status}, {len(body)} bytes, ct={hdrs.get('content-type')}")
    if not ok:
        return [f"Live feed failed: HTTP {status}"]
    root = ET.fromstring(body.decode("utf-8"))
    live_items = root.findall("channel/item")
    if local_info and len(live_items) != local_info["item_count"]:
        errors.append(f"Live item count {len(live_items)} != local {local_info['item_count']}")

    # Landing page
    base = live_feed_url.rsplit("/", 1)[0] + "/"
    s_idx, _, b_idx = http_req(base)
    ok_idx = s_idx == 200 and b"The Atlas Files" in b_idx
    print(("PASS" if ok_idx else "FAIL") + f" [LIVE index.html] HTTP {s_idx}, {len(b_idx)} bytes")
    if not ok_idx:
        errors.append(f"index.html check failed: HTTP {s_idx}")

    # Covers
    all_covers = []
    sc = root.find("channel/itunes:image", NS)
    if sc is not None and sc.attrib.get("href"):
        all_covers.append(sc.attrib["href"])
    for it in live_items:
        ic = it.find("itunes:image", NS)
        if ic is not None and ic.attrib.get("href"):
            all_covers.append(ic.attrib["href"])
    for cu in all_covers:
        st, hd, _ = http_req(cu, method="HEAD")
        ct = hd.get("content-type", "")
        ok_c = st == 200 and "image/jpeg" in ct
        print(("PASS" if ok_c else "FAIL") + f" [LIVE cover] HTTP {st} {ct} {cu}")
        if not ok_c:
            errors.append(f"Cover failed: {st} {ct} {cu}")

    # MP3 enclosures + byte-range streaming (206 Partial Content required by Spotify/Apple!)
    for it in live_items:
        enc = it.find("enclosure")
        if enc is None:
            continue
        url = enc.attrib["url"]
        exp_len = int(enc.attrib["length"])
        st_h, hd_h, _ = http_req(url, method="HEAD")
        ar = hd_h.get("accept-ranges", "")
        cl = int(hd_h.get("content-length", "0"))
        ok_h = st_h == 200 and cl == exp_len and "bytes" in ar.lower()
        print(("PASS" if ok_h else "FAIL") + f" [LIVE mp3 HEAD] HTTP {st_h} len={cl}/{exp_len} accept-ranges={ar!r} {url}")
        if not ok_h:
            errors.append(f"MP3 HEAD failed: {url} st={st_h} cl={cl}/{exp_len} ar={ar!r}")

        st_r, hd_r, b_r = http_req(url, method="GET", headers={"Range": "bytes=0-1023"})
        ok_r = st_r == 206 and len(b_r) == 1024
        print(("PASS" if ok_r else "FAIL") + f" [LIVE mp3 Range] HTTP {st_r} got={len(b_r)}B cr={hd_r.get('content-range')}")
        if not ok_r:
            errors.append(f"MP3 Range 206 failed: {url} st={st_r} got={len(b_r)}")

    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate The Atlas Files RSS feed locally and live.")
    parser.add_argument("--local", help="Path to local .site/feed.xml")
    parser.add_argument("--live", help="HTTPS URL of live feed.xml")
    args = parser.parse_args()
    if not args.local and not args.live:
        parser.error("Provide --local and/or --live")

    all_errors: list[str] = []
    local_info: dict[str, Any] = {}
    if args.local:
        errs, local_info = validate_local(Path(args.local))
        all_errors.extend(errs)
    if args.live:
        all_errors.extend(validate_live(args.live, local_info))

    if all_errors:
        print("\nVALIDATION FAILED:", file=sys.stderr)
        for e in all_errors:
            print(f"  - {e}", file=sys.stderr)
        sys.exit(1)
    print("\nALL CHECKS PASSED.")


if __name__ == "__main__":
    main()
