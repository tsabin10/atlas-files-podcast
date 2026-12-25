# The Atlas Files — Podcast RSS Publisher

Automated Google Drive-to-GitHub-Pages RSS 2.0 publisher for **The Atlas Files** (overlooked chapters of world history where geography, economics, and human ingenuity collide).

- **Spotify Show:** https://open.spotify.com/show/7sBhx4eH8xrYuSlA9ylKCi
- **Live Podcast Site:** https://tsabin10.github.io/atlas-files-podcast/
- **Live RSS Feed URL:** https://tsabin10.github.io/atlas-files-podcast/feed.xml
- **Verification Email:** `tsabin10@gmail.com`

## Usage

```bash
# Build .site/ locally and push changes to origin/gh-pages
python3 sync_podcast.py --push --json-summary

# Validate local build + live HTTPS feed, artwork, and 206 byte-range MP3 streaming
python3 validate_feed.py --local .site/feed.xml --live https://tsabin10.github.io/atlas-files-podcast/feed.xml
```

## How Auto-Discovery Works
1. Scans the Google Drive root folder `The Atlas Files` (`1C6NZylujEOYt80ijeAPBl5pCretjcRJe`) for legacy folders (`Cuba Medical Aid` -> Ep 1, `Cod Wars` -> Ep 2) and standard `Ep <N> - <Topic>` folders (Ep 3+).
2. Downloads new/updated MP3s and cover art into `.cache/`, automatically normalizing any non-compliant audio to MPEG-1 Layer III `44.1 kHz`, `128 kbps` mono via `ffmpeg`.
3. Formats show art (`3000×3000`) and episode art (`1400×1400`) as non-progressive RGB JPEGs under `480 KB` (compatible with both Spotify and Apple Podcasts).
4. Uses curated notes from `episodes_metadata.json` for Ep. 1–4 and automatically extracts Executive Summary + verified sources from each future episode's Research Briefing Google Doc (Ep. 5+).

## One-Time Spotify for Creators Setup
1. Open https://creators.spotify.com/ and click **Add a new show** → **Find an existing show** (external RSS).
2. Paste: `https://tsabin10.github.io/atlas-files-podcast/feed.xml`
3. Enter the 8-digit verification code sent to `tsabin10@gmail.com`.
4. Choose Country, Language (`English`), and Primary Category (`History`), then submit. Future Thursday 10:30 PM PT episodes publish automatically!
