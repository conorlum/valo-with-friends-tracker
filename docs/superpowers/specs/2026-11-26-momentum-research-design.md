# What makes players play better? (momentum research): pre-declared analysis

Written 2026-11-26, before any measurement. Code: `webapp/scripts/momentum_rows.py` (rows, events, windows),
`momentum_stats.py` (statistics), `momentum_research.py` (export and report). The report is local, written to a
path outside the repo, and never committed.

## Goal

Find out, with pre-declared methods, whether a multikill or the round's first kill is followed by better play in
the next rounds, once good-day/weak-lobby, economy, side and regression to the mean are controlled for. The
owner reads a local findings report (every condition with effect, CI, n, placebo) and decides from it whether a
player-page section is built (a follow-up card, not this build).

Done when: this spec is committed; the research code and its tests are committed and pass the offline lane; the
report has been produced from the live database (read-only) to a local, uncommitted path outside the repo, with
both measures, every condition, the placebo and per-friend estimates.

Out of scope: the player-page section, replay-only measures, any change to Impact scoring, any new table,
migration, route or background job.

## Decisions

- **D1 Measures.** Two, both reported at full weight; the owner chooses which leads after reading the report.
  (a) State-adjusted duel win rate: per duel, won (1/0) minus the expected win probability for that duel's state
  (own team alive, enemy alive, side, spike planted), the expectation fitted cross-fit by match (5 folds; a match
  is never valued by a fit that saw it). (b) Combined per-round score: the mean of three per-round z-scores (z
  over all player-rounds): the round's duel residual sum from (a) (0 when no duel), `impact`, and `-death_impact`
  (smaller death cost is better). Kills per round and first-blood rate are secondary.
- **D2 Windows.** Rounds r+1..r+K, K = 1, 2, 3; K = 2 is the headline. Windows cross halftime (side is a
  control); they end only at the match's last round.
- **D3 Events.** Q1 multikill: the player's round has 3+ kills OR two of the player's enemy kills within 2.0 s of
  each other (a quick double). The two parts are also reported separately. Q2 first kill: the player makes the
  round's first kill. 2.0 s is the owner's figure; the real gap distribution has no natural break (same-killer
  consecutive kill gaps rise to a peak at 1.0 to 1.5 s and fall slowly), so it is kept as given.
- **D4 Population.** Every player in our matches is used to fit; results are reported for friends only (players
  in `friendships`): the pooled-over-friends effect plus each friend's own, shrunk toward the pooled one.
  Strangers are never named or listed.
- **D5 Scope.** Research only: spec, code, tests, local report. The page (pooled and each friend's own, with n
  and CI, worded as association) is a follow-up the owner decides on after the report.
- **D6 Replay-only measures** (saw-first, time to kill) are left for later.
- **D7 Exploratory conditions.** Every one on the handoff's list is measured and reported, nulls included:
  previous round won; clutch won; team ace; team win/loss streak; comeback from a deficit; full buy after a save;
  pistol won/lost; first-half result; session match number; time of day; squad (who of the friends is on the
  team); agent; map; ahead/behind in kills in the match. Squad results appear only in the local report.
- **D8 Multiple testing.** Q1 and Q2 x the two measures are the primary family (Holm over 4); exploratory
  conditions get Benjamini-Hochberg q-values, shown beside raw CIs.
- **D9 Score-difference sensitivity** (owner ruling 2026-11-28). The headline keeps the declared controls. Each
  primary condition (multikill, first_kill x K = 1, 2, 3 x measures a, b) also gets a sensitivity row fitted
  without the score-difference control (every other control stays), with its CI, labelled uncorrected, and a note
  that in simulation the declared controls lean about +0.5 point under no effect (the score carries the player's
  own earlier rounds). Sensitivity rows are in neither the Holm nor the BH family, have their own seed keys, and
  are stored with their condition's result.
