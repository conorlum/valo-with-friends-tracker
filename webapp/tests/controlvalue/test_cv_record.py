"""The round record and its codec (W2)."""
import numpy as np

from app.coach import areas
from app.controlvalue import record as rec
from app.controlvalue.record import CellAreas, build_record, cell_areas, cell_mask, decode, encode
from app.replays import format as fmt

SIDES = {"A": "defense", "B": "attack"}


def _areas3():
    leaf = np.array([0] * 10 + [1] * 10 + [2] * 10)
    names = ["X", "Y", "Z"]
    members = {n: np.arange(10 * i, 10 * i + 10) for i, n in enumerate(names)}
    return CellAreas(leaf, names, members, True, "abc")


def _round(t_decided=12.0, t_end=12.0, winner="attack", walk=None, plant=None, ca=None):
    times = [float(t) for t in range(13)]
    frames = np.zeros((13, 30), dtype=np.uint8)
    frames[:, 0:10] = 3   # A active: X is A's
    frames[:, 10:20] = 6  # B active: Y is B's
    frames[:, 20:30] = 8  # Z contested throughout
    unk = np.zeros((13, 30), dtype=bool)
    return build_record(
        frames=frames, unknown_a=unk, unknown_b=unk, times=times,
        walk=list(range(30)) if walk is None else walk, t_decided=t_decided, t_end=t_end,
        group_side=SIDES, cell_areas=ca or _areas3(),
        alive_steps=[[0, 5, 5], [3, 5, 4], [5, 4, 4], [8, 3, 4], [10, 2, 4]],
        attack_team="team-2", plant=plant, winner_side=winner,
        side_players={"attack": [1, 2], "defense": [3, 4]},
    )


def test_synthetic_round_hand_values():
    r = _round()
    assert r["v"] == rec.RULES_VERSION == 1
    assert r["grid_cells"] == 16384
    assert [w["key"] for w in r["windows"]] == ["pre:0", "pre:1"]
    w0, w1 = r["windows"]
    assert w0["label"] == "0-5 s" and (w0["start"], w0["end"]) == (0.0, 5.0)
    # step at t=3 is the last before 5; attackers are team-2
    assert w0["alive"] == [4, 5]
    # step at exactly t=10 is not used for the window ending at 10
    assert w1["alive"] == [4, 3]
    assert w0["areas"] == {"X": "defense", "Y": "attack", "Z": None}
    assert cell_mask(r, "pre:0", "defense")[:10].all()
    assert cell_mask(r, "pre:0", "defense").sum() == 10
    assert cell_mask(r, "pre:0", "attack")[10:20].all()
    assert cell_mask(r, "pre:0", "attack").sum() == 10
    assert cell_mask(r, "pre:0", "contested")[20:30].all()
    assert r["contests"]["Z"] == [[0.0, None, None, None]]
    assert r["contests"]["X"] == []
    assert r["area_cells"] == {"X": 10, "Y": 10, "Z": 10}
    assert r["areas"] == ["X", "Y", "Z"]
    assert r["players"] == {"attack": [1, 2], "defense": [3, 4]}
    assert r["winner"] == "attack" and r["plant"] is None


def test_windows_store_the_areas_that_were_contested_d12():
    r = _round()
    assert [w["contested_areas"] for w in r["windows"]] == [["Z"], ["Z"]]       # Z is contested; X and Y are held
    assert decode(None, encode(r)[1])["windows"][0]["contested_areas"] == ["Z"]   # usage reads this part


def _round_with_z(z_states):
    times = [float(t) for t in range(13)]
    frames = np.zeros((13, 30), dtype=np.uint8)
    frames[:, 0:10] = 3
    frames[:, 10:20] = 6
    frames[:, 20:30] = np.array(z_states, dtype=np.uint8)[:, None]
    unk = np.zeros((13, 30), dtype=bool)
    return build_record(
        frames=frames, unknown_a=unk, unknown_b=unk, times=times, walk=list(range(30)), t_decided=12.0, t_end=12.0,
        group_side=SIDES, cell_areas=_areas3(), alive_steps=[[0, 5, 5]], attack_team="team-2", plant=None,
        winner_side="attack", side_players={"attack": [1], "defense": [2]})


def test_an_area_nobody_claimed_is_not_contested():
    r = _round_with_z([0] * 13)                      # state 0 everywhere in Z: no one is on it
    assert [w["areas"]["Z"] for w in r["windows"]] == [None, None]
    assert [w["contested_areas"] for w in r["windows"]] == [[], []]


def test_an_area_one_side_holds_is_not_contested():
    r = _round_with_z([3] * 13)                      # A holds Z: claimed, and one side is at 100%
    assert [w["contested_areas"] for w in r["windows"]] == [[], []]


