"""Tests for collect_mtgtop8.py against a small fake site in MTGTop8's page
layout (no network, no waiting)."""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collect_mtgtop8 as collector  # noqa: E402

STAR = "<img src=/graph/star.png>"
ROBOTS = "User-agent: *\nDisallow: /compare\nCrawl-delay: 5\n"


def list_row(event_id, name, ddmmyy, stars):
    return (f'<tr class=hover_tr>\n<td width=5%><img src=/graph/online/mtgo.png title="MTG Online"></td>\n'
            f"<td width=70% class=S14><a href=event?e={event_id}&f=MO>{name}</a></td>\n"
            f"<td width=13% align=center>{STAR * stars}</td>\n"
            f"<td align=right width=12% class=S12>{ddmmyy}</td>\n</tr>\n")


def list_page(rows, page_no, last=False, majors=()):
    nav = "" if last else f"<div class=Nav_norm><a href=?f=MO&meta=44&cp={page_no + 1}>Next</a></div>"
    title = "LAST 20 EVENTS" if page_no == 1 else f"Events {page_no * 20 - 19} to {page_no * 20}"
    return ("<div class=w_title align=center>LAST MAJOR EVENTS<div class=c_tl></div></div>\n<table>"
            + "".join(list_row(*m) for m in majors) + "</table>\n"
            + f"<div class=w_title align=center>{title}<div class=c_tl></div></div>\n<table>"
            + "".join(list_row(*r) for r in rows)
            + f'</table>\n<div style="display:flex;">{nav}</div>\n'
            + "<div class=w_title align=center>MOST PLAYED CARDS</div>")


FORMAT_PAGE = (
    '<a href="?f=MO&meta=54&a="><div class="S14">Last 2 Weeks</div></a>'
    '<a href="?f=MO&meta=339&a="><div class="S14">All 2026 Decks</div></a>'
    '<a href="?f=MO&meta=44&a="><div class="S14">All Modern Decks</div></a>')


def deck_row(event_id, deck_id, rank, archetype, player="SomePlayer"):
    return (f'<div class=hover_tr style="padding:3px;" align=left>\n<div style="display:flex;">\n'
            f'<div style="width:42px;" align=center class=S14>{rank}</div>\n'
            f'<div style="width:80px;height:40px;background:black;"><a href=?e={event_id}&d={deck_id}&f=MO>'
            f"<img src=/metas_thumbs/1.jpg></a></div>\n"
            f'<div style="flex:1;">\n<div class=S14 style="padding-left:4px;"><a href=?e={event_id}&d={deck_id}&f=MO>'
            f"{archetype}</a> </div>\n"
            f'<div align=right class=G11><a class=player href=search?player={player}>{player}</a></div>\n'
            f"</div></div></div>\n")


def event_page(event_id, name, info, stars, online, decks):
    venue = '<img src=/graph/online/mtgo.png title="MTG Online">' if online else \
        '<img src=/graph/online/paper.png title="Paper">'
    return (f"<div class=w_title align=center><div class=event_title>{name}</div>\n"
            f"<div class=event_title>#1 Something - <a class=player_big href=search?player=X>X</a></div></div>\n"
            f'<div class=meta_arch style="padding:2px;">Modern {STAR * stars} {venue}</div>\n'
            f'\t<div style="margin-bottom:5px;">{info}</div>\n'
            + "".join(deck_row(event_id, *d) for d in decks))


DECK_TEXT = ("4 Lightning Bolt\n2 Fable of the Mirror-Breaker\n1 Lightning Bolt\n1 Wear/Tear\n"
             "1 Troll of Khazad-dum\n\nSideboard\n3 Blood Moon\n")