- **D10 Per-friend floor** (owner ruling). A friend gets a CI and a shrunk estimate only with at least 20 matches
  holding their outcome rounds for that condition (`n_matches` in the friend's counts). Below that the raw figure
  and counts are shown, CI and shrunk are "n/a", and the friend is left out of tau^2. A figure with no window
  observation behind it (measure a with no duel in the window) is "n/a", not 0. Match-level levels no friend holds
  are neither stored nor printed, and are not in the BH family.
- **D11 Row floor** (owner ruling, from the first branch review). Every printed CI, p, Holm and BH value needs at
  least 20 matches behind the figure (the same floor as D10). Below it the raw figure and the counts are shown, CI
  and p are n/a, and the row is not in the BH family. It applies to match-level levels (the matches at the level,
  and the reference level must have 20 too), pooled window and entering rows, placebos (declared and clean),
  sensitivity rows and secondary measures. "Matches behind the figure" are the matches that contribute
  observations to that measure (for measure a, matches with a window duel; the report's "window rounds" and
  "matches" columns count the same way). A match-level level is also n/a (no estimate, not in the BH family) unless
  at least one friend has both that level and the reference level; the squad reference is fixed to "other". A Holm
  member below the floor stays n/a and the Holm family size is stated as the number of members that have a p.
  Bootstrap draws that came out NaN are dropped and counted: a row resting on fewer draws says so beside its CI.
- **D12 Clean placebo** (owner ruling "both", added after the first report was read; the declared placebo is
  unchanged). Beside the declared placebo (R3) every condition that has a window placebo also gets a clean placebo:
  the same model on the placebo rounds that lie in no event's forward window (a round just after an earlier event
  is not a "before" round). Same effect, CI and n format, uncorrected (in no family), own seed keys. Full buy after
  a save has one too, with its forward windows read as its outcome rounds; the round before an outcome round is a
  save or eco, never a full buy, so there the two placebos agree by construction.

## Rules

- **R1 Within-match comparison.** Each effect compares a player's window rounds after the event with the same
  player's other rounds of the same match (match-by-player fixed effect / demeaning). The event round itself is
  never an outcome round, and rounds inside another event's window are not used as comparison rounds.
- **R2 No leakage.** Controls for an outcome round use only what is known at its buy phase (player's loadout,
  both teams' loadouts, side, half, round number, score difference before the round); the duel expectation is
  cross-fit by match. A test plants a future value and checks it changes nothing.
- **R3 Placebo.** The same model run on rounds r-K..r-1 before the event (the event cannot cause them) is
  reported next to every effect, with its CI. Full buy after a save uses the round before it. Conditions defined
  by the rounds before them (previous round won, streaks, comeback, ahead/behind in kills, first-half result)
  would have a placebo non-zero by construction, and match-level conditions have no before-period: both are
  marked "no placebo" in the report, with the reason. The declared placebo keeps rounds that follow an earlier
  event; the clean placebo (D12) leaves them out. The placebo of full buy after a save is the save or eco round
  itself compared with full-buy rounds, so it mostly measures the economy gap and is not like for like: the report
  says so beside it.
- **R4 Intervals.** Cluster bootstrap by match; every figure carries n (events, outcome rounds, duels, matches),
  placebos included (their own window rounds and matches), and a match-level row shows its reference level's
  matches too. For measure a the rounds and matches shown are those with a duel.
- **R5 Units.** Effects are reported as percentage points of duel win rate (D1a) and SD units (D1b).
- **R6 Shrinkage.** Per-friend estimates are shrunk toward the pooled friends' effect (empirical Bayes on the
  effect and its bootstrap variance).
- **R7 Privacy.** Committed code, tests and this spec contain no player names, Riot IDs or match ids; the report
  is written only to a path outside the repo given on the command line; strangers appear in no output. "Outside the
  repo" means outside every checkout: the script refuses (exit 2) any output, cache, partial-file or parts-folder path
  that has a `.git` file or folder in the path or any ancestor directory (this worktree, the main checkout, sibling
  worktrees). The export's parts folder only resumes an interrupted run: each part records the friend ids it was cut
  with and is refetched when they differ, and the folder is deleted after a successful join.
- **R8 Simulation.** A simulated data set with a planted effect recovers it (within its CI); one with none gives
  a CI covering 0; a planted good-day effect (whole-match lift) gives about 0 under R1 and a non-zero naive
  career comparison.
- **R9 Catalog.** New test files and modules go into `webapp/tests/suites.toml` (suite `momentum-research`).

## The method

- **Rows.** One `PlayerRound` per (match_player, round) in the rounds `state_replay.replay_round` accepts:
  match, round number, player, team, side (attack/defense; round 1 to 12 team 1 attacks, 13 to 24 team 2, from 25
  the side alternates), half (1, 2, overtime), score for / against before the round, own loadout, own-team and
  enemy-team loadout sums, own econ tier, kills, deaths, impact, death_impact, duels (list of won 0/1, own
  alive, enemy alive, side, post_plant), is_friend. Rounds the replay excludes (surrendered, unknown winner,
  equal-time ambiguity, missing terminal time, revive conflicts) give no rows and are counted by reason; a
  player-round with no stats row (or no impact row) is dropped and counted.
