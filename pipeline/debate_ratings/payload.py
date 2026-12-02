import collections
import datetime
import gzip
import itertools
import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import brotli

from . import board, db
from .fit import mid
from .idnorm import canon
from .rooms import (
    SPLIT_SEP,
    apply_roster_fixes,
    clashing_aliases,
    is_anon,
    keyname,
    norm_name,
    normalize_splits,
    prelim_seq_list,
    resolve_roster,
    side_code,
    speaks_by_team,
    team_rosters,
)
from .settings import EPOCH

SIDES = ["og", "oo", "cg", "co", "aff", "neg"]
BIAS_SCALE = 400
BREAK_EDGE = 4
BROTLI_QUALITY = 10
# Hand-assigned region per institution key; new institutions stay unassigned until added.
REGIONS = json.loads((Path(__file__).parent / "regions.json").read_text(encoding="utf-8"))

ROUND_NAME = {0: "Final", 1: "Semifinals", 2: "Quarterfinals", 3: "Octofinals",
              4: "Double-Octofinals", 5: "Triple-Octofinals"}
DEPTH_LABEL = {0: "Finalist", 1: "Semifinalist", 2: "Quarterfinalist",
               3: "Octofinalist", 4: "Double-Octofinalist",
               5: "Triple-Octofinalist"}

# Score-only tournaments with no surviving tab; names/dates reconstructed by hand.
RECOVERED = {90016: ("Thessaloniki WUDC 2016", "2015-12-27"),
             90017: ("Dutch WUDC 2017", "2016-12-27"),
             90018: ("Southern African UDC 2018", "2018-07-04"),
             90019: ("Cape Town WUDC 2019", "2018-12-27"),
             90118: ("Novi Sad EUDC 2018", "2018-08-13"),
             90020: ("Southern African UDC 2017", "2017-07-08")}


def day_of(iso: str) -> int:
    return (datetime.date.fromisoformat(iso) - EPOCH).days


def phi(x: float) -> float:
    """Standard normal CDF."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def elim_info(name):
    """Classify an elim round name into (break category, depth from the final)."""
    n = (name or "").strip().lower()
    n = n.replace("-", " ").replace("_", " ")
    n = re.sub(r"\s+", " ", n)
    cat = "Open"
    for key, lab in (("esl", "ESL"), ("efl", "EFL"), ("novice", "Novice"),
                     ("rookie", "Novice"), ("junior", "Novice"),
                     ("masters", "Masters"), ("pro am", "Pro-Am"),
                     ("proam", "Pro-Am"), ("high school", "Schools"),
                     ("schools", "Schools"), ("school", "Schools"),
                     ("u16", "U16"), ("u18", "U18"), ("women", "Women's"),
                     ("bronze", "Bronze"), ("silver", "Silver"),
                     ("gold", "Gold"), ("plate", "Plate")):
        if key in n:
            cat = lab
            break
    depth = None
    if "triple octo" in n or "triple oct" in n:
        depth = 5
    elif "double octo" in n or "doble octavos" in n:
        depth = 4
    elif "octo" in n or "octavos" in n or "round of 16" in n or "ro16" in n:
        depth = 3
    elif "quarter" in n or "cuartos" in n or "ro8" in n or "pre semi" in n or "presemi" in n:
        depth = 2
    elif "semi" in n or "pre final" in n or "prefinal" in n:
        depth = 1
    elif "final" in n:
        depth = 0
    if depth is None:
        return cat, None
    return cat, depth


GENERIC_ROUND = re.compile(r"^(?:the|a|an|open|grand|main|championship|final|finals|round)$")


def division_of(name):
    """Whatever qualifies a round name beyond a plain final — "Partial Finals"
    is the Partial division's final, not a second Open one."""
    words = [w for w in re.split(r"[^a-z0-9]+", (name or "").lower())
             if w and not GENERIC_ROUND.match(w)]
    return " ".join(words).title()


def speaker_rows(tab, disp):
    rows = []
    for key, pts in tab.curves().items():
        if not isinstance(key, str) or key.startswith("anon::"):
            continue
        last_t, g = pts[-1]
        rows.append({
            "name": disp.get(key) or key.title(), "key": key,
            "skill_mu": round(g.mu, 4), "skill_sigma": round(g.sigma, 4),
            "conservative_skill": round(g.mu - 2 * g.sigma, 4),
            "tournaments": len(pts),
            "last_seen": (EPOCH + datetime.timedelta(days=last_t)).isoformat()})
    rows.sort(key=lambda r: -r["conservative_skill"])
    for i, r in enumerate(rows):
        r["rank"] = i + 1
    return rows


def ranking_lookup(rows):
    return {r["key"]: (r["skill_mu"], r["skill_sigma"], r["tournaments"], r["last_seen"])
            for r in rows}


def motion_bias_tables(abl_tab, occs, texts):
    bias_by_round = {}
    by_text = {}
    for (slug, side), g in sorted(abl_tab.motion_bias().items()):
        if slug.startswith("m"):
            places = occs.get(slug, [])
        else:
            row, seq = slug.split("::", 1)
            places = [(int(row), seq)]
        for row, seq in places:
            bias_by_round.setdefault((int(row), str(seq)), {})[side] = (g.mu, g.sigma)
        if slug.startswith("m") and side in ("og", "oo", "cg", "co"):
            by_text.setdefault(mid(texts.get(slug, slug)), {})[side] = (g.mu, g.sigma)
    by_text = {k: v for k, v in by_text.items() if len(v) == 4}
    return bias_by_round, by_text


HIDDEN_NAME = "(hidden)"
# profile key -> the name to show, for people who go by something other than their tab name
DISPLAY_NAMES = "display_names"
# every profile key ever published, in id order: site links are /debaters/<id>, so ids never move
PLAYER_IDS = "player_ids"