def test_contested_at_any_tick_in_force_counts_for_that_window_only():
    states = [3] * 13
    states[6] = states[7] = 8                         # contested at 6 s and 7 s: inside window 5-10 s only
    r = _round_with_z(states)
    assert [w["contested_areas"] for w in r["windows"]] == [[], ["Z"]]


def test_round_trip_and_grid_positions():
    r = _round(walk=[5, 130, 9000] + list(range(20, 47)))  # 30 walk entries
    # walk index 1 -> grid cell 130 held by A (defense): frames column 1 is state 3
    mask = cell_mask(r, "pre:0", "defense")
    assert mask.shape == (16384,)
    assert mask[130] and mask[5] and mask.sum() == 10
    assert not mask[0] and not mask[131]
    cells_b, states_b = encode(r)
    assert decode(cells_b, states_b) == r
    assert isinstance(cells_b, bytes) and isinstance(states_b, bytes)


def test_single_held_cell_at_grid_position():
    times = [float(t) for t in range(6)]
    frames = np.zeros((6, 3), dtype=np.uint8)
    frames[:, 1] = 3
    unk = np.zeros((6, 3), dtype=bool)
    ca = CellAreas(np.array([0, 0, 0]), ["X"], {"X": np.arange(3)}, True, "h")
    r = build_record(
        frames=frames, unknown_a=unk, unknown_b=unk, times=times, walk=[5, 130, 9000],
        t_decided=5.0, t_end=5.0, group_side=SIDES, cell_areas=ca,
        alive_steps=[[0, 5, 5]], attack_team="team-1", plant=None, winner_side=None,
        side_players={"attack": [], "defense": []},
    )
    m = cell_mask(r, "pre:0", "defense")
    assert m[130] and m.sum() == 1
    assert cell_mask(r, "pre:0", "attack").sum() == 0
    assert decode(*encode(r)) == r


def test_decode_without_cells():
    r = _round()
    cells_b, states_b = encode(r)
    d = decode(None, states_b)
    assert "walk" not in d
    assert all("cells" not in w for w in d["windows"])
    assert d["windows"][0]["alive"] == [4, 5]
    assert d["windows"][0]["areas"]["X"] == "defense"
    assert d["contests"]["Z"] == [[0.0, None, None, None]]


def test_winner_none():
    r = _round(winner=None)
    assert r["winner"] is None
    cells_b, states_b = encode(r)
    assert decode(cells_b, states_b)["winner"] is None


def test_t_decided_none_falls_back_to_t_end():
    r = _round(t_decided=None, t_end=7.0)
    assert [w["key"] for w in r["windows"]] == ["pre:0"]
    r2 = _round(t_decided=None, t_end=12.0)
    assert [w["key"] for w in r2["windows"]] == ["pre:0", "pre:1"]


def test_cell_areas_nearest_callout_and_hash():
    table = {"Fake": [
        {"name": "Left", "super": "A", "u": 0.0, "v": 0.0},
        {"name": "Right", "super": "B", "u": fmt.UV_SCALE, "v": 0.0},
    ]}
    ca = cell_areas("Fake", [0, 127], table=table)
    assert ca.names == ["Left", "Right"]
    assert [ca.names[i] for i in ca.leaf] == ["Left", "Right"]
    assert ca.approximate is True
    assert list(ca.members["Left"]) == [0] and list(ca.members["Right"]) == [1]
    table2 = {"Fake": [dict(table["Fake"][0], u=0.01), table["Fake"][1]]}
    assert cell_areas("Fake", [0, 127], table=table2).areas_hash != ca.areas_hash
    assert len(ca.areas_hash) == 16


def test_cell_areas_painted_ancestors():
    cells = tuple(2 if c == 5 else 1 for c in range(16384))
    painted = areas.Painted(
        names={1: {"id": 1, "name": "Site"}, 2: {"id": 2, "name": "Alley", "parent": 1}},
        cells=cells, cell_runs=(), bands={}, paths={}, raw=b"raw-bytes",
        ancestors={1: frozenset({1}), 2: frozenset({1, 2})},
    )
    ca = cell_areas("Fake", [5, 6], painted=painted)
    assert ca.approximate is False
    assert ca.names == ["Alley", "Site"]
    assert [ca.names[i] for i in ca.leaf] == ["Alley", "Site"]
    assert list(ca.members["Site"]) == [0, 1] and list(ca.members["Alley"]) == [0]
    import hashlib
    assert ca.areas_hash == hashlib.sha256(b"raw-bytes").hexdigest()[:16]
