#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Turn the product photos in public/data/egyptian-drugs.json into clean, local shop images.

For every product whose `image_url` is a remote https:// link, this script:
  1) downloads the picture (with the URL properly encoded, so links with spaces/Arabic work),
  2) removes the background with `rembg` (AI model, runs on your own computer, free),
     unless the photo already sits on a plain white/light background (then it is kept as is,
     because background removal tends to eat white boxes on white backgrounds),
  3) puts the product on pure white, trims the empty margins, centres it in a square,
  4) saves a small WebP under public/images/drugs/ and writes its path to the row's `image` field.

The original link stays in `image_url` (as the source), so enrich_drugs.py never searches again
for a product that already has a photo. The website prefers `image` and falls back to `image_url`.

Usage (from the project root):
    pip install requests pillow "rembg[cpu]"
    python scripts/process_images.py                 # every product with a remote photo
    python scripts/process_images.py --limit 20      # try it on 20 products first
    python scripts/process_images.py --no-rembg      # skip background removal (white padding only)
    python scripts/process_images.py --retry-failed  # try again the downloads that failed earlier
    python scripts/process_images.py --force         # re-make images that already exist

Typical order:  enrich_drugs.py images  (find links)  ->  process_images.py  (make local photos).
Safe to stop with Ctrl+C and re-run: progress is saved every 50 images.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from enrich_drugs import DATA, ROOT, ensure_backup, load, save  # noqa: E402

OUT_DIR = ROOT / "public" / "images" / "drugs"
WEB_PREFIX = "images/drugs/"  # path stored in the JSON, relative to the site root
FAILED = ROOT / "scripts" / "backup" / "image-processing-failed.json"

SIZE = 500            # output is SIZE x SIZE pixels
MARGIN = 0.07         # white space around the product, as a fraction of SIZE
QUALITY = 80          # WebP quality: ~10–30 KB per image
DOWNLOAD_TIMEOUT = 20
MAX_BYTES = 12_000_000
SAVE_EVERY = 50

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Safari/537.36",
    "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8,*/*;q=0.5",
}

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


# ───────────────────────────── helpers ─────────────────────────────

def file_name(name_en: str, url: str) -> str:
    """Readable, URL-safe file name: one file per photo link (products sharing a link share the file)."""
    slug = re.sub(r"[^a-z0-9]+", "-", name_en.lower()).strip("-")[:60].strip("-") or "drug"
    digest = url_tag(url)
    return f"{slug}-{digest}.webp"


def clean_url(url: str) -> str:
    """Encode spaces, Arabic letters, ×, ✔, [ ] … so the request does not crash."""
    from requests.utils import requote_uri

    url = re.sub(r"[\x00-\x1f\x7f]", "", url.strip())
    return requote_uri(url)


def remote_url(row: dict) -> str | None:
    url = row.get("image_url")
    return url if isinstance(url, str) and url.startswith("https://") else None


def url_tag(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]


def local_ok(row: dict) -> bool:
    """The row's local photo exists and was made from its current image_url (not an older link)."""
    local, url = row.get("image"), remote_url(row)
    return (isinstance(local, str) and url is not None and local.endswith(f"-{url_tag(url)}.webp")
            and (ROOT / "public" / local).exists())


def download(session, url: str) -> bytes:
    parts = urlsplit(url)
    # Many shops refuse pictures requested from another site; present their own site as the referrer.
    headers = {"Referer": f"{parts.scheme}://{parts.netloc}/"}
    last_error = "download failed"
    for attempt in range(3):
        try:
            with session.get(clean_url(url), headers=headers, timeout=DOWNLOAD_TIMEOUT, stream=True) as response:
                if response.status_code in (429, 500, 502, 503, 504):
                    last_error = f"HTTP {response.status_code}"
                    time.sleep(2 ** attempt)
                    continue
                if response.status_code != 200:
                    raise ValueError(f"HTTP {response.status_code}")
                data = bytearray()
                for chunk in response.iter_content(65536):
                    data += chunk
                    if len(data) > MAX_BYTES:
                        raise ValueError("file too large")
                return bytes(data)
        except ValueError:
            raise
        except Exception as error:  # network hiccup: retry
            last_error = type(error).__name__
            time.sleep(1 + attempt)
    raise ValueError(last_error)


# ───────────────────────────── image processing ─────────────────────────────