def fake_site():
    """Two pages of events. Page 2 runs past the start date, so page 3 is never needed."""
    page1 = [(103, "MTGO Challenge 32", "02/12/26", 2), (102, "Local Weekly", "01/12/26", 1),
             (101, "Regional Championship", "28/11/26", 3)]
    page2 = [(100, "The Decks to Beat", "20/11/26", 3), (99, "MTGO Challenge &amp; Friends", "15/11/26", 2),
             (98, "Too Early", "01/11/26", 2)]
    site = {
        "robots.txt": ROBOTS,
        "format?f=MO": FORMAT_PAGE,
        "format?f=MO&meta=44&cp=1": list_page(page1, 1, majors=[(50, "Old Major", "01/01/25", 3)]),
        "format?f=MO&meta=44&cp=2": list_page(page2, 2),
        "event?e=103&f=MO": event_page(103, "MTGO Challenge 32", "54 players - 02/12/26", 2, True, [
            (1031, "1", "Rakdos Delirium"), (1032, "2", "Amulet Titan"), (1033, "3-4", "Boros &amp; Friends"),
            (1034, "5-8", "UrzaTron"), (1035, "9", "Merfolk")]),
        "event?e=101&f=MO": event_page(101, "Regional Championship", "200 players - 28/11/26", 3, False, [
            (1011, "1", "Living End"), (1012, "2", "Burn")]),
        "event?e=100&f=MO": event_page(100, "The Decks to Beat", "20/11/26", 3, False, []),
        "event?e=99&f=MO": event_page(99, "MTGO Challenge &amp; Friends", "15/11/26", 2, True, [
            (991, "1", "Burn")]),
    }
    for deck_id in (1031, 1032, 1033, 1034, 1035, 1011, 1012, 991):
        site[f"mtgo?d={deck_id}"] = DECK_TEXT
    return site


class FakeTransport:
    def __init__(self, site, statuses=None):
        self.site, self.statuses, self.calls = site, dict(statuses or {}), []

    def __call__(self, url, user_agent):
        path = url.removeprefix(collector.BASE_URL)
        self.calls.append((path, user_agent))
        if path in self.statuses and self.statuses[path]:
            return self.statuses[path].pop(0), ""
        return (200, self.site[path]) if path in self.site else (404, "")


class FakeClock:
    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def make_fetcher(tmp_path, transport, clock=None, **kwargs):
    clock = clock or FakeClock()
    return collector.PoliteFetcher(tmp_path / "cache", transport=transport, clock=clock, sleep=clock.sleep,
                                   log=lambda *a: None, **kwargs)


def query(db, sql):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


# ---------------------------------------------------------------- parsers

def test_parse_event_list_skips_major_events_box():
    events, has_next = collector.parse_event_list(list_page([(7, "A &amp; B", "31/12/26", 2)], 3,
                                                            majors=[(1, "Major", "01/01/26", 3)]))
    assert events == [collector.EventRow(7, "A & B", "2026-12-31", 2)]
    assert has_next
    assert collector.parse_event_list(list_page([(7, "A", "31/12/26", 1)], 2, last=True))[1] is False


def test_parse_all_decks_meta_skips_year_lists():
    assert collector.parse_all_decks_meta(FORMAT_PAGE) == 44
    assert collector.parse_all_decks_meta("<p>nothing</p>") is None


def test_parse_event():
    event = collector.parse_event(fake_site()["event?e=103&f=MO"])
    assert (event.name, event.date, event.stars, event.online, event.players) == \
        ("MTGO Challenge 32", "2026-12-02", 2, True, 54)
    assert [(d.deck_id, d.rank, d.rank_best, d.archetype) for d in event.decks][1:3] == \
        [(1032, "2", 2, "Amulet Titan"), (1033, "3-4", 3, "Boros & Friends")]
    paper = collector.parse_event(fake_site()["event?e=100&f=MO"])
    assert (paper.online, paper.players, paper.decks) == (False, None, [])
    with pytest.raises(ValueError):
        collector.parse_event("<html>not found</html>")


def test_parse_decklist_sums_repeated_lines():
    assert collector.parse_decklist(DECK_TEXT) == {
        ("main", "Lightning Bolt"): 5, ("main", "Fable of the Mirror-Breaker"): 2, ("main", "Wear/Tear"): 1,
        ("main", "Troll of Khazad-dum"): 1, ("side", "Blood Moon"): 3}


# ---------------------------------------------------------------- fetcher

def test_fetcher_waits_between_requests_and_caches(tmp_path):
    transport, clock = FakeTransport(fake_site()), FakeClock()
    fetcher = make_fetcher(tmp_path, transport, clock)
    for _ in range(2):
        fetcher.get("event?e=103&f=MO", Path("events/103.html"))
        fetcher.get("mtgo?d=1031", Path("decks/1031.txt"))
    assert [path for path, _ in transport.calls] == ["robots.txt", "event?e=103&f=MO", "mtgo?d=1031"]
    assert clock.sleeps == [5.0, 5.0], "one request every 5 seconds"
    assert fetcher.cache_hits == 2
    assert transport.calls[0][1] == collector.USER_AGENT