@dataclass
class Inputs:
    merges: dict
    id_splits: dict
    display: dict
    display_raw: dict
    renamed: dict
    clean: dict
    extra_motions: dict
    tagged: dict
    neighbors_raw: dict
    judges_struct: dict
    motions_by_row: dict
    sco_games: dict
    used_rows: set
    hidden_players: set
    hidden_insts: set
    ongoing: list
    order: list
    positions: dict = field(default_factory=dict)

    def pkey(self, name: str, row=None, team=None, unmerged=frozenset()) -> str:
        k = canon(name)
        if row is not None and team is not None:
            names = self.id_splits.get(str(row), {}).get(keyname(team), {})
            # "Will Ryan💻" on the tab is still the "will ryan" a split names
            tag = names.get(keyname(name)) or names.get(canon(name))
            if tag:
                k = k + SPLIT_SEP + tag
        return k if k in unmerged else self.merges.get(k, k)


def load_inputs(conn) -> Inputs:
    merges = db.get_artifact(conn, "id_merges", {})
    hidden = db.get_artifact(conn, "hidden", {"players": [], "institutions": []})
    display = dict(db.get_artifact(conn, "legacy_display", {}))
    display.update(db.get_artifact(conn, "rooms_meta", {}).get("display") or {})

    board.configure(db.get_artifact(conn, "inst_alias", {"skip": [], "alias": {}}))

    motions_by_row = {}
    with conn.cursor() as cur:
        cur.execute("SELECT row_id, payload FROM raw_motions")
        for row_id, payload in cur.fetchall():
            if payload and not payload.get("_err"):
                motions_by_row[str(row_id)] = payload

    positions = {}
    with conn.cursor() as cur:
        cur.execute("SELECT row_id, payload FROM raw_positions")
        for row_id, payload in cur.fetchall():
            if not payload or payload.get("_err"):
                continue
            # rows fetched before scores were collected map each round straight to a position
            positions[str(row_id)] = payload["s"] if "_v" in payload else {
                nm: {q: [c, None] for q, c in rds.items()} for nm, rds in payload.items()}

    sco_games = collections.defaultdict(list)
    used_rows = set()
    for g in db.iter_extra_games(conn):
        sco_games[g["row"]].append(g)
        used_rows.add(g["row"])
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT row_id FROM rooms")
        used_rows.update(r for (r,) in cur.fetchall())

    watches = db.get_artifact(conn, "ongoing_watches", {})
    # redactions and running tabs hide people independently; a tab ending unhides only its own
    hidden_keys = set(hidden.get("players") or [])
    for w in watches.values():
        hidden_keys.update(w.get("players") or [])

    return Inputs(
        merges=merges,
        id_splits=normalize_splits(db.get_artifact(conn, "id_splits", {})),
        display=display,
        display_raw=db.get_artifact(conn, "display_raw", {}),
        renamed=db.get_artifact(conn, DISPLAY_NAMES, {}),
        clean=db.get_artifact(conn, "motions_clean", {}),
        extra_motions=db.get_artifact(conn, "motions_extra", {}),
        tagged=db.get_artifact(conn, "motions_tags", {}),
        neighbors_raw=db.get_artifact(conn, "motions_neighbors", {}),
        judges_struct=db.get_artifact(conn, "judges", {}),
        motions_by_row=motions_by_row,
        hidden_players={merges.get(k, k) for k in hidden_keys},
        hidden_insts=set(hidden.get("institutions") or []),
        # tabs still running, whose rosters this build hides
        ongoing=sorted(({"n": w.get("name") or root, "u": w.get("url") or root}
                        for root, w in watches.items()),
                       key=lambda t: t["n"]),
        sco_games=sco_games,
        used_rows=used_rows,
        order=db.get_artifact(conn, PLAYER_IDS, []),
        positions=positions)


class PlayerIndex:
    def __init__(self):
        self.of = {}
        self.keys = []

    def id(self, key: str) -> int:
        i = self.of.get(key)
        if i is None:
            i = self.of[key] = len(self.keys)
            self.keys.append(key)
        return i

    def __len__(self) -> int:
        return len(self.keys)


@dataclass
class World:
    pid: PlayerIndex = field(default_factory=PlayerIndex)
    tours: list = field(default_factory=list)
    careers: dict = field(default_factory=lambda: collections.defaultdict(list))
    rparts: dict = field(default_factory=dict)
    rooms_pp: list = field(default_factory=list)
    seq2ridx: dict = field(default_factory=dict)
    nroom: dict = field(default_factory=dict)
    rosters: dict = field(default_factory=dict)
    broke_by_tid: dict = field(default_factory=dict)
    row_of_tid: dict = field(default_factory=dict)


def placings_first(games: list) -> list:
    return sorted(games, key=lambda g: g["obs"] == "C")


def add_speaks(rounds: list, ri: int, val: float) -> None:
    """A round's speaks join its placing when both were recorded, as one round, not two."""
    for r in rounds:
        if r[0] == ri and r[3] is None:
            r[3] = val
            return
    rounds.append([ri, -1, -1, val])


