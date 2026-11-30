import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TypeVar
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal, get_db
from app.models import AccountGroupMember, MatchPlayer, Player
from app.models.replay import Replay
from app.replays import layouts
from app.moments import constants as mc
from app.services import coach as coach_service
from app.services import aim_stats, postplant_page, postplant_stats, site_health, util_model
from app.services.account_groups import (
    get_cached_group_views,
    group_fingerprint,
    list_group_members,
    store_group_views,
)
from app.services.auth import SESSION_KEY
from app.services.economy_graphs import (
    build_loadout_win_scatter_from_aggregates,
    build_pistol_match_stats_from_aggregates,
    build_pistol_stats_from_aggregates,
    build_tier_matrix_from_aggregates,
)
from app.services.fight_ev import PAGE_BOOTSTRAP_DRAWS, serialize_fight_ev_views
from app.services.friends import get_current_player_and_friendship
from app.services.map_streaks import compute_map_streaks
from app.services.match_streaks import compute_form, form_entry
from app.services.agent_roles import ROLES, filter_agents, filter_label, parse_filter, rank_agents
from app.services.player_data import RECENT_MATCH_LIMIT, one_row_per_match, played_agent_counts
from app.services.player_graphs import build_state_diagrams_from_aggregates, top_kill_order_state_deltas
from app.services.player_view_cache import (
    CachedPlayerViews,
    cache_scope_key,
    get_cached_views,
    store_player_views,
)
from app.services.player_views import PlayerViews, compute_player_views
from app.services.players import get_player_and_cached_views, get_player_or_404, list_players
from app.services.recent_match_rows import build_recent_match_rows, recent_form_entries
from app.services.request_trace import get_current_trace, log_trace, span, start_trace, submit_traced
from app.templates import match_label, templates

router = APIRouter(prefix="/players", tags=["players"])

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def _run_in_own_session(fn, *args, _trace_phase: str | None = None, **kwargs):
    """Runs `fn(session, *args, **kwargs)` on a fresh session/connection of its
    own. What this backs today -- map streaks, the write-through after a
    cache miss -- doesn't share any mutable state with the request session,
    so giving each its own connection lets it go out over the wire
    independently instead of paying round-trip latency to the DB serially --
    on a latency-heavy connection (e.g. Neon from a dev machine) that adds up
    fast. (Profile and econ used to run through here too, each as their own
    independent query thread -- Step 2, docs/player_page_render_speed.txt,
    retired both: they're now either read straight off the cache or produced
    by compute_player_views's single shared load, on the request thread.)

    `_trace_phase`, if given, wraps the call in a Step 0 instrumentation span
    tagged with that phase (see app.services.request_trace) -- purely
    diagnostic, changes no behavior."""

    def _call():
        session = SessionLocal()
        try:
            return fn(session, *args, **kwargs)
        finally:
            session.close()

    if _trace_phase is None:
        return _call()
    with span(f"executor:{fn.__name__}", phase=_trace_phase):
        return _call()


@dataclass(frozen=True)
class _AccountView:
    """Which accounts a player page shows. `group` is set only for the
    combined "All accounts" view of a group of two or more."""
    members: list[AccountGroupMember]
    group: tuple[int, frozenset[int], str] | None = None   # (group_id, player_ids, fingerprint)

    @property
    def player_ids(self) -> frozenset[int] | None:
        return self.group[1] if self.group else None

    @property
    def query(self) -> str:
        """Appended to the page's own fragment URLs so they show the same accounts."""
        return "?accounts=all" if self.group else ""


def _account_view(db: Session, player: Player, accounts: str | None) -> _AccountView:
    if settings.demo_mode:   # accounts are never grouped on the demo
        return _AccountView([])
    members = list_group_members(db, player.id)
    if accounts != "all" or len(members) < 2:
        return _AccountView(members)
    player_ids = frozenset(m.player_id for m in members)
    return _AccountView(members, (members[0].group_id, player_ids, group_fingerprint(db, player_ids)))


@dataclass(frozen=True)
class _FilterView:
    """The role/agent filter a player page was asked for. `key` is "" for no
    filter (or a key that is not a role or a played agent); `agents` is None
    then. `counts` are the played-agent rows, `matches` how many of them the
    filter keeps; `empty` means it keeps none (nothing is computed)."""
    key: str = ""
    agents: frozenset[str] | None = None
    counts: tuple = ()
    matches: int = 0
    empty: bool = False


