import datetime
import gzip
import json

import pytest
from debate_ratings import board, fit, ingest, payload, pipeline, priors, tabbycat

from . import world

QUIET = lambda *a, **k: None


def test_run_pipeline_fit_only_publishes():
    conn = world.make_conn()
    res = pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    assert res["rebuilt"] is True
    assert res["n_speakers"] > 0
    assert set(conn.payloads) == {("data", "gz"), ("data", "br"),
                                  ("rest", "gz"), ("rest", "br")}
    assert len(conn.snapshots) == 1


def test_skip_ingest_without_force_skips_rebuild():
    conn = world.make_conn()
    res = pipeline.run_pipeline(conn, skip_ingest=True, log=QUIET)
    assert res == {"ingested": 0, "positions": 0, "requests": 0, "rebuilt": False}
    assert conn.payloads == {}


def test_publish_gate_blocks_regressions():
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    conn.snapshots.append((datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=1),
                       10000, 10000, "{}"))
    with pytest.raises(pipeline.SanityError):
        pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    assert len(conn.payloads) == 4
    res = pipeline.run_pipeline(conn, fit_only=True, publish_anyway=True, log=QUIET)
    assert res["rebuilt"] is True


def test_quality_priors_follow_first_tournament_tier():
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    assert priors.quality_prior_mus(conn, 0.0) == {}
    mus = priors.quality_prior_mus(conn, 1.0)
    assert mus["ann alpha"] < mus["pat cape"]
    assert abs(sum(mus.values()) / len(mus)) < 1e-9
    assert not any(k.startswith(("anon::", "ANON::")) for k in mus)
    doubled = priors.quality_prior_mus(conn, 2.0)
    assert doubled["pat cape"] == pytest.approx(2 * mus["pat cape"])


def test_fit_enrolls_quality_priors(monkeypatch):
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    lines = []
    monkeypatch.setattr(fit, "QUALITY_PRIOR_STRENGTH", 1.0)
    tab = fit.fit(conn, False, {}, log=lines.append)
    assert any("quality priors" in ln for ln in lines)
    assert tab.size > 0



def _count_fits(monkeypatch):
    calls, real = [], fit.fit
    monkeypatch.setattr(fit, "fit", lambda *a, **k: calls.append(1) or real(*a, **k))
    return calls


def _bodies(conn):
    return {k: v[1] for k, v in conn.payloads.items()}


def test_unchanged_inputs_reuse_the_cached_fits(monkeypatch):
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    first = _bodies(conn)
    calls = _count_fits(monkeypatch)
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    assert calls == []
    assert _bodies(conn) == first


def test_hiding_needs_no_refit(monkeypatch):
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    conn.artifacts["hidden"] = {"players": ["edward delta"], "institutions": []}
    calls = _count_fits(monkeypatch)
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    assert calls == []
    data = json.loads(gzip.decompress(conn.payloads[("data", "gz")][1]))
    assert "Edward Delta" not in [p[0] for p in data["players"]]


def test_a_merge_forces_a_refit(monkeypatch):
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    conn.artifacts["id_merges"] = dict(conn.artifacts["id_merges"], **{"eddie delta": "edward delta"})
    calls = _count_fits(monkeypatch)
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    assert len(calls) == 2


def test_merges_reach_score_only_games():
    conn = world.make_conn()
    conn.artifacts["id_merges"] = dict(conn.artifacts["id_merges"], **{"sue cape": "ann alpha"})
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    data = json.loads(gzip.decompress(conn.payloads[("data", "gz")][1]))
    rest = json.loads(gzip.decompress(conn.payloads[("rest", "gz")][1]))
    names = [p[0] for p in data["players"]]
    assert "Sue Cape" not in names
    ann = str(names.index("Ann Alpha"))
    assert {data["tournaments"][e[0]]["n"] for e in rest["careers"][ann]} == {
        "Fixture Open 2024", "Cape Town WUDC 2019"}


