"""app.openings.cells: the one place person and team cells are built (pure)."""
import json

from app.openings import cells, model


def row(replay=1, n=1, slot=0, match=1, side="attack", group="A", won=True, rtype="FULL_BUY", opener="A",
        player=1, impact=1.0, margin=None, duel=None, contact=10.0, casts=1, asset="Ascent", uuid=None):
    return {"replay_id": replay, "round_number": n, "slot": slot, "match_id": match, "match_player_id": slot,
            "asset_key": asset, "side": side, "team_group": group, "team_won": won, "round_type": rtype,
            "opener": opener, "entered_at": 2.0, "contact_t": contact, "contact_kind": "damage",
            "first_duel": duel, "util_casts": casts, "control_margin": margin, "control_fp": None,
            "recipe": "r", "linked_at": None, "stamp": "s", "player_id": player, "impact": impact,
            "replay_uuid": uuid or f"uuid-{replay}"}


def person_rows(count, matches, side="attack", openers=("A", "B"), asset="Ascent", start=0):
    out = []
    for i in range(count):
        m = i % matches
        out.append(row(replay=start + m, n=i // matches + 1, match=start + m, side=side, opener=openers[i % 2],
                       won=i % 3 != 0, asset=asset, duel="kill" if i % 2 else "death"))
    return out


def test_side_switch_and_previous_loss_give_context():
    rows = [row(n=12, side="attack", won=False, opener="A"), row(n=13, side="defense", opener="B"),
            row(n=11, side="attack", won=False, opener="B"), row(n=14, side="defense", won=True, opener="A")]
    by_n = {r["round_number"]: r for r in cells.with_context(rows)}
    assert (by_n[13]["prev"], by_n[13]["last"]) == ("?", "?")
    assert (by_n[12]["prev"], by_n[12]["last"]) == ("lost", "B")
    assert (by_n[14]["prev"], by_n[14]["last"]) == ("won", "B")
    assert by_n[11]["prev"] == "?"


def test_a_missing_previous_round_is_unknown():
    [r] = cells.with_context([row(n=5)])
    assert (r["prev"], r["last"]) == ("?", "?")


def test_rows_without_an_opener_are_dropped():
    assert [r["round_number"] for r in cells.with_context([row(n=1, opener=None), row(n=2)])] == [2]


def test_thirty_rounds_over_four_matches_is_eligible_with_figures():
    [cell] = cells.person_cells(person_rows(30, 4))
    assert cell["eligible"] is True and cell["rounds"] == 30 and cell["matches"] == 4
    assert cell["asset_key"] == "Ascent" and cell["side"] == "attack"
    for key in ("b_top1", "b_lo", "b_hi", "a_top1", "b_top2", "b_logloss", "b_brier", "entropy_bits",
                "median_contact_t", "median_util_casts", "matters"):
        assert key in cell, key
    assert set(cell["matters"]) == {"usual", "called"}
    assert set(cell["matters"]["usual"]) == {"win", "duel", "impact"}


def test_twenty_nine_rounds_has_no_figures():
    [cell] = cells.person_cells(person_rows(29, 4))
    assert cell["eligible"] is False and cell["rounds"] == 29
    assert "b_top1" not in cell and "matters" not in cell and "entropy_bits" not in cell
    assert cell["openers"]


def test_thirty_rounds_in_three_matches_is_not_eligible():
    [cell] = cells.person_cells(person_rows(30, 3))
    assert cell["eligible"] is False


def test_openers_list_top_four_with_round_links():
    rows = person_rows(12, 2)
    cell = cells.person_cells(rows)[0]
    first = cell["openers"][0]
    assert set(first) == {"label", "share", "n", "links"} and len(first["links"]) <= 3
    assert all(link.startswith("/replays/uuid-") and "?round=" in link for link in first["links"])
    assert len(cell["openers"]) <= 4 and abs(sum(o["share"] for o in cell["openers"]) - 1) < 1e-9