def _player_and_cached_views(
    db: Session, display_name: str, scope: str, accounts: str | None, filter: str | None = None
) -> tuple[Player, CachedPlayerViews | None, _AccountView, _FilterView]:
    """The player, its cached page for `scope`, which accounts it shows and the
    filter. The usual (single-account, unfiltered) path keeps its one merged
    lookup; only the combined view asks for the group's cache row instead."""
    if not filter:
        if accounts != "all":
            player, cached = get_player_and_cached_views(db, display_name, scope)
            view = _account_view(db, player, None)
        else:
            player = get_player_or_404(db, display_name)
            view = _account_view(db, player, accounts)
            cached = _read_cached(db, player, scope, view, "")
        # Only the page itself shows the dropdown; the career fragment skips its counts.
        counts = tuple(played_agent_counts(db, player.id, view.player_ids)) if scope == "recent" else ()
        return player, cached, view, _FilterView(counts=counts)

    player = get_player_or_404(db, display_name)
    view = _account_view(db, player, accounts)
    counts = tuple(played_agent_counts(db, player.id, view.player_ids))
    played = [agent for agent, _, _ in counts]
    key = parse_filter(filter, played)
    if not key:
        return player, _read_cached(db, player, scope, view, ""), view, _FilterView(counts=counts)
    agents = filter_agents(key, played)
    matches = sum(n for agent, n, _ in counts if agent in agents)
    fview = _FilterView(key, agents, counts, matches, empty=not agents or matches == 0)
    if fview.empty:
        return player, None, view, fview
    return player, _read_cached(db, player, scope, view, key), view, fview


def _read_cached(db: Session, player: Player, scope: str, view: _AccountView, key: str):
    if view.group is None:
        return get_cached_views(db, player, scope, key)
    group_id, _, fingerprint = view.group
    return get_cached_group_views(db, group_id, scope, fingerprint, player, key=key)


def _filter_context(fview: _FilterView, view: _AccountView) -> dict:
    options = [("", "All agents")]
    options += [(f"role:{role}", filter_label(f"role:{role}")) for role in ROLES]
    count_of = {agent: n for agent, n, _ in fview.counts}
    options += [(f"agent:{a}", f"{a} ({count_of[a]})") for a in rank_agents(list(fview.counts))]
    pairs = ([("accounts", "all")] if view.group else []) + ([("filter", fview.key)] if fview.key else [])
    return {
        "filter_key": fview.key,
        "filter_label": filter_label(fview.key) if fview.key else "",
        "filter_options": options,
        "filter_matches": fview.matches,
        "filter_empty": fview.empty,
        "view_query": "?" + urlencode(pairs) if pairs else "",
    }


def _account_context(view: _AccountView) -> dict:
    return {
        "account_members": view.members if len(view.members) > 1 else [],
        "accounts_combined": view.group is not None,
        "accounts_query": view.query,
    }