def test_id_split_applies_row_wide_across_tab_and_extra_games():
    conn = world.make_conn()
    # Ann Alpha's tab appearance (row 10, Alpha A) and her separate scoreonly
    # "Trial" entry (extra_games carries no team) are the same tournament, so
    # tagging her tab occurrence also tags the scoreonly one: one identity,
    # not two orphaned halves.
    conn.artifacts["id_splits"] = {"10": {"alpha a": {"Ann Alpha": "other-ann"}}}
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    data = json.loads(gzip.decompress(conn.payloads[("data", "gz")][1]))
    names = [p[0] for p in data["players"]]
    assert names.count("Ann Alpha") == 1


def test_id_split_keeps_two_identities_coexisting_by_display_name():
    conn = world.make_conn()
    # Tagging a team bucket that doesn't match Ed Beta's real tab team ("beta
    # a") only reaches her team-less scoreonly "Trial" entry, leaving her tab
    # identity untouched: two separate people both showing as "Ed Beta".
    conn.artifacts["id_splits"] = {"10": {"extra": {"Ed Beta": "trial-ed"}}}
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    data = json.loads(gzip.decompress(conn.payloads[("data", "gz")][1]))
    names = [p[0] for p in data["players"]]
    assert names.count("Ed Beta") == 2




def test_room_points_derive_from_relative_rank_not_raw_sort_scale():
    # Some tabs report each team's own points/place on a non-standard scale
    # instead of the usual tight 1..4 sequence; points should still come out
    # as the standard BP 3/2/1/0 by rank, not the raw (possibly huge) values.
    conn = world.make_conn()
    room1 = conn.raw_tabs[10]["rounds"][0]["rooms"][0]
    for entry, sort in zip(room1, [9, 6, 5, 2], strict=True):
        entry["sort"] = sort
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    data = json.loads(gzip.decompress(conn.payloads[("data", "gz")][1]))
    rest = json.loads(gzip.decompress(conn.payloads[("rest", "gz")][1]))
    names = [p[0] for p in data["players"]]
    ann = str(names.index("Ann Alpha"))  # Alpha A / OG, the room's best raw sort (9)
    res_by_round = {e[0]: e[1] for e in rest["careers"][ann][0][3]}
    assert res_by_round[1] == 3  # Round 1 (index 0 is the fixture's separate scoreonly Trial); still full BP points


def test_weighted_recent_speaks_normalizes_for_short_careers():
    assert payload.weighted_recent_speaks([]) is None
    assert payload.weighted_recent_speaks([80]) == 80.0
    assert payload.weighted_recent_speaks([80, 70]) == 75.56
    assert payload.weighted_recent_speaks([80, 70, 70]) == 74.1


def test_a_hidden_institution_is_never_anyones_primary():
    # four people seen twice at Harvard, then twice under a junk "Double" team prefix
    w = payload.World()
    teams = ["Harvard A", "Harvard B", "Double A", "Double B"]
    w.tours = [{"d": "2024-0%d-01" % (t + 1), "rounds": []} for t in range(4)]
    for i in range(4):
        w.careers[i] = [[t, teams[t], [], []] for t in range(4)]
    assert [r[8] for r in payload.build_board(w, 4, set())[0]] == ["Double"] * 4
    rows = payload.build_board(w, 4, {"double"})[0]
    assert [(r[8], r[9]) for r in rows] == [("Harvard", ["harvard"])] * 4


def test_a_shared_team_prefix_splits_by_where_the_debater_mostly_competes(monkeypatch):
    # three Canadian and three Dutch events, each with a local field; the Ottawa pair
    # makes one trip to the Netherlands and the Rotterdam pair one to Canada
    monkeypatch.setattr(payload, "REGIONS", {"mcgill": "Americas", "leiden": "Europe", "eds": "Americas"})
    w = payload.World()
    w.tours = [{"d": "2024-0%d-01" % (t + 1), "rounds": []} for t in range(6)]
    for i in range(8):
        ottawa = i < 4
        w.careers[i] = [[t, "EDS %s" % "AB"[i % 2], [], []]
                        for t in sorted((0, 1, 3) if ottawa else (3, 4, 0))]
    for i in range(8, 12):
        w.careers[i] = [[t, "%s %s" % ("McGill" if t < 3 else "Leiden", "AB"[i % 2]), [], []]
                        for t in range(6)]
    rows, inst_at, names, _ = payload.build_board(w, 12, set())
    assert [names.get(k) for k in inst_at[0]] == ["EDS"] * 3
    assert [names.get(k) for k in inst_at[4]] == ["Erasmus"] * 3