class TabTournament:
    def __init__(self, w: World, inp: Inputs, rec: dict):
        self.w = w
        self.inp = inp
        self.rec = rec
        self.row = rec["row"]
        self.tid = len(w.tours)
        self.date = rec.get("date")
        self.rds = sorted(rec.get("rounds") or [], key=lambda r: r.get("seq") or 0)
        self.prelim_seqs = prelim_seq_list(rec)
        self.teams = team_rosters(rec)
        self.spk = speaks_by_team(rec)
        self.pos = inp.positions.get(str(rec["row"])) or {}
        self.unmerged = clashing_aliases(rec, inp.merges, inp.id_splits.get(str(rec["row"])))
        self.rmeta = []
        self.rp = {}
        self.tp = {}
        self.broke = collections.defaultdict(set)
        self.troster = {}
        self.tpts = collections.Counter()
        self.tspk = collections.Counter()
        self.sco_ridx = {}

    def assemble(self) -> None:
        if self.row not in self.inp.used_rows:
            return
        self.add_sco_rounds()
        for rd in self.rds:
            self.add_round(rd)
        self.apply_sco_games()
        if self.tp:
            self.finish()

    def round_motions(self, seq):
        return (self.inp.motions_by_row.get(str(self.row)) or {}).get(str(seq)) or []

    def add_sco_rounds(self) -> None:
        games = self.inp.sco_games.get(self.row)
        if not games:
            return
        tab_seqs = {rd.get("seq") for rd in self.rds}
        for s in sorted({g["seq"] for g in games} - tab_seqs,
                        key=lambda x: (str(type(x)), x)):
            nm = ("Round %s" % s) if isinstance(s, int) else str(s)
            self.sco_ridx[s] = len(self.rmeta)
            self.w.seq2ridx.setdefault(self.tid, {})[str(s)] = len(self.rmeta)
            ms = [{k: v for k, v in mo.items() if k in ("t", "i", "tg")}
                  for mo in self.round_motions(s) if isinstance(mo, dict)]
            self.rmeta.append([s, "P", nm, None, "", ms])

    def add_round(self, rd: dict) -> None:
        rooms_ = rd.get("rooms")
        if not rooms_:
            return
        seq = rd.get("seq")
        is_prelim = (seq in self.prelim_seqs) if self.prelim_seqs else (rd.get("stage") == "P")
        pidx = self.prelim_seqs.index(seq) if seq in self.prelim_seqs else None
        nm = (rd.get("name") or "").strip() or ("Round %s" % seq)
        if is_prelim:
            cat, depth = "", None
        else:
            cat, depth = elim_info(nm)
        ridx = len(self.rmeta)
        self.w.seq2ridx.setdefault(self.tid, {})[str(seq)] = ridx
        ms = self.round_motions(seq)
        if not ms:
            byname = (self.inp.extra_motions.get(str(self.row)) or {}).get("byname") or {}
            if nm in byname:
                ms = [byname[nm]]
        ms = [{k: v for k, v in mo.items() if k in ("t", "i", "tg")}
              for mo in ms if isinstance(mo, dict)]
        self.rmeta.append([seq, "P" if is_prelim else "E", nm, depth, cat, ms])
        self.w.nroom[(self.tid, ridx)] = sum(1 for rm in rooms_ if len(rm) >= 2)
        for rm in rooms_:
            if len(rm) >= 2:
                self.add_room(rm, ridx, is_prelim, pidx, cat)

    def add_room(self, rm: list, ridx: int, is_prelim: bool, pidx, cat: str) -> None:
        ents = []
        for x in rm:
            tk, roster = resolve_roster(x, self.teams, self.spk)
            if not roster or x.get("sort") is None:
                return
            ents.append((tk, x.get("team"), roster, x.get("sort"),
                         side_code(x.get("side"), len(rm))))
        best = max(e[3] for e in ents)
        # "sort" is usually already the tight sequence 1..N (rank, high = best), but some
        # tabs report raw points on their own scale; rank_of derives 0-indexed rank-from-worst
        # (BP points: 3,2,1,0) from relative order alone, so it's a no-op on the normal case.
        rank_of = {v: i for i, v in enumerate(sorted({e[3] for e in ents}))}
        room_acc = []
        for tk, traw, roster, sort, side in ents:
            pids = [self.w.pid.id(self.inp.pkey(p, self.row, tk, self.unmerged)) for p in roster if not is_anon(p)]
            acc = None
            if is_prelim:
                acc = {"refs": [], "pids": pids, "side": side}
                room_acc.append(acc)
            self.troster.setdefault(tk, set()).update(pids)
            if not is_prelim:
                self.rp.setdefault(ridx, set()).update(pids)
            if is_prelim:
                res = rank_of[sort]
                self.tpts[tk] += res
                self.tspk.setdefault(tk, 0)
            else:
                res = 10 if sort == best else 11  # 10 = advanced, 11 = eliminated
                self.broke[cat or "Open"].add(tk)
            for p in roster:
                if is_anon(p):
                    continue
                i = self.w.pid.id(self.inp.pkey(p, self.row, tk, self.unmerged))
                e = self.tp.get(i)
                if e is None:
                    team = (self.rec.get("team_names") or {}).get(tk) or norm_name(traw or tk)
                    e = self.tp[i] = {"team": team, "tk": tk,
                                      "mates": collections.Counter(), "r": []}
                sc = None
                code, api_sc = self.pos.get(keyname(p), {}).get(str(self.rmeta[ridx][0])) or ("", None)
                if is_prelim and pidx is not None:
                    s = self.spk.get(tk, {}).get(norm_name(p))
                    if s and pidx < len(s) and s[pidx] is not None:
                        sc = float(s[pidx])
                # the speaker tab leaves a round blank when a name doesn't match or a column didn't parse
                if is_prelim and sc is None and api_sc is not None:
                    sc = float(api_sc)
                if sc is not None:
                    sc = round(sc, 2)
                    if sc == int(sc):
                        sc = int(sc)
                    self.tspk[tk] += sc
                # Wire format: [round idx, result, side idx, speaks(, expected points)].
                e["r"].append([ridx, res, SIDES.index(side) if side in SIDES else -1, sc])
                if code:
                    e.setdefault("pos", {})[ridx] = code
                if acc is not None:
                    acc["refs"].append(e["r"][-1])
                for q in roster:
                    if q is not p and not is_anon(q):
                        e["mates"][self.inp.pkey(q, self.row, tk, self.unmerged)] += 1
        if is_prelim and len(room_acc) >= 2:
            self.w.rooms_pp.append((self.tid, ridx, room_acc))

    def apply_sco_games(self) -> None:
        for g in placings_first(self.inp.sco_games.get(self.row) or []):
            ri = self.sco_ridx.get(g["seq"])
            if ri is None:
                continue
            if g["obs"] == "C":
                self.apply_sco_continuous(g, ri)
            else:
                self.apply_sco_ordinal(g, ri)

    def sco_entry(self, key: str) -> dict:
        return self.tp.setdefault(self.w.pid.id(key),
                                  {"team": "", "mates": collections.Counter(), "r": []})

    def apply_sco_continuous(self, g: dict, ri: int) -> None:
        for team, val in zip(g["c"], g["r"], strict=False):
            for k in team:
                if k.startswith("anon::"):
                    continue
                add_speaks(self.sco_entry(k)["r"], ri, round(float(val), 2))
        if len(g["c"]) == 2 and all(len(t) == 1 for t in g["c"]):
            a, b = g["c"][0][0], g["c"][1][0]
            if not a.startswith("anon::") and not b.startswith("anon::"):
                self.tp[self.w.pid.id(a)]["mates"][b] += 1
                self.tp[self.w.pid.id(b)]["mates"][a] += 1

    def apply_sco_ordinal(self, g: dict, ri: int) -> None:
        for ci, team in enumerate(g["c"]):
            real = g.get("sch") == "ptsb4" and self.rmeta[ri][1] == "P"
            res = int(g["r"][ci]) if real else (10 if g["r"][ci] == max(g["r"]) else 11)
            tnm = (g.get("tm") or [None] * len(g["c"]))[ci]
            tky = keyname(tnm) if tnm else None
            if real and tky:
                self.tpts[tky] += res
            for k in team:
                if k.startswith("anon::"):
                    continue
                e = self.sco_entry(k)
                if tnm and not e["team"]:
                    e["team"] = tnm
                if tky and not e.get("tk"):
                    e["tk"] = tky
                self.troster.setdefault(tky, set()).add(self.w.pid.id(k))
                e["r"].append([ri, res, -1, None])
                for q in team:
                    if q != k and not q.startswith("anon::"):
                        e["mates"][q] += 1

    def resolve_finals(self) -> None:
        """Each category has exactly one final. Names are unreliable: a "final"
        spanning several rooms is really a deeper round, and sibling finals are
        divisions elim_info() did not recognise."""
        by_cat = collections.defaultdict(list)
        for ridx, m in enumerate(self.rmeta):
            if m[1] != "E" or m[3] != 0:
                continue
            rooms = self.w.nroom.get((self.tid, ridx)) or 1
            if rooms > 1:
                m[3] = rooms.bit_length() - 1
            else:
                by_cat[m[4]].append(ridx)
        for idxs in by_cat.values():
            if len(idxs) < 2:
                continue
            keep = max(idxs, key=lambda r: (not division_of(self.rmeta[r][2]), r))
            for r in idxs:
                if r != keep:
                    self.rmeta[r][4] = division_of(self.rmeta[r][2]) or self.rmeta[r][2]

    def infer_brackets(self) -> None:
        """Untitled elim rounds ("Round 10") take their bracket from the teams advancing
        into them and their depth from how far they are from that bracket's final."""
        chains = []  # [round idxs, teams advancing from the latest, first rooms, teams, latest's depth]
        for rd in self.rds:
            ridx = self.w.seq2ridx.get(self.tid, {}).get(str(rd.get("seq")))
            if (ridx is None or (rd.get("name") or "").strip() or self.rmeta[ridx][1] != "E"
                    or self.rmeta[ridx][3] is not None):
                continue
            rooms_ = [rm for rm in rd.get("rooms") or [] if rm]
            teams = {keyname(x.get("team")) for rm in rooms_ for x in rm}
            tops = [[keyname(x.get("team")) for x in rm
                     if x.get("sort") == max(y.get("sort") or 0 for y in rm)] for rm in rooms_]
            adv = {t for top in tops for t in top}
            chain = next((c for c in reversed(chains) if teams & c[1]), None)
            if chain is None:
                chain = [[], set(), len(rooms_), set(), 0]
                chains.append(chain)
            chain[0].append(ridx)
            chain[1] = adv
            chain[3] |= teams
            # a bracket can stop short of its final in the tab: only one winner per room is a final
            chain[4] = 0 if all(len(top) == 1 for top in tops) else max(1, len(rooms_).bit_length() - 1)
        if not chains:
            return
        # the biggest bracket is the open break; the rest are divisions the tab never named
        main = max(chains, key=lambda c: c[2])
        others = [c for c in chains if c is not main]
        for n, (idxs, _adv, _rooms, teams, last) in enumerate([main] + others):
            cat = "Open" if n == 0 else "Break %d" % (n + 1)
            for depth, ridx in enumerate(reversed(idxs), last):
                name = ROUND_NAME.get(depth, "Round %d" % self.rmeta[ridx][0])
                self.rmeta[ridx][2:5] = [name if n == 0 else "%s %s" % (cat, name), depth, cat]
            if n:
                self.broke["Open"] -= teams - main[3]
                self.broke[cat] |= teams

    def gold_is_open(self) -> None:
        """With gold/silver finals and no open break, the gold final decides the title."""
        cats = {m[4] for m in self.rmeta if m[1] == "E"}
        if "Gold" not in cats or "Open" in cats:
            return
        for m in self.rmeta:
            if m[1] == "E" and m[4] == "Gold":
                m[4] = "Open"
        self.broke["Open"] |= self.broke.pop("Gold", set())

    def finish(self) -> None:
        self.infer_brackets()
        self.gold_is_open()
        self.resolve_finals()
        w = self.w
        w.tours.append({"i": self.tid, "row": self.row,
                        "n": self.rec.get("name") or ("row %d" % self.row),
                        "d": self.date, "u": self.rec.get("url") or "",
                        "rounds": self.rmeta,
                        "field": 0, "bs": {},
                        "xm": ((self.inp.extra_motions.get(str(self.row)) or {})
                               .get("extra") or [])})
        w.broke_by_tid[self.tid] = (self.date, self.broke, self.troster)
        w.rosters[self.tid] = self.troster
        w.row_of_tid[self.row] = self.tid
        w.rparts[self.tid] = self.rp
        order = sorted(self.tpts, key=lambda k: (-self.tpts[k], -self.tspk.get(k, 0)))
        standing = {k: n + 1 for n, k in enumerate(order)}
        for i, e in self.tp.items():
            mates = [w.pid.id(m) for m, _ in e["mates"].most_common(4)]
            # Career entry: [tid, team name, mate pids, rounds(, rank, field size(, positions))],
            # positions one character per round: "1"/"2" speaker, "i" iron, "0" unknown.
            row_c = [self.tid, e["team"], mates, e["r"]]
            rk = standing.get(e.get("tk"))
            if rk:
                row_c.append(rk)
                row_c.append(len(order))
            if e.get("pos"):
                row_c += [None] * (6 - len(row_c))
                row_c.append("".join(e["pos"].get(r[0], "0") for r in e["r"]))
            w.careers[i].append(row_c)
        w.tours[-1]["field"] = len(self.tp)


