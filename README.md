# MTG Price Analysis

What moves Magic: The Gathering card prices? SQL and Tableau analysis of daily card prices from [MTGJSON](https://mtgjson.com).

## Loading the data

The data comes from [MTGJSON](https://mtgjson.com): about 90 days of daily prices for every card from several vendors, plus card and set details. `load_mtgjson.py` downloads it and loads it into a local SQLite database at `data/mtg.db`.

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python load_mtgjson.py
```

A full load downloads about 175 MB, takes a couple of minutes, and builds a database of about 1.4 GB. Running it again only adds days that are new, and files are only downloaded again when MTGJSON has published a newer build.

| Option | What it does |
| --- | --- |
| `--today` | Add just the latest day of prices (a 6 MB download). Run it daily to keep history beyond MTGJSON's 90 days. |
| `--providers all` | Load every vendor. The default is `tcgplayer cardkingdom`; the others are `manapool`, `cardmarket` (EUR) and `cardhoarder` (Magic Online). |
| `--skip-download` | Use the files already in `data/raw`. |
| `--db`, `--data-dir` | Change where the database and downloads go. |

### Tables

| Table | One row per |
| --- | --- |
| `raw_cards`, `raw_sets`, `raw_card_legalities` | Card printing, set, and printing's format legality, copied as-is from MTGJSON |
| `raw_price_series` | Price series: card printing × game × vendor × price type (`retail` or `buylist`) × finish (`normal`, `foil`, `etched`) |
| `raw_price_points` | Series per day: `(series_id, date, price)` |
| `raw_prices` (view) | The two price tables joined into one long table |
| `load_runs` | Run of the loader, with the MTGJSON build and rows added |

Only Card Kingdom publishes buylist prices; the other vendors have retail prices only.

### Tests

```bash
python -m pytest
```

The tests use small files in MTGJSON's format, so they don't download anything.
