import collections
import json

import httpx
from debate_ratings import tabbycat
from debate_ratings.payload import elim_info
from debate_ratings.rooms import find_chair, speaks_by_team
from debate_ratings.tabbycat import group_rooms, parse_results_page, parse_speaker_tab


def row(team, sort=1, debate=None, opp=None, mates=None):
    return {"team": team, "sort": sort, "text": "", "side": "",
            "debate": debate, "opp": opp, "roster": None, "mates": mates}


def test_group_by_debate_link():
    rows = [row("a", debate=7), row("b", debate=7), row("c", debate=8), row("d", debate=8)]
    rooms, how = group_rooms(rows)
    assert how == "debate-link"
    assert sorted(len(r) for r in rooms) == [2, 2]


def test_group_by_mates_popover():
    rows = [row(t, mates=m) for t, m in
            (("a", ["a", "b"]), ("b", ["a", "b"]), ("c", ["c", "d"]), ("d", ["c", "d"]))]
    rooms, how = group_rooms(rows)
    assert how == "mates-popover"
    assert len(rooms) == 2


def test_group_by_reciprocal_opponents():
    rows = [row("a", opp=("Won against", "b")), row("b", opp=("Lost to", "a")),
            row("c", opp=("Won against", "d")), row("d", opp=("Lost to", "c"))]
    rooms, how = group_rooms(rows)
    assert how == "vs-pair"
    assert {frozenset((r[0]["team"], r[1]["team"])) for r in rooms} == \
        {frozenset("ab"), frozenset("cd")}


def test_group_consecutive_fours_checks_sorts():
    rows = [row(t, sort=s) for t, s in
            (("a", 1), ("b", 2), ("c", 3), ("d", 4),
             ("e", 4), ("f", 3), ("g", 2), ("h", 1))]
    rooms, how = group_rooms(rows)
    assert how == "consec4"
    assert len(rooms) == 2

    bad = [row(t, sort=1) for t in "abcdefgh"]
    rooms, how = group_rooms(bad)
    assert rooms is None


def test_single_small_table_is_one_room():
    rows = [row("a", 1), row("b", 2)]
    rooms, how = group_rooms(rows)
    assert how == "single"
    assert rooms == [rows]


def page_with(tables):
    return "var x = {tablesData: %s};" % json.dumps(tables)


def test_parse_results_page_counts_drops():
    table = {"head": [{"key": "team"}, {"key": "result"}],
             "data": [[{"text": "Alpha A"}, {"sort": 1, "text": "1st"}],
                      [],
                      [{"text": "Beta B"}, {"sort": 2, "text": "2nd"}]]}
    stats = collections.Counter()
    out = parse_results_page(page_with([table]), stats=stats)
    assert len(out) == 1
    assert len(out[0]) == 2
    assert stats["result_rows_parsed"] == 2
    assert stats["result_rows_dropped"] == 1


def test_parse_results_page_skips_a_code_name_line_for_the_real_roster():
    # Some tabs show an anonymized "Code name: N" popover line ahead of the
    # real roster line instead of in place of it.
    table = {"head": [{"key": "team"}, {"key": "result"}],
             "data": [[{"text": "Alpha A", "popover": {"content": [
                 {"text": "Code name: <strong>12</strong>"},
                 {"text": "Ann Alpha, Bob Alpha"},
                 {"text": "View Alpha A's Record", "link": "/x"},
             ]}}, {"sort": 1, "text": "1st"}]]}
    out = parse_results_page(page_with([table]))
    assert out[0][0]["roster"] == "Ann Alpha, Bob Alpha"


def test_parse_speaker_tab_scores_and_drops():
    table = {"head": [{"key": "name"}, {"key": "team"}, {"title": "R1"}, {"title": "R2"}],
             "data": [[{"text": "Ann One"}, {"text": "Alpha A"},
                       {"text": "76.0"}, {"text": "n/a"}],
                      []]}
    stats = collections.Counter()
    out = parse_speaker_tab(page_with([table]), stats=stats)
    assert out["Ann One"] == {"team": "Alpha A", "scores": [76.0, None]}
    assert stats["speaker_rows_parsed"] == 1
    assert stats["speaker_rows_dropped"] == 1


def test_speaker_tab_keeps_a_name_repeated_across_teams():
    table = {"head": [{"key": "name"}, {"key": "team"}, {"title": "R1"}],
             "data": [[{"text": "Speaker 1"}, {"text": "Backpack"}, {"text": "81"}],
                      [{"text": "Speaker 1"}, {"text": "Oxford C"}, {"text": "74"}]]}
    rec = {"speaks": parse_speaker_tab(page_with([table]))}
    by_team = speaks_by_team(rec)
    assert by_team["backpack"]["Speaker 1"] == [81.0]
    assert by_team["oxford c"]["Speaker 1"] == [74.0]


def test_elim_info():
    assert elim_info("Open Quarterfinal") == ("Open", 2)
    assert elim_info("ESL Grand Final") == ("ESL", 0)
    assert elim_info("Novice Semi-Final") == ("Novice", 1)
    assert elim_info("Double-Octofinals") == ("Open", 4)
    assert elim_info("Round 5") == ("Open", None)


def test_find_chair():
    lookup = {"1": [(frozenset("abcd"), "j1"), (frozenset("wxyz"), "j2")]}
    assert find_chair(lookup, 1, frozenset("abcd")) == "j1"
    assert find_chair(lookup, 1, frozenset("abce")) == "j1"
    assert find_chair(lookup, 1, frozenset("abxy")) is None
    assert find_chair(lookup, 2, frozenset("abcd")) is None
    tied = {"1": [(frozenset("abcx"), "j1"), (frozenset("abcy"), "j2")]}
    assert find_chair(tied, 1, frozenset("abcd")) is None


API = "http://tab.example/api/v1/tournaments/fix"


def test_fetch_positions_places_each_speaker(monkeypatch):
    def rd(seq, *pos):
        return {"round": f"{API}/rounds/{seq}",
                "speeches": [{"position": p, "score": 70 + p, "ghost": p == 2 and len(pos) > 1} for p in pos]}

    pages = {
        f"{API}/speakers": [{"url": "s1", "name": "Ann  Alpha"}, {"url": "s2", "name": "Bob Alpha"},
                            {"url": "s3", "name": "Sam Same"}, {"url": "s4", "name": "Sam Same"},
                            {"url": "s5", "name": "Hidden", "anonymous": True}],
        f"{API}/speakers/standings/rounds": [
            {"speaker": "s1", "rounds": [rd(1, 1), rd(2, 2), rd(3)]},
            {"speaker": "s2", "rounds": [rd(1, 2), rd(2, 1, 2)]},
            {"speaker": "s3", "rounds": [rd(1, 1)]},
            {"speaker": "s5", "rounds": [rd(1, 1)]}],
    }
    monkeypatch.setattr(tabbycat, "get_json", lambda url, timeout=40: pages[url])
    assert tabbycat.fetch_positions("http://tab.example/fix/") == {"_v": 2, "s": {
        "ann alpha": {"1": ["1", 71], "2": ["2", 72]}, "bob alpha": {"1": ["2", 72], "2": ["i", 71]}}}


def test_fetch_positions_records_a_tab_without_the_api(monkeypatch):
    def missing(url, timeout=40):
        req = httpx.Request("GET", url)
        raise httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req))

    monkeypatch.setattr(tabbycat, "get_json", missing)
    assert tabbycat.fetch_positions("http://tab.example/fix/") == {"_v": 2, "_err": "404"}