def add_recovered(w: World, inp: Inputs) -> None:
    """Synthesize partial tournaments from score-only games for RECOVERED rows."""
    tab_rows = set(w.row_of_tid)
    rec_games = {r: gs for r, gs in inp.sco_games.items()
                 if r in RECOVERED and r not in tab_rows}
    for row, gs in sorted(rec_games.items()):
        name, date = RECOVERED[row]
        tid = len(w.tours)
        seqs = sorted({g["seq"] for g in gs})
        xm = inp.extra_motions.get(str(row)) or {}
        byname = xm.get("byname") or {}
        rmeta = []
        for s in seqs:
            nm = ("Round %s" % s) if (isinstance(s, int) and s <= 9) else str(s)
            ms = [byname[nm]] if nm in byname else []
            rmeta.append([s, "P" if isinstance(s, int) and s <= 9 else "E",
                          nm, None, "", ms])
        sidx = {s: i for i, s in enumerate(seqs)}
        tp = {}
        for g in placings_first(gs):
            ri = sidx[g["seq"]]
            if g["obs"] == "C":
                for team, val in zip(g["c"], g["r"], strict=False):
                    for k in team:
                        if k.startswith("anon::"):
                            continue
                        e = tp.setdefault(w.pid.id(k), {"team": "", "mates":
                                          collections.Counter(), "r": []})
                        add_speaks(e["r"], ri, round(float(val), 2))
                if len(g["c"]) == 2 and all(len(t) == 1 for t in g["c"]):
                    a, b = g["c"][0][0], g["c"][1][0]
                    if not a.startswith("anon::") and not b.startswith("anon::"):
                        tp[w.pid.id(a)]["mates"][b] += 1
                        tp[w.pid.id(b)]["mates"][a] += 1
            else:
                for ti, team in enumerate(g["c"]):
                    res = 10 if g["r"][ti] == max(g["r"]) else 11
                    for k in team:
                        if k.startswith("anon::"):
                            continue
                        e = tp.setdefault(w.pid.id(k), {"team": "", "mates":
                                          collections.Counter(), "r": []})
                        e["r"].append([ri, res, -1, None])
                        for q in team:
                            if q != k and not q.startswith("anon::"):
                                e["mates"][q] += 1
        if not tp:
            continue
        w.tours.append({"i": tid, "row": row, "n": name, "d": date, "u": "",
                        "rounds": rmeta, "xm": xm.get("extra") or [],
                        "field": len(tp), "partial": 1})
        for i, e in tp.items():
            w.careers[i].append([tid, e["team"],
                                 [w.pid.id(m) for m, _ in e["mates"].most_common(4)],
                                 e["r"]])


