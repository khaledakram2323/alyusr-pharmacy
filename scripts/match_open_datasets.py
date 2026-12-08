#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Give products in public/data/egyptian-drugs.json a photo by cross-matching them with open datasets,
instead of scraping image search engines (which block automated requests).

Sources, most exact first:
  1. Barcode match   eg-drugs (github.com/mahmoudfalous/eg-drugs) lists the EAN barcode of each
                     Egyptian product. Those barcodes are looked up offline in the Open Beauty Facts and
                     Open Products Facts dumps and the Open Food Facts "Egypt" product list, which
                     store user-contributed product photos.
  2. Brand match     A US brand of the same name in NLM DailyMed whose label lists at least one of
                     the same active ingredients -> a "principal display panel" (carton / label) image
                     from its official label. A brand usually has one panel per strength or pack, so
                     each product gets the panel whose text best matches its own strength and wording
                     (e.g. "10 mg", "adult"). Only for medicines.
  3. Brand spread    A medicine that got a photo shares it with the other strengths / packs of the
                     same brand (e.g. AUGMENTIN 1 GM tabs -> AUGMENTIN 457 MG suspension).
                     Never applied to cosmetics, where one brand covers many different products.

Generic / active-ingredient matching is deliberately NOT done: another company's box on a medicine
listing would tell customers they are buying a product they are not.

Every new URL is checked with a lightweight request before it is saved; dead links are dropped.
Rows that already have an image are never touched. Each new photo records its `image_source`,
so a source can be reverted later.

Usage (from the project root):
    python scripts/match_open_datasets.py              # match, verify, save
    python scripts/match_open_datasets.py --dry-run    # match and report only
Downloads are cached in .tmp/ (delete it to refresh).
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from enrich_drugs import DATA, ROOT, has_image, is_listed, is_stop, load, save  # noqa: E402

TMP = ROOT / ".tmp"
UA = {"User-Agent": "AlYusrPharmacyCatalog/1.0 (open-data image matching)"}
EG_DRUGS_CSV = "https://raw.githubusercontent.com/mahmoudfalous/eg-drugs/HEAD/data/eg_drugs.csv"
FACTS_DUMPS = {
    "openbeautyfacts": "https://static.openbeautyfacts.org/data/en.openbeautyfacts.org.products.csv",
    "openproductsfacts": "https://static.openproductsfacts.org/data/en.openproductsfacts.org.products.csv",
}
OFF_SEARCH = "https://world.openfoodfacts.org/api/v2/search"
DAILYMED = "https://dailymed.nlm.nih.gov/dailymed/services/v2"
PANEL_CODE = "51945-4"  # LOINC: "Package label. Principal display panel"
MEDICINE_ROUTES = {"ORAL.SOLID", "ORAL.LIQUID", "INJECTION", "EYE", "EAR", "EFF", "RECTAL", "VAGINAL", "SPRAY", "INHALATION"}

session = requests.Session()
session.headers.update(UA)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def log(message: str) -> None:
    print(message, flush=True)


# ───────────────────────── normalisation ─────────────────────────

def norm_name(text: str) -> str:
    """Full product name, lower-case, punctuation folded: used to join our rows with eg-drugs rows."""
    text = re.sub(r"[^a-z0-9%]+", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def brand_key(name_en: str) -> str:
    """The brand part of a product name: words before the first strength / form / qualifier.
    "AUGMENTIN 1 GM 14 F.C.TABS." -> "augmentin", "PANADOL EXTRA 24 TABS" -> "panadol extra"."""
    tokens = re.sub(r"\([^)]*\)?", " ", name_en).split()
    end = len(tokens)
    for i in range(len(tokens)):
        if is_stop(tokens, i):
            end = i
            break
    return norm_name(" ".join(tokens[: max(end, 1)]))


def ingredient_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{5,}", text.lower())} - {
        "sodium", "calcium", "potassium", "hydrochloride", "acid", "magnesium", "sulfate", "sulphate",
        "acetate", "citrate", "phosphate", "chloride", "monohydrate", "dihydrate", "trihydrate", "maleate",
        "tablet", "tablets", "film", "coated", "capsule", "injection", "solution", "suspension", "extended", "release",
    }


# ───────────────────────── downloads (cached) ─────────────────────────