def _build_profile_context(
    db: Session, player: Player, match_limit: int | None, scope: str, *,
    cached: CachedPlayerViews | None, include_map_streaks: bool = False,
    extra_work: Callable[[], _T] | None = None,
    account_view: _AccountView | None = None,
    filter_view: _FilterView | None = None,
) -> tuple[dict, _T | None]:
    """Builds the profile-page context. `cached` is the ALREADY-FETCHED cache
    result (Step 1 merges its lookup with the player lookup one level up, in
    the router -- see get_player_and_cached_views) rather than queried here.

    Since Step 2, `cached` (or, on a miss, `compute_player_views`) supplies
    the profile and econ aggregates too -- threads A (get_player_profile) and
    B (player_econ_samples) are GONE from this function entirely, on both the
    hit and the miss path. The ONLY worker this executor ever fans out to now
    is map_streaks (Step 4 territory); Step 2's own invariant is to narrow
    this fan-out, not add to it.

    `extra_work`, if given, runs on the REQUEST thread but INSIDE the
    ThreadPoolExecutor `with` block below -- i.e. concurrently with the
    submitted future(s), the same way the live-compute branch already
    overlaps them on a cache miss. This is how Step 1(b)'s auth/friendship
    lookup gets run "off the critical path" without widening the executor's
    own fan-out or handing the request Session to another thread.

    `account_view`, if it is a group's combined view, builds the page from
    every one of the group's accounts and writes through to the group's
    cache instead of the player's."""
    trace = get_current_trace()
    if trace is not None:
        trace.tags["scope"] = scope
        trace.tags["cache_hit"] = cached is not None
    computed: PlayerViews | None = None
    group = account_view.group if account_view is not None else None
    player_ids = group[1] if group else None
    filter_view = filter_view or _FilterView()
    empty = filter_view.empty

    with ThreadPoolExecutor(max_workers=1) as executor:
        map_streaks_future = (
            submit_traced(
                executor, _run_in_own_session, compute_map_streaks, player.id, player_ids,
                _trace_phase="executor:map_streaks",
            )
            if include_map_streaks else None
        )

        if empty:
            pass   # the filter keeps no match: nothing to read or compute
        elif cached is not None:
            round_win_graph = cached.round_win_graph
            kill_order_graph = cached.kill_order_graph
            fight_ev_data = cached.fight_ev_data
            profile = cached.profile
            econ_tier_matrix = cached.econ_tier_matrix
            econ_pistol_stats = cached.econ_pistol_stats
            econ_loadout_scatter = cached.econ_loadout_scatter
            pistol_match_stats = cached.pistol_match_stats
        else:
            # Cache miss: full live compute on this thread, overlapped with
            # the future(s) above. Tagged as an "executor:" phase (even
            # though it runs on the request thread, not a submitted task)
            # because it genuinely overlaps the fan-out above and must be
            # counted in the same max() as the other concurrent chains, not
            # added serially.
            with span("live_compute", phase="executor:main_thread_live_compute"):
                computed = compute_player_views(
                    db, player, match_limit, PAGE_BOOTSTRAP_DRAWS, player_ids=player_ids,
                    agents=filter_view.agents,
                )
                round_win_graph, kill_order_graph = build_state_diagrams_from_aggregates(
                    computed.win_stats, computed.kill_order_weights
                )
                fight_ev_data = serialize_fight_ev_views(computed.fight_ev)
                profile = computed.profile
                econ_tier_matrix = build_tier_matrix_from_aggregates(computed.econ_aggregates["tier_pairs"])
                econ_pistol_stats = build_pistol_stats_from_aggregates(computed.econ_aggregates["pistol"])
                econ_loadout_scatter = build_loadout_win_scatter_from_aggregates(
                    computed.econ_aggregates["loadout_buckets"]
                )
                pistol_match_stats = build_pistol_match_stats_from_aggregates(computed.pistol_match_stats)

        extra_result: _T | None = None
        if extra_work is not None:
            with span("auth_and_friends", phase="executor:auth_friends"):
                extra_result = extra_work()

        map_streaks = map_streaks_future.result() if map_streaks_future is not None else None

    if computed is not None:
        # Opportunistic write-through on its OWN session: committing the
        # request session here would expire `player` and every other ORM
        # object the caller still uses. Failure is non-fatal.
        try:
            if group:
                _run_in_own_session(
                    store_group_views, group[0], scope, group[2], computed, filter_view.key,
                    _trace_phase="post_executor_writethrough",
                )
            else:
                _run_in_own_session(
                    store_player_views, player.id, {cache_scope_key(scope, filter_view.key): computed},
                    _trace_phase="post_executor_writethrough",
                )
        except Exception:
            logger.exception("Cache write-through failed for player %s (%s)", player.id, scope)
            site_health.count("cache_fallback", "player_page:write_through", player.id)

    if empty:
        context = {"page_player": player, "scope": scope, **_filter_context(filter_view, account_view or _AccountView([]))}
        if include_map_streaks:
            context["map_streaks"] = map_streaks
        if account_view is not None:
            context.update(_account_context(account_view))
        return context, extra_result

    recent_first_matches = list(reversed(profile.matches))
    chart_data = {
        "labels": [match_label(m.match) for m in recent_first_matches],
        "kill_impact": [m.average_kill_impact for m in recent_first_matches],
        "death_impact": [m.average_death_impact for m in recent_first_matches],
        "avg_impact": profile.overall_average_impact,
    }
    highlights_chart_data = {
        "labels": ["Econ", "Clutch / High-Impact", "Post-Plant"],
        "kill": [profile.avg_econ_kill, profile.avg_clutch_kill, profile.avg_post_plant_kill],
        "death": [profile.avg_econ_death, profile.avg_clutch_death, profile.avg_post_plant_death],
    }
    map_chart_data = {
        "labels": [s.key for s in profile.map_stats],
        "kill_impact": [s.average_kill_impact for s in profile.map_stats],
        "death_impact": [s.average_death_impact for s in profile.map_stats],
    }
    top_kill_differentials, top_death_differentials = top_kill_order_state_deltas(kill_order_graph)

    context = {
        "profile": profile,
        "chart_data": chart_data,
        "highlights_chart_data": highlights_chart_data,
        "map_chart_data": map_chart_data,
        "round_win_graph": round_win_graph,
        "kill_order_graph": kill_order_graph,
        "top_kill_differentials": top_kill_differentials,
        "top_death_differentials": top_death_differentials,
        "econ_tier_matrix": econ_tier_matrix,
        "econ_pistol_stats": econ_pistol_stats,
        "econ_loadout_scatter": econ_loadout_scatter,
        "pistol_match_stats": pistol_match_stats,
        "fight_ev_data": fight_ev_data,
        "scope": scope,
        "page_player": player,
        **_filter_context(filter_view, account_view or _AccountView([])),
        "form": compute_form([form_entry(m.match, m.team, m.win) for m in profile.matches]),
    }
    if include_map_streaks:
        context["map_streaks"] = map_streaks
    if account_view is not None:
        context.update(_account_context(account_view))
    return context, extra_result


