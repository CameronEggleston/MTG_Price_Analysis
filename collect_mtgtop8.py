"""Collect Magic tournament results from MTGTop8 into the local SQLite database.

This lands which decks placed in which tournaments, and the cards in each
deck, next to the MTGJSON price tables, so prices can be compared with how
often a card shows up in winning decks.

Collecting politely
-------------------
MTGTop8 (https://www.mtgtop8.com) is a free, fan-run site, so this script
keeps its footprint small:

* It reads robots.txt first, never requests a path robots.txt disallows, and
  waits at least robots.txt's Crawl-delay (5 seconds) between requests.
  Requests are sent one at a time, never in parallel.
* Every page is saved under data/raw/mtgtop8 and never requested twice.
  Tournament pages and decklists are kept for good; event-list pages are kept
  for the day, so a rerun the same day sends no requests.
* Decklists come from the site's plain-text export (mtgo?d=<deck id>) rather
  than the full deck page.
* By default it collects one format, only the dates the price data covers,
  only tournaments of 2 stars or more on MTGTop8's 1-3 star scale, and only
  the top 8 decks of each.
* Players' names are not stored.
* If the site answers 403, or keeps answering 429 or 5xx, it stops.

Tables it writes
----------------
raw_tournaments     One row per tournament: name, date, format, stars, online
                    or paper, player count when given.
raw_decks           One row per deck kept: its tournament, finish (as shown,
                    e.g. "3-4") and archetype.
raw_deck_cards      One row per deck x section (main or side) x card name.
mtgtop8_runs        One row per run, with requests sent and rows added.

Card names are kept exactly as MTGTop8 gives them. Most match raw_cards.name,
but double-faced cards appear by their front face (raw_cards.faceName), split
cards as "Wear/Tear" and accented names without accents (raw_cards.asciiName).
CARD_NAME_KEYS below is the SQL that maps all of these to card printings.

Usage
-----
    python collect_mtgtop8.py --dry-run          # list tournaments, estimate requests
    python collect_mtgtop8.py                    # Modern, dates covered by the price data
    python collect_mtgtop8.py --format PI --since 2026-10-01 --max-rank 0

Data: MTGTop8 (https://www.mtgtop8.com). Magic card names are the property of
Wizards of the Coast.
"""

import argparse
import html
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import urllib.robotparser
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE_URL = "https://www.mtgtop8.com/"
USER_AGENT = "mtg-price-analysis (personal project)"
MIN_DELAY = 5.0          # seconds between requests; robots.txt's Crawl-delay wins if larger
MAX_RETRIES = 3          # for 429 / 5xx / network errors, before giving up for good
RETRY_WAIT = 60.0        # seconds; multiplied by the attempt number

FORMATS = {              # MTGTop8's format codes
    "ST": "Standard", "PI": "Pioneer", "MO": "Modern", "LE": "Legacy",
    "VI": "Vintage", "PAU": "Pauper", "EDH": "Duel Commander", "cEDH": "cEDH",
}


class StopCollecting(Exception):
    """The site asked us to stop (403, repeated 429/5xx), or a page we need is missing."""


class LimitReached(StopCollecting):
    """--max-requests was reached: a deliberate stop, not a failure."""


# ---------------------------------------------------------------- fetching

def urllib_transport(url: str, user_agent: str):
    """GET a URL. Returns (status, text); network failures raise OSError."""
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            charset = response.headers.get_content_charset() or "iso-8859-1"
            return response.status, response.read().decode(charset, errors="replace")
    except urllib.error.HTTPError as error:
        return error.code, ""


