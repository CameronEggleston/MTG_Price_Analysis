"""Download MTGJSON card and price data and load it into a local SQLite database.

This script only *lands* the raw data (extract + load). It does not decide how
the data is modelled for analysis; that happens in SQL on top of these tables.

Tables it writes
----------------
raw_cards, raw_sets, raw_card_legalities
    Copied as-is from MTGJSON's AllPrintings database, replaced on every full load.
raw_price_series
    One row per price series: a card printing (uuid) x game x vendor x price
    type (retail or buylist) x finish (normal, foil or etched), plus its currency.
raw_price_points
    One row per series per day: (series_id, date, price).
raw_prices (view)
    The two tables above joined back into one long table, for easy querying.
load_runs
    One row per run: when it ran, which MTGJSON build it loaded and how many
    rows it added.
edhrec_rank_history
    One row per card per MTGJSON build: the card's EDHREC rank (how popular it
    is in Commander; 1 is the most played) and saltiness. raw_cards only holds
    the latest ranks, so this table keeps a snapshot from every full load;
    loading the same build twice adds nothing.

Prices are split into series + points because there are tens of millions of
daily prices: repeating the uuid, vendor, price type and finish on every row
would roughly triple the size of the database.

Loading is idempotent: a (series, date) pair is only ever stored once, so
running the script again only adds days that are new. MTGJSON keeps about 90
days of history; running with --today every day keeps the history growing past
that.

Usage
-----
    python load_mtgjson.py                     # full load: cards + ~90 days of prices
    python load_mtgjson.py --today             # append just the latest day of prices
    python load_mtgjson.py --providers all     # every vendor, not just the defaults
    python load_mtgjson.py --skip-download     # reuse the files already in data/raw

Run a full load weekly to build up EDHREC rank history; --today only adds prices.

Data: MTGJSON (https://mtgjson.com).
"""

import argparse
import gzip
import json
import lzma
import shutil
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import ijson

BASE_URL = "https://mtgjson.com/api/v5/"
USER_AGENT = "mtg-price-analysis-loader/1.0"

FULL_PRICES = "AllPrices.json.xz"         # ~90 days of daily prices, every card (~50 MB)
TODAY_PRICES = "AllPricesToday.json.gz"   # just the latest day (~6 MB)
PRINTINGS = "AllPrintings.sqlite.xz"      # card and set details (~125 MB)

# Vendors loaded by default. TCGplayer has retail (selling) prices only; Card
# Kingdom has both retail and buylist (what the store pays), which is what the
# margin analysis needs. Others: manapool (USD), cardmarket (EUR) and, for
# Magic Online, cardhoarder.
DEFAULT_PROVIDERS = ("tcgplayer", "cardkingdom")

# Tables copied unchanged from AllPrintings.sqlite (source name -> our name).
CARD_TABLES = {"cards": "raw_cards", "sets": "raw_sets", "cardLegalities": "raw_card_legalities"}

BATCH_SIZE = 200_000   # price points per INSERT batch


# ---------------------------------------------------------------- downloading

def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def download(name: str, raw_dir: Path) -> Path:
    """Download one MTGJSON file into raw_dir, streaming it to disk."""
    target = raw_dir / name
    partial = target.with_suffix(target.suffix + ".part")
    request = urllib.request.Request(BASE_URL + name, headers={"User-Agent": USER_AGENT})
    print(f"  downloading {name} ...", flush=True)
    with urllib.request.urlopen(request, timeout=60) as response, open(partial, "wb") as out:
        shutil.copyfileobj(response, out, length=1 << 20)
    partial.replace(target)   # only a complete download gets the real name
    return target


def refresh_files(names, raw_dir: Path, skip_download: bool) -> dict:
    """Make sure the requested files are in raw_dir and current; returns MTGJSON's build info.

    MTGJSON publishes a new build every day, and Meta.json says which one is
    live. downloads.json records which build each local file came from, so a
    file is only downloaded again when a newer build is out (or it's missing).
    """
    raw_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = raw_dir / "downloads.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}

    if skip_download:
        missing = [n for n in names if not (raw_dir / n).exists()]
        if missing:
            sys.exit(f"--skip-download, but these files are not in {raw_dir}: {', '.join(missing)}")
        return {"version": manifest.get(names[0])}

    live = json.loads(fetch(BASE_URL + "Meta.json"))["data"]
    for name in names:
        if manifest.get(name) == live["version"] and (raw_dir / name).exists():
            print(f"  {name} is current (MTGJSON {live['version']})")
            continue
        download(name, raw_dir)
        manifest[name] = live["version"]
        manifest_path.write_text(json.dumps(manifest, indent=2))
    return live


