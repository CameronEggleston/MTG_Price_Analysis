"""Tests for load_mtgjson.py, using tiny files in MTGJSON's format (no network)."""

import gzip
import json
import lzma
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import load_mtgjson as loader  # noqa: E402

CARD_A = "00000000-0000-0000-0000-00000000000a"
CARD_B = "00000000-0000-0000-0000-00000000000b"

FULL = {
    "meta": {"date": "2026-01-03", "version": "5.3.0+20260103"},
    "data": {
        CARD_A: {
            "paper": {
                "tcgplayer": {"currency": "USD", "buylist": {},
                              "retail": {"normal": {"2026-01-01": 1.0, "2026-01-02": 1.5, "2026-01-03": 2.0},
                                         "foil": {"2026-01-01": 5.0, "2026-01-03": 6.0}}},
                "cardkingdom": {"currency": "USD",
                                "retail": {"normal": {"2026-01-01": 1.2, "2026-01-02": 1.3}},
                                "buylist": {"normal": {"2026-01-01": 0.6, "2026-01-02": 0.7}}},
                "cardmarket": {"currency": "EUR", "buylist": {}, "retail": {"normal": {"2026-01-01": 0.9}}},
            },
            "mtgo": {"cardhoarder": {"currency": "USD", "buylist": {}, "retail": {"normal": {"2026-01-01": 0.02}}}},
        },
        CARD_B: {
            "paper": {"tcgplayer": {"currency": "USD", "buylist": {},
                                    "retail": {"etched": {"2026-01-02": 10.0}}}},
        },
    },
}

TODAY = {
    "meta": {"date": "2026-01-04", "version": "5.3.0+20260104"},
    "data": {
        CARD_A: {"paper": {"tcgplayer": {"currency": "USD", "buylist": {},
                                         "retail": {"normal": {"2026-01-04": 2.5}}}}},
        CARD_B: {"paper": {"tcgplayer": {"currency": "USD", "buylist": {},
                                         "retail": {"etched": {"2026-01-02": 10.0, "2026-01-04": 11.0}}}}},
    },
}


def write_printings(path: Path) -> None:
    """A tiny AllPrintings.sqlite.xz with the three tables the loader copies."""
    db = path.with_suffix("")
    con = sqlite3.connect(db)
    con.executescript(f"""
        CREATE TABLE cards (uuid TEXT, name TEXT, setCode TEXT, rarity TEXT);
        INSERT INTO cards VALUES ('{CARD_A}', 'Card A', 'TST', 'rare'), ('{CARD_B}', 'Card B', 'TST', 'mythic');
        CREATE TABLE sets (code TEXT, name TEXT, releaseDate TEXT);
        INSERT INTO sets VALUES ('TST', 'Test Set', '2025-12-01');
        CREATE TABLE cardLegalities (uuid TEXT, modern TEXT);
        INSERT INTO cardLegalities VALUES ('{CARD_A}', 'Legal'), ('{CARD_B}', 'Banned');
    """)
    con.close()
    path.write_bytes(lzma.compress(db.read_bytes()))
    db.unlink()


@pytest.fixture
def raw_dir(tmp_path):
    d = tmp_path / "raw"
    d.mkdir()
    (d / loader.FULL_PRICES).write_bytes(lzma.compress(json.dumps(FULL).encode()))
    (d / loader.TODAY_PRICES).write_bytes(gzip.compress(json.dumps(TODAY).encode()))
    write_printings(d / loader.PRINTINGS)
    return d


def query(db, sql):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_full_load_default_vendors(tmp_path, raw_dir):
    db = tmp_path / "mtg.db"
    result = loader.run(db, raw_dir, today=False, providers=set(loader.DEFAULT_PROVIDERS), skip_download=True)

    # TCGplayer normal (3) + foil (2) + etched (1) + Card Kingdom retail (2) + buylist (2)
    assert result == {"series_added": 5, "points_added": 10, "points_seen": 10}
    assert query(db, "SELECT DISTINCT provider FROM raw_price_series ORDER BY 1") == [("cardkingdom",), ("tcgplayer",)]
    assert query(db, "SELECT price FROM raw_prices WHERE provider = 'cardkingdom' AND price_type = 'buylist' "
                     "AND date = '2026-01-02'") == [(0.7,)]
    assert query(db, "SELECT name FROM raw_cards ORDER BY name") == [("Card A",), ("Card B",)]
    assert query(db, "SELECT modern FROM raw_card_legalities WHERE uuid = '%s'" % CARD_B) == [("Banned",)]
    assert query(db, "SELECT mode, providers, points_added FROM load_runs") == [("full", "cardkingdom,tcgplayer", 10)]
    assert not (raw_dir / "AllPrintings.sqlite").exists(), "the unpacked card database is cleaned up"


def test_rerun_adds_nothing(tmp_path, raw_dir):
    db = tmp_path / "mtg.db"
    loader.run(db, raw_dir, today=False, providers=set(loader.DEFAULT_PROVIDERS), skip_download=True)
    again = loader.run(db, raw_dir, today=False, providers=set(loader.DEFAULT_PROVIDERS), skip_download=True)
    assert again == {"series_added": 0, "points_added": 0, "points_seen": 10}
    assert query(db, "SELECT COUNT(*) FROM raw_price_points") == [(10,)]
    assert query(db, "SELECT COUNT(*) FROM raw_cards") == [(2,)], "card tables are replaced, not appended"


def test_all_vendors_and_currency(tmp_path, raw_dir):
    db = tmp_path / "mtg.db"
    result = loader.run(db, raw_dir, today=False, providers=None, skip_download=True)
    assert result["points_added"] == 12   # + Cardmarket and Cardhoarder (MTGO)
    assert query(db, "SELECT game, currency FROM raw_price_series WHERE provider = 'cardmarket'") == [("paper", "EUR")]
    assert query(db, "SELECT game FROM raw_price_series WHERE provider = 'cardhoarder'") == [("mtgo",)]


def test_today_appends_only_new_days(tmp_path, raw_dir):
    db = tmp_path / "mtg.db"
    loader.run(db, raw_dir, today=False, providers=set(loader.DEFAULT_PROVIDERS), skip_download=True)
    result = loader.run(db, raw_dir, today=True, providers=set(loader.DEFAULT_PROVIDERS), skip_download=True)
    # 2026-01-04 for both cards is new; Card B's 2026-01-02 was already loaded
    assert result == {"series_added": 0, "points_added": 2, "points_seen": 3}
    assert query(db, "SELECT MAX(date) FROM raw_price_points") == [("2026-01-04",)]
    assert query(db, "SELECT mode FROM load_runs ORDER BY run_id") == [("full",), ("today",)]


def test_missing_files_with_skip_download(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(SystemExit):
        loader.run(tmp_path / "mtg.db", empty, today=False, providers=None, skip_download=True)