def build_players(w: World, inp: Inputs, base: dict, abl: dict):
    alias_of = collections.defaultdict(set)
    for variant, rootk in inp.merges.items():
        nm = (inp.display_raw.get(variant) or variant).strip()
        if nm:
            alias_of[rootk].add(nm)

    players, aliases = [], {}
    for i, k in enumerate(w.pid.keys):
        b = base.get(k)
        a = abl.get(k)
        # hidden and retired (merged away, or tab removed) profiles keep their slot
        if k in inp.hidden_players or not w.careers.get(i):
            players.append([HIDDEN_NAME, None, None, None, None, None])
            continue
        base_k = k.split(SPLIT_SEP, 1)[0]
        natural = inp.display.get(k) or inp.display.get(base_k) or base_k.title()
        disp = inp.renamed.get(k) or natural
        # a renamed profile stays findable by the name on its tabs
        alt = sorted(n for n in alias_of.get(k, set()) | {natural} if n.casefold() != disp.casefold())
        if alt:
            aliases[str(len(players))] = alt
        if b:
            players.append([disp, round(b[0], 3), round(b[1], 3),
                            day_of(b[3]),
                            round(a[0], 3) if a else None,
                            round(a[1], 3) if a else None])
        else:
            players.append([disp, None, None, None, None, None])
    return players, aliases


def curve_tables(abl_tab, pid: PlayerIndex):
    cv, at = {}, {}
    for key, pts in abl_tab.curves().items():
        if not isinstance(key, str) or key.startswith("anon::"):
            continue
        i = pid.of.get(key)
        if i is None:
            continue
        ser = [[t, round(g.mu, 3), round(g.sigma, 3)] for t, g in pts]
        at[i] = {t: mu for t, mu, sg in ser}
        if len(ser) >= 3:
            cv[i] = ser
    return cv, at


def attach_field_strength(w: World, at: dict, log) -> None:
    nrs = 0
    for tid, rp in w.rparts.items():
        d0 = w.tours[tid]["d"]
        if not d0:
            continue
        day = day_of(d0)
        for ridx, pids in rp.items():
            got = [at[i][day] for i in pids if i in at and day in at[i]]
            if len(got) >= 2:
                w.tours[tid]["rounds"][ridx].append(round(sum(got) / len(got), 4))
                nrs += 1
    log("elimination rounds rated by field strength: %d" % nrs)