- **Events at round r (D3).** `multikill` = kills >= 3 OR a quick double (two of the player's enemy kills <= 2.0
  s apart, `QUICK_DOUBLE_S = 2.0`); `multikill_3k` and `multikill_quick` are reported separately (quick = has a
  quick pair and kills < 3). `first_kill` = the player is the killer of the round's first kill event with a
  killer (an enemy kill). Kills here are enemy kills only: a team kill or self-kill is not a kill.
- **Windows (D2, R1).** For an event at r and K in {1, 2, 3}: outcome rounds r+1..r+K that exist in the match
  (crossing halftime). Comparison rounds of that player-match: every round that is neither an event round nor in
  any event's K-window. Placebo (R3): rounds r-K..r-1 that are not event rounds, compared with the same
  comparison set. Clean placebo (D12): the same, minus the rounds that lie in any event's forward window.
  Player-matches with no comparison round or no window round drop out and are counted.
- **Rounds the replay engine rejects.** Replay acceptance decides only which rounds give outcome or comparison
  observations (rows). Events, the kills lead and the previous round's economy tier are worked out from every
  non-surrendered round's stats and kill events (D3 defines a multikill by the round's enemy kills), so an event in a
  rejected round still opens its window (its accepted window rounds are outcomes, the event round gives no
  observation, and a window round is never a comparison). Where a fact cannot be known, the affected rounds are left
  out of both sets, never defaulted to comparison: (1) `multikill_3k`, `multikill_quick`, `multikill` and the team ace
  are always known (kill counts, the player's own kill times, the set of enemies one player killed; a revive round
  counts the player's enemy kills as they are listed); (2) `first_kill` is unknown for the players whose enemy kills
  tie for the round's earliest time (two kills by one player at the same time stay that player's), and the tie is not
  an event; (3) `clutch_won` needs who was alive in what order, which only an accepted round verifies, so in a rejected
  round it is unknown for all ten players and no clutch is recorded there; (4) `pistol_won` / `pistol_lost` are read
  from the outcome and unknown for all ten players if it has no winner; (5) the kills lead entering a round is the sum of
  kills minus deaths over all earlier non-surrendered rounds, and is unknown for a player from the first round with no
  stats row for them (or no round record) on; (6) full buy after a save reads the previous round's loadout from its
  stats, and is unknown when that round has no stats row for the player, is absent or was surrendered (round 1 has no
  previous round: a full buy there is a comparison round). A player-round of an unknown event, and that player's K
  rounds after it, are neither outcomes nor comparisons for that event. Surrendered rounds stay excluded
  everywhere (nothing was played). Not changed: streaks and comeback use each round's winner and an unreadable winner
  still reads as "no streak".
- **Duel expectation (D1a, R2).** p-hat = logistic on one-hot (own_alive, enemy_alive) pairs (5x5), side,
  post_plant, side x post_plant, fitted on duels from 4 of 5 match folds (fold = `match_id % 5`) and applied to
  the 5th. Duel residual = won - p-hat. Post-plant is derived as the plant being down and the kill at or after
  the plant time.
- **Measure (a).** Duel-level linear model on residuals within player-match: y = residual, x = window indicator,
  controls = own loadout/1000, own-team loadout sum/5000, enemy-team loadout sum/5000, side, half dummies, round
  number, score difference before the round. Fixed effect per player-match by demeaning y, x and every control
  within the player-match (Frisch-Waugh); effect = OLS coefficient on x times 100 (percentage points).
- **Measure (b).** Per player-round: duel residual sum (0 without duels), impact, -death_impact, each z-scored
  over all player-rounds in the data set, averaged. Same within-player-match model at round level; effect in SD
  units. Stored Impact also reads the next round's economy (and in rounds 2 and 14 the next round's deaths and
  kills), so measure b is not a property of its round alone; measure a, kills per round and first blood are
  unaffected. The report says so by measure b and its placebo; there is no sensitivity row for it.
