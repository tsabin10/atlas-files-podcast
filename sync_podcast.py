#!/usr/bin/env python3
"""Automated Google Drive-to-RSS publisher for The Atlas Files podcast.

Scans Google Drive root folder (1C6NZylujEOYt80ijeAPBl5pCretjcRJe) for episode
folders, downloads & caches podcast MP3s and cover art, normalizes audio/artwork
to Spotify and Apple Podcasts standards, generates RSS 2.0 feed.xml + a branded
landing page index.html in .site/, and optionally commits & pushes to gh-pages.
"""

from __future__ import annotations

import argparse
import email.utils
import html
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape, quoteattr

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent
META_PATH = REPO_ROOT / "episodes_metadata.json"
CACHE_DIR = REPO_ROOT / ".cache"
SITE_DIR = REPO_ROOT / ".site"

EP_FOLDER_RE = re.compile(r"^Ep\.?\s+(\d+)\s*[-—–:]\s*(.+)$", re.IGNORECASE)
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
LAST_BUILD_RE = re.compile(r"<lastBuildDate>.*?</lastBuildDate>", re.DOTALL)

BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
SAMPLE_RATES_V1 = (44100, 48000, 32000, 0)
SAMPLE_RATES_V2 = (22050, 24000, 16000, 0)
SAMPLE_RATES_V25 = (11025, 12000, 8000, 0)

MIN_SPOTIFY_KBPS = 95.0
MIN_SPOTIFY_SR = 44100
TARGET_NORM_KBPS = 128
MAX_COVER_BYTES = 480 * 1024  # Safe margin under Apple/Spotify 512 KB cap.


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run_cmd(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, text=True, capture_output=True, check=check)


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s or "episode"


def drive_ls(folder_id: str) -> list[dict[str, Any]]:
    res = run_cmd(["gdrive", "readonly", "ls", folder_id, "--json"])
    raw = res.stdout.strip()
    return json.loads(raw) if raw else []