class PoliteFetcher:
    """Fetches pages one at a time, at most one request per `delay` seconds,
    obeying robots.txt and caching every page on disk."""

    def __init__(self, cache_dir: Path, delay: float = MIN_DELAY, user_agent: str = USER_AGENT,
                 offline: bool = False, max_requests=None, transport=urllib_transport,
                 clock=time.monotonic, sleep=time.sleep, log=print):
        self.cache_dir = Path(cache_dir)
        self.delay = max(delay, MIN_DELAY)
        self.user_agent = user_agent
        self.offline = offline
        self.max_requests = max_requests
        self.transport = transport
        self.clock, self.sleep, self.log = clock, sleep, log
        self.requests = 0
        self.cache_hits = 0
        self._last = None
        self._robots = None

    def _wait_turn(self) -> None:
        if self._last is not None:
            remaining = self.delay - (self.clock() - self._last)
            if remaining > 0:
                self.sleep(remaining)
        self._last = self.clock()

    def _request(self, path: str):
        """One network request, with backoff on 429/5xx. Returns text, or None on 404."""
        if self.offline:
            raise StopCollecting(f"--offline and {path} is not cached")
        url = BASE_URL + path
        for attempt in range(1, MAX_RETRIES + 1):
            if self.max_requests is not None and self.requests >= self.max_requests:
                raise LimitReached(f"reached --max-requests ({self.max_requests})")
            self._wait_turn()
            self.requests += 1
            try:
                status, text = self.transport(url, self.user_agent)
            except OSError as error:
                status, text = None, str(error)
            if status == 200:
                return text
            if status == 404:
                return None
            if status in (401, 403):
                raise StopCollecting(f"{url} answered {status}: the site is refusing us, so stopping")
            if status is None or status == 429 or status >= 500:
                wait = RETRY_WAIT * attempt
                self.log(f"  {url} answered {status or text}; waiting {wait:.0f}s (attempt {attempt}/{MAX_RETRIES})")
                self.sleep(wait)
                continue
            raise StopCollecting(f"{url} answered {status}")
        raise StopCollecting(f"{url} kept failing after {MAX_RETRIES} attempts, so stopping")

    def robots(self) -> urllib.robotparser.RobotFileParser:
        if self._robots is None:
            text = self.get("robots.txt", Path("robots") / f"{date.today().isoformat()}.txt", check_robots=False)
            parser = urllib.robotparser.RobotFileParser()
            parser.parse((text or "").splitlines())
            crawl_delay = parser.crawl_delay(self.user_agent)
            if crawl_delay:
                self.delay = max(self.delay, float(crawl_delay))
            self._robots = parser
        return self._robots

    def get(self, path: str, cache_file: Path, check_robots: bool = True):
        """Page text for `path` (relative to BASE_URL), from the cache when possible.
        Returns None if the page doesn't exist."""
        cached = self.cache_dir / cache_file
        if cached.exists():
            self.cache_hits += 1
            return cached.read_text(encoding="utf-8")
        if check_robots and not self.robots().can_fetch(self.user_agent, BASE_URL + path):
            raise StopCollecting(f"robots.txt disallows {path}")
        text = self._request(path)
        if text is not None:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(text, encoding="utf-8")
        return text


# ---------------------------------------------------------------- parsing

@dataclass
class EventRow:          # one line of a format's event list
    event_id: int
    name: str
    date: str            # ISO yyyy-mm-dd
    stars: int


@dataclass
class DeckRow:
    deck_id: int
    rank: str            # as shown: "1", "3-4", "5-8"
    archetype: str

    @property
    def rank_best(self):
        first = self.rank.split("-")[0]
        return int(first) if first.isdigit() else None


@dataclass
class Event:
    name: str
    date: str
    stars: int
    online: bool
    players: int = None
    decks: list = field(default_factory=list)


def iso_date(ddmmyy: str) -> str:
    return datetime.strptime(ddmmyy, "%d/%m/%y").date().isoformat()