def test_refit_option_bypasses_the_cache(monkeypatch):
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    calls = _count_fits(monkeypatch)
    pipeline.run_pipeline(conn, fit_only=True, refit=True, log=QUIET)
    assert len(calls) == 2


def published_players(conn):
    return json.loads(gzip.decompress(conn.payloads[("data", "gz")][1]))


def test_merging_keeps_every_other_id_and_redirects_the_merged_one():
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    before = published_players(conn)
    names = [p[0] for p in before["players"]]
    root, alias = names.index("Ann Alpha"), names.index("Pat Cape")
    assert before["moved"] == {}
    conn.artifacts["id_merges"]["pat cape"] = "ann alpha"
    pipeline.run_pipeline(conn, fit_only=True, publish_anyway=True, log=QUIET)
    after = published_players(conn)
    assert after["moved"] == {str(alias): root}
    assert len(after["players"]) == len(names)
    for i, name in enumerate(names):
        if i != alias:
            assert after["players"][i][0] == name
    assert after["players"][alias][0] == payload.HIDDEN_NAME


def test_ids_are_only_handed_out_once_published():
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    ids = conn.artifacts[payload.PLAYER_IDS]
    assert len(ids) == len(published_players(conn)["players"])
    conn.snapshots.append((datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=1),
                           10000, 10000, "{}"))
    conn.artifacts["id_merges"]["pat cape"] = "ann alpha"
    with pytest.raises(pipeline.SanityError):
        pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    assert conn.artifacts[payload.PLAYER_IDS] == ids


def test_a_rounds_placing_and_speaks_make_one_round():
    rounds = []
    payload.add_speaks(rounds, 0, 77.0)  # speaks only: a round of its own
    rounds.append([1, 2, -1, None])
    payload.add_speaks(rounds, 1, 79.0)
    assert rounds == [[0, -1, -1, 77.0], [1, 2, -1, 79.0]]
    games = [{"obs": "C"}, {"obs": "O"}]
    assert [g["obs"] for g in payload.placings_first(games)] == ["O", "C"]


def test_bare_nwu_is_the_south_african_one_only_for_debaters_in_africa(monkeypatch):
    monkeypatch.setattr(payload, "REGIONS", {"wits": "Africa", "fudan": "Asia", "nwu vaal": "Africa"})
    monkeypatch.setattr(board, "INST_ALIAS", {"nwu potch": "North West - Potch"})
    w = payload.World()
    w.tours = [{"d": "2024-0%d-01" % (t + 1), "rounds": []} for t in range(4)]  # two African, two Asian
    teams = (["NWU %s"] * 4 + ["NWU Potch Leaders of Tomorrow"] * 4 + ["NWU Vaal %s"] * 4
             + ["Wits %s"] * 4)
    for i, team in enumerate(teams):
        w.careers[i] = [[t, team % "AB"[i % 2] if "%" in team else team, [], []] for t in (0, 1)]
    for i in range(16, 24):
        w.careers[i] = [[t, ("NWU %s" if i < 20 else "Fudan %s") % "AB"[i % 2], [], []] for t in (2, 3)]
    rows, inst_at, names, _ = payload.build_board(w, 24, set())
    assert [names.get(inst_at[i][0]) for i in (0, 4, 8, 16)] == [
        "North West - Potch", "North West - Potch", "NWU Vaal", "NWU"]


def test_a_merge_never_puts_one_person_on_two_teams():
    # like a bare "Abid" merged into "Abid Zafar": at this tab Gus Beta is someone else
    conn = world.make_conn()
    conn.artifacts["id_merges"]["gus beta"] = "ann alpha"
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    data = published_players(conn)
    rest = json.loads(gzip.decompress(conn.payloads[("rest", "gz")][1]))
    names = [p[0] for p in data["players"]]
    assert "Gus Beta" in names
    ann = rest["careers"][str(names.index("Ann Alpha"))]
    tab = [e for e in ann if e[1] == "Alpha A"]
    assert len(tab) == 1 and "Gus Beta" not in [names[m] for m in tab[0][2]]
    assert not any(e[1] == "Beta B" for e in ann)
    keys = [[k for t in room["teams"] for k in t["roster"]] for (_r, _t, _s, room) in conn.rooms]
    assert all(ks.count("ann alpha") <= 1 for ks in keys)
    assert any("gus beta" in ks for ks in keys)
    assert any("edward delta" in ks for ks in keys)  # a merge with no clash still applies


