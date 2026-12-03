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
| `edhrec_rank_history` | Card × MTGJSON build: the card's EDHREC rank (Commander popularity; 1 = most played) and saltiness |

Only Card Kingdom publishes buylist prices; the other vendors have retail prices only.

#### Commander popularity over time

MTGJSON includes each card's [EDHREC](https://edhrec.com) rank: how often it's played in Commander, where 1 is the most played (Sol Ring). `raw_cards` only holds the latest ranks, so every full load also saves them to `edhrec_rank_history`, dated by the MTGJSON build. Loading the same build twice adds nothing, and `--today` doesn't touch it.

To build up a history, run a full load (`python load_mtgjson.py`) about once a week. Ranks then change from one snapshot to the next:

```sql
SELECT name, snapshot_date, edhrec_rank
FROM edhrec_rank_history
WHERE name = 'The Chain Veil'
ORDER BY snapshot_date;
```

The ranks come through MTGJSON rather than from EDHREC directly: EDHREC's [terms](https://edhrec.com/terms) don't allow automated requests to its site.

## Tournament results

`collect_mtgtop8.py` collects which decks placed in recent tournaments, and the cards in each deck, from [MTGTop8](https://www.mtgtop8.com). That makes it possible to compare a card's price with how often it shows up in winning decks. It writes to the same `data/mtg.db`, so run `load_mtgjson.py` first.

```bash
python collect_mtgtop8.py --dry-run   # list the tournaments and estimate the requests
python collect_mtgtop8.py             # collect them
```

By default it collects Modern tournaments of 2 stars or more on MTGTop8's 1–3 star scale (Challenges, qualifiers and bigger), the top 8 decks of each, from the first day of the price data to today. That is about 240 tournaments and 2,000 requests, which takes about 3 hours: run it once and leave it. If it stops partway, run it again; it carries on from where it got to. You can query the database, or open it in Tableau, while it runs; if `load_mtgjson.py` is writing at the same time, each waits for the other.

### Collecting politely

MTGTop8 is a free, fan-run site, so the collector keeps its footprint small:

- It follows the site's [robots.txt](https://www.mtgtop8.com/robots.txt): one request every 5 seconds at most, one at a time, and never the pages it disallows. `--delay` can slow it down but not speed it up.
- Every page is saved under `data/raw/mtgtop8` and never requested again, so reruns cost the site nothing.
- Decklists come from the site's plain-text export, not the full deck pages.
- Players' names are not stored.
- If the site refuses a request (403), or keeps returning errors, it stops.
- Only derived statistics from this data are published in this repository, not the collected decklists.

| Option | What it does |
| --- | --- |
| `--format` | MTGTop8 format code: `MO` (Modern, the default), `PI`, `ST`, `LE`, `VI`, `PAU`, ... |
| `--since`, `--until` | Date range, `YYYY-MM-DD`. Defaults: the first day of price data, and today. |
| `--min-stars` | Smallest tournament to keep, 1–3. 1 adds local events and MTGO Leagues (about twice as many tournaments). |
| `--max-rank` | Keep decks that finished this place or better (default 8). `0` keeps every deck. |
| `--dry-run` | List the tournaments and estimate the requests, then stop. |
| `--max-requests` | Stop after this many requests. |
| `--offline` | Use only pages already downloaded. |
| `--user-agent` | Change the User-Agent sent with each request (default `mtg-price-analysis (personal project)`), e.g. to add contact details. |

### Tables

| Table | One row per |
| --- | --- |
| `raw_tournaments` | Tournament: name, date, format, stars, online or paper, player count when given |
| `raw_decks` | Deck kept: its tournament, finish as shown (`1`, `3-4`, `5-8`; `rank_best` is the number) and archetype |
| `raw_deck_cards` | Deck × section (`main` or `side`) × card name, with the quantity |
| `mtgtop8_runs` | Run of the collector, with requests sent, rows added and why it stopped |

Card names are kept as MTGTop8 gives them. To join them to `raw_cards`, match on `name`, `faceName` (front faces of double-faced cards), `asciiName` (names without accents) or `replace(name, ' // ', '/')` (split cards such as `Wear/Tear`); `CARD_NAME_KEYS` in the script is that join. In a test run, every collected name matched.

Tournament data: [MTGTop8](https://www.mtgtop8.com). Magic: The Gathering card names are the property of Wizards of the Coast.

## Tests

```bash
python -m pytest
```

The tests use small files in MTGJSON's and MTGTop8's formats, so they don't download anything or wait.