def text_of(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def parse_all_decks_meta(page: str):
    """The format page offers several date ranges ("metas"); find the id of
    the one covering every event ("All Modern Decks"), whose list goes back
    furthest. Year ranges ("All 2026 Decks") are skipped."""
    for meta, label in re.findall(r'href="\?f=\w+&meta=(\d+)&a="><div[^>]*>([^<]*)<', page):
        if re.fullmatch(r"All (?!\d{4} )[\w' -]+ Decks", label.strip()):
            return int(meta)
    return None


EVENT_LIST_TITLE = re.compile(r"class=w_title align=center>(?:LAST 20 EVENTS|Events \d+ to \d+)")
EVENT_ROW = re.compile(r"<tr class=hover_tr>(.*?)</tr>", re.S)


def parse_event_list(page: str):
    """Events on one page of a format's event list, newest first, and whether
    there is a next page."""
    start = EVENT_LIST_TITLE.search(page)
    if not start:
        return [], False
    end = page.find("class=w_title", start.end())
    section = page[start.end(): end if end != -1 else len(page)]
    events = []
    for row in EVENT_ROW.findall(section):
        link = re.search(r"<a href=event\?e=(\d+)&f=\w+>(.*?)</a>", row)
        day = re.search(r"class=S12>(\d\d/\d\d/\d\d)</td>", row)
        if link and day:
            events.append(EventRow(int(link.group(1)), text_of(link.group(2)), iso_date(day.group(1)),
                                   row.count("star.png")))
    has_next = re.search(r"cp=\d+>Next</a>", section) is not None
    return events, has_next


DECK_ROW = re.compile(
    r"<div style=\"width:42px;\" align=center class=S14>([^<]*)</div>\s*"   # finish
    r"<div style=\"width:80px[^>]*><a href=\?e=\d+&d=(\d+)&f=\w+>.*?</a></div>\s*"
    r"<div style=\"flex:1;\">\s*<div[^>]*><a href=\?e=\d+&d=\d+&f=\w+>(.*?)</a>",   # archetype
    re.S)


def parse_event(page: str) -> Event:
    title = re.search(r"<div class=event_title>(.*?)</div>", page, re.S)
    header = re.search(r"<div class=meta_arch[^>]*>(.*?)</div>\s*<div style=\"margin-bottom:5px;\">([^<]*)</div>",
                       page, re.S)
    if not (title and header):
        raise ValueError("not a tournament page")
    format_line, info = header.groups()
    day = re.search(r"(\d\d/\d\d/\d\d)", info)
    players = re.search(r"(\d+) players", info)
    decks = [DeckRow(int(deck_id), text_of(rank), text_of(name)) for rank, deck_id, name in DECK_ROW.findall(page)]
    return Event(name=text_of(title.group(1)), date=iso_date(day.group(1)),
                 stars=format_line.count("star.png"), online='title="MTG Online"' in format_line,
                 players=int(players.group(1)) if players else None, decks=decks)


def parse_decklist(text: str):
    """A plain-text decklist ("4 Card Name" lines, then "Sideboard") as
    {(section, card name): quantity}. A card listed twice in a section is summed."""
    cards = {}
    section = "main"
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith("sideboard"):
            section = "side"
            continue
        match = re.fullmatch(r"(\d+)x?\s+(.+)", line)
        if match:
            key = (section, match.group(2).strip())
            cards[key] = cards.get(key, 0) + int(match.group(1))
    return cards


# ---------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_tournaments (
    event_id    INTEGER PRIMARY KEY,
    format      TEXT NOT NULL,
    name        TEXT NOT NULL,
    date        TEXT NOT NULL,
    stars       INTEGER NOT NULL,
    online      INTEGER NOT NULL,
    players     INTEGER
);
CREATE INDEX IF NOT EXISTS raw_tournaments_date ON raw_tournaments (format, date);
CREATE TABLE IF NOT EXISTS raw_decks (
    deck_id     INTEGER PRIMARY KEY,
    event_id    INTEGER NOT NULL REFERENCES raw_tournaments (event_id),
    rank        TEXT NOT NULL,
    rank_best   INTEGER,
    archetype   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS raw_decks_event ON raw_decks (event_id);
CREATE TABLE IF NOT EXISTS raw_deck_cards (
    deck_id     INTEGER NOT NULL REFERENCES raw_decks (deck_id),
    section     TEXT NOT NULL CHECK (section IN ('main', 'side')),
    card_name   TEXT NOT NULL,
    quantity    INTEGER NOT NULL,
    PRIMARY KEY (deck_id, section, card_name)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS raw_deck_cards_name ON raw_deck_cards (card_name);
CREATE TABLE IF NOT EXISTS mtgtop8_runs (
    run_id          INTEGER PRIMARY KEY,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    format          TEXT NOT NULL,
    since           TEXT NOT NULL,
    until           TEXT NOT NULL,
    min_stars       INTEGER NOT NULL,
    max_rank        INTEGER NOT NULL,
    requests        INTEGER,
    tournaments_added INTEGER,
    decks_added     INTEGER,
    stopped_because TEXT
);
"""


# Every name a printing in raw_cards can appear under in a decklist: its full
# name, either face of a double-faced or split card, its accent-free name
# ("Troll of Khazad-dum"), and split cards written with one slash ("Wear/Tear").
CARD_NAME_KEYS = """
    SELECT uuid, name AS card_key FROM raw_cards
    UNION SELECT uuid, faceName FROM raw_cards WHERE faceName IS NOT NULL
    UNION SELECT uuid, asciiName FROM raw_cards WHERE asciiName IS NOT NULL
    UNION SELECT uuid, replace(name, ' // ', '/') FROM raw_cards WHERE name LIKE '% // %'"""


LOCK_WAIT = 300   # seconds to wait if another program (e.g. load_mtgjson.py) is writing


def connect(db_path: Path) -> sqlite3.Connection:
    """Open the database in WAL mode, so reading it (queries, Tableau) never
    blocks the collector, and wait for other writers rather than failing."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=LOCK_WAIT)
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)
    return con


def default_since(con: sqlite3.Connection) -> str:
    """The first day of price data, if prices are loaded; otherwise 90 days ago."""
    has_prices = con.execute("SELECT 1 FROM sqlite_master WHERE name = 'raw_price_points'").fetchone()
    if has_prices:
        first = con.execute("SELECT MIN(date) FROM raw_price_points").fetchone()[0]
        if first:
            return first
    return (date.today() - timedelta(days=90)).isoformat()


def name_match_rate(con: sqlite3.Connection, fmt: str):
    """Share of distinct collected card names found in raw_cards, or None if
    the card tables aren't loaded. See CARD_NAME_KEYS for the matching rule."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'raw_cards'").fetchone():
        return None
    total, matched = con.execute(f"""
        WITH keys AS ({CARD_NAME_KEYS}),
        names AS (
            SELECT DISTINCT c.card_name FROM raw_deck_cards c
            JOIN raw_decks d USING (deck_id) JOIN raw_tournaments t USING (event_id)
            WHERE t.format = ?)
        SELECT COUNT(*), SUM(card_name IN (SELECT card_key FROM keys)) FROM names""", (fmt,)).fetchone()
    return (matched or 0, total)


# ---------------------------------------------------------------- collecting

def list_events(fetcher: PoliteFetcher, fmt: str, since: str, until: str, meta=None, log=print):
    """Every event in the format between `since` and `until`, walking the
    format's event list (newest first) until it passes `since`."""
    today = date.today().isoformat()
    if meta is None:
        page = fetcher.get(f"format?f={fmt}", Path("lists") / today / f"format_{fmt}.html")
        meta = parse_all_decks_meta(page or "")
        if meta is None:
            raise StopCollecting(f"couldn't find the all-events list for format {fmt}; pass --meta")
    events, page_no = [], 1
    while True:
        page = fetcher.get(f"format?f={fmt}&meta={meta}&cp={page_no}",
                           Path("lists") / today / f"format_{fmt}_meta{meta}_p{page_no}.html")
        rows, has_next = parse_event_list(page or "")
        events += [row for row in rows if since <= row.date <= until]
        if not rows or not has_next or min(row.date for row in rows) < since:
            break
        page_no += 1
    log(f"Event list: {page_no} page(s), {len(events)} {FORMATS.get(fmt, fmt)} events from {since} to {until}")
    return events


def collect(db_path: Path, cache_dir: Path, fmt: str = "MO", since=None, until=None, min_stars: int = 2,
            max_rank: int = 8, meta=None, dry_run: bool = False, fetcher=None, log=print) -> dict:
    fetcher = fetcher or PoliteFetcher(cache_dir, log=log)
    con = connect(db_path)
    since = since or default_since(con)
    until = until or date.today().isoformat()
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    run_id = con.execute(
        "INSERT INTO mtgtop8_runs (started_at, format, since, until, min_stars, max_rank) VALUES (?, ?, ?, ?, ?, ?)",
        (started, fmt, since, until, min_stars, max_rank)).lastrowid
    con.commit()

    added = {"tournaments_added": 0, "decks_added": 0}
    stopped, failed = None, False
    try:
        events = [e for e in list_events(fetcher, fmt, since, until, meta, log) if e.stars >= min_stars]
        decks_each = max_rank if max_rank else 16
        todo = [e for e in events if not (fetcher.cache_dir / "events" / f"{e.event_id}.html").exists()]
        log(f"{len(events)} events with {min_stars}+ stars ({len(todo)} not yet downloaded). "
            f"At most about {len(todo) * (1 + decks_each)} requests, "
            f"{len(todo) * (1 + decks_each) * fetcher.delay / 3600:.1f} hours at one per {fetcher.delay:.0f}s.")
        if dry_run:
            stopped = "dry run"
            events = []

        for number, row in enumerate(events, 1):
            page = fetcher.get(f"event?e={row.event_id}&f={fmt}", Path("events") / f"{row.event_id}.html")
            if page is None:
                continue
            try:
                event = parse_event(page)
            except ValueError:
                log(f"  skipped event {row.event_id}: page not recognised")
                continue
            decks = [d for d in event.decks if d.rank_best is not None and (not max_rank or d.rank_best <= max_rank)]
            if not decks:      # e.g. "The Decks to Beat" round-ups, which have tiers, not finishes
                continue
            added["tournaments_added"] += con.execute(
                "INSERT OR IGNORE INTO raw_tournaments VALUES (?, ?, ?, ?, ?, ?, ?)",
                (row.event_id, fmt, event.name, event.date, event.stars, int(event.online), event.players)).rowcount
            for deck in decks:
                if con.execute("SELECT 1 FROM raw_decks WHERE deck_id = ?", (deck.deck_id,)).fetchone():
                    continue
                text = fetcher.get(f"mtgo?d={deck.deck_id}", Path("decks") / f"{deck.deck_id}.txt")
                cards = parse_decklist(text or "")
                if not cards:
                    log(f"  skipped deck {deck.deck_id}: empty decklist")
                    continue
                con.execute("INSERT INTO raw_decks VALUES (?, ?, ?, ?, ?)",
                            (deck.deck_id, row.event_id, deck.rank, deck.rank_best, deck.archetype))
                con.executemany("INSERT INTO raw_deck_cards VALUES (?, ?, ?, ?)",
                                [(deck.deck_id, section, name, qty) for (section, name), qty in cards.items()])
                added["decks_added"] += 1
            con.commit()      # after every tournament, so an interrupted run keeps its progress
            log(f"  [{number}/{len(events)}] {event.date} {event.name}: {len(decks)} decks "
                f"({fetcher.requests} requests so far)")
    except StopCollecting as reason:
        stopped, failed = str(reason), not isinstance(reason, LimitReached)
        log(f"Stopped: {stopped}")
    except KeyboardInterrupt:
        stopped = "interrupted"
        log("Interrupted; everything collected so far is saved.")
    finally:
        con.commit()
        con.execute("""UPDATE mtgtop8_runs SET finished_at = ?, requests = ?, tournaments_added = ?,
                       decks_added = ?, stopped_because = ? WHERE run_id = ?""",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"), fetcher.requests,
                     added["tournaments_added"], added["decks_added"], stopped, run_id))
        con.commit()

    match = name_match_rate(con, fmt)
    if match and match[1]:
        log(f"{match[0]} of {match[1]} card names ({match[0] / match[1]:.1%}) match raw_cards.")
    con.close()
    log(f"Added {added['tournaments_added']} tournaments and {added['decks_added']} decks "
        f"with {fetcher.requests} requests ({fetcher.cache_hits} pages read from the cache).")
    return {**added, "requests": fetcher.requests, "stopped": stopped, "failed": failed}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--format", default="MO", choices=sorted(FORMATS),
                        help="MTGTop8 format code (default: MO, Modern)")
    parser.add_argument("--since", help="first date, YYYY-MM-DD (default: first day of the price data)")
    parser.add_argument("--until", help="last date, YYYY-MM-DD (default: today)")
    parser.add_argument("--min-stars", type=int, default=2, choices=[1, 2, 3],
                        help="smallest tournament to keep, on MTGTop8's 1-3 star scale (default: 2)")
    parser.add_argument("--max-rank", type=int, default=8,
                        help="keep decks that finished this place or better; 0 for every deck (default: 8)")
    parser.add_argument("--db", type=Path, default=Path("data/mtg.db"), help="SQLite database (default: data/mtg.db)")
    parser.add_argument("--cache-dir", type=Path, default=Path("data/raw/mtgtop8"),
                        help="where downloaded pages are kept (default: data/raw/mtgtop8)")
    parser.add_argument("--delay", type=float, default=MIN_DELAY,
                        help=f"seconds between requests; can't go below {MIN_DELAY:.0f} or robots.txt's Crawl-delay")
    parser.add_argument("--max-requests", type=int, help="stop after this many requests")
    parser.add_argument("--offline", action="store_true", help="use only pages already in the cache")
    parser.add_argument("--dry-run", action="store_true", help="list the tournaments and estimate requests, then stop")
    parser.add_argument("--meta", type=int, help="MTGTop8's id for the format's all-events list (found automatically)")
    parser.add_argument("--user-agent", default=USER_AGENT, help=f'User-Agent header (default: "{USER_AGENT}")')
    args = parser.parse_args(argv)

    for value in (args.since, args.until):
        if value:
            date.fromisoformat(value)
    fetcher = PoliteFetcher(args.cache_dir, delay=args.delay, user_agent=args.user_agent,
                            offline=args.offline, max_requests=args.max_requests)
    result = collect(args.db, args.cache_dir, fmt=args.format, since=args.since, until=args.until,
                     min_stars=args.min_stars, max_rank=args.max_rank, meta=args.meta,
                     dry_run=args.dry_run, fetcher=fetcher)
    if result["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