def test_a_profile_can_be_shown_under_the_name_it_goes_by():
    conn = world.make_conn()
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    before = [p[0] for p in published_players(conn)["players"]]
    conn.artifacts[payload.DISPLAY_NAMES] = {"ann alpha": "Annie"}
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    data = published_players(conn)
    i = before.index("Ann Alpha")
    assert data["players"][i][0] == "Annie"  # same id, new name
    assert "Ann Alpha" in data["aliases"][str(i)]


def test_untitled_elim_rounds_get_their_bracket_and_depth_from_the_teams():
    conn = world.make_conn()
    rec = conn.raw_tabs[10]

    def rm(*teams, wins=2):  # the first `wins` teams advance; a final has one winner
        return world.room(*((t, 2 if k < wins else 1, sd) for k, (t, sd)
                            in enumerate(zip(teams, ("OG", "OO", "CG", "CO"), strict=True))))
    rec["rounds"][2:] = [
        {"seq": 3, "rooms": [rm("Alpha A", "Beta A", "Gamma A", "Delta A"),
                             rm("Alpha B", "Beta B", "Gamma B", "Delta B")]},
        {"seq": 4, "rooms": [rm("Alpha A", "Beta A", "Alpha B", "Beta B", wins=1)]},
        {"seq": 5, "rooms": [rm("Gamma A", "Delta A", "Gamma B", "Delta B", wins=1)]},
    ]
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    rounds = published_players(conn)["tournaments"][0]["rounds"]
    assert [r[:5] for r in rounds if r[1] == "E"] == [[3, "E", "Semifinals", 1, "Open"],
                                                      [4, "E", "Final", 0, "Open"],
                                                      [5, "E", "Break 2 Final", 0, "Break 2"]]


def test_an_untitled_bracket_missing_its_final_is_not_called_a_final():
    conn = world.make_conn()
    rec = conn.raw_tabs[10]
    rooms = [world.room(("Alpha A", 2, "OG"), ("Beta A", 2, "OO"), ("Gamma A", 1, "CG"), ("Delta A", 1, "CO")),
             world.room(("Alpha B", 2, "OG"), ("Beta B", 2, "OO"), ("Gamma B", 1, "CG"), ("Delta B", 1, "CO"))]
    rec["rounds"][2:] = [{"seq": 3, "rooms": rooms}]  # two rooms advancing two each: semis
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    rounds = published_players(conn)["tournaments"][0]["rounds"]
    assert [r[2:5] for r in rounds if r[1] == "E"] == [["Semifinals", 1, "Open"]]


def test_a_gold_final_decides_the_title_when_there_is_no_open_break():
    conn = world.make_conn()
    rec = conn.raw_tabs[10]
    rec["rounds"][2]["name"] = "Gold Final"
    rec["rounds"].append({"seq": 4, "stage": "E", "name": "Silver Final", "rooms": [
        world.room(("Gamma A", 2, "OG"), ("Delta A", 1, "OO"), ("Beta B", 1, "CG"), ("Delta B", 1, "CO"))]})
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    data = published_players(conn)
    elims = [r[2:5] for r in data["tournaments"][0]["rounds"] if r[1] == "E"]
    assert elims == [["Gold Final", 0, "Open"], ["Silver Final", 0, "Silver"]]
    names = [p[0] for p in data["players"]]
    assert data["board"][names.index("Ann Alpha")][4] == 1  # Alpha A won the gold final: a title
    assert data["board"][names.index("Ivo Gamma")][4] == 0  # the silver final is not