def _has_coach_trends(db: Session, player_id: int) -> bool:
    try:
        return bool(coach_service.has_trend_report(db, player_id))
    except Exception:
        db.rollback()
        return False  # a missing table or a DB error never costs the page


@router.get("")
def player_list(request: Request, db: Session = Depends(get_db)):
    players = list_players(db)
    return templates.TemplateResponse(request, "players/list.html", {"players": players})


@router.get("/{display_name}")
def player_detail(
    request: Request, display_name: str, accounts: str | None = None, filter: str | None = None,
    db: Session = Depends(get_db),
):
    trace = start_trace(f"players.detail:{display_name}", endpoint="detail")
    try:
        with span("player_lookup", phase="pre_executor"):
            player, cached, account_view, filter_view = _player_and_cached_views(
                db, display_name, "recent", accounts, filter
            )

        session_player_id = request.session.get(SESSION_KEY)

        has_trends: dict[str, bool] = {}

        def _auth_and_friends():
            result = get_current_player_and_friendship(db, session_player_id, player.id)
            has_trends["value"] = _has_coach_trends(db, player.id)   # overlaps the executor's work
            return result

        # Map streaks aren't scoped by match_limit (their own windowing logic already
        # bounds itself to the current pool era) and aren't part of the recent/career
        # toggle -- computed here (rather than always in the shared context builder)
        # so the career fragment endpoint below doesn't redundantly recompute it.
        # _auth_and_friends is passed in (rather than run after context = ... returns)
        # so it executes ON the request thread but INSIDE _build_profile_context's
        # ThreadPoolExecutor block -- concurrently with the submitted futures,
        # off the critical path, per Step 1(b).
        context, (current_player, is_friend) = _build_profile_context(
            db, player, match_limit=RECENT_MATCH_LIMIT, scope="recent",
            cached=cached, include_map_streaks=True, extra_work=_auth_and_friends,
            account_view=account_view, filter_view=filter_view,
        )
        context["is_own_profile"] = current_player is not None and current_player.id == player.id
        context["is_friend"] = is_friend
        context["is_own_account"] = current_player is not None and any(
            m.player_id == current_player.id for m in account_view.members
        )
        if "value" not in has_trends:   # the extra work did not run: ask here instead
            has_trends["value"] = _has_coach_trends(db, player.id)
        context["has_coach_trends"] = has_trends["value"]

        with span("template_render", phase="render"):
            response = templates.TemplateResponse(request, "players/detail.html", context)
        return response
    finally:
        log_trace(trace)