# ---------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_price_series (
    series_id  INTEGER PRIMARY KEY,
    uuid       TEXT NOT NULL,        -- MTGJSON card printing id (raw_cards.uuid)
    game       TEXT NOT NULL,        -- 'paper' or 'mtgo'
    provider   TEXT NOT NULL,        -- vendor, e.g. 'tcgplayer', 'cardkingdom'
    price_type TEXT NOT NULL,        -- 'retail' (vendor sells) or 'buylist' (vendor buys)
    finish     TEXT NOT NULL,        -- 'normal', 'foil' or 'etched'
    currency   TEXT,                 -- 'USD' or 'EUR'
    UNIQUE (uuid, game, provider, price_type, finish)
);

CREATE TABLE IF NOT EXISTS raw_price_points (
    series_id INTEGER NOT NULL REFERENCES raw_price_series (series_id),
    date      TEXT    NOT NULL,      -- 'YYYY-MM-DD'
    price     REAL,
    PRIMARY KEY (series_id, date)
) WITHOUT ROWID;

CREATE VIEW IF NOT EXISTS raw_prices AS
SELECT s.uuid, s.game, s.provider, s.price_type, s.finish, s.currency, p.date, p.price
FROM raw_price_points AS p
JOIN raw_price_series AS s USING (series_id);

CREATE TABLE IF NOT EXISTS load_runs (
    run_id         INTEGER PRIMARY KEY,
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    mode           TEXT NOT NULL,    -- 'full' or 'today'
    mtgjson_version TEXT,
    providers      TEXT NOT NULL,
    series_added   INTEGER,
    points_added   INTEGER,
    points_seen    INTEGER
);

CREATE TABLE IF NOT EXISTS edhrec_rank_history (
    snapshot_date    TEXT NOT NULL,      -- date of the MTGJSON build the ranks came from
    name             TEXT NOT NULL,      -- card name, as in raw_cards.name
    edhrec_rank      INTEGER,            -- Commander popularity rank; 1 = most played
    edhrec_saltiness REAL,               -- how much players dislike facing the card
    mtgjson_version  TEXT,
    PRIMARY KEY (snapshot_date, name)
) WITHOUT ROWID;
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=300)   # wait for e.g. collect_mtgtop8.py rather than failing
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA synchronous = NORMAL")
    con.executescript(SCHEMA)
    return con


def load_card_tables(con: sqlite3.Connection, printings_xz: Path) -> int:
    """Replace raw_cards, raw_sets and raw_card_legalities with the latest copy,
    and add this build's EDHREC ranks to edhrec_rank_history. Returns the
    number of rank rows added."""
    unpacked = printings_xz.with_suffix("")   # AllPrintings.sqlite
    print("  unpacking card database ...", flush=True)
    with lzma.open(printings_xz, "rb") as src, open(unpacked, "wb") as out:
        shutil.copyfileobj(src, out, length=1 << 20)
    try:
        con.execute("ATTACH DATABASE ? AS src", (str(unpacked),))
        with con:
            for source, target in CARD_TABLES.items():
                con.execute(f'DROP TABLE IF EXISTS "{target}"')
                con.execute(f'CREATE TABLE "{target}" AS SELECT * FROM src."{source}"')
                count = con.execute(f'SELECT COUNT(*) FROM "{target}"').fetchone()[0]
                print(f"  {target}: {count:,} rows")
            con.execute("CREATE INDEX IF NOT EXISTS raw_cards_uuid ON raw_cards (uuid)")
            con.execute("CREATE INDEX IF NOT EXISTS raw_card_legalities_uuid ON raw_card_legalities (uuid)")
            ranks_added = snapshot_edhrec_ranks(con)
        con.execute("DETACH DATABASE src")
    finally:
        unpacked.unlink(missing_ok=True)   # ~700 MB; the .xz stays as the cached copy
    return ranks_added


def snapshot_edhrec_ranks(con: sqlite3.Connection) -> int:
    """Copy each card's EDHREC rank and saltiness from the freshly loaded
    raw_cards into edhrec_rank_history, dated by the MTGJSON build (from the
    attached AllPrintings database's meta table)."""
    build_date, version = con.execute("SELECT date, version FROM src.meta").fetchone()
    before = con.total_changes
    # A card's printings share one rank; MIN/MAX just collapse them to one row per name.
    con.execute("""
        INSERT OR IGNORE INTO edhrec_rank_history
        SELECT ?, name, MIN(edhrecRank), MAX(edhrecSaltiness), ?
        FROM raw_cards
        WHERE edhrecRank IS NOT NULL OR edhrecSaltiness IS NOT NULL
        GROUP BY name""", (build_date, version))
    added = con.total_changes - before
    print(f"  edhrec_rank_history: {added:,} ranks added for {build_date}")
    return added


def open_prices(path: Path):
    opener = lzma.open if path.suffix == ".xz" else gzip.open if path.suffix == ".gz" else open
    return opener(path, "rb")