def fetch(url: str, *, timeout: int = 60, tries: int = 4, **kwargs) -> requests.Response | None:
    for attempt in range(tries):
        try:
            response = session.get(url, timeout=timeout, **kwargs)
            if response.status_code in (429, 500, 502, 503, 504):
                time.sleep(3 * (attempt + 1))
                continue
            return response
        except requests.RequestException:
            time.sleep(2 * (attempt + 1))
    return None


def cached_json(name: str, build):
    path = TMP / name
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    value = build()
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return value


def download_text(url: str) -> str:
    response = fetch(url, timeout=300, stream=False)
    if response is None or not response.ok:
        raise RuntimeError(f"Download failed: {url}")
    return response.content.decode("utf-8-sig", errors="replace")


# ───────────────────────── source 1: barcodes ─────────────────────────

def egyptian_barcodes() -> dict[str, list[str]]:
    """normalised product name -> EAN barcodes (from eg-drugs)."""
    def build():
        log("  downloading eg-drugs (barcodes)…")
        mapping: dict[str, list[str]] = defaultdict(list)
        for row in csv.DictReader(io.StringIO(download_text(EG_DRUGS_CSV))):
            code = re.sub(r"\D", "", row.get("barcode") or "")
            if len(code) >= 8 and row.get("barcode_valid", "1") != "0":
                mapping[norm_name(row.get("name") or "")].append(code)
        return mapping
    return cached_json("eg_drugs_barcodes.json", build)


def facts_dump_images(source: str, url: str, wanted: set[str]) -> dict[str, str]:
    """Streams one Open*Facts TSV dump and keeps image URLs only for the barcodes we need."""
    def build():
        log(f"  streaming the {source} dump…")
        response = session.get(url, stream=True, timeout=120)
        response.raise_for_status()
        lines = response.iter_lines(decode_unicode=False)
        header = next(lines).decode("utf-8", "replace").split("\t")
        i_code, i_img = header.index("code"), header.index("image_url")
        found: dict[str, str] = {}
        rows = 0
        for raw in lines:
            rows += 1
            cells = raw.decode("utf-8", "replace").split("\t")
            if len(cells) <= i_img:
                continue
            code = cells[i_code].strip().lstrip("0")
            image = cells[i_img].strip()
            if image.startswith("https://") and code in wanted:
                found[code] = image
        log(f"    {rows:,} products scanned, {len(found):,} of our barcodes have a photo")
        return found
    return cached_json(f"{source}_images.json", build)


def off_egypt_images(wanted: set[str]) -> dict[str, str]:
    """Open Food Facts products sold in Egypt (supplements, infant milk…); the full OFF dump is ~10 GB."""
    def build():
        log("  querying Open Food Facts (products sold in Egypt)…")
        found: dict[str, str] = {}
        for page in range(1, 60):
            response = fetch(OFF_SEARCH, params={"countries_tags_en": "egypt", "fields": "code,image_front_url",
                                                 "page_size": 1000, "page": page}, timeout=120)
            if response is None or not response.ok:
                log(f"    stopped at page {page} (HTTP {getattr(response, 'status_code', '—')})")
                break
            products = response.json().get("products", [])
            for product in products:
                code = str(product.get("code", "")).lstrip("0")
                image = product.get("image_front_url") or ""
                if image.startswith("https://") and code in wanted:
                    found[code] = image
            if len(products) < 1000:
                break
            time.sleep(7)  # OFF allows ~10 search requests a minute
        log(f"    {len(found):,} of our barcodes have a photo")
        return found
    return cached_json("openfoodfacts_egypt_images.json", build)


# ───────────────────────── source 2: DailyMed brands ─────────────────────────

def dailymed_brand_names() -> list[str]:
    def build():
        first = fetch(f"{DAILYMED}/drugnames.json", params={"name_type": "b", "pagesize": 100, "page": 1}).json()
        pages = first["metadata"]["total_pages"]
        log(f"  downloading {pages:,} pages of DailyMed brand names…")

        def page(number: int) -> list[str]:
            response = fetch(f"{DAILYMED}/drugnames.json", params={"name_type": "b", "pagesize": 100, "page": number})
            return [item["drug_name"] for item in response.json()["data"]] if response is not None and response.ok else []

        names = [item["drug_name"] for item in first["data"]]
        with ThreadPoolExecutor(6) as pool:
            for result in pool.map(page, range(2, pages + 1)):
                names.extend(result)
        return sorted(set(names))
    return cached_json("dailymed_brand_names.json", build)