@router.get("/{display_name}/recent-matches")
def player_recent_matches_fragment(
    request: Request, display_name: str, accounts: str | None = None, filter: str | None = None,
    db: Session = Depends(get_db),
):
    """The Form card's recent-match rows, loaded after the page itself (via
    htmx) since the badges need per-round data the page cache doesn't hold.
    `filter` ("role:<role>" or "agent:<Name>") limits them to those agents; a
    key that is not a role or an agent the player has played is ignored."""
    player = get_player_or_404(db, display_name)
    player_ids = _account_view(db, player, accounts).player_ids if accounts == "all" else None
    agents = None
    if filter:
        agents_played = [agent for agent, _, _ in played_agent_counts(db, player.id, player_ids)]
        key = parse_filter(filter, agents_played)
        agents = filter_agents(key, agents_played) if key else None
    entries = recent_form_entries(db, player.id, player_ids=player_ids, agents=agents)
    rows = build_recent_match_rows(db, player.id, entries, player_ids=player_ids, agents=agents)
    return templates.TemplateResponse(request, "_recent_match_rows.html", {"recent_rows": rows})


POSTPLANT_SIDE_NAMES = {"attack": "Hold", "defense": "Retake"}
POSTPLANT_NOTE = (
    "Where this player stands after the spike goes down, from replays. Signed figures are points of round-win "
    "chance per post-plant; n is the number of post-plants behind each figure."
)
POSTPLANT_NO_BLOCKS_NOTE = (
    "No map and site has {n} post-plants yet, so none is listed; each one needs {n} to show."
)


def _postplant_player_slots(db: Session, player: Player, player_ids, agents) -> dict:
    """{match id: player id} for the matches the section covers: one row per match for a combined view (the
    lowest player id's, chosen before the agent filter, as player_data does), then the agent filter."""
    if agents is not None and not agents:
        return {}
    query = db.query(MatchPlayer.match_id, MatchPlayer.player_id)
    if player_ids:
        query = query.filter(MatchPlayer.player_id.in_(player_ids), one_row_per_match(player_ids))
    else:
        query = query.filter(MatchPlayer.player_id == player.id)
    if agents is not None:
        query = query.filter(MatchPlayer.agent.in_(agents))
    return {match_id: player_id for match_id, player_id in query.all()}


def _postplant_sections(db: Session, player: Player, player_ids, agents) -> list[dict]:
    """The sides the player is eligible on (D6), each with its blocks beside the Everyone rows of the same
    layout, site and side (from the cached map tables), and the sentence."""
    chosen = _postplant_player_slots(db, player, player_ids, agents)
    if not chosen:
        return []
    replay_ids_by_key: dict[str, set[int]] = {}
    for replay_id, map_name, branch in (db.query(Replay.id, Replay.map_name, Replay.game_branch)
                                        .filter(Replay.match_id.in_(list(chosen))).all()):
        selection = layouts.layout_for(map_name, branch)
        if selection.state == "ok":
            replay_ids_by_key.setdefault(selection.layout.asset_key, set()).add(replay_id)
    rounds, slots = [], {}
    for asset_key, replay_ids in sorted(replay_ids_by_key.items()):
        for r in postplant_page.read_rounds(db, asset_key, replay_ids=replay_ids):
            slot = next((s for s, pid in r.slot_players.items() if pid is not None and chosen.get(r.match_id) == pid),
                        None)
            if slot is not None:
                rounds.append(r)
                slots[r.replay_uuid, r.round_number] = slot
    sections = []
    tables: dict[tuple, dict] = {}         # one Everyone table per (asset key, site, side) per request
    prints: dict[str, str] = {}            # one fingerprint per asset key per request

    def everyone_table(block):
        key = (block["asset_key"], block["site"], block["side"])
        if key not in tables:
            if block["asset_key"] not in prints:
                prints[block["asset_key"]] = postplant_page.fingerprint(db, block["asset_key"], None)
            tables[key] = postplant_page.page_data(db, block["asset_key"], None, site=block["site"],
                                                   side=block["side"], spot=None,
                                                   current=prints[block["asset_key"]])
        return tables[key]

    for summary in postplant_stats.player_blocks(rounds, slots, util_model.load(db)):
        if not summary["eligible"]:
            continue
        blocks = []
        for block in summary["blocks"]:
            everyone = everyone_table(block)
            every_rows = {row["name"]: row for row in everyone["areas"]}
            every_held = sum(row["held_s"] for row in everyone["areas"]) or None
            rows = []
            for row in sorted((r for r in block["areas"] if r.get("held_s", 0) > 0),
                              key=lambda r: (-r["held_s"], r["name"])):
                other = every_rows.get(row["name"])
                net = row["net_win_per_n"]
                other_net = other["net_win_per_n"] if other else None
                rows.append({
                    "name": row["name"], "share": row["held_share"], "n": row["n"],
                    "net": postplant_stats.pts(net) if net is not None else None,
                    "everyone_n": other["n"] if other else 0,
                    "everyone_share": other["held_s"] / every_held if other and every_held else None,
                    "everyone_net": postplant_stats.pts(other_net) if other_net is not None else None,
                })
            blocks.append({
                "map_name": block["map_name"], "site": block["site"], "n": block["n"], "rows": rows,
                "sentence": postplant_stats.sentence(block, everyone["areas"]),
            })
        sections.append({"side": POSTPLANT_SIDE_NAMES[summary["side"]], "total_n": summary["total_n"],
                         "blocks": blocks,
                         "no_blocks_note": None if blocks else POSTPLANT_NO_BLOCKS_NOTE.format(
                             n=postplant_stats.PLAYER_ROW_MIN_N)})
    return sections