def attach_break_strength(w: World, at: dict, log) -> None:
    """Rate each break by its bubble: weakest teams in vs strongest teams out."""
    nbs = 0
    for tid, (date, broke, troster) in w.broke_by_tid.items():
        if not date:
            continue
        day = day_of(date)

        def rate(tk):
            got = [at[i][day] for i in troster.get(tk, ()) if i in at and day in at[i]]
            return sum(got) / len(got) if got else None

        rated = {tk: r for tk in troster for r in [rate(tk)] if r is not None}
        broke_any = set().union(*broke.values()) if broke else set()
        out_bs = {}
        w.tours[tid]["bn"] = {cat: len(teams) for cat, teams in broke.items()}
        for cat, teams in broke.items():
            miss = set(rated) - (teams if cat == "Open" else broke_any)
            got_in = sorted(rated[t] for t in teams if t in rated)[:BREAK_EDGE]
            left_out = sorted((rated[t] for t in miss), reverse=True)[:BREAK_EDGE]
            edge = got_in + left_out
            if edge:
                out_bs[cat] = round(sum(edge) / len(edge), 4)
        if out_bs:
            w.tours[tid]["bs"] = out_bs
            nbs += 1
    log("break strength computed for %d tournaments" % nbs)


def attach_tags(tours: list, tagged: dict) -> list:
    if not tagged:
        return []
    tag_names = sorted({t for v in tagged.values() for t in v}, key=str.lower)
    tag_idx = {t: i for i, t in enumerate(tag_names)}

    def attach(mo):
        t = mo.get("t")
        if not t:
            return
        tg = tagged.get(mid(t))
        if tg:
            mo["tg"] = [tag_idx[x] for x in tg]

    for t in tours:
        for rd in t["rounds"]:
            for mo in (rd[5] or []):
                attach(mo)
        for mo in (t.get("xm") or []):
            attach(mo)
    return tag_names