def dailymed_panels(brand: str, our_ingredients: set[str], max_labels: int = 4) -> list[tuple[str, str]]:
    """Every carton/label panel image (url, panel text) from DailyMed labels for `brand`
    whose title shares an active ingredient with ours."""
    response = fetch(f"{DAILYMED}/spls.json", params={"drug_name": brand, "name_type": "b", "pagesize": 20})
    if response is None or not response.ok:
        return []
    panels: list[tuple[str, str]] = []
    labels = 0
    for spl in response.json().get("data", []):
        title = spl.get("title", "")
        if not norm_name(title).startswith(norm_name(brand) + " "):
            continue
        if not (ingredient_words(title) & our_ingredients):
            continue  # same name, different medicine
        setid = spl["setid"]
        xml = fetch(f"{DAILYMED}/spls/{setid}.xml")
        if xml is None or not xml.ok:
            continue
        try:
            root = ET.fromstring(xml.content)
        except ET.ParseError:
            continue
        labels += 1
        for section in root.iter("{urn:hl7-org:v3}section"):
            code = section.find("{urn:hl7-org:v3}code")
            if code is None or code.get("code") != PANEL_CODE:
                continue
            text = re.sub(r"\s+", " ", " ".join(section.itertext())).lower()  # raw: keeps "2.5 mg" intact
            for reference in section.iter("{urn:hl7-org:v3}reference"):
                file = reference.get("value", "")
                if re.search(r"\.(jpe?g|png)$", file, re.I):
                    url = f"https://dailymed.nlm.nih.gov/dailymed/image.cfm?name={requests.utils.quote(file)}&setid={setid}"
                    panels.append((url, f"{text} {file.lower()}"))
        if labels >= max_labels:
            break
    return panels


STRENGTH = re.compile(r"(\d+(?:\.\d+)?)\s*(mcg|mg|gm|g|ml|iu|%)")
UNIT_ALIASES = {"gm": "g"}


def strengths(text: str) -> set[str]:
    """{"10mg", "5ml", …} — numbers with their unit, unit spelling folded."""
    return {f"{float(n):g}{UNIT_ALIASES.get(u, u)}" for n, u in STRENGTH.findall(text.lower())}


def best_panel(name_en: str, panels: list[tuple[str, str]]) -> str | None:
    """Pick the panel that names this product's strength; wording ("adult", "syrup") breaks ties.
    A panel that prints a different strength is never chosen over one that does not print any."""
    ours = strengths(name_en)
    words = {w for w in norm_name(name_en).split() if len(w) >= 4 and not w.isdigit()}
    scored = []
    for order, (url, text) in enumerate(panels):
        theirs = strengths(text)
        exact = len(ours & theirs)
        conflict = bool(ours) and bool(theirs) and not exact
        overlap = len(words & set(norm_name(text).split()))
        scored.append((not conflict, exact, overlap, -order, url))
    if not scored:
        return None
    best = max(scored)
    return best[4] if best[0] else None  # every panel names a different strength -> no photo


# ───────────────────────── validation ─────────────────────────

def is_live(url: str) -> bool:
    for method in ("head", "get"):
        try:
            response = session.request(method, url, timeout=20, allow_redirects=True, stream=True)
            response.close()
            if response.status_code == 200 and response.headers.get("Content-Type", "").startswith("image/"):
                return True
            if method == "head" and response.status_code not in (403, 405):
                return False
        except requests.RequestException:
            return False
    return False