def test_cells_are_split_by_layout_and_side_and_sorted_by_rounds():
    rows = person_rows(5, 2, side="attack") + person_rows(8, 2, side="defense", start=10) \
        + person_rows(3, 2, asset="Ascent_13_8", start=20)
    out = cells.person_cells(rows)
    assert [(c["asset_key"], c["side"], c["rounds"]) for c in out] == [
        ("Ascent", "defense", 8), ("Ascent", "attack", 5), ("Ascent_13_8", "attack", 3)]


def test_lomo_is_called_per_cell_with_only_that_cells_records(monkeypatch):
    seen = []
    real = model.lomo

    def recorder(records, *a, **k):
        records = list(records)
        seen.append(records)
        return real(records, *a, **k)

    monkeypatch.setattr(model, "lomo", recorder)
    rows = person_rows(30, 4, side="attack", openers=("A", "B")) \
        + person_rows(30, 4, side="defense", openers=("C", "D"), start=10)
    cells.person_cells(rows)
    assert len(seen) == 2
    label_sets = sorted(sorted({r["label"] for r in call}) for call in seen)
    assert label_sets == [["A", "B"], ["C", "D"]]
    assert all(len(call) == 30 for call in seen)


def team_rows(replays=4, rounds=8, openers=("A", "A", "A", "B", "B"), viewer=1, margin=None, won=True):
    out = []
    for rep in range(replays):
        for n in range(1, rounds + 1):
            for slot in range(5):
                out.append(row(replay=rep, n=n, slot=slot, match=rep, opener=openers[slot], player=viewer + slot,
                               margin=margin(rep, n) if callable(margin) else margin,
                               won=won(rep, n) if callable(won) else won, duel="kill" if slot % 2 else "death"))
    return out


def test_team_defaults_count_and_four_row_rounds_are_skipped():
    rows = team_rows(replays=1, rounds=3)
    rows = [r for r in rows if not (r["round_number"] == 2 and r["slot"] == 4)]
    [cell] = cells.team_cells(rows, {1}, {1, 2})
    assert cell["rounds"] == 2
    assert cell["defaults"] == [{"label": "3A 2B", "n": 2}]
    assert cell["eligible"] is False and "b_top1" not in cell


def test_team_cells_never_carry_a_player_id():
    rows = team_rows(viewer=98765)
    out = cells.team_cells(rows, {98765}, {98765, 98766})
    text = json.dumps(out)
    for pid in range(98765, 98770):
        assert str(pid) not in text
    assert out[0]["eligible"] is True


def test_an_eligible_team_cell_has_figures_and_friend_counts():
    out = cells.team_cells(team_rows(), {1}, {1, 2})
    [cell] = out
    assert cell["eligible"] is True and cell["rounds"] == 32 and cell["matches"] == 4
    for key in ("b_top1", "b_lo", "b_hi", "friends_called", "friends_predicted", "called_per_round",
                "ahead_share", "ahead", "behind", "repeat_share"):
        assert key in cell, key
    assert cell["friends_predicted"] == 64 and cell["friends_called"] <= 64


def test_ahead_early_share_ignores_none_margins():
    margin = lambda rep, n: None if n <= 4 else (0.3 if n % 2 else -0.3)  # noqa: E731
    [cell] = cells.team_cells(team_rows(margin=margin, won=lambda rep, n: n % 2 == 1), {1}, {1})
    assert cell["ahead_share"] == 0.5
    assert cell["ahead"]["n"] == 8 and cell["behind"]["n"] == 8
    assert cell["ahead"]["rate"] == 1.0 and cell["behind"]["rate"] == 0.0


def test_no_margins_gives_no_ahead_figures():
    [cell] = cells.team_cells(team_rows(), {1}, {1})
    assert cell["ahead_share"] is None and cell["ahead"] is None and cell["behind"] is None


def test_other_peoples_rounds_are_not_the_viewers():
    rows = team_rows(viewer=1)
    assert cells.team_cells(rows, {999}, {999}) == []