def drive_download_cached(file_info: dict[str, Any], dest_dir: Path, ext: str) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    fid = file_info["id"]
    mtime = re.sub(r"[^A-Za-z0-9]", "", file_info.get("modifiedTime", ""))
    target = dest_dir / f"{fid}_{mtime}{ext}"
    if target.is_file() and target.stat().st_size > 0:
        return target
    # Clean older cached versions of the same Drive ID.
    for old in dest_dir.glob(f"{fid}_*{ext}"):
        old.unlink(missing_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.unlink(missing_ok=True)
    log(f"  Downloading {file_info['name']} ({fid})...")
    run_cmd(["gdrive", "readonly", "download", fid, "--out", str(tmp)])
    if not tmp.is_file() or tmp.stat().st_size == 0:
        raise RuntimeError(f"Empty download for {fid}")
    os.replace(tmp, target)
    return target


def parse_mp3_spec(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    size = len(data)
    pos = 0
    if size >= 10 and data[:3] == b"ID3":
        flags = data[5]
        tag_size = ((data[6] & 0x7F) << 21) | ((data[7] & 0x7F) << 14) | ((data[8] & 0x7F) << 7) | (data[9] & 0x7F)
        pos = 10 + tag_size + (10 if (flags & 0x10) else 0)
    end = size - 128 if size >= 128 and data[-128:-125] == b"TAG" else size

    mpeg_ver, sample_rate, bitrate_bps, frame_count = None, 0, 0, 0
    while pos + 4 <= end:
        if data[pos] != 0xFF or (data[pos + 1] & 0xE0) != 0xE0:
            pos += 1
            continue
        b1, b2 = data[pos + 1], data[pos + 2]
        ver_id, layer = (b1 >> 3) & 3, (b1 >> 1) & 3
        br_idx, sr_idx, pad = (b2 >> 4) & 15, (b2 >> 2) & 3, (b2 >> 1) & 1
        if ver_id == 1 or layer != 1 or br_idx in (0, 15) or sr_idx == 3:
            pos += 1
            continue
        if ver_id == 3:
            mv, br, sr, fl = 1.0, BITRATES_V1_L3[br_idx] * 1000, SAMPLE_RATES_V1[sr_idx], (144 * BITRATES_V1_L3[br_idx] * 1000) // SAMPLE_RATES_V1[sr_idx] + pad
        else:
            mv = 2.0 if ver_id == 2 else 2.5
            br = BITRATES_V2_L3[br_idx] * 1000
            sr = SAMPLE_RATES_V2[sr_idx] if ver_id == 2 else SAMPLE_RATES_V25[sr_idx]
            fl = (72 * br) // sr + pad
        if sr <= 0 or fl < 4:
            pos += 1
            continue
        if mpeg_ver is None:
            mpeg_ver, sample_rate, bitrate_bps = mv, sr, br
        frame_count += 1
        pos += fl

    # Use ffprobe for exact duration if available.
    duration_s = 0.0
    if shutil.which("ffprobe"):
        out = run_cmd([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ]).stdout.strip()
        duration_s = float(out) if out else 0.0
    kbps = (bitrate_bps / 1000.0) if bitrate_bps else 0.0
    compliant = (mpeg_ver == 1.0) and (sample_rate >= MIN_SPOTIFY_SR) and (kbps >= MIN_SPOTIFY_KBPS) and (frame_count > 10)
    return {
        "mpeg_ver": mpeg_ver,
        "sample_rate": sample_rate,
        "kbps": round(kbps, 1),
        "duration_s": round(duration_s, 2),
        "size_bytes": size,
        "compliant": compliant,
    }


def ensure_compliant_mp3(src_mp3: Path, dst_mp3: Path) -> dict[str, Any]:
    dst_mp3.parent.mkdir(parents=True, exist_ok=True)
    spec = parse_mp3_spec(src_mp3)
    if spec["compliant"]:
        shutil.copy2(src_mp3, dst_mp3)
        spec["transcoded"] = False
        return spec

    log(f"  Transcoding non-compliant MP3 ({spec['mpeg_ver']} {spec['sample_rate']}Hz {spec['kbps']}kbps) -> 44.1kHz {TARGET_NORM_KBPS}kbps mono...")
    tmp = dst_mp3.with_name(f".{dst_mp3.name}.tmp")
    run_cmd([
        "ffmpeg", "-y", "-i", str(src_mp3),
        "-ac", "1", "-ar", "44100", "-b:a", f"{TARGET_NORM_KBPS}k",
        "-codec:a", "libmp3lame", "-f", "mp3", str(tmp),
    ])
    os.replace(tmp, dst_mp3)
    out_spec = parse_mp3_spec(dst_mp3)
    if not out_spec["compliant"]:
        raise RuntimeError(f"Transcoded MP3 still fails compliance: {dst_mp3} {out_spec}")
    out_spec["transcoded"] = True
    return out_spec


def ensure_cover_jpeg(src_img: Path, dst_img: Path, target_size: int = 1400, max_bytes: int = MAX_COVER_BYTES) -> dict[str, Any]:
    dst_img.parent.mkdir(parents=True, exist_ok=True)
    im = Image.open(src_img).convert("RGB")
    w, h = im.size
    if w != h:
        side = min(w, h)
        im = im.crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2))
    if im.size != (target_size, target_size):
        im = im.resize((target_size, target_size), Image.Resampling.LANCZOS)

    chosen_q = 88
    for q in (88, 84, 80, 76, 72, 68, 64, 60, 56, 52, 48, 44, 40):
        im.save(dst_img, format="JPEG", quality=q, optimize=True, progressive=False, subsampling=2)
        chosen_q = q
        if dst_img.stat().st_size <= max_bytes:
            break
    if dst_img.stat().st_size > max_bytes:
        raise RuntimeError(f"Cover JPEG exceeds {max_bytes} bytes: {dst_img} ({dst_img.stat().st_size})")
    return {"size_px": target_size, "bytes": dst_img.stat().st_size, "quality": chosen_q}