# ───────────────────────── main ─────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="report matches without saving")
    parser.add_argument("--no-dailymed", action="store_true", help="skip the DailyMed brand step")
    args = parser.parse_args()
    TMP.mkdir(exist_ok=True)

    rows = load(DATA)
    before = sum(1 for row in rows if has_image(row))
    todo = [i for i, row in enumerate(rows) if is_listed(row) and not has_image(row)]
    log(f"Products: {len(rows):,} | with a photo: {before:,} | listed without a photo: {len(todo):,}\n")

    found: dict[int, tuple[str, str]] = {}  # row index -> (url, source)

    # 1) barcodes
    log("[1] Barcode match")
    barcodes = egyptian_barcodes()
    row_codes = {i: [c.lstrip("0") for c in barcodes.get(norm_name(rows[i]["commercial_name_en"]), [])] for i in todo}
    wanted = {code for codes in row_codes.values() for code in codes}
    log(f"  {sum(1 for c in row_codes.values() if c):,} of our products have a barcode ({len(wanted):,} codes)")
    by_code: dict[str, tuple[str, str]] = {}
    for source, url in FACTS_DUMPS.items():
        try:
            for code, image in facts_dump_images(source, url, wanted).items():
                by_code.setdefault(code, (image, source))
        except Exception as error:  # one unavailable source must not stop the rest
            log(f"    ! {source} skipped: {error}")
    try:
        for code, image in off_egypt_images(wanted).items():
            by_code.setdefault(code, (image, "openfoodfacts"))
    except Exception as error:
        log(f"    ! openfoodfacts skipped: {error}")
    for i, codes in row_codes.items():
        for code in codes:
            if code in by_code:
                found[i] = by_code[code]
                break
    log(f"  -> {len(found):,} products matched by barcode\n")

    # 2) DailyMed brand + ingredient match (medicines only)
    if not args.no_dailymed:
        log("[2] DailyMed brand match")
        dm_names = {norm_name(name): name for name in dailymed_brand_names()}
        log(f"  {len(dm_names):,} US brand names")
        groups: dict[str, list[int]] = defaultdict(list)
        for i in todo:
            if i in found or rows[i].get("route") not in MEDICINE_ROUTES:
                continue
            key = brand_key(rows[i]["commercial_name_en"])
            scientific = norm_name(rows[i].get("scientific_name") or "")
            # skip short / generic names: "ATORVASTATIN 20 MG" is not a brand
            if len(key) >= 4 and key in dm_names and key not in scientific:
                groups[key].append(i)
        log(f"  {len(groups):,} of our brands also exist in DailyMed — reading their labels…")

        def lookup(item):
            key, indexes = item
            ingredients = set().union(*(ingredient_words(rows[i].get("scientific_name") or "") for i in indexes))
            return key, indexes, (dailymed_panels(dm_names[key], ingredients) if ingredients else [])

        hits = 0
        with ThreadPoolExecutor(4) as pool:
            for key, indexes, panels in pool.map(lookup, sorted(groups.items())):
                matched = False
                for i in indexes:
                    image = best_panel(rows[i]["commercial_name_en"], panels)
                    if image:
                        found.setdefault(i, (image, "dailymed"))
                        matched = True
                hits += matched
        log(f"  -> {hits:,} brands matched ({sum(1 for s in found.values() if s[1] == 'dailymed'):,} products)\n")

    # 3) verify every new link before spreading or saving it
    log("[3] Checking links")
    unique = sorted({url for url, _ in found.values()})
    with ThreadPoolExecutor(8) as pool:
        live = {url for url, ok in zip(unique, pool.map(is_live, unique)) if ok}
    dead = len(unique) - len(live)
    found = {i: hit for i, hit in found.items() if hit[0] in live}
    log(f"  {len(live):,} live, {dead:,} dead links dropped\n")

    # 4) spread within a medicine brand
    log("[4] Sharing photos across strengths / packs of the same medicine brand")
    brand_photo: dict[str, tuple[str, str]] = {}
    for i, row in enumerate(rows):
        if row.get("route") not in MEDICINE_ROUTES:
            continue
        photo = (row["image_url"], row.get("image_source", "existing")) if has_image(row) else found.get(i)
        key = brand_key(row["commercial_name_en"])
        if photo and len(key) >= 4:
            brand_photo.setdefault(key, photo)
    spread = 0
    for i in todo:
        if i in found or rows[i].get("route") not in MEDICINE_ROUTES:
            continue
        key = brand_key(rows[i]["commercial_name_en"])
        if key in brand_photo:
            url, source = brand_photo[key]
            if source.startswith("dailymed"):
                continue  # official labels print the strength; DailyMed already picked per product where it could
            found[i] = (url, f"{source}+brand")
            spread += 1
    log(f"  -> {spread:,} more products\n")

    # summary + save
    counts = Counter(source for _, source in found.values())
    for source, count in counts.most_common():
        log(f"  {source:<28} {count:,}")
    after = before + len(found)
    log(f"\nNew photos: {len(found):,} | total with a photo: {before:,} -> {after:,} of {len(rows):,}")
    if args.dry_run:
        log("Dry run — nothing written.")
        return
    for i, (url, source) in found.items():
        rows[i]["image_url"] = url
        rows[i]["image_source"] = source
    save(rows)
    log(f"Saved {DATA.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