- **Secondary measures (D1).** Kills per round and first-blood rate (the player made the round's first kill),
  same round-level model, in their own units (kills, percentage points), on the same window and comparison sets.
  Built-in bias: event rounds are never outcome or comparison rounds, so first-blood rate is not reported for the
  first_kill event (0 by construction, marked "n/a: defined by the event"), and kills per round after a multikill
  is biased downward (outcome rounds cannot hold a 3k). The same exclusion applies to the primary measures:
  dropping event rounds from both sets keeps the comparison unbiased when there is no effect, but shrinks any
  true effect toward 0 (this exclusion alone never inflates an effect; the declared controls are a separate
  matter and lean about +0.5 point upward under no effect, see D9).
- **Fast fits (R4).** For within-match designs the fixed effect is per player-match, nested in a match, so:
  demean once per (condition, K, measure); per match, precompute X'X and X'y (X = window indicators split friend
  / non-friend, or one indicator per friend, plus controls). One bootstrap draw = the sum of the resampled
  matches' X'X and X'y (a match drawn twice adds twice), solved with a least-squares solve. Placebo rows are
  taken out of the comparison rows they would otherwise belong to, so no row is counted twice. Match-level
  conditions are NOT nested (the player fixed effect spans matches): they get their own bootstrap that resamples
  match ids and re-demeans by player each draw, with level dummies split friend / non-friend as in D4. Target:
  the whole live report in under 30 minutes at 1000 draws.
- **Friends only (D4).** The model is fitted on everyone's rows with the window indicator split in two (friend /
  non-friend), controls shared; the reported pooled effect is the friend coefficient. Strangers' coefficient is
  never printed. Per friend: the friend's own window coefficient (an indicator per friend, controls shared), with
  a bootstrap variance, shrunk toward the pooled friend effect by empirical Bayes: tau^2 = max(0, var(estimates)
  - mean(variances)), shrunk = pooled + tau^2/(tau^2 + v_i) * (est_i - pooled).
- **Intervals (R4).** Cluster bootstrap by match, `--draws` (default 1000, tests use 50). The bootstrap returns
  the draw array; the 95% CI (percentiles), the p-value (2 x the share of draws on the other side of 0, capped
  at 1) and the variance (for R6) all come from it. With no draw on the other side p is 0, labelled "< 2/draws"
  (p is 2 x the share, so 2/draws is the smallest non-zero value), and the same 2/draws is what Holm and BH are
  fed for it. NaN draws are dropped and counted. Each condition's seed = a fixed base seed + a stable hash of
  its key (crc32 of "condition|K|measure|friend"), never a shared RNG stream. Holm over the primary family
  {multikill, first_kill} x {a, b} at K = 2. Benjamini-Hochberg over the exploratory family, fixed here: every
  exploratory condition x {a, b}, at K = 2 for after-round events and K = 1 for entering-state conditions, each
  match-level level against its reference level counting once (D8), and only rows that have a p (D11). The
  biased kills_ahead and kills_behind rows are members as declared, and their near-zero p-values lower the other
  rows' q; the report says so. multikill_3k / multikill_quick, K = 1 and 3, secondary measures and placebos
  (declared and clean) are reported without correction and labelled so.
- **Exploratory (D7), three kinds.**
  - *After-round events* (window design, as above; all rare): clutch won (the player was their team's last alive
    against >= 1 enemy and the team won); team ace (one teammate, the player included, killed all five enemies);
    pistol won and pistol lost (rounds 1 and 13).
  - *Entering-state conditions* (the outcome round is the round in that state, K = 1 only; every round of the
    player-match is either an outcome or a comparison round): previous round won (outcome round r where the team
    won r-1, compared with rounds after a loss; not the window design, which would drop half of all rounds as
    events); team win streak >= 3 entering the round; team loss streak >= 3; comeback (the team was behind by >= 4
    earlier in the match and is now within 1); full buy after a save (own tier FULL_BUY this round and SAVE or ECO
    the round before; compared only with the player-match's other FULL_BUY rounds); ahead in kills (own kills -
    deaths so far >= +3) and behind (<= -3), each against -2..+2. Placebo: only full buy after a save has one (the
    round before it, against the same comparison set); the others are defined by the rounds before them, so a
    placebo would be non-zero by construction: "no placebo: defined by the prior rounds" (R3).
  - *Match-level conditions* (within-player, not within-match: outcome = the player's mean residual (a) / mean
    combined score (b) over the match; fixed effect per player; each level against the player's other matches):
    session match number (1, 2, 3, 4+; sessions from the player's own matches, gaps <= 6 h), time of day
    (played_at in America/Los_Angeles, the site's display zone: 06-12, 12-18, 18-24, 00-06; a null played_at gets
    no session or time-of-day level), agent, map, first-half result (won / drew / lost the first 12, outcome =
    second-half rounds only), squad (the set of friends on the player's team, each squad with >= 20 of the
    player's matches; local report only). Match-level conditions have no placebo ("no placebo: match-level";
    first-half result: "no placebo: defined by the prior rounds"), R3. The report marks the entering-state
    "ahead/behind in kills" rows with the caveat that within-match demeaning biases kills_ahead downward and
    kills_behind upward (together, toward a negative effect of being ahead), possibly by a lot, so neither the size
    nor the sign of those two rows is to be read as an effect.

## Reading the result

An effect here is an association within a match: a player's own rounds after the event against their other
rounds of the same match, with the controls above. It is not a causal claim, and a small or null effect after a
multikill is a finding, not a failure. Each figure carries its CI and n; the placebo is read beside it.