def fmt_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hh, rem = divmod(total, 3600)
    mm, ss = divmod(rem, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def extract_briefing_notes(doc_id: str, ep_num: int, topic: str) -> dict[str, Any]:
    """Auto-extract summary & verified sources from a future episode's Research Briefing Doc."""
    try:
        md = run_cmd(["gdocs", "readonly", "read", doc_id]).stdout
    except Exception as exc:
        log(f"  WARN: could not read briefing doc {doc_id}: {exc}")
        return {
            "summary": f"In Episode {ep_num} of The Atlas Files, Alex and Sam unpack the overlooked story of {topic}—where geography, economics, and human ingenuity collide.",
            "highlights": [],
            "sources": [],
        }

    # Grab first substantive paragraphs under Executive Summary.
    summary_parts = []
    in_exec = False
    for line in md.splitlines():
        s = line.strip()
        if re.match(r"^##\s+1\.", s) or "Executive Summary" in s:
            in_exec = True
            continue
        if in_exec and s.startswith("## "):
            break
        if in_exec and s and not s.startswith(("-", "*", "|", "---")):
            clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
            clean = re.sub(r"[*_`]+", "", clean).strip()
            if clean:
                summary_parts.append(clean)
            if len(" ".join(summary_parts)) >= 320:
                break

    summary = " ".join(summary_parts) if summary_parts else f"Alex and Sam uncover the overlooked history of {topic} on Episode {ep_num} of The Atlas Files."
    sources = []
    seen = set()
    for m in MD_LINK_RE.finditer(md):
        label = re.sub(r"[*_`]+", "", m.group(1)).strip()
        url = m.group(2).strip()
        if url not in seen and len(sources) < 5:
            seen.add(url)
            sources.append([label, url])
    return {"summary": summary[:600], "highlights": [], "sources": sources}


def pick_best_file(files: list[dict[str, Any]], exts: tuple[str, ...], prefer_prefix: str = "The Atlas Files") -> dict[str, Any] | None:
    cands = [f for f in files if f.get("name", "").lower().endswith(exts) and f.get("mimeType") != "application/vnd.google-apps.folder"]
    if not cands:
        return None
    cands.sort(key=lambda f: (0 if f.get("name", "").startswith(prefer_prefix) else 1, f.get("name", "")))
    return cands[0]


def discover_episodes(meta: dict[str, Any]) -> list[dict[str, Any]]:
    root_id = meta["show"]["drive_root_id"]
    legacy = meta.get("legacy_folders", {})
    root_items = drive_ls(root_id)
    found: dict[int, dict[str, Any]] = {}

    for item in root_items:
        if item.get("mimeType") != "application/vnd.google-apps.folder":
            continue
        fid, name = item["id"], item["name"]
        ep_num, topic = None, name
        if fid in legacy:
            ep_num = int(legacy[fid])
        else:
            m = EP_FOLDER_RE.match(name)
            if m:
                ep_num = int(m.group(1))
                topic = m.group(2).strip()
        if ep_num is None:
            continue

        children = drive_ls(fid)
        mp3 = pick_best_file(children, (".mp3",))
        if not mp3:
            log(f"Skipping Ep. {ep_num} ({name}): no MP3 uploaded yet.")
            continue
        cover = pick_best_file(children, (".jpg", ".jpeg", ".png"))
        briefing = next(
            (c for c in children if c.get("mimeType") == "application/vnd.google-apps.document" and ("Research Briefing" in c.get("name", "") or "History" in c.get("name", ""))),
            None,
        )
        found[ep_num] = {
            "ep_num": ep_num,
            "folder_id": fid,
            "folder_name": name,
            "topic": topic,
            "mp3_file": mp3,
            "cover_file": cover,
            "briefing_file": briefing,
        }

    return [found[k] for k in sorted(found.keys())]


def build_plain_and_html(ep_meta: dict[str, Any]) -> tuple[str, str]:
    summary = ep_meta["summary"]
    highlights = ep_meta.get("highlights") or []
    sources = ep_meta.get("sources") or []

    plain_lines = [summary]
    html_parts = [f"<p>{html.escape(summary)}</p>"]

    if highlights:
        plain_lines.append("")
        plain_lines.append("Key Highlights:")
        html_parts.append("<h3>Key Highlights</h3><ul>")
        for h in highlights:
            plain_lines.append(f"• {h}")
            html_parts.append(f"<li>{html.escape(h)}</li>")
        html_parts.append("</ul>")

    if sources:
        plain_lines.append("")
        plain_lines.append("Verified Sources:")
        html_parts.append("<h3>Verified Sources</h3><ul>")
        for label, url in sources:
            plain_lines.append(f"• {label}: {url}")
            html_parts.append(f'<li><a href="{html.escape(url, quote=True)}">{html.escape(label)}</a></li>')
        html_parts.append("</ul>")

    plain_lines.append("")
    plain_lines.append("The Atlas Files — Overlooked chapters of world history where geography, economics, and human ingenuity collide.")
    html_parts.append("<p><em>The Atlas Files — Overlooked chapters of world history where geography, economics, and human ingenuity collide.</em></p>")
    return "\n".join(plain_lines), "".join(html_parts)


def build_rss_xml(show: dict[str, Any], episodes: list[dict[str, Any]]) -> str:
    base_url = show["base_url"].rstrip("/")
    feed_url = f"{base_url}/feed.xml"
    show_cover_url = f"{base_url}/{show['show_cover_out'].lstrip('/')}"
    build_dt = email.utils.format_datetime(datetime.now(timezone.utc))

    cat_lines = []
    for cat in show["categories"]:
        if len(cat) == 1:
            cat_lines.append(f'    <itunes:category text={quoteattr(cat[0])}/>')
        else:
            cat_lines.append(f'    <itunes:category text={quoteattr(cat[0])}>')
            cat_lines.append(f'      <itunes:category text={quoteattr(cat[1])}/>')
            cat_lines.append("    </itunes:category>")

    # Newest-first ordering (highest episode number first).
    ordered = sorted(episodes, key=lambda e: e["ep_num"], reverse=True)
    pub_top = ordered[0]["pub_date"] if ordered else build_dt

    item_blocks = []
    for ep in ordered:
        mp3_url = f"{base_url}/{ep['mp3_rel']}"
        cov_url = f"{base_url}/{ep['cover_rel']}"
        item_link = f"{base_url}/#ep-{ep['ep_num']}"
        desc_plain, desc_html = build_plain_and_html(ep)
        desc_plain = desc_plain.replace("]]>", "]]]]><![CDATA[>")
        desc_html = desc_html.replace("]]>", "]]]]><![CDATA[>")
        item_blocks.append(
            "\n".join([
                "    <item>",
                f"      <title>{xml_escape(ep['title'])}</title>",
                f"      <itunes:title>{xml_escape(ep['title'])}</itunes:title>",
                f"      <link>{xml_escape(item_link)}</link>",
                f"      <guid isPermaLink=\"false\">{xml_escape(ep['guid'])}</guid>",
                f"      <pubDate>{xml_escape(ep['pub_date'])}</pubDate>",
                f"      <description><![CDATA[{desc_plain}]]></description>",
                f"      <content:encoded><![CDATA[{desc_html}]]></content:encoded>",
                f"      <enclosure url={quoteattr(mp3_url)} length=\"{ep['audio_spec']['size_bytes']}\" type=\"audio/mpeg\"/>",
                f"      <itunes:duration>{fmt_duration(ep['audio_spec']['duration_s'])}</itunes:duration>",
                f"      <itunes:image href={quoteattr(cov_url)}/>",
                f"      <itunes:author>{xml_escape(show['author'])}</itunes:author>",
                f"      <itunes:subtitle>{xml_escape(ep['summary'][:240])}</itunes:subtitle>",
                f"      <itunes:summary>{xml_escape(ep['summary'])}</itunes:summary>",
                f"      <itunes:explicit>{'true' if show.get('explicit') else 'false'}</itunes:explicit>",
                f"      <itunes:season>1</itunes:season>",
                f"      <itunes:episode>{ep['ep_num']}</itunes:episode>",
                "      <itunes:episodeType>full</itunes:episodeType>",
                "    </item>",
            ])
        )

    return "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"',
        '  xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"',
        '  xmlns:content="http://purl.org/rss/1.0/modules/content/"',
        '  xmlns:atom="http://www.w3.org/2005/Atom"',
        '  xmlns:podcast="https://podcastindex.org/namespace/1.0">',
        "  <channel>",
        f"    <title>{xml_escape(show['title'])}</title>",
        f"    <link>{xml_escape(base_url + '/')}</link>",
        f"    <language>{xml_escape(show['language'])}</language>",
        f"    <copyright>{xml_escape(show['copyright'])}</copyright>",
        f"    <description>{xml_escape(show['description'])}</description>",
        f'    <atom:link href={quoteattr(feed_url)} rel="self" type="application/rss+xml"/>',
        "    <podcast:locked>no</podcast:locked>",
        f"    <pubDate>{xml_escape(pub_top)}</pubDate>",
        f"    <lastBuildDate>{xml_escape(build_dt)}</lastBuildDate>",
        "    <generator>The Atlas Files Drive-to-RSS Publisher</generator>",
        f"    <itunes:type>{xml_escape(show['itunes_type'])}</itunes:type>",
        f"    <itunes:author>{xml_escape(show['author'])}</itunes:author>",
        f"    <itunes:subtitle>{xml_escape(show['subtitle'])}</itunes:subtitle>",
        f"    <itunes:summary>{xml_escape(show['description'])}</itunes:summary>",
        f"    <itunes:explicit>{'true' if show.get('explicit') else 'false'}</itunes:explicit>",
        "    <itunes:owner>",
        f"      <itunes:name>{xml_escape(show['owner_name'])}</itunes:name>",
        f"      <itunes:email>{xml_escape(show['owner_email'])}</itunes:email>",
        "    </itunes:owner>",
        f"    <itunes:image href={quoteattr(show_cover_url)}/>",
        "    <image>",
        f"      <url>{xml_escape(show_cover_url)}</url>",
        f"      <title>{xml_escape(show['title'])}</title>",
        f"      <link>{xml_escape(base_url + '/')}</link>",
        "    </image>",
        *cat_lines,
        *item_blocks,
        "  </channel>",
        "</rss>",
        "",
    ])