def test_fetcher_obeys_robots_txt(tmp_path):
    site = {**fake_site(), "robots.txt": "User-agent: *\nDisallow: /compare\nCrawl-delay: 12\n", "compare?d=1": "x"}
    clock = FakeClock()
    fetcher = make_fetcher(tmp_path, FakeTransport(site), clock)
    with pytest.raises(collector.StopCollecting, match="robots.txt disallows"):
        fetcher.get("compare?d=1", Path("x.html"))
    fetcher.get("mtgo?d=1031", Path("d.txt"))
    assert fetcher.delay == 12 and clock.sleeps == [12.0], "a longer Crawl-delay wins"


def test_fetcher_cannot_go_faster_than_five_seconds(tmp_path):
    assert make_fetcher(tmp_path, FakeTransport({}), delay=1).delay == 5


def test_fetcher_backs_off_on_429_then_stops_on_403(tmp_path):
    transport = FakeTransport(fake_site(), statuses={"mtgo?d=1031": [429, 503], "mtgo?d=1032": [403]})
    clock = FakeClock()
    fetcher = make_fetcher(tmp_path, transport, clock)
    assert fetcher.get("mtgo?d=1031", Path("a.txt")) == DECK_TEXT
    assert 60.0 in clock.sleeps and 120.0 in clock.sleeps
    with pytest.raises(collector.StopCollecting, match="403"):
        fetcher.get("mtgo?d=1032", Path("b.txt"))


def test_fetcher_gives_up_after_repeated_errors(tmp_path):
    transport = FakeTransport(fake_site(), statuses={"mtgo?d=1031": [500, 500, 500]})
    with pytest.raises(collector.StopCollecting, match="kept failing"):
        make_fetcher(tmp_path, transport).get("mtgo?d=1031", Path("a.txt"))


def test_fetcher_limits(tmp_path):
    offline = make_fetcher(tmp_path, FakeTransport(fake_site()), offline=True)
    with pytest.raises(collector.StopCollecting, match="offline"):
        offline.get("robots.txt", Path("r.txt"), check_robots=False)
    capped = make_fetcher(tmp_path, FakeTransport(fake_site()), max_requests=2)
    capped.get("mtgo?d=1031", Path("a.txt"))       # robots.txt + this = 2
    with pytest.raises(collector.StopCollecting, match="max-requests"):
        capped.get("mtgo?d=1032", Path("b.txt"))


# ---------------------------------------------------------------- end to end

def run(tmp_path, transport, **kwargs):
    fetcher = make_fetcher(tmp_path, transport)
    return collector.collect(tmp_path / "mtg.db", tmp_path / "cache", since="2026-11-10", until="2026-12-03",
                             fetcher=fetcher, log=lambda *a: None, **kwargs)


def test_collect_top8_of_2_star_events(tmp_path):
    transport = FakeTransport(fake_site())
    result = run(tmp_path, transport)
    db = tmp_path / "mtg.db"

    assert result["stopped"] is None
    assert result["tournaments_added"] == 3          # 103, 101, 99; 102 is 1 star, 100 has no finishes
    assert result["decks_added"] == 7                # 103's 9th place is outside the top 8
    paths = [p for p, _ in transport.calls]
    assert "format?f=MO&meta=44&cp=3" not in paths, "stops paging once past the start date"
    assert not any(p.startswith(("event?e=102", "event?e=98", "event?e=50")) for p in paths)
    assert "mtgo?d=1035" not in paths
    assert query(db, "SELECT event_id, name, date, stars, online, players FROM raw_tournaments ORDER BY 1") == [
        (99, "MTGO Challenge & Friends", "2026-11-15", 2, 1, None),
        (101, "Regional Championship", "2026-11-28", 3, 0, 200),
        (103, "MTGO Challenge 32", "2026-12-02", 2, 1, 54)]
    assert query(db, "SELECT rank, rank_best, archetype FROM raw_decks WHERE deck_id = 1033") == \
        [("3-4", 3, "Boros & Friends")]
    assert query(db, "SELECT section, card_name, quantity FROM raw_deck_cards WHERE deck_id = 1031 ORDER BY 1, 2") == [
        ("main", "Fable of the Mirror-Breaker", 2), ("main", "Lightning Bolt", 5), ("main", "Troll of Khazad-dum", 1),
        ("main", "Wear/Tear", 1), ("side", "Blood Moon", 3)]
    columns = {row[1] for table in ("raw_tournaments", "raw_decks", "raw_deck_cards")
               for row in query(db, f"PRAGMA table_info({table})")}
    assert not any("player" in c and c != "players" for c in columns), "no player names are stored"
    assert query(db, "SELECT requests, tournaments_added, decks_added, stopped_because FROM mtgtop8_runs") == \
        [(len(transport.calls), 3, 7, None)]