@router.get("/{display_name}/postplant")
def player_postplant_fragment(
    request: Request, display_name: str, accounts: str | None = None, filter: str | None = None,
    db: Session = Depends(get_db),
):
    """The post-plant section, loaded after the page (htmx). It covers all the player's replays, not the
    Recent/Career toggle, and honours `accounts=all` and `filter` like the other fragments. It names only
    this player (R11). Empty when the player is not eligible on either side."""
    if settings.demo_mode:
        raise HTTPException(status_code=404)
    player = get_player_or_404(db, display_name)
    player_ids = _account_view(db, player, accounts).player_ids if accounts == "all" else None
    agents = None
    if filter:
        agents_played = [agent for agent, _, _ in played_agent_counts(db, player.id, player_ids)]
        key = parse_filter(filter, agents_played)
        agents = filter_agents(key, agents_played) if key else None
    sections = _postplant_sections(db, player, player_ids, agents)
    return templates.TemplateResponse(request, "players/_postplant.html", {
        "postplant_sections": sections, "postplant_note": POSTPLANT_NOTE,
    })


@router.get("/{display_name}/aim")
def player_aim_fragment(
    request: Request, display_name: str, accounts: str | None = None, filter: str | None = None,
    db: Session = Depends(get_db),
):
    """The Aim section, loaded after the page (htmx). It covers all the player's replays, not the Recent/Career
    toggle, honours `accounts=all` (one row per shared match) and `filter`, and shows the all-players figure
    beside each of the player's (D5). Aggregates only: no opponent is named (R11). Never on the demo (R10)."""
    if settings.demo_mode:
        raise HTTPException(status_code=404)
    player = get_player_or_404(db, display_name)
    combined = accounts == "all"
    player_ids = _account_view(db, player, accounts).player_ids if combined else None
    agents = None
    if filter:
        agents_played = [agent for agent, _, _ in played_agent_counts(db, player.id, player_ids)]
        key = parse_filter(filter, agents_played)
        agents = filter_agents(key, agents_played) if key else None
    events = aim_stats.events_for(db, player_ids or [player.id], agents, one_per_match=combined)
    summary = aim_stats.summary(events)
    return templates.TemplateResponse(request, "players/_aim_section.html", {
        "aim": summary, "aim_everyone": aim_stats.everyone_summary(db), "aim_trend": aim_stats.trend(events),
        "aim_bands": aim_stats.BANDS, "aim_near_deg": mc.CROSSHAIR_NEAR_DEG,
    })


@router.get("/{display_name}/career")
def player_career_fragment(
    request: Request, display_name: str, accounts: str | None = None, filter: str | None = None,
    db: Session = Depends(get_db),
):
    trace = start_trace(f"players.career:{display_name}", endpoint="career")
    try:
        with span("player_lookup", phase="pre_executor"):
            player, cached, account_view, filter_view = _player_and_cached_views(
                db, display_name, "career", accounts, filter
            )
        context, _ = _build_profile_context(
            db, player, match_limit=None, scope="career", cached=cached, account_view=account_view,
            filter_view=filter_view,
        )
        with span("template_render", phase="render"):
            response = templates.TemplateResponse(request, "players/_profile_sections.html", context)
        return response
    finally:
        log_trace(trace)