def build_index_html(show: dict[str, Any], episodes: list[dict[str, Any]]) -> str:
    base_url = show["base_url"].rstrip("/")
    feed_url = f"{base_url}/feed.xml"
    spotify_url = show.get("spotify_url", "").strip()
    ordered = sorted(episodes, key=lambda e: e["ep_num"], reverse=True)

    spotify_svg = (
        '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
        '<path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm4.58 14.42a.62.62 0 0 1-.86.2c-2.35-1.44-5.31-1.76-8.8-.96a.62.62 0 1 1-.28-1.22c3.82-.87 7.1-.5 9.74 1.12a.62.62 0 0 1 .2.86zm1.22-2.72a.78.78 0 0 1-1.07.26c-2.69-1.65-6.8-2.13-9.98-1.17a.78.78 0 1 1-.45-1.5c3.64-1.1 8.17-.57 11.24 1.34a.78.78 0 0 1 .26 1.07zm.1-2.83C14.68 8.95 9.36 8.77 6.28 9.7a.93.93 0 1 1-.54-1.78c3.54-1.07 9.42-.86 13.14 1.34a.93.93 0 0 1-.98 1.61z"/>'
        '</svg>'
    )
    spotify_btn = (
        f'<a class="btn btn-spotify" href="{html.escape(spotify_url, quote=True)}" target="_blank" rel="noopener noreferrer">{spotify_svg}Listen on Spotify</a>\n          '
        if spotify_url else ""
    )
    spotify_footer = (
        f' &bull; <a style="color: var(--gold);" href="{html.escape(spotify_url, quote=True)}" target="_blank" rel="noopener noreferrer">Listen on Spotify</a>'
        if spotify_url else ""
    )

    cards = []
    for ep in ordered:
        dur_str = fmt_duration(ep["audio_spec"]["duration_s"])
        mb = ep["audio_spec"]["size_bytes"] / (1024 * 1024)
        _, desc_html = build_plain_and_html(ep)
        try:
            date_disp = email.utils.parsedate_to_datetime(ep["pub_date"]).strftime("%b %d, %Y")
        except Exception:
            date_disp = ep["pub_date"]
        cards.append(f"""
        <article class="ep-card" id="ep-{ep['ep_num']}">
          <img class="ep-art" src="{html.escape(ep['cover_rel'])}" alt="{html.escape(ep['title'])} cover art" loading="lazy"/>
          <div class="ep-body">
            <div class="ep-meta">SEASON 1 &bull; EPISODE {ep['ep_num']} &bull; {html.escape(date_disp)} &bull; {dur_str} &bull; {mb:.1f} MB</div>
            <h2>{html.escape(ep['title'])}</h2>
            <p class="ep-summary">{html.escape(ep['summary'])}</p>
            <audio controls preload="none" src="{html.escape(ep['mp3_rel'])}">
              Your browser does not support audio playback.
            </audio>
            <details class="ep-notes">
              <summary>Show notes &amp; verified sources</summary>
              <div class="notes-inner">{desc_html}</div>
            </details>
          </div>
        </article>""")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>{html.escape(show['title'])} — Overlooked World History Podcast</title>
  <meta name="description" content="{html.escape(show['subtitle'])}"/>
  <link rel="alternate" type="application/rss+xml" title="{html.escape(show['title'])} RSS Feed" href="{html.escape(feed_url)}"/>
  <link rel="preconnect" href="https://fonts.googleapis.com"/>
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin/>
  <link href="https://fonts.googleapis.com/css2?family=Montserrat:wght@500;700&family=Oswald:wght@600;700&display=swap" rel="stylesheet"/>
  <style>
    :root {{
      --navy: #122E3C;
      --teal: #1A4B5C;
      --terra: #B84A32;
      --gold: #D8B268;
      --cream: #F4EFE3;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: 'Montserrat', -apple-system, BlinkMacSystemFont, sans-serif;
      background: radial-gradient(circle at top, #1A4B5C 0%, #122E3C 62%, #0B1F29 100%);
      color: var(--cream);
      min-height: 100vh;
      line-height: 1.6;
    }}
    .banner {{
      border-bottom: 2px solid var(--gold);
      background: rgba(11, 31, 41, 0.85);
      padding: 14px 24px;
      text-align: center;
      font-size: 0.78rem;
      letter-spacing: 0.28em;
      text-transform: uppercase;
      color: var(--gold);
      font-weight: 700;
    }}
    .wrap {{ max-width: 980px; margin: 0 auto; padding: 48px 20px 80px; }}
    .hero {{
      display: grid;
      grid-template-columns: 270px 1fr;
      gap: 36px;
      align-items: center;
      padding: 32px;
      background: rgba(18, 46, 60, 0.72);
      border: 1px solid rgba(216, 178, 104, 0.45);
      border-radius: 12px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.35);
      margin-bottom: 44px;
    }}
    .hero img {{
      width: 100%;
      aspect-ratio: 1;
      border-radius: 8px;
      border: 3px solid var(--gold);
      box-shadow: 0 12px 30px rgba(0, 0, 0, 0.45);
    }}
    h1 {{
      font-family: 'Oswald', sans-serif;
      font-size: 3rem;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      color: var(--cream);
      line-height: 1.05;
      margin-bottom: 12px;
    }}
    .tagline {{ color: var(--gold); font-weight: 700; font-size: 0.95rem; margin-bottom: 14px; }}
    .pitch {{ color: rgba(244, 239, 227, 0.9); font-size: 0.95rem; margin-bottom: 22px; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }}
    .btn {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 11px 18px;
      border-radius: 6px;
      font-size: 0.85rem;
      font-weight: 700;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      text-decoration: none;
      cursor: pointer;
      border: 2px solid var(--gold);
    }}
    .btn-primary {{ background: var(--gold); color: var(--navy); }}
    .btn-secondary {{ background: transparent; color: var(--cream); }}
    .btn-spotify {{ background: #1DB954; color: #0B1F29; border-color: #1DB954; }}
    .btn-primary:hover, .btn-spotify:hover {{ filter: brightness(1.07); }}
    .btn-secondary:hover {{ background: rgba(216, 178, 104, 0.16); }}
    .rss-box {{
      margin-top: 14px;
      font-size: 0.78rem;
      color: rgba(244, 239, 227, 0.78);
      word-break: break-all;
    }}
    .section-head {{
      font-family: 'Oswald', sans-serif;
      font-size: 1.65rem;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--gold);
      border-bottom: 1px solid rgba(216, 178, 104, 0.35);
      padding-bottom: 8px;
      margin-bottom: 24px;
    }}
    .ep-card {{
      display: grid;
      grid-template-columns: 150px 1fr;
      gap: 24px;
      padding: 22px;
      margin-bottom: 22px;
      background: rgba(18, 46, 60, 0.65);
      border: 1px solid rgba(216, 178, 104, 0.28);
      border-radius: 10px;
    }}
    .ep-art {{
      width: 150px;
      height: 150px;
      border-radius: 6px;
      border: 2px solid rgba(216, 178, 104, 0.6);
      object-fit: cover;
    }}
    .ep-meta {{
      font-size: 0.72rem;
      letter-spacing: 0.12em;
      color: var(--gold);
      font-weight: 700;
      margin-bottom: 6px;
    }}
    .ep-card h2 {{
      font-family: 'Oswald', sans-serif;
      font-size: 1.45rem;
      color: var(--cream);
      letter-spacing: 0.02em;
      margin-bottom: 8px;
    }}
    .ep-summary {{ font-size: 0.9rem; color: rgba(244, 239, 227, 0.88); margin-bottom: 14px; }}
    audio {{ width: 100%; height: 38px; margin-bottom: 10px; }}
    .ep-notes summary {{
      cursor: pointer;
      color: var(--gold);
      font-size: 0.82rem;
      font-weight: 700;
    }}
    .notes-inner {{
      margin-top: 10px;
      font-size: 0.84rem;
      color: rgba(244, 239, 227, 0.86);
    }}
    .notes-inner h3 {{ color: var(--gold); font-size: 0.85rem; margin: 10px 0 4px; }}
    .notes-inner ul {{ margin-left: 18px; }}
    .notes-inner a {{ color: var(--gold); }}
    footer {{
      margin-top: 48px;
      text-align: center;
      font-size: 0.78rem;
      color: rgba(244, 239, 227, 0.62);
    }}
    @media (max-width: 720px) {{
      .hero, .ep-card {{ grid-template-columns: 1fr; text-align: left; }}
      .hero img {{ max-width: 240px; margin: 0 auto; }}
      .ep-art {{ width: 120px; height: 120px; }}
      h1 {{ font-size: 2.35rem; }}
    }}
  </style>
</head>
<body>
  <div class="banner">The Atlas Files &bull; Season 1 &bull; Podcast Archive</div>
  <main class="wrap">
    <section class="hero">
      <img src="{html.escape(show['show_cover_out'])}" alt="{html.escape(show['title'])} Cover Art"/>
      <div>
        <h1>{html.escape(show['title'])}</h1>
        <p class="tagline">{html.escape(show['subtitle'])}</p>
        <p class="pitch">{html.escape(show['description'])}</p>
        <div class="actions">
          {spotify_btn}<button class="btn btn-primary" onclick="navigator.clipboard.writeText('{html.escape(feed_url)}').then(()=>this.textContent='Copied RSS URL!')">Copy RSS Feed URL</button>
          <a class="btn btn-secondary" href="feed.xml">Open feed.xml</a>
        </div>
        <p class="rss-box">RSS Feed: <code>{html.escape(feed_url)}</code></p>
      </div>
    </section>

    <h2 class="section-head">Episodes ({len(ordered)})</h2>
    {"".join(cards)}

    <footer>
      {html.escape(show['copyright'])} &bull; Hosted by {html.escape(show['author'])} &bull; Contact: {html.escape(show['owner_email'])}{spotify_footer}
    </footer>
  </main>
</body>
</html>
"""


def _strip_build_date(xml_text: str) -> str:
    return LAST_BUILD_RE.sub("", xml_text)


def push_gh_pages(site_dir: Path) -> bool:
    """Publish site_dir contents to origin gh-pages branch via temporary worktree."""
    origin_url = run_cmd(["git", "remote", "get-url", "origin"], cwd=REPO_ROOT).stdout.strip()
    has_remote = run_cmd(["git", "ls-remote", "--heads", "origin", "gh-pages"], cwd=REPO_ROOT).stdout.strip() != ""

    with tempfile.TemporaryDirectory(prefix="atlas_ghp_") as tmp:
        wt = Path(tmp) / "ghp"
        wt.mkdir()
        if has_remote:
            run_cmd(["git", "clone", "--branch", "gh-pages", "--single-branch", "--depth", "1", origin_url, str(wt)])
        else:
            run_cmd(["git", "init", "-b", "gh-pages"], cwd=wt)
            run_cmd(["git", "remote", "add", "origin", origin_url], cwd=wt)

        run_cmd(["git", "config", "user.name", "tsabin10"], cwd=wt)
        run_cmd(["git", "config", "user.email", "tsabin10@gmail.com"], cwd=wt)

        old_feed = (wt / "feed.xml").read_text(encoding="utf-8") if (wt / "feed.xml").is_file() else ""
        new_feed = (site_dir / "feed.xml").read_text(encoding="utf-8")

        # Sync directory contents (preserve .git).
        for existing in list(wt.iterdir()):
            if existing.name == ".git":
                continue
            if existing.is_dir():
                shutil.rmtree(existing)
            else:
                existing.unlink()
        for src in site_dir.iterdir():
            dst = wt / src.name
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)

        # Avoid noisy commits when only lastBuildDate changed.
        if has_remote and _strip_build_date(old_feed) == _strip_build_date(new_feed):
            diff_names = run_cmd(["git", "status", "--porcelain"], cwd=wt).stdout.splitlines()
            non_feed = [ln for ln in diff_names if not ln.strip().endswith("feed.xml")]
            if not non_feed:
                log("No substantive changes to gh-pages (skipping empty commit).")
                return False

        run_cmd(["git", "add", "-A"], cwd=wt)
        status = run_cmd(["git", "status", "--porcelain"], cwd=wt).stdout.strip()
        if not status:
            log("gh-pages already up to date.")
            return False
        run_cmd(["git", "commit", "-m", f"Publish The Atlas Files RSS feed ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})"], cwd=wt)
        run_cmd(["git", "push", "-u", "origin", "gh-pages"], cwd=wt)
        log("Pushed updated site and feed.xml to origin/gh-pages.")
        return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Drive-to-RSS publisher for The Atlas Files.")
    parser.add_argument("--push", action="store_true", help="Commit & push .site/ to origin gh-pages")
    parser.add_argument("--json-summary", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args()

    meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    show = meta["show"]
    curated = meta.get("episodes", {})

    if SITE_DIR.exists():
        shutil.rmtree(SITE_DIR)
    (SITE_DIR / "assets").mkdir(parents=True, exist_ok=True)
    (SITE_DIR / "episodes").mkdir(parents=True, exist_ok=True)
    (SITE_DIR / ".nojekyll").write_text("", encoding="utf-8")

    # Copy & validate master 3000x3000 show cover.
    show_cover_src = REPO_ROOT / show["show_cover_src"]
    show_cover_dst = SITE_DIR / show["show_cover_out"]
    show_cover_info = ensure_cover_jpeg(show_cover_src, show_cover_dst, target_size=3000, max_bytes=MAX_COVER_BYTES)
    log(f"Show cover ready: {show_cover_dst.name} ({show_cover_info['size_px']}px, {show_cover_info['bytes']/1024:.1f} KB, q={show_cover_info['quality']})")

    discovered = discover_episodes(meta)
    synced: list[dict[str, Any]] = []

    for item in discovered:
        n = item["ep_num"]
        key = str(n)
        ep_curated = curated.get(key, {})
        slug = ep_curated.get("slug") or slugify(item["topic"])
        title = ep_curated.get("title") or f"Ep. {n} — {item['topic']}"
        guid = ep_curated.get("guid") or f"the-atlas-files:episode:{n}"

        if ep_curated.get("pub_date"):
            pub_date = ep_curated["pub_date"]
        else:
            raw_mt = item["mp3_file"].get("modifiedTime")
            dt = datetime.fromisoformat(raw_mt.replace("Z", "+00:00")) if raw_mt else datetime.now(timezone.utc)
            pub_date = email.utils.format_datetime(dt.astimezone(timezone.utc))

        log(f"Processing Ep. {n}: {title}")
        mp3_cached = drive_download_cached(item["mp3_file"], CACHE_DIR / "mp3", ".mp3")
        mp3_rel = f"episodes/ep{n:02d}-{slug}.mp3"
        audio_spec = ensure_compliant_mp3(mp3_cached, SITE_DIR / mp3_rel)

        cover_rel = f"assets/ep{n:02d}-cover.jpg"
        if item["cover_file"]:
            cov_cached = drive_download_cached(item["cover_file"], CACHE_DIR / "covers", Path(item["cover_file"]["name"]).suffix.lower() or ".jpg")
            cover_info = ensure_cover_jpeg(cov_cached, SITE_DIR / cover_rel, target_size=1400, max_bytes=MAX_COVER_BYTES)
        else:
            cover_info = ensure_cover_jpeg(show_cover_src, SITE_DIR / cover_rel, target_size=1400, max_bytes=MAX_COVER_BYTES)

        if ep_curated.get("summary"):
            summary = ep_curated["summary"]
            highlights = ep_curated.get("highlights", [])
            sources = ep_curated.get("sources", [])
        elif item["briefing_file"]:
            extracted = extract_briefing_notes(item["briefing_file"]["id"], n, item["topic"])
            summary, highlights, sources = extracted["summary"], extracted["highlights"], extracted["sources"]
        else:
            summary = f"Alex and Sam uncover the overlooked history of {item['topic']} on Episode {n} of The Atlas Files."
            highlights, sources = [], []

        synced.append({
            "ep_num": n,
            "title": title,
            "slug": slug,
            "guid": guid,
            "pub_date": pub_date,
            "summary": summary,
            "highlights": highlights,
            "sources": sources,
            "mp3_rel": mp3_rel,
            "cover_rel": cover_rel,
            "audio_spec": audio_spec,
            "cover_info": cover_info,
        })

    feed_xml = build_rss_xml(show, synced)
    (SITE_DIR / "feed.xml").write_text(feed_xml, encoding="utf-8")
    (SITE_DIR / "index.html").write_text(build_index_html(show, synced), encoding="utf-8")
    log(f"Built .site/feed.xml and .site/index.html with {len(synced)} episodes.")

    pushed = push_gh_pages(SITE_DIR) if args.push else False

    out = {
        "feed_url": f"{show['base_url'].rstrip('/')}/feed.xml",
        "site_url": f"{show['base_url'].rstrip('/')}/",
        "show_cover": show_cover_info,
        "pushed_gh_pages": pushed,
        "episode_count": len(synced),
        "episodes": [
            {
                "ep_num": e["ep_num"],
                "title": e["title"],
                "duration": fmt_duration(e["audio_spec"]["duration_s"]),
                "kbps": e["audio_spec"]["kbps"],
                "sample_rate": e["audio_spec"]["sample_rate"],
                "size_mb": round(e["audio_spec"]["size_bytes"] / (1024 * 1024), 2),
                "transcoded": e["audio_spec"]["transcoded"],
                "cover_kb": round(e["cover_info"]["bytes"] / 1024, 1),
            }
            for e in synced
        ],
    }
    if args.json_summary:
        print(json.dumps(out, indent=2))
    else:
        log(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