def test_rerun_sends_no_requests(tmp_path):
    run(tmp_path, FakeTransport(fake_site()))
    again = FakeTransport(fake_site())
    result = run(tmp_path, again)
    assert again.calls == [] and result["requests"] == 0
    assert (result["tournaments_added"], result["decks_added"]) == (0, 0)
    assert query(tmp_path / "mtg.db", "SELECT COUNT(*) FROM raw_deck_cards") == [(35,)]


def test_options_widen_the_collection(tmp_path):
    result = run(tmp_path, FakeTransport(fake_site()), min_stars=1, max_rank=0)
    assert result["decks_added"] == 8                # every finish, including 9th
    assert query(tmp_path / "mtg.db", "SELECT COUNT(*) FROM raw_tournaments") == [(3,)]   # 102 has no page here


def test_dry_run_only_reads_the_event_list(tmp_path):
    transport = FakeTransport(fake_site())
    result = run(tmp_path, transport, dry_run=True)
    assert [p for p, _ in transport.calls] == ["robots.txt", "format?f=MO", "format?f=MO&meta=44&cp=1",
                                               "format?f=MO&meta=44&cp=2"]
    assert result["stopped"] == "dry run" and result["decks_added"] == 0


def test_stops_cleanly_and_keeps_progress(tmp_path):
    transport = FakeTransport(fake_site(), statuses={"mtgo?d=1012": [403]})
    result = run(tmp_path, transport)
    assert "403" in result["stopped"] and result["failed"]
    assert query(tmp_path / "mtg.db", "SELECT COUNT(*) FROM raw_decks") == [(5,)], "103's decks were saved"
    assert query(tmp_path / "mtg.db", "SELECT stopped_because LIKE '%403%' FROM mtgtop8_runs") == [(1,)]


def test_reports_name_matches_against_card_table(tmp_path):
    db = tmp_path / "mtg.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE raw_cards (uuid TEXT, name TEXT, faceName TEXT, asciiName TEXT);
        INSERT INTO raw_cards VALUES ('a', 'Lightning Bolt', NULL, NULL),
            ('b', 'Fable of the Mirror-Breaker // Reflection of Kiki-Jiki', 'Fable of the Mirror-Breaker', NULL),
            ('c', 'Wear // Tear', 'Wear', NULL), ('d', 'Troll of Khazad-dûm', NULL, 'Troll of Khazad-dum'),
            ('e', 'Summon: Choco/Mog', NULL, NULL);
        CREATE TABLE raw_price_points (series_id INTEGER, date TEXT, price REAL);
        INSERT INTO raw_price_points VALUES (1, '2026-11-20', 1.0);
    """)
    con.close()
    messages = []
    fetcher = make_fetcher(tmp_path, FakeTransport(fake_site()))
    collector.collect(db, tmp_path / "cache", until="2026-12-03", fetcher=fetcher, log=messages.append)
    assert "Event list: 2 page(s), 4 Modern events from 2026-11-20 to 2026-12-03" in messages, \
        "the start date defaults to the first day of price data"
    assert "4 of 5 card names (80.0%) match raw_cards." in messages, "Blood Moon is not in the table"


def test_request_cap_is_not_a_failure(tmp_path):
    fetcher = make_fetcher(tmp_path, FakeTransport(fake_site()), max_requests=8)
    result = collector.collect(tmp_path / "mtg.db", tmp_path / "cache", since="2026-11-10", until="2026-12-03",
                               fetcher=fetcher, log=lambda *a: None)
    assert result["stopped"] == "reached --max-requests (8)" and not result["failed"]
    assert result["requests"] == 8


def test_reading_the_database_does_not_block_the_collector(tmp_path):
    db = tmp_path / "mtg.db"
    collector.connect(db).close()
    reader = sqlite3.connect(db)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM raw_decks").fetchall()   # an open read, like a long query or Tableau
    try:
        result = run(tmp_path, FakeTransport(fake_site()))
    finally:
        reader.close()
    assert result["stopped"] is None and result["decks_added"] == 7
    assert query(db, "PRAGMA journal_mode") == [("wal",)]