def border_is_plain_light(rgb, share: float = 0.65) -> bool:
    """True when most (65%+) of the photo's outer edge is (near) white.

    Such pictures are kept as they are: background removal on white-on-white packs and printed
    labels erases parts of the label. Text or a barcode touching the edge is fine, which is why
    this counts white pixels instead of requiring a perfectly even border.
    """
    w, h = rgb.size
    band = max(2, min(w, h) // 40)
    strips = [rgb.crop((0, 0, w, band)), rgb.crop((0, h - band, w, h)),
              rgb.crop((0, 0, band, h)), rgb.crop((w - band, 0, w, h))]
    white = total = 0
    for strip in strips:
        # 1 where all three channels are >= 225, else 0 (per-channel threshold, then AND via min).
        r, g, b = (channel.point(lambda v: 255 if v >= 225 else 0) for channel in strip.split())
        from PIL import ImageChops

        mask = ImageChops.darker(ImageChops.darker(r, g), b)
        white += mask.histogram()[255]
        total += strip.width * strip.height
    return white / total >= share


def flatten(rgba):
    """RGBA -> RGB on pure white."""
    from PIL import Image

    white = Image.new("RGB", rgba.size, (255, 255, 255))
    white.paste(rgba, mask=rgba.getchannel("A"))
    return white


def content_box(rgb, threshold: int = 240):
    """Bounding box of everything that is not (near) white, or None for an empty picture."""
    from PIL import ImageOps

    gray = ImageOps.grayscale(rgb)
    mask = gray.point(lambda v: 255 if v < threshold else 0)
    return mask.getbbox()


def make_square(rgb, size: int = SIZE, margin: float = MARGIN):
    from PIL import Image

    box = content_box(rgb)
    if box:
        rgb = rgb.crop(box)
    inner = max(1, round(size * (1 - 2 * margin)))
    scale = min(inner / rgb.width, inner / rgb.height)
    new_size = (max(1, round(rgb.width * scale)), max(1, round(rgb.height * scale)))
    rgb = rgb.resize(new_size, Image.LANCZOS)
    canvas = Image.new("RGB", (size, size), (255, 255, 255))
    canvas.paste(rgb, ((size - rgb.width) // 2, (size - rgb.height) // 2))
    return canvas


class Processor:
    def __init__(self, use_rembg: bool, model: str):
        self.session = None
        if use_rembg:
            try:
                from rembg import new_session
            except ImportError:
                sys.exit('Background removal needs rembg:  pip install "rembg[cpu]"   (or run with --no-rembg)')
            print(f"Loading background-removal model '{model}' (downloaded once, the first time)…", flush=True)
            self.session = new_session(model)

    def remove_background(self, rgba):
        from rembg import remove

        return remove(rgba, session=self.session, post_process_mask=True)

    def process(self, data: bytes) -> tuple[bytes, str]:
        """Returns (webp bytes, how it was made)."""
        from PIL import Image, ImageOps

        try:
            image = Image.open(io.BytesIO(data))
            image.load()
        except Exception:
            raise ValueError("not an image (the site sent a web page or a broken file)") from None
        if min(image.size) < 80:
            raise ValueError("image too small")
        image = ImageOps.exif_transpose(image).convert("RGBA")

        alpha = image.getchannel("A")
        if alpha.getextrema()[0] < 250:  # already a cut-out (transparent PNG/WebP)
            rgb, how = flatten(image), "transparent"
        else:
            rgb = image.convert("RGB")
            if border_is_plain_light(rgb) or self.session is None:
                how = "kept"
            else:
                cut = self.remove_background(image)
                # If the model kept almost nothing (or everything), trust the original instead.
                coverage = sum(cut.getchannel("A").resize((64, 64)).histogram()[129:]) / 4096
                if 0.04 <= coverage <= 0.97:
                    rgb, how = flatten(cut), "rembg"
                else:
                    how = "kept"

        out = io.BytesIO()
        make_square(rgb).save(out, "WEBP", quality=QUALITY, method=6)
        return out.getvalue(), how


# ───────────────────────────── main loop ─────────────────────────────

def bounded_map(pool, fn, items, window: int):
    """Like pool.map (results in order) but never more than `window` downloads held in memory."""
    from collections import deque

    pending = deque()
    iterator = iter(items)
    for item in iterator:
        pending.append(pool.submit(fn, item))
        if len(pending) >= window:
            break
    while pending:
        yield pending.popleft().result()
        item = next(iterator, None)
        if item is not None:
            pending.append(pool.submit(fn, item))


def run(limit: int, workers: int, use_rembg: bool, model: str, retry_failed: bool, force: bool) -> None:
    try:
        import requests
        import PIL  # noqa: F401
    except ImportError:
        sys.exit('This script needs:  pip install requests pillow "rembg[cpu]"')

    ensure_backup()
    rows = load(DATA)
    failed: dict[str, str] = {}
    if FAILED.exists():
        failed = load(FAILED)
    if retry_failed:
        failed = {}

    # Several products often share one photo link (e.g. every strength of a brand): process each link once.
    by_url: dict[str, list[int]] = {}
    cleaned = 0
    for i, row in enumerate(rows):
        url = remote_url(row)
        if url:
            by_url.setdefault(url, []).append(i)
        if "image" in row and not local_ok(row):
            row.pop("image")  # missing file, or made from an older link
            cleaned += 1
    shared = 0
    targets: list[str] = []
    for url, indexes in by_url.items():
        done_file = next((rows[i]["image"] for i in indexes if local_ok(rows[i])), None)
        if done_file and not force:
            for i in indexes:  # a product whose link was already processed for another product
                if rows[i].get("image") != done_file:
                    rows[i]["image"] = done_file
                    shared += 1
        elif url not in failed:
            targets.append(url)
    if shared or cleaned:
        save(rows)
        print(f"Linked {shared:,} products to photos already made for the same link.", flush=True)
    if limit:
        targets = targets[:limit]
    print(f"Photo links to process: {len(targets):,} (for {sum(len(by_url[u]) for u in targets):,} products)", flush=True)
    if not targets:
        return

    processor = Processor(use_rembg, model)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    session.headers.update(HEADERS)

    def fetch(url: str):
        try:
            return url, download(session, url), None
        except Exception as error:
            return url, None, str(error) or type(error).__name__

    def checkpoint() -> None:
        save(rows)
        FAILED.parent.mkdir(parents=True, exist_ok=True)
        tmp = FAILED.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(failed, fh, ensure_ascii=False, indent=0, sort_keys=True)
        os.replace(tmp, FAILED)

    done = made = unsaved = 0
    started = time.monotonic()
    stopped = ""
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        # Downloads run in parallel; background removal runs one at a time on the main thread.
        for url, data, error in bounded_map(pool, fetch, targets, workers * 3):
            indexes = by_url[url]
            name = rows[indexes[0]]["commercial_name_en"]
            done += 1
            how = ""
            if data is not None:
                try:
                    webp, how = processor.process(data)
                    fname = file_name(name, url)
                    (OUT_DIR / fname).write_bytes(webp)
                    for i in indexes:
                        rows[i]["image"] = WEB_PREFIX + fname
                    failed.pop(url, None)
                    made += 1
                    unsaved += 1
                except Exception as process_error:
                    error = f"bad image: {process_error}"
            if error:
                failed[url] = f"{error} | {name}"
                for i in indexes:
                    rows[i].pop("image", None)
            status = f"OK {how:<11}" if not error else f"-- {error[:28]:<28}"
            more = f" (+{len(indexes) - 1} more)" if len(indexes) > 1 else ""
            print(f"  [{done:,}/{len(targets):,}] {status} {name[:50]}{more}", flush=True)
            if unsaved >= SAVE_EVERY:
                checkpoint()
                unsaved = 0
                rate = (time.monotonic() - started) / done
                print(f"  … saved. about {(len(targets) - done) * rate / 60:.0f} min left", flush=True)
    except KeyboardInterrupt:
        stopped = "Interrupted — progress saved. Run again to continue."
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        checkpoint()

    if stopped:
        print(f"\n{stopped}")
    total = sum(1 for row in rows if isinstance(row.get("image"), str))
    size_mb = sum(f.stat().st_size for f in OUT_DIR.glob("*.webp")) / 1_048_576
    print(f"Done. Made {made:,}/{done:,} photos. Products with a local photo: {total:,} "
          f"({size_mb:.1f} MB in {OUT_DIR.relative_to(ROOT)}). Failed so far: {len(failed):,} "
          f"(listed in {FAILED.relative_to(ROOT)})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Download product photos, put them on white and save them locally.")
    parser.add_argument("--limit", type=int, default=0, help="maximum products in this run (0 = all)")
    parser.add_argument("--workers", type=int, default=6, help="parallel downloads")
    parser.add_argument("--model", default="u2net", help="rembg model: u2net (default), isnet-general-use (sharper, slower), u2netp (fast)")
    parser.add_argument("--no-rembg", action="store_true", help="do not remove backgrounds, only trim and pad on white")
    parser.add_argument("--retry-failed", action="store_true", help="try again products that failed before")
    parser.add_argument("--force", action="store_true", help="re-make photos that already exist")
    args = parser.parse_args()
    if not DATA.exists():
        sys.exit(f"Not found: {DATA}")
    run(args.limit, args.workers, not args.no_rembg, args.model, args.retry_failed, args.force)


if __name__ == "__main__":
    main()