def build_balance(w: World, inp: Inputs, bias_by_round: dict, by_text: dict,
                  tag_list: list, log) -> list:
    if not tag_list:
        return []
    balance = []
    for ti, t in enumerate(w.tours):
        # Rooms estimate when unknown: ceil(players / 8), i.e. 4 teams of 2.
        est = -(-t["field"] // 8) if t["field"] else 0
        bs = (t.get("bs") or {}).get("Open")
        for ridx, rd in enumerate(t["rounds"]):
            rooms_n = w.nroom.get((t["i"], ridx))
            if not rooms_n:
                rooms_n = est
            b = bias_by_round.get((t["row"], str(rd[0])))
            if b is not None:
                b = {s: v for s, v in b.items() if s in ("og", "oo", "cg", "co")}
            mos = list(rd[5] or [])
            if not mos:
                continue
            for mo in mos:
                cl = inp.clean.get(mid(mo["t"]))
                if cl and cl["skip"]:
                    continue
                mb = by_text.get(mid(cl["t"] if cl else mo["t"])) or b
                if not mb or len(mb) < 4:
                    continue
                SS = ("og", "oo", "cg", "co")
                sides = [round(mb[s][0] * BIAS_SCALE, 2) for s in SS]
                c = [x - sum(sides) / 4.0 for x in sides]
                sg = [mb[s][1] * BIAS_SCALE for s in SS]
                # Imbalance score: RMS of centered biases, penalized by uncertainty.
                adj = (sum(x * x for x in c) / 4.0
                       + 0.75 * sum(x * x for x in sg) / 4.0) ** 0.5
                tg = sorted(set(mo.get("tg") or []))
                balance.append([ti, rd[2], cl["t"] if cl else mo["t"],
                                (cl["i"] if cl else mo.get("i")) or "",
                                tg, rooms_n, bs, *sides, round(adj, 2)])
    log("motion balance rows: %d" % len(balance))
    return balance


def build_neighbours(balance: list, neighbors_raw: dict) -> tuple[list, list]:
    """Number each distinct motion (appended to its balance rows); returns neighbours and ids by number."""
    if not balance:
        return [], []
    order, mi_of = [], {}
    for row in balance:
        k = mid(row[2])
        if k not in mi_of:
            mi_of[k] = len(order)
            order.append(k)
        row.append(mi_of[k])
    out = []
    if neighbors_raw:
        for k in order:
            out.append([[mi_of[j], int(round(s * 1000))]
                        for j, s in (neighbors_raw.get(k) or []) if j in mi_of])
    return out, order


def attach_expected_points(w: World, inp: Inputs, by_text: dict, at: dict, log) -> None:
    """Append each prelim team's expected points: pairwise win probs vs the room."""
    n_ep = 0
    for tid, ridx, room in w.rooms_pp:
        d0 = w.tours[tid]["d"]
        if not d0:
            continue
        day = day_of(d0)
        mb = {}
        for mo in (w.tours[tid]["rounds"][ridx][5] or []):
            t = mo.get("t")
            if not t:
                continue
            c = inp.clean.get(mid(t))
            mb = by_text.get(mid(c["t"] if c else t)) or {}
            if mb:
                break
        st = []
        for acc in room:
            got = [at[i][day] for i in acc["pids"] if i in at and day in at[i]]
            if not got:
                st = None
                break
            _b = mb.get(acc["side"])
            st.append(2.0 * sum(got) / len(got) + float(_b[0] if _b else 0.0))
        if not st or len(st) < 2:
            continue
        for k, acc in enumerate(room):
            ep = round(sum(phi((st[k] - st[j]) / 2.0)
                           for j in range(len(st)) if j != k), 2)
            for ref in acc["refs"]:
                ref.append(ep)
                n_ep += 1
    log("expected points attached: %d player-rounds" % n_ep)


def build_judges(w: World, inp: Inputs, at: dict):
    jn, jc, jlink = [], [], []
    if not inp.judges_struct:
        return jn, jc, jlink
    disp_j = inp.judges_struct.get("d") or {}
    byp = {}
    for key in disp_j:
        byp.setdefault(inp.pkey(disp_j[key] or ""), []).append(key)
    label = {p: max((disp_j[k] or "" for k in ks), key=lambda n: (len(n), n))
             for p, ks in byp.items()}
    jidx = {}
    for p in sorted(byp, key=lambda p: label[p]):
        if p in inp.hidden_players:
            continue
        for key in byp[p]:
            jidx[key] = len(jn)
        jn.append(label[p])
        jc.append([])
        jlink.append(w.pid.of.get(p, -1))
    ROLE = {"p": 0, "c": 1, "t": 2}
    for row, seqs in (inp.judges_struct.get("p") or {}).items():
        tid = w.row_of_tid.get(int(row))
        if tid is None:
            continue
        d0 = w.tours[tid]["d"]
        day = day_of(d0) if d0 else None
        tr = w.rosters.get(tid) or {}
        for seq, ps in seqs.items():
            ridx = (w.seq2ridx.get(tid) or {}).get(seq)
            if ridx is None:
                continue
            for crew, teams_j in ps:
                got = []
                if day is not None:
                    for tk in teams_j:
                        got += [at[i][day] for i in tr.get(tk, ())
                                if i in at and day in at[i]]
                st = round(sum(got) / len(got), 3) if len(got) >= 2 else None
                for key, role in crew:
                    i = jidx.get(key)
                    if i is None:
                        continue
                    jc[i].append([tid, ridx, ROLE.get(role, 0), st])
    for i, rows_j in enumerate(jc):
        seen, keep = set(), []
        for r in rows_j:
            k = (r[0], r[1])
            if k in seen:
                continue
            seen.add(k)
            keep.append(r)
        keep.sort(key=lambda r: (w.tours[r[0]]["d"] or "", r[1]))
        jc[i] = keep
    return jn, jc, jlink


# Team-name prefixes two societies share, resolved by where the team debated:
# Ottawa's English Debating Society and Rotterdam's Erasmus Debating Society both enter as "EDS".
# "NWU" is North-West University in South Africa, and other universities in China and the Philippines.
REGIONAL_PREFIX = {"eds": {"Europe": "Erasmus"}, "nwu": {"Africa": "North West - Potch"}}
TOUR_REGION_SHARE = 0.6


def named_campus(team: str) -> bool:
    """"NWU Vaal 3" already says which NWU it is; only a bare prefix needs the region."""
    two = " ".join(team.lower().split()[:2])
    return two in REGIONS or two in board.INST_ALIAS


def regional_teams(w: World, pl: list, teams_of: dict, insts: dict) -> dict:
    """Rename shared prefixes by where the debater mostly competes.

    A tournament's region comes from the field's other institutions; the debater's is the most
    common among their tournaments, so one trip abroad doesn't flip them to the other society."""
    field = collections.defaultdict(collections.Counter)
    for i in pl:
        for e, k in zip(w.careers[i], insts[i]["at"], strict=True):
            if k in REGIONS and k not in REGIONAL_PREFIX:
                field[e[0]][REGIONS[k]] += 1
    region = {t: c.most_common(1)[0][0] for t, c in field.items()
              if c.most_common(1)[0][1] >= TOUR_REGION_SHARE * sum(c.values())}

    out = {}
    for i in pl:
        names = teams_of[i]
        heads = [None if named_campus(nm) else REGIONAL_PREFIX.get(nm.partition(" ")[0].lower())
                 for nm in names]
        if not any(heads):
            out[i] = names
            continue
        seen = collections.Counter(region[e[0]] for e in w.careers[i] if e[0] in region)
        home = seen.most_common(1)[0][0] if seen else None
        out[i] = [f"{to[home]} {nm.partition(' ')[2]}".strip() if to and home in to else nm
                  for nm, to in zip(names, heads, strict=True)]
    return out


def weighted_recent_speaks(speaks_desc: list) -> float | None:
    if not speaks_desc:
        return None
    remaining, total, wsum = 1.0, 0.0, 0.0
    for sc in speaks_desc:
        wt = remaining * 0.2
        total += wt * sc
        wsum += wt
        remaining -= wt
    return round(total / wsum, 2)


def build_board(w: World, n_players: int, hidden: set):
    pl = sorted(w.careers)
    teams_of = {i: [e[1] or "" for e in w.careers[i]] for i in pl}
    days_of = {}
    for i in pl:
        ds, last = [], 0
        for e in w.careers[i]:
            d0 = w.tours[e[0]]["d"]
            last = day_of(d0) if d0 else last
            ds.append(last)
        days_of[i] = ds
    insts = board.institutions(pl, teams_of, days_of)
    renamed = regional_teams(w, pl, teams_of, insts)
    if renamed != teams_of:
        insts = board.institutions(pl, renamed, days_of)

    board_rows, inst_at = [], []
    for i in range(n_players):
        car = w.careers.get(i) or []
        nr = wins = finals = breaks = obreaks = pts = ptsr = 0
        allsp = []
        for e in car:
            rm = w.tours[e[0]]["rounds"]
            elim = won = openc = False
            obd = None
            for r in e[3]:
                nr += 1
                meta = rm[r[0]] if r[0] < len(rm) else None
                if not meta:
                    continue
                if r[3] is not None:
                    allsp.append(r[3])
                if meta[1] == "P":
                    if 0 <= r[1] <= 3:
                        pts += r[1]
                        ptsr += 1
                else:
                    elim = True
                    isopen = (not meta[4]) or meta[4] == "Open"
                    if isopen:
                        openc = True
                        # advancing counts as reaching the next round, as in site/app.js
                        reach = meta[3] - 1 if meta[3] and r[1] == 10 else meta[3]
                        if reach is not None and (obd is None or reach < obd):
                            obd = reach
                        if meta[3] == 0 and r[1] == 10:
                            won = True
            if elim:
                breaks += 1
            if openc:
                obreaks += 1
            if won:
                wins += 1
            if obd == 0:
                finals += 1
        rec_sp = allsp[-30:]
        it = insts.get(i) or {}
        # insts is a run of affiliations over time; dropping one must not
        # leave its neighbours showing as a repeat.
        kept = (k for k, _n in (it.get("insts") or []) if k not in hidden)
        own = [k for k, _ in itertools.groupby(kept)]
        # "inst" is a display name; skip hidden ones by key, falling back to the latest real one
        shown = dict(it.get("insts") or [])
        primary = next((shown.get(k) for k in reversed(it.get("at") or [])
                        if k is not None and k not in hidden), None)
        board_rows.append([len(car), nr,
                           weighted_recent_speaks(list(reversed(rec_sp))),
                           round(pts / ptsr, 3) if ptsr else None,
                           wins, finals, breaks, obreaks,
                           primary, own,
                           (w.tours[car[0][0]]["d"] if car else None)])
        inst_at.append([None if k in hidden else k for k in (it.get("at") or [])]
                       if car else [])

    inames = {}
    for v in insts.values():
        for k, n in v["insts"]:
            if k not in hidden:
                inames[k] = n
    aka = {}
    for k, n in inames.items():
        alts = [a for a, full in board.INST_ALIAS.items()
                if full == n and a != n.lower()]
        if alts:
            aka[k] = sorted(alts)
    return board_rows, inst_at, inames, aka


def assemble(conn, inp: Inputs) -> World:
    w = World()
    for k in inp.order:
        w.pid.id(k)
    fixes = db.get_artifact(conn, "roster_fixes", {})
    with conn.cursor(name="payload_tabs") as cur:
        cur.itersize = 20
        cur.execute("SELECT payload FROM raw_tabs ORDER BY row_id")
        for (rec,) in cur:
            TabTournament(w, inp, apply_roster_fixes(rec, fixes)).assemble()
    add_recovered(w, inp)
    for i in w.careers:
        w.careers[i].sort(key=lambda e: w.tours[e[0]]["d"])
    return w


def drop_hidden(w: World, inp: Inputs) -> set:
    gone = {i for i, k in enumerate(w.pid.keys) if k in inp.hidden_players}
    for i in gone:
        w.careers.pop(i, None)
    for car in w.careers.values():
        for e in car:
            e[2] = [m for m in e[2] if m not in gone]
    return gone


def moved_ids(w: World, inp: Inputs) -> dict:
    """Retired id -> the id its profile was merged into, so old links follow the merge."""
    out = {}
    for i, k in enumerate(w.pid.keys):
        j = w.pid.of.get(inp.merges.get(k, k))
        if not w.careers.get(i) and j is not None and w.careers.get(j):
            out[str(i)] = j
    return out


def identities(conn):
    """The profiles, careers and institutions a build would publish, without needing the fits.

    Shaped like a payload's (data, rest), plus the profile keys, for automerge."""
    inp = load_inputs(conn)
    w = assemble(conn, inp)
    players, _ = build_players(w, inp, {}, {})
    drop_hidden(w, inp)
    board_rows, inst_at, inames, _ = build_board(w, len(players), inp.hidden_insts)
    data = {"players": players, "tournaments": w.tours, "board": board_rows, "instAt": inst_at,
            "instNames": inames, "instRegion": {k: REGIONS[k] for k in inames if k in REGIONS}}
    rest = {"careers": {str(i): w.careers[i] for i in sorted(w.careers)}, "keys": list(w.pid.keys)}
    return data, rest


def build(conn, base_tab, abl_tab, occs, texts, built_date, log=print):
    """Assemble the site payload; returns (data, rest, base rows, ablation rows, player id keys)."""
    inp = load_inputs(conn)
    rows_b = speaker_rows(base_tab, inp.display)
    rows_a = speaker_rows(abl_tab, inp.display)
    base = ranking_lookup(rows_b)
    abl = ranking_lookup(rows_a)
    bias_by_round, by_text = motion_bias_tables(abl_tab, occs, texts)

    w = assemble(conn, inp)
    players, aliases = build_players(w, inp, base, abl)

    cv, at = curve_tables(abl_tab, w.pid)
    attach_field_strength(w, at, log)
    attach_break_strength(w, at, log)
    tag_list = attach_tags(w.tours, inp.tagged)
    balance = build_balance(w, inp, bias_by_round, by_text, tag_list, log)
    neighbours, mids = build_neighbours(balance, inp.neighbors_raw)
    attach_expected_points(w, inp, by_text, at, log)
    jn, jc, jlink = build_judges(w, inp, at)
    for i in drop_hidden(w, inp):
        cv.pop(i, None)
    board_rows, inst_at, inames, aka = build_board(w, len(players), inp.hidden_insts)
    moved = moved_ids(w, inp)

    data = {"built": built_date,
            "epoch": "2010-01-01",
            "tournaments": w.tours,
            "players": players,
            "aliases": aliases,
            "moved": moved,
            "board": board_rows,
            "instAt": inst_at,
            "instNames": inames,
            "instAka": aka,
            "instRegion": {k: REGIONS[k] for k in inames if k in REGIONS},
            "sides": SIDES,
            "ongoing": inp.ongoing,
            "tags": tag_list,
            "jn": jn,
            "jlink": jlink,
            "depthLabel": {str(k): v for k, v in DEPTH_LABEL.items()}}
    rest = {"n_players": len(players),
            "careers": {str(i): w.careers[i] for i in sorted(w.careers)},
            "curves": {str(i): v for i, v in sorted(cv.items())},
            "balance": balance,
            "nbr": neighbours,
            "mids": mids,
            "jc": jc}
    log("tournaments %d  players %d  careers %d  curves %d"
        % (len(w.tours), len(players), len(w.careers), len(cv)))
    return data, rest, rows_b, rows_a, list(w.pid.keys)


def store(conn, data, rest, built_at, ids):
    """Upsert gzip and brotli bodies; the Go server picks by Accept-Encoding."""
    raws = [(name, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            for name, obj in (("data", data), ("rest", rest))]
    codecs = (("gz", lambda r: gzip.compress(r, 9, mtime=0)),
              ("br", lambda r: brotli.compress(r, quality=BROTLI_QUALITY)))
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [(name, enc, pool.submit(fn, raw)) for name, raw in raws for enc, fn in codecs]
        bodies = [(name, enc, job.result()) for name, enc, job in jobs]
    with conn.cursor() as cur:
        for name, encoding, body in bodies:
            cur.execute(
                "INSERT INTO payloads (name, encoding, built_at, body) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (name, encoding) DO UPDATE "
                "SET built_at = EXCLUDED.built_at, body = EXCLUDED.body",
                (name, encoding, built_at, body))
    conn.commit()
    # only once published: an unpublished build's ids must not be handed out
    db.set_artifact(conn, PLAYER_IDS, ids)
    return len(bodies)