def iter_points(prices_path: Path, providers):
    """Yield (series key, currency, date, price) for every price in the file.

    The file looks like
        {"meta": {...}, "data": {uuid: {game: {provider: {"currency": "USD",
            "retail": {finish: {date: price}}, "buylist": {finish: {date: price}}}}}}}
    It is far too big to load whole, so ijson streams it one card at a time.
    """
    with open_prices(prices_path) as f:
        for uuid, games in ijson.kvitems(f, "data", use_float=True):
            for game, vendors in games.items():
                for provider, entry in vendors.items():
                    if providers is not None and provider not in providers:
                        continue
                    currency = entry.get("currency")
                    for price_type in ("retail", "buylist"):
                        for finish, series in (entry.get(price_type) or {}).items():
                            key = (uuid, game, provider, price_type, finish)
                            for date, price in series.items():
                                yield key, currency, date, price


def load_prices(con: sqlite3.Connection, prices_path: Path, providers) -> tuple:
    """Insert every new (series, date) price; returns (series added, points added, points seen)."""
    series_ids = {tuple(row[1:]): row[0] for row in con.execute(
        "SELECT series_id, uuid, game, provider, price_type, finish FROM raw_price_series")}
    series_before = len(series_ids)
    points_before = con.execute("SELECT COUNT(*) FROM raw_price_points").fetchone()[0]

    seen = 0
    batch = []
    started = time.time()
    with con:   # one transaction: a failed run leaves the database as it was
        for key, currency, date, price in iter_points(prices_path, providers):
            series_id = series_ids.get(key)
            if series_id is None:
                series_id = con.execute(
                    "INSERT INTO raw_price_series (uuid, game, provider, price_type, finish, currency) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (*key, currency)).lastrowid
                series_ids[key] = series_id
            batch.append((series_id, date, price))
            seen += 1
            if len(batch) >= BATCH_SIZE:
                con.executemany("INSERT OR IGNORE INTO raw_price_points VALUES (?, ?, ?)", batch)
                batch.clear()
                print(f"\r  {seen:,} prices read ({time.time() - started:.0f}s)", end="", flush=True)
        con.executemany("INSERT OR IGNORE INTO raw_price_points VALUES (?, ?, ?)", batch)
    print(f"\r  {seen:,} prices read ({time.time() - started:.0f}s)")

    points_after = con.execute("SELECT COUNT(*) FROM raw_price_points").fetchone()[0]
    return len(series_ids) - series_before, points_after - points_before, seen


# ---------------------------------------------------------------- main

def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run(db_path: Path, raw_dir: Path, today: bool, providers, skip_download: bool) -> dict:
    mode = "today" if today else "full"
    names = [TODAY_PRICES] if today else [FULL_PRICES, PRINTINGS]
    print(f"Checking MTGJSON files in {raw_dir} ...")
    meta = refresh_files(names, raw_dir, skip_download)

    con = connect(db_path)
    try:
        provider_label = ",".join(sorted(providers)) if providers else "all"
        with con:
            run_id = con.execute(
                "INSERT INTO load_runs (started_at, mode, mtgjson_version, providers) VALUES (?, ?, ?, ?)",
                (now(), mode, meta.get("version"), provider_label)).lastrowid

        if not today:
            print("Loading card and set details ...")
            load_card_tables(con, raw_dir / PRINTINGS)

        print(f"Loading prices ({provider_label}) ...")
        series_added, points_added, seen = load_prices(con, raw_dir / names[0], providers)

        with con:
            con.execute(
                "UPDATE load_runs SET finished_at = ?, series_added = ?, points_added = ?, points_seen = ? "
                "WHERE run_id = ?", (now(), series_added, points_added, seen, run_id))
        first, last = con.execute("SELECT MIN(date), MAX(date) FROM raw_price_points").fetchone()
    finally:
        con.close()

    print(f"Done: {points_added:,} new prices ({seen - points_added:,} already loaded), "
          f"{series_added:,} new series. Prices now cover {first} to {last}.")
    return {"series_added": series_added, "points_added": points_added, "points_seen": seen}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=Path("data/mtg.db"), help="SQLite database (default: data/mtg.db)")
    parser.add_argument("--data-dir", type=Path, default=Path("data/raw"), help="where downloads are kept (default: data/raw)")
    parser.add_argument("--today", action="store_true", help="append only the latest day of prices")
    parser.add_argument("--providers", nargs="+", default=list(DEFAULT_PROVIDERS),
                        help="vendors to load, or 'all' (default: tcgplayer cardkingdom)")
    parser.add_argument("--skip-download", action="store_true", help="use the files already in --data-dir")
    args = parser.parse_args(argv)

    providers = None if args.providers == ["all"] else set(args.providers)
    run(args.db, args.data_dir, args.today, providers, args.skip_download)


if __name__ == "__main__":
    main()