def test_a_short_alias_leading_a_long_team_name_is_the_institution(monkeypatch):
    monkeypatch.setattr(board, "INST_ALIAS", {"uq": "Queensland"})
    reg = {"queensland": "Queensland"}
    assert board.inst_spans("UQ Silk Road", reg) == [(0, "queensland")]
    assert board.inst_spans("Silk Road UQ", reg) == []  # anywhere else it's just a word


def test_someone_split_off_does_not_block_a_merge_at_that_tab():
    # Gus Beta is split off to his own person at this tab, so "Fay Beta" (merged into Gus) no longer
    # clashes with him being on Beta B
    conn = world.make_conn()
    conn.artifacts["id_merges"]["fay beta"] = "gus beta"
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    keys = [[k for t in room["teams"] for k in t["roster"]] for (_r, _t, _s, room) in conn.rooms]
    assert any("fay beta" in ks for ks in keys)  # clash: withheld
    conn.artifacts["id_splits"] = {"10": {"Beta B": {"Gus Beta": "x"}}}
    pipeline.run_pipeline(conn, fit_only=True, publish_anyway=True, log=QUIET)
    keys = [[k for t in room["teams"] for k in t["roster"]] for (_r, _t, _s, room) in conn.rooms]
    assert not any("fay beta" in ks for ks in keys) and any("gus beta" in ks for ks in keys)


def test_speaking_positions_ride_along_with_career_rounds():
    conn = world.make_conn()
    conn.raw_positions = {10: {"_v": 2, "s": {"ann alpha": {"1": ["1", 99], "2": ["i", None]},
                                              "zed beta": {"1": ["2", 74.5]}}},
                          90019: {"_v": 2, "_err": "404"}}
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    data = json.loads(gzip.decompress(conn.payloads[("data", "gz")][1]))
    rest = json.loads(gzip.decompress(conn.payloads[("rest", "gz")][1]))
    names = [p[0] for p in data["players"]]
    entry = next(e for e in rest["careers"][str(names.index("Ann Alpha"))]
                 if data["tournaments"][e[0]]["n"] == "Fixture Open 2024")
    rounds = data["tournaments"][entry[0]]["rounds"]
    got = {rounds[r[0]][2]: entry[6][k] for k, r in enumerate(entry[3])}
    assert (got["Round 1"], got["Round 2"], got["Grand Final"]) == ("1", "i", "0")
    speaks = {rounds[r[0]][2]: r[3] for r in entry[3]}
    assert speaks["Round 1"] == 78  # the speaker tab outranks the API's score
    assert all(len(e) <= 6 for e in rest["careers"][str(names.index("Cara Alpha"))])
    zed = next(e for e in rest["careers"][str(names.index("Zed Beta"))])
    assert {rounds[r[0]][2]: r[3] for r in zed[3]}["Round 1"] == 74.5  # blank on the tab, filled from the API


def test_positions_fetched_before_scores_still_load():
    conn = world.make_conn()
    conn.raw_positions = {10: {"ann alpha": {"1": "1"}}}
    pipeline.run_pipeline(conn, fit_only=True, log=QUIET)
    data = json.loads(gzip.decompress(conn.payloads[("data", "gz")][1]))
    rest = json.loads(gzip.decompress(conn.payloads[("rest", "gz")][1]))
    names = [p[0] for p in data["players"]]
    entry = next(e for e in rest["careers"][str(names.index("Ann Alpha"))] if len(e) > 6)
    assert entry[6].count("1") == 1


def test_backfill_fetches_positions_once_and_retries_transient_failures(monkeypatch):
    conn = world.make_conn()
    monkeypatch.setattr(tabbycat, "fetch_positions", lambda url: (_ for _ in ()).throw(TimeoutError()))
    assert ingest.backfill_positions(conn, log=QUIET) == 0
    assert conn.raw_positions == {}
    conn.raw_positions = {10: {"ann alpha": {"1": "1"}}}  # fetched before scores: due again
    fresh = {"_v": 2, "s": {"ann alpha": {"1": ["1", 76.0]}}}
    monkeypatch.setattr(tabbycat, "fetch_positions", lambda url: fresh)
    assert ingest.backfill_positions(conn, log=QUIET) == 1
    assert conn.raw_positions == {10: fresh}
    assert ingest.backfill_positions(conn, log=QUIET) == 0
