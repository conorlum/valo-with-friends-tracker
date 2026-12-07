/*
 * The 2D replay viewer (docs/replay-viewer-plan.md, "The viewer").
 *
 * Plays one round of a condensed replay (JSON format v1) on a canvas over the minimap. No build
 * step and no dependencies. Unlinked mode shows agents and side groups only. Linked mode
 * (`options.linked`, the replay page for a linked replay) adds names and team colours, the
 * kill feed with each kill's weapon and Impact, a round scoreboard, ability objects, shot
 * tracers and the spike. Abilities and shots come from the blob's `util` (kinds "ability" and
 * "shot", Stage 2); the page merges the site's fields onto each round: kills[].weapon/gain/
 * loss/state, db and stats.
 *
 * A round blob: {v, round, map, hz, t_start, t_decided, t_end, players:[{slot, agent, side}],
 * tracks:{slot:[{t0, u, v, yaw}]}, alive:{slot:[[from, to, cause, flags?]]}, kills:[{i, t, killer,
 * victim, u, v}], plant, defuse, util}. Track arrays are delta-encoded; u/v are 0..10000 of the
 * square minimap; yaw is map-space degrees (0 = +u, 90 = +v).
 */
(function (global) {
  "use strict";

  var SUPPORTED_VERSIONS = [1];
  var LAST_KNOWN_S = 2;           // a hollow last-known marker shows this long after a segment ends
  var SPEEDS = [0.5, 1, 2, 4];
  var STEP_S = 5;
  var UV = 10000;
  var HELD_SPIKE_LABEL = "Spike";
  var HELD_FLEX_LABEL = "Flex";   // the cosmetic flex item, "<its name> flex out" (e.g. "Snake flex out")
  var HELD_DEFUSER_LABEL = "Defuser";
  var ARENA_ROOM = { centre: [-5000, 0], size_m: [18, 28],
    starts: { iso: [-5000, 100], target: [-5000, -110] }, outline: null };
  // Owner's ruling: fit clear of the map with a visible gap.
  var INSET_MIN_SIZE = 0.15, INSET_MARGIN_CELLS = 8;

  // Clockwise quarter turns in the square map, with screen y pointing down.
  function rotatePoint(x, y, size, k) {
    switch (((k % 4) + 4) % 4) {
      case 1: return { x: size - y, y: x };
      case 2: return { x: size - x, y: size - y };
      case 3: return { x: y, y: size - x };
      default: return { x: x, y: y };
    }
  }

  function unrotatePoint(x, y, size, k) {
    return rotatePoint(x, y, size, -k);
  }

  function rotateYaw(deg, k) {
    return deg + 90 * k;
  }

  // Map pixels -> display pixels -> canvas pixels. The origin is in the display frame.
  function viewMatrix(view, k, size) {
    var q = view.k, ox = view.ox, oy = view.oy;
    switch (((k % 4) + 4) % 4) {
      case 1: return [0, q, -q, 0, (size - ox) * q, -oy * q];
      case 2: return [-q, 0, 0, -q, (size - ox) * q, (size - oy) * q];
      case 3: return [0, -q, q, 0, -ox * q, (size - oy) * q];
      default: return [q, 0, 0, q, -ox * q, -oy * q];
    }
  }

  // ------------------------------------------------------------ decoding (pure; tested in node)

  function decodeSegment(segment, hz) {
    var out = [];
    var u = 0, v = 0, yaw = 0, z = 0;
    if (segment.z && segment.z.length !== segment.u.length) throw new Error("segment arrays differ in length");
    for (var i = 0; i < segment.u.length; i++) {
      u = i ? u + segment.u[i] : segment.u[0];
      v = i ? v + segment.v[i] : segment.v[0];
      yaw = i ? yaw + segment.yaw[i] : segment.yaw[0];
      out.push({ t: Math.round((segment.t0 + i / hz) * 1e6) / 1e6, u: u, v: v, yaw: ((yaw % 360) + 360) % 360 });
      if (segment.z) {
        z = i ? z + segment.z[i] : segment.z[0];
        out[out.length - 1].z = z;
      }
    }
    return out;
  }

  function decodeRound(blob) {
    if (SUPPORTED_VERSIONS.indexOf(blob.v) < 0) throw new Error("unsupported replay format v" + blob.v);
    var tracks = {};
    Object.keys(blob.tracks || {}).forEach(function (slot) {
      tracks[slot] = blob.tracks[slot].map(function (segment) { return decodeSegment(segment, blob.hz); });
    });
    return tracks;
  }

  function decodeArena(blob) {
    if (!Object.prototype.hasOwnProperty.call(blob, "arena")) return null;
    var tracks = {};
    Object.keys(blob.arena || {}).forEach(function (slot) {
      tracks[slot] = blob.arena[slot].map(function (seg) {
        var x = 0, y = 0, yaw = 0;
        return seg.x.map(function (dx, i) {
          x = i ? x + dx : dx; y = i ? y + seg.y[i] : seg.y[i];
          yaw = i ? yaw + seg.yaw[i] : seg.yaw[i];
          return { t: Math.round((seg.t0 + i / blob.hz) * 1e6) / 1e6,
            x: x, y: y, yaw: ((yaw % 360) + 360) % 360 };
        });
      });
    });
    return tracks;
  }

  // One room frame in dm. Positive world y points toward the first end of the box's long side.
  // Rotating a portrait box into a landscape box preserves that long axis (and rotates yaw with it).
  function arenaPoint(x, y, box, room) {
    room = room || ARENA_ROOM;
    var u = Math.max(0, Math.min(1, 0.5 + (x - room.centre[0]) / (room.size_m[0] * 10)));
    var v = Math.max(0, Math.min(1, 0.5 - (y - room.centre[1]) / (room.size_m[1] * 10)));
    return box.w > box.h ? { x: box.x + v * box.w, y: box.y + (1 - u) * box.h }
      : { x: box.x + u * box.w, y: box.y + v * box.h };
  }

  // Search the minimap once, in its alpha grid. An integral image makes each clearance check O(1).
  // `view` is the map transform plus canvas `size`; returned coordinates are canvas pixels.
  function placeInset(alpha, n, view, aspect, opts) {
    opts = opts || {};
    var size = view.size || n, k = view.k || 1, unit = size / n;
    var side = n / k, x0 = (view.ox || 0) / unit, y0 = (view.oy || 0) / unit;
    var margin = opts.margin === undefined ? INSET_MARGIN_CELLS : opts.margin;
    var min = side * (opts.minSize === undefined ? INSET_MIN_SIZE : opts.minSize);
    var stride = n + 1, sum = new Int32Array(stride * stride);
    for (var y = 0; y < n; y++) {
      var row = 0;
      for (var x = 0; x < n; x++) {
        row += !alpha || alpha[y * n + x] > 16 ? 1 : 0;
        sum[(y + 1) * stride + x + 1] = sum[y * stride + x + 1] + row;
      }
    }
    function clear(x, y, w, h) {
      var a = Math.max(0, Math.min(n, Math.floor(x - margin)));
      var b = Math.max(0, Math.min(n, Math.floor(y - margin)));
      var c = Math.max(0, Math.min(n, Math.ceil(x + w + margin)));
      var d = Math.max(0, Math.min(n, Math.ceil(y + h + margin)));
      return sum[d * stride + c] - sum[b * stride + c] - sum[d * stride + a] + sum[b * stride + a] === 0;
    }
    function find(w, h, corner) {
      if (corner) {
        var x = corner === "left" ? x0 : x0 + side - w, y = y0 + side - h;
        return clear(x, y, w, h) ? {x: x, y: y, w: w, h: h} : null;
      }
      for (var y = y0; y <= y0 + side - h + 1e-8; y += 1) {
        for (var x = x0; x <= x0 + side - w + 1e-8; x += 1) {
          if (clear(x, y, w, h)) return {x: x, y: y, w: w, h: h};
        }
      }
      return null;
    }
    function largest(ratio, corner) {
      // Binary search short-side lengths to one alpha cell; existence is monotone.
      var lo = Math.ceil(min), hi = Math.floor(side * Math.min(ratio, 1 / ratio)), best = null;
      while (lo <= hi) {
        var short = (lo + hi) >> 1, w = ratio < 1 ? short : short * ratio;
        var h = ratio < 1 ? short / ratio : short;
        var b = find(w, h, corner);
        if (b) { best = b; lo = short + 1; } else hi = short - 1;
      }
      return best;
    }
    var box = largest(aspect, "left") || largest(aspect, "right");
    if (!box) {
      var a = largest(aspect), b = largest(1 / aspect);
      box = a && (!b || a.w * a.h >= b.w * b.h) ? a : b;
    }
    var over = !box;
    if (!box) {
      var w = aspect < 1 ? min : min * aspect, h = aspect < 1 ? min / aspect : min;
      box = {x: x0, y: y0 + side - h, w: w, h: h};
    }
    return {x: (box.x * unit - (view.ox || 0)) * k, y: (box.y * unit - (view.oy || 0)) * k,
      w: box.w * unit * k, h: box.h * unit * k, over_map: over};
  }

  function lerpYaw(a, b, f) {
    var turn = ((b - a + 540) % 360) - 180;
    return ((a + turn * f) % 360 + 360) % 360;
  }

  // Where a slot is at time t: live (inside a segment, interpolated between grid samples),
  // last-known (up to LAST_KNOWN_S after a segment ends), or null.
  function trackAt(segments, t) {
    var last = null;
    for (var s = 0; s < (segments || []).length; s++) {
      var seg = segments[s];
      var a = seg[0], b = seg[seg.length - 1];
      if (t >= a.t && t <= b.t) {
        var lo = 0, hi = seg.length - 1;
        while (hi - lo > 1) {
          var mid = (lo + hi) >> 1;
          if (seg[mid].t <= t) lo = mid; else hi = mid;
        }
        var p = seg[lo], q = seg[hi];
        var f = q.t > p.t ? Math.min(1, Math.max(0, (t - p.t) / (q.t - p.t))) : 0;
        return { u: p.u + (q.u - p.u) * f, v: p.v + (q.v - p.v) * f, yaw: lerpYaw(p.yaw, q.yaw, f), live: true };
      }
      if (b.t < t) last = b;
    }
    if (last && t - last.t <= LAST_KNOWN_S) return { u: last.u, v: last.v, yaw: last.yaw, live: false };
    return null;
  }

  // The alive interval holding t, with its cause and flags ("unobserved", "uncertain"), or null.
  function aliveAt(intervals, t, tEnd) {
    for (var i = 0; i < (intervals || []).length; i++) {
      var iv = intervals[i];
      var to = iv[1] === null ? tEnd : iv[1];
      if (t >= iv[0] && t <= to) return { from: iv[0], to: iv[1], cause: iv[2], flags: iv[3] || [] };
    }
    return null;
  }

  // ------------------------------------------------------------ linked-mode helpers (pure; tested in node)

  // Ability archetypes -> the ability they are and how to draw them. The key is the extras row's
  // `<code>_<name>` (extras.py normalises slot-first archetypes). `ability` is its display name
  // (the key in static/data/abilities.json, which gives its icon); `shape` is smoke (a dark
  // disc), area (a team-tinted disc), reveal (a pulsing ring), wire (a line to its paired end),
  // line (a wall or an aim, from the object's yaw: see lineEnds), wall (Viper's screen, along its
  // laid points; with `trace`, along that projectile's flight: traceWalls), box (a rectangle along the
  // object's yaw, `len` by `width`: boxCorners; a `sweep` runs a front across it in that many seconds), lanes
  // (two walls `width` apart along the yaw: Fast Lane), badge (a team-coloured disc with the ability's glyph)
  // or hidden. `part`: a later stage of an object already placed (a Cyber Cage going up from its trap), so not a
  // use of its own in the players panel. The offsets were measured on live replays: each directional object spawns a fixed distance
  // straight ahead of its caster with the caster's facing as its yaw. `pop` (seconds):
  // the ability goes off in an instant though its object lives on, so it shows only until that long
  // after its last pop (see popTimes), each pop drawn as a burst. `r` and `len` are world units. First match wins; an
  // unknown archetype is a badge with no glyph. Projectiles are never drawn (their object is).
  // Radii are approximate in-game sizes, tuned by eye on the map.
  // `life` (seconds): a unit's full run from its spawn (a drone, a bot), drawn as a timer round its badge that runs
  // down whether or not it lasts; one destroyed sooner goes as any ability does. Each is where the full lives of its
  // kind end over 843 live rounds (2026-10-18): Owl Drone 7.1 (83 of 223), Trailblazer 6.1 (48 of 186), Boom Bot 5.1
  // (103 of 174), FAKEOUT 11.0 (50 of 97; 5 more to 11.34), Seekers 15.25 (7 of 113), Tejo's drone 6.3-6.6 (13 of
  // 55), Thrash 6.0 (2 of 7).
  // Prowler runs 2.5 s (249 of 502) but chases past it once it locks on. Wingman has no fixed run (5 to 8 s): none.
  // `carried` (seconds): an ult the owner carries, drawn as a timer round the owner (carriedAt), not on the map.
  // `trip` (world units): a device's trigger radius; `cone` (degrees each side of its facing) and `coneLen`: a turret's
  // view, drawn fading out (it sees as far as its line of sight goes). Both are the engine's (TURRET_HALF, ALARMBOT_M,
  // CHAMBER_TRAP_M in app/control/engine.py; test_replay_viewer pins them). `activeFor` (seconds): a device's run
  // from its row's `active` (Veto's Interceptor, set off), with a line to each of its `intercepts`.
  var ABILITY_STYLES = [
    // Omen
    [/^Wraith_4_Smoke$/, { ability: "Dark Cover", shape: "smoke", r: 410 }],
    [/^Wraith_Q_NearsightMissile_TrajectoryWarning$/, { ability: "Paranoia", shape: "hidden" }],
    // Clove (the _PDS smoke is cast after death)
    [/^Smonk_NewSmoke(_PDS)?$/, { ability: "Ruse", shape: "smoke", r: 410 }],
    [/^Smonk_Q_DecayExplosion$/, { ability: "Meddle", shape: "area", r: 450, pop: 1.0 }],
    // Cypher
    [/^Gumshoe_Q_Cage$/, { ability: "Cyber Cage", shape: "smoke", r: 330, part: true }],
    [/^Gumshoe_Q_CageTrap$/, { ability: "Cyber Cage", shape: "badge" }],
    [/^Gumshoe_4_TripWire$/, { ability: "Trapwire", shape: "wire" }],
    [/^Gumshoe_4_TripWire_SecondWire$/, { ability: "Trapwire", shape: "hidden" }],
    [/^Gumshoe_E_PossessableCamera$/, { ability: "Spycam", shape: "badge" }],
    [/^Gumshoe_RemovableObject_GumshoeTrackingDart$/, { ability: "Spycam", shape: "badge", small: true, label: "Spycam dart" }],
    [/^Gumshoe_X_InterrogateHat$/, { ability: "Neural Theft", shape: "badge" }],
    // Sova
    [/^Hunter_Q_SonarPing$/, { ability: "Recon Bolt", shape: "reveal", r: 1500 }],
    [/^Hunter_Q_SonarBolt$/, { ability: "Recon Bolt", shape: "hidden" }],
    // Shock Bolt is one blast where it lands; its object stays 4.0 s after (every one in a live match, 2026-11-14).
    [/^Hunter_4_ExplosiveBolt_Explosion$/, { ability: "Shock Bolt", shape: "area", r: 350, pop: 0.6 }],
    [/^Hunter_E_Drone$/, { ability: "Owl Drone", shape: "badge", life: 7.1 }],
    [/^Hunter_E_Drone_RevealDart$/, { ability: "Owl Drone", shape: "badge", small: true, label: "Owl Drone dart" }],
    // Waylay
    [/^Terra_E_RewindTime_RewindTarget$/, { ability: "Refract", shape: "badge", label: "Refract (return point)" }],
    [/^Terra_C_TimeSlowGrenade_Explosion$/, { ability: "Saturate", shape: "area", r: 500, pop: 1.0 }],
    // Convergent Paths: 36 by 13.5 m, from 3 m ahead of Waylay (its object spawns 3.5 m ahead), 1 s windup.
    [/^Terra_X_DelayedBeam/, { ability: "Convergent Paths", shape: "box", len: 3600, width: 1350, sweep: 1.0 }],
    // Hush. Flow's anchor is the object the dash lands on. Displacement's area is the pull where the dice go off
    // (windup 0.8 s, then the object stays a moment); wiki.playvalorant.com/en-us/Displacement (fetched 2026-11-15)
    // gives no radius, so r 600 is provisional: in the two Hush replays players were pulled from 4.0 to 5.3 m of
    // the object (no cleaner figure; the object carries no radius field). Suspension's zone is 7 m radius, 4 s of
    // levitation (wiki.playvalorant.com/en-us/Suspension, fetched 2026-11-15). The force-module proxies and the
    // proxy manager are Suspension's per-player bookkeeping (160 proxies in two replays): ignored, hidden.
    [/^Paprika_4_PullBlast$/, { ability: "Flow", shape: "badge", label: "Flow (anchor)" }],
    [/^Paprika_E_RedirectPullArea$/, { ability: "Displacement", shape: "area", r: 600, pop: 1.0 }],
    [/^Paprika_X_LevitateZone$/, { ability: "Suspension", shape: "area", r: 700 }],
    [/^Paprika_X_Force(ProxyManager|ModuleProxy)$/, { ability: "Suspension", shape: "hidden" }],
    // Iso
    [/^Sequoia_E_Shield$/, { ability: "Double Tap", shape: "hidden" }],
    [/^Sequoia_E_Orb$/, { ability: "Double Tap", shape: "badge", part: true, label: "Double Tap orb" }],
    // Contingency: the wall forms 5 m ahead of Iso (its object, 4.5 m) and travels 27.5 m along his aim over its
    // 5.4 s: the band it sweeps, with the wall as the sweep's front. The alt cast is its own object (`_Slower`),
    // half the speed over the same 5.4 s: 13.75 m. The wiki gives no width: 4.75 m is measured off valoplant's
    // drawing of it beside Tejo's ult (12 m wide on the wiki), 2026-10-17.
    [/^Sequoia_4_MovingCover$/, { ability: "Contingency", shape: "box", len: 2750, width: 475, sweep: 5.4 }],
    [/^Sequoia_4_MovingCover_Slower$/, { ability: "Contingency", shape: "box", len: 1375, width: 475, sweep: 5.4,
                                         label: "Contingency (alt cast, half speed)" }],
    // Undercut's bolt: 3 m radius, 22.5 m/s for 1.55 s (34.9 m), from Iso. Kill Contract: a 36 by 15 m column
    // from Iso, 0.9 s windup. Contingency is with the box shapes below.
    [/^Sequoia_Q_FragileMissile_TrajectoryWarning$/, { ability: "Undercut", shape: "box", len: 3488, width: 600, sweep: 1.55 }],
    [/^Sequoia_X_LineCapture$/, { ability: "Kill Contract", shape: "box", len: 3600, width: 1500, sweep: 0.9 }],
    // Phoenix
    [/^Phoenix_MolotovFire$/, { ability: "Hot Hands", shape: "area", r: 450 }],
    // Blaze: its laid line (the condenser's `points`, along its projectile's flight); a badge when it has none.
    [/^Phoenix_Q_FlameWallManager/, { ability: "Blaze", shape: "wall", fire: true }],
    // Run it Back: the return point, and round Phoenix the 11 s he has (140 live rows: 66 ran to 11.0, the rest he died).
    [/^Phoenix_X_ResTarget/, { ability: "Run it Back", shape: "badge", label: "Run it Back (return point)", carried: 11.0 }],
    // Skye
    [/^Guide_4_Heal_AOE$/, { ability: "Regrowth", shape: "area", r: 900 }],
    [/^Guide_E_HawkFlash_FlashSource$/, { ability: "Guiding Light", shape: "badge", unlisted: true }],
    [/^Guide_Q_PossessableScout$/, { ability: "Trailblazer", shape: "badge", life: 6.1 }],
    // Astra: stars are placed markers; a fake nebula is a dissipate (a thin, fading smoke).
    [/^Rift_E_SmokeZone$/, { ability: "Nebula  / Dissipate", shape: "smoke", r: 475, label: "Nebula" }],
    [/^Rift_E_SmokeZone_Fake$/, { ability: "Nebula  / Dissipate", shape: "smoke", r: 475, faint: true, label: "Dissipate" }],
    [/^Rift_Q_FlashBurst$/, { ability: "Nova Pulse", shape: "area", r: 475, pop: 1.0 }],
    [/^Rift_4_BlackHole$/, { ability: "Gravity Well", shape: "area", r: 475 }],
    [/^Rift_X_GlobalWall$/, { ability: "Astral Form / Cosmic Divide", shape: "line", dir: "along", full: true, label: "Cosmic Divide" }],
    [/^Rift_X_Markers$/, { ability: "Astral Form / Cosmic Divide", shape: "badge", small: true, unlisted: true, label: "Astra star" }],
    // Gekko: globules are what's left to reclaim.
    [/^Aggrobot_C_ExplodeyPatch$/, { ability: "Mosh Pit", shape: "area", r: 550 }],
    [/^Aggrobot_SeekerNade$/, { ability: "Wingman", shape: "badge" }],
    [/^Aggrobot_RollyPolly$/, { ability: "Thrash", shape: "badge", life: 6.0 }],
    [/^Aggrobot_(X_)?Reclaim_Orb/, { ability: "Wingman", shape: "badge", small: true, unlisted: true, label: "Gekko globule" }],
    // Raze
    [/^Clay_Q_Explosion$/, { ability: "Blast Pack", shape: "area", r: 450 }],
    [/^Clay_E_Boomba$/, { ability: "Boom Bot", shape: "badge", life: 5.1 }],
    // Chamber
    [/^Deadeye_E_Trap$/, { ability: "Trademark", shape: "badge", trip: 700 }],
    [/^Deadeye_E_Slow_Large$/, { ability: "Trademark", shape: "area", r: 550, part: true, label: "Trademark slow" }],
    [/^Deadeye_E_Teleporter_Tether$/, { ability: "Rendezvous", shape: "badge" }],
    // Sage: the wall runs across its yaw (every Summit wall's four segments did); segments hidden.
    [/^Thorne_E_Wall_Fortifying$/, { ability: "Barrier Orb", shape: "line", dir: "across", len: 1040 }],
    [/^Thorne_E_Wall_Segment_Fortifying$/, { ability: "Barrier Orb", shape: "hidden" }],
    [/^Thorne_4_SlowField_Production$/, { ability: "Slow Orb", shape: "area", r: 600 }],
    // Reyna
    [/^Vampire_4_NearsightAOE_Source$/, { ability: "Leer", shape: "badge" }],
    [/^Vampire_Q_Heal_HealPool/, { ability: "Devour", shape: "badge", small: true, unlisted: true, label: "Soul orb" }],
    // Fade
    [/^BountyHunter_E_LoSReveal_Source_Reactivate$/, { ability: "Haunt", shape: "reveal", r: 1500 }],
    [/^BountyHunter_Q_Tether_SphereExpansion$/, { ability: "Seize", shape: "area", r: 600 }],
    // Nightfall: 40 by 20 m from its object (2 m ahead of Fade), crossed in 10 ticks 0.355 s apart. Its object
    // lives on for the marks; the wave shows for the sweep and a fade after it.
    [/^BountyHunter_X_WaveForm$/, { ability: "Nightfall", shape: "box", len: 4000, width: 2000, sweep: 3.55, pop: 4.2 }],
    [/^BountyHunter_4_WolfHound$/, { ability: "Prowler", shape: "badge", life: 2.5 }],
    // Veto
    [/^Pine_4_UsableTeleport$/, { ability: "Crosscut", shape: "badge" }],
    [/^Pine_Q_SeizeTrap$/, { ability: "Chokehold", shape: "badge" }],
    [/^Pine_Q_Tether_SphereExpansion$/, { ability: "Chokehold", shape: "area", r: 500, part: true }],
    [/^Pine_E_RadEater$/, { ability: "Interceptor", shape: "badge", activeFor: 9.0 }],
    // Viper: the screen is the line it was laid along (`points`), solid while up (`on`).
    [/^Pandemic_E_SmokeScreenManager$/, { ability: "Toxic Screen", shape: "wall" }],
    // Deadlock (2026-10-05: her actors were dropped before; extras.py ARCHETYPE_ALIASES). The mesh is its arms
    // from the root to each node (`arms`), solid while `on`; a sensor's trigger is a short pop.
    [/^Cable_E_CableJam_Root$/, { ability: "Barrier Mesh", shape: "mesh" }],
    [/^Cable_Q_SoundSensor$/, { ability: "Sonic Sensor", shape: "badge" }],
    [/^Cable_Q_SoundSensor_Fissure$/, { ability: "Sonic Sensor", shape: "area", r: 350, part: true, pop: 0.6, label: "Sonic Sensor (went off)" }],
    [/^Cable_4_NetToss$/, { ability: "GravNet", shape: "area", r: 450 }],
    [/^Cable_4_RemovableNet$/, { ability: "GravNet", shape: "hidden" }],
    [/^Cable_X_FishingHook$/, { ability: "Annihilation", shape: "badge" }],
    [/^Cable_X_FishingHook_Cage$/, { ability: "Annihilation", shape: "area", r: 250, part: true, label: "Annihilation (caught)" }],
    // Vyse's Shear: its line (`line`), dashed until raised, solid while `raised` (Nox_Wall is that raised wall).
    [/^Nox_WallTrap$/, { ability: "Shear", shape: "shear" }],
    [/^Nox_Wall$/, { ability: "Shear", shape: "hidden" }],
    // Razorvine lies set from placement until it's triggered, so its close says nothing ahead: no timer.
    [/^Nox_BarbedWire$/, { ability: "Razorvine", shape: "area", r: 625, untimed: true }],
    // Arc Rose: a burst at each flash (`fx`, when the extractor saw Vyse trigger it). Flashing doesn't use it up (the
    // owner): it stays until it closes, shot or pulled back, or at the round's end.
    [/^Nox_StealthingTrap_Flash/, { ability: "Arc Rose", shape: "badge", burst: 0.8 }],
    [/^Nox_DisarmPulse$/, { ability: "Steel Garden", shape: "area", r: 2800 }],
    // Killjoy: Lockdown's 32.5 m dome counts down its 13 s windup; the detain is a burst over the same dome.
    [/^Killjoy_E_Turret$/, { ability: "TURRET", shape: "badge", cone: 50, coneLen: 2000 }],
    [/^Killjoy_Q_StealthAlarmbot$/, { ability: "ALARMBOT", shape: "badge", trip: 550 }],
    [/^Killjoy_4_BeeSwarm_Damage$/, { ability: "Nanoswarm", shape: "area", r: 450 }],
    [/^Killjoy_X_Bomb$/, { ability: "Lockdown", shape: "area", r: 3250 }],
    [/^Killjoy_X_Shockwave$/, { ability: "Lockdown", shape: "area", r: 3250, pop: 1.0, unlisted: true, label: "Lockdown (detain)" }],
    // Harbor: High Tide's wall rises along its orb's flight, from Harbor to wherever the orb is.
    [/^Mage_Q_WallManager$/, { ability: "High Tide", shape: "wall", trace: "Mage_Q_Wall" }],
    // Reckoning: a wave 21 m wide that rolls 34 m out at 8 m/s (its five chunks are the wave's width).
    [/^Mage_X_TidalWave$/, { ability: "Reckoning", shape: "box", len: 3400, width: 2100, sweep: 4.25, pop: 4.8 }],
    [/^Mage_X_TidalWave_Chunk$/, { ability: "Reckoning", shape: "hidden" }],
    // Cove: a 4.6 m sphere (wiki) where the orb lands, its object living as long as it stands (about 20 s, less when
    // its shield is broken). Storm Surge: its object is the 0.6 s windup before a 6 m nearsight and slow (wiki), so its
    // timer runs down to the burst. Both are objects only in 13.08 replays; their thrown orbs are projectiles.
    [/^Mage_E_WorldSmoke$/, { ability: "Cove", shape: "smoke", r: 460 }],
    [/^Mage_4_SplashGrenade$/, { ability: "Storm Surge", shape: "area", r: 600 }],
    // Neon: Fast Lane's two walls, 3.5 m apart, from 1.5 m behind Neon to 45 m ahead; its object is on her.
    // Terrain stops the walls short in game; the replay doesn't record where, so they're drawn at full length.
    [/^Sprinter_4_Tunnel$/, { ability: "Fast Lane", shape: "lanes", from: -150, len: 4650, width: 350 }],
    // Relay Bolt: a 5 m concuss where it lands, 1 s after (its object's life): the timer counts that down.
    [/^Sprinter_Q_ElectricSphere$/, { ability: "Relay Bolt", shape: "area", r: 500 }],
    // KAY/O: NULL/cmd's pulses (42.5 m, one every 3 s) go out from him; the manager is the cast, drawn as a timer
    // round him (12.75 s: 16 of the 17 live casts the round didn't end). A downed KAY/O is his revive point.
    [/^Grenadier_X_UltPulseManager$/, { ability: "NULL/cmd", shape: "carried", carried: 12.75 }],
    [/^Grenadier_X_UltPulse$/, { ability: "NULL/cmd", shape: "area", r: 4250, pop: 1.0, unlisted: true, label: "NULL/cmd pulse" }],
    [/^Grenadier_X_RechargeUsable$/, { ability: "NULL/cmd", shape: "badge", part: true, label: "NULL/cmd (downed KAY/O)" }],
    // Skye's ult; Yoru's teleport beacon.
    [/^Guide_X_Pack$/, { ability: "Seekers", shape: "badge", life: 15.25 }],
    [/^Stealth_E_Teleporter(Moving|Stationary)_FakeTP$/, { ability: "GATECRASH", shape: "badge" }],
    // Omen's ult destination while he channels; Waylay's return point.
    [/^Wraith_X_GlobalTeleport_Intention$/, { ability: "From the Shadows", shape: "badge", label: "From the Shadows (destination)" }],
    [/^Pandemic_4_SmokeZone$/, { ability: "Poison Cloud", shape: "smoke", r: 450 }],
    [/^Pandemic_X_Circular$/, { ability: "Viper's Pit", shape: "smoke", r: 900 }],
    [/^Pandemic_AcidMolotov_NewMolotov$/, { ability: "Snake Bite", shape: "area", r: 450 }],
    // Jett
    [/^Wushu_4_SmokeZone$/, { ability: "Cloudburst", shape: "smoke", r: 335 }],
    // Breach: both objects spawn 800 units ahead of Breach along its aim, where the wiki starts both areas.
    // Fault Line is 8 m wide and 8 to 56 m long over a 1 s charge, taken as even: with the row's `charge` (condenser
    // revision 19, extras.fault_line_charge) that length, solid; without it the full reach, dashed (`reach`). It fires
    // 1.1 s after the cast (its own effect). Rolling Thunder: 32 by 18 m, 8 ticks 0.255 s
    // apart after a 0.6 s delay. Aftershock's blasts hit at +2.2/+2.8 s (wiki); no fx recorded, checked on 88f60040.
    [/^Breach_E_SweetSpotFissure$/, { ability: "Fault Line", shape: "box", len: 5600, width: 800, reach: true, pop: 0.8,
                                                chargeLen: [800, 5600], label: "Fault Line (reach drawn at full charge)" }],
    [/^Breach_X_Shockwave$/, { ability: "Rolling Thunder", shape: "box", len: 3200, width: 1800, sweep: 2.6, pop: 3.0 }],
    [/^Breach_4_FusionBlast$/, { ability: "Aftershock", shape: "area", r: 300, capsule: 1000, pop: 0.6, pulses: [2.2, 2.8] }],
    // KAY/O: ZERO/point's knife pulses 1 s after it sticks; its object lingers 15 s in the replay.
    [/^Grenadier_E_SuppressionPulse$/, { ability: "ZERO/point", shape: "area", r: 700, pop: 1.0 }],
    [/^Grenadier_Q_SemtexBasic_Zone$/, { ability: "FRAG/ment", shape: "area", r: 400, pop: 0.6,
                                      pulses: [0.5, 1.5, 2.5, 3.5], part: true, unlisted: true }],
    // Tejo
    [/^Cashew_4_SonarPing$/, { ability: "Stealth Drone", shape: "reveal", r: 1000 }],
    [/^Cashew_4_Spider_LockOn$/, { ability: "Stealth Drone", shape: "badge", life: 6.6 }],
    [/^Cashew_E_Explosion$/, { ability: "Guided Salvo", shape: "area", r: 450 }],
    [/^Cashew_E_MapMissileMarker/, { ability: "Guided Salvo", shape: "badge", small: true, unlisted: true, label: "Guided Salvo target" }],
    [/^Cashew_E_AirStrikeMortar$/, { ability: "Guided Salvo", shape: "hidden" }],
    [/^Cashew_Q_ShellShockGrenade/, { ability: "Special Delivery", shape: "area", r: 500, pop: 0.8 }],
    // Armageddon: the manager is the cast, at the strip's start with the strike's yaw: the 32 by 12 m strip it
    // targets, dashed. Each segment that strikes spawns 0.25 s after the last, 2 m on along the yaw (centred on
    // its object), a 2 by 12 m bar; only the ones that struck exist. Measured on three local exports, 2026-10-18.
    [/^Cashew_X_Segment$/, { ability: "Armageddon", shape: "box", from: -100, len: 200, width: 1200, bare: true,
                             unlisted: true, label: "Armageddon strike" }],
    [/^Cashew_X_SegmentManager$/, { ability: "Armageddon", shape: "box", len: 3200, width: 1200, reach: true }],
    // Brimstone
    [/^Sarge_4_Smoke_Production/, { ability: "Sky Smoke", shape: "smoke", r: 415 }],
    [/^Sarge_4_SmokeManager/, { ability: "Sky Smoke", shape: "hidden" }],
    [/^Sarge_Q_Molotov_Production$/, { ability: "Incendiary", shape: "area", r: 450 }],
    [/^Sarge_E_SpeedStim$/, { ability: "Stim Beacon", shape: "area", r: 500 }],
    [/^Sarge_X_OrbitalStrike/, { ability: "Orbital Strike", shape: "area", r: 900 }],
    // Yoru
    [/^Stealth_4_Decoy_V2$/, { ability: "FAKEOUT", shape: "badge", life: 11.0 }],
    [/^Stealth_DecoySpawner$/, { ability: "FAKEOUT", shape: "hidden" }],
    // Miks (`Thumper` objects are read as Miks's: see extras.CODE_ALIASES)
    [/^Iris_E_Smoke$/, { ability: "Waveform", shape: "smoke", r: 400 }],
    // Bassquake: a 60° cone 40 m out from Miks, released after a 1.6 s channel.
    [/^Iris_X_SonicWave$/, { ability: "Bassquake", shape: "cone", r: 4000, angle: 60, sweep: 1.6, pop: 2.2 }],
    // M-pulse pulses at +0, +2 and +4 s (its own effects): a ring each, not a 5 s disc.
    [/^Iris_Concuss$/, { ability: "M-pulse", shape: "area", r: 500, pop: 0.8 }],
    [/^Iris_ConcussPulse$/, { ability: "M-pulse", shape: "hidden" }],
    // Harmonize is a buff with no object; M-pulse's heal-mode object lives 5.0 s.
    [/^Iris_Heal$/, { ability: "M-pulse", shape: "area", r: 500, pop: 0.8, pulses: [0, 2, 4], label: "M-pulse (heal)" }]
  ];

  // A line ability's two ends in minimap uv, from its yaw (degrees on the map: 0 = +u, 90 = +v):
  // `along` the yaw from `from` to `from + len` world units, or `across` it, centred; `full` runs
  // the length of the map both ways (Astra's divide). Null without a yaw.
  function lineEnds(a, style, uvPerUnit) {
    if (a.yaw === null || a.yaw === undefined) return null;
    var rad = a.yaw * Math.PI / 180, du = Math.cos(rad), dv = Math.sin(rad);
    if (style.dir === "across") { var tmp = du; du = -dv; dv = tmp; }
    var lo, hi;
    if (style.full) { lo = -20000; hi = 20000; }
    else if (style.dir === "across") { lo = -style.len * uvPerUnit / 2; hi = style.len * uvPerUnit / 2; }
    else { lo = (style.from || 0) * uvPerUnit; hi = lo + style.len * uvPerUnit; }
    return [[a.u + du * lo, a.v + dv * lo], [a.u + du * hi, a.v + dv * hi]];
  }

  // A capsule extends from its stuck point along the map yaw, in the same units as boxes.
  function capsuleEnds(a, style, uvPerUnit) {
    if (a.yaw === null || a.yaw === undefined) return null;
    var rad = a.yaw * Math.PI / 180, len = style.capsule * uvPerUnit;
    return [[a.u, a.v], [a.u + Math.cos(rad) * len, a.v + Math.sin(rad) * len]];
  }

  // A box ability's corners in minimap uv, from its yaw like lineEnds: `from` to `from + len` world units along
  // it and `width` across, centred. f0..f1 cut a share of that length (a sweep's front). In order: near left,
  // far left, far right, near right, so the two long sides are 0-1 and 3-2 (Fast Lane's walls). Null without a yaw.
  function boxCorners(a, style, uvPerUnit, f0, f1) {
    if (a.yaw === null || a.yaw === undefined) return null;
    var rad = a.yaw * Math.PI / 180, du = Math.cos(rad), dv = Math.sin(rad);
    var from = (style.from || 0) * uvPerUnit, len = style.len * uvPerUnit, half = style.width * uvPerUnit / 2;
    var lo = from + len * (f0 === undefined ? 0 : f0), hi = from + len * (f1 === undefined ? 1 : f1);
    var pu = -dv * half, pv = du * half;
    return [[a.u + du * lo + pu, a.v + dv * lo + pv], [a.u + du * hi + pu, a.v + dv * hi + pv],
            [a.u + du * hi - pu, a.v + dv * hi - pv], [a.u + du * lo - pu, a.v + dv * lo - pv]];
  }

  // A wall laid along a projectile's flight (Harbor's High Tide follows its orb): {index of the wall: that
  // flight}, from the same owner's projectile of the style's `trace` archetype spawned closest to it, within 0.5 s.
  function traceWalls(abilities) {
    var out = {};
    (abilities || []).forEach(function (a, i) {
      if (a.kind === "Projectile" || a.kind === "Bomb" || !a.name) return;
      var trace = abilityStyle(a).trace;
      if (!trace) return;
      var best = null;
      abilities.forEach(function (p) {
        if (p.kind !== "Projectile" || p.code + "_" + p.name !== trace || p.slot !== a.slot || !p.flight) return;
        var gap = Math.abs(p.t0 - a.t0);
        if (gap <= 0.5 && (!best || gap < Math.abs(best.t0 - a.t0))) best = p;
      });
      if (best) out[i] = best.flight;
    });
    return out;
  }

  // A projectile in flight (2026-10-05): drawn on its own layer ("projectiles", on by default), at its recorded
  // flight's place at t (`flight`, [[t, u, v, z], ...]) or, with no flight, at its spawn point; never with an
  // invented path. `width` (world units): a wide shape, drawn as a band across its travel (Paranoia).
  var PROJECTILE_STYLES = [
    [/^Wraith_Q_NearsightMissile$/, { ability: "Paranoia", width: 650 }],
    [/^Grenadier_C_Flash(_Underhand)?$/, { ability: "FLASH/drive" }],
    [/^Grenadier_E_SuppressionBlade$/, { ability: "ZERO/point" }],
    [/^Grenadier_Q_SemtexBasic$/, { ability: "FRAG/ment" }],
    [/^Phoenix_E_FlareCurve/, { ability: "Curveball" }],
    [/^Phoenix_Q_FlameWall/, { ability: "Blaze" }],
    // Hush: Flashbulb (overhand and underhand throws, styled like Grenadier's FLASH/drive), Displacement's dice, Suspension's missile.
    [/^Paprika_Q_RedirectFlash(_Underhand)?$/, { ability: "Flashbulb" }],
    [/^Paprika_E_RedirectPull$/, { ability: "Displacement" }],
    [/^Paprika_X_FullBendPop$/, { ability: "Suspension" }],
    [/^Cable_4_NetToss$/, { ability: "GravNet" }],
    [/^Cable_E_CableJam$/, { ability: "Barrier Mesh" }]
  ];

  function projectileStyle(ability) {
    var key = ability.code + "_" + ability.name;
    for (var i = 0; i < PROJECTILE_STYLES.length; i++) {
      if (PROJECTILE_STYLES[i][0].test(key)) {
        var st = PROJECTILE_STYLES[i][1];
        return { label: st.ability, ability: st.ability, agent: ability.agent, shape: "projectile", width: st.width };
      }
    }
    return { label: ability.name.replace(/_/g, " "), agent: ability.agent, shape: "projectile" };
  }

  // Where a projectile is at t: its flight's place (interpolated), or its spawn point when it has no flight;
  // null outside its life. `moving` says whether the place came from a recorded flight.
  function projectileAt(a, t) {
    var end = typeof a.t1 === "number" ? a.t1 : a.t0;
    if (t < a.t0 || t > end) return null;
    var at = a.flight && a.flight.length > 1 ? pathAt(a.flight, t) : null;
    if (at) return { u: at.u, v: at.v, moving: true };
    if (a.flight && a.flight.length > 1) {
      var last = t < a.flight[0][0] ? a.flight[0] : a.flight[a.flight.length - 1];
      return { u: last[1], v: last[2], moving: true };
    }
    return { u: a.u, v: a.v, moving: false };
  }

  // FRAG/ment's area starts at the recorded landing; it is a later part of the projectile's use.
  function fragmentZones(abilities) {
    var zones = [];
    (abilities || []).forEach(function (a, i) {
      if (a.kind !== "Projectile" || a.code !== "Grenadier" || a.name !== "Q_SemtexBasic" ||
          !a.flight || !a.flight.length) return;
      var last = a.flight[a.flight.length - 1];
      zones.push({ kind: "GameObject", code: "Grenadier", name: "Q_SemtexBasic_Zone", agent: a.agent, slot: a.slot,
                   u: last[1], v: last[2], t0: last[0], t1: typeof a.t1 === "number" ? a.t1 : last[0] + 3.5,
                   zoneOf: i });
    });
    return zones;
  }

  // A thrown object whose throw is also a projectile row with a recorded flight: that flight is drawn, not the
  // throw's arc too.
  function throwShownAsProjectile(a, abilities) {
    if (!a.thrown) return false;
    return (abilities || []).some(function (p) {
      return p.kind === "Projectile" && p.code === a.code && p.flight && p.flight.length > 1 &&
        Math.abs(p.t0 - a.thrown.t0) <= 0.05;
    });
  }

  // A Barrier Mesh's arms standing at t (each [u, v] of its node): the mesh is solid (`on`), the arm not gone.
  function meshArmsAt(a, t) {
    if (!wallUp(a, t)) return [];
    return (a.arms || []).filter(function (arm) { return arm[3] === null || arm[3] === undefined || t < arm[3]; })
      .map(function (arm) { return [arm[0], arm[1]]; });
  }

  // A Barrier Orb's segments standing at t: [[u, v], ...] of the intact ones.
  function sageSegmentsAt(a, t) {
    return (a.segments || []).filter(function (sg) { return sg[2] <= t && (sg[3] === null || sg[3] === undefined || t < sg[3]); })
      .map(function (sg) { return [sg[0], sg[1]]; });
  }

  // A Shear at t: "set" (its line waits), "raised" or null (no line).
  function shearAt(a, t) {
    if (!a.line) return null;
    var up = a.raised && a.raised[0] <= t && (a.raised[1] === null || a.raised[1] === undefined || t <= a.raised[1]);
    return up ? "raised" : "set";
  }

  function utilLookOf(style) {
    var look = style.look, settings = {};
    if (typeof look === "string") return { kind: look, settings: settings };
    if (look && typeof look === "object") {
      Object.keys(look).forEach(function (key) { if (key !== "kind") settings[key] = look[key]; });
    }
    return { kind: (look && look.kind) || (style.shape === "smoke" ? "glass" : "grain"), settings: settings };
  }

  function abilityStyle(ability) {
    if (ability.kind === "Bomb") return { label: "Spike", shape: "spike" };
    if (ability.kind === "Projectile") return projectileStyle(ability);
    var key = ability.code + "_" + ability.name;
    for (var i = 0; i < ABILITY_STYLES.length; i++) {
      if (ABILITY_STYLES[i][0].test(key)) {
        var style = ABILITY_STYLES[i][1];
        // A charged reach (Fault Line): its length from the row's `charge` (s, at most 1), when the extractor found it.
        var charged = style.chargeLen && typeof ability.charge === "number";
        var len = charged ? style.chargeLen[0] + (style.chargeLen[1] - style.chargeLen[0]) * Math.min(1, ability.charge)
          : style.len;
        var label = style.label || style.ability;
        if (charged) label = style.ability + " (charged " + ability.charge.toFixed(2) + " s: " + Math.round(len / 100) + " m)";
        return {
          ability: style.ability, agent: style.agent || ability.agent, shape: style.shape, r: style.r,
          badge: style.badge === undefined ? style.shape !== "smoke" : style.badge, look: utilLookOf(style),
          small: !!style.small, unlisted: !!style.unlisted, label: label,
          faint: !!style.faint, dir: style.dir, len: len, from: style.from, full: !!style.full, aim: !!style.aim,
          pop: style.pop, pulses: style.pulses, capsule: style.capsule, burst: style.burst, part: !!style.part,
          width: style.width, sweep: style.sweep, trace: style.trace, bare: !!style.bare,
          reach: !!style.reach && !(style.chargeLen && typeof ability.charge === "number"),
          angle: style.angle, untimed: !!style.untimed, tail: style.tail !== false,
          life: style.life, carried: style.carried, trip: style.trip, cone: style.cone, coneLen: style.coneLen,
          activeFor: style.activeFor
        };
      }
    }
    return { label: ability.name.replace(/_/g, " "), agent: ability.agent, shape: "badge", badge: true,
      look: utilLookOf({ shape: "badge" }) };
  }

  // A W-e utility cast's ability id ("omen_paranoia", "phoenix_curveball_left") -> {agent, ability}.
  var UTIL_ABILITIES = {
    omen_paranoia: ["Omen", "Paranoia"], skye_guiding_light: ["Skye", "Guiding Light"],
    phoenix_curveball_left: ["Phoenix", "Curveball"], phoenix_curveball_right: ["Phoenix", "Curveball"],
    hush_flashbulb_overhand: ["Hush", "Flashbulb"], hush_flashbulb_underhand: ["Hush", "Flashbulb"]
  };

  function utilAbility(id) {
    var known = UTIL_ABILITIES[id];
    if (known) return { agent: known[0], ability: known[1] };
    var parts = String(id || "").split("_").filter(function (w) { return w && w !== "left" && w !== "right"; });
    var title = function (w) { return w.charAt(0).toUpperCase() + w.slice(1); };
    return parts.length > 1 ? { agent: title(parts[0]), ability: parts.slice(1).map(title).join(" ") } : { agent: null, ability: id };
  }

  // Where a moving pawn (a drone) is at t, from its [[t, u, v], ...] path, or null outside it.
  function pathAt(path, t) {
    if (!path || !path.length || t < path[0][0] || t > path[path.length - 1][0]) return null;
    for (var i = 1; i < path.length; i++) {
      if (path[i][0] >= t) {
        var p = path[i - 1], q = path[i], f = q[0] > p[0] ? (t - p[0]) / (q[0] - p[0]) : 0;
        return { u: p[1] + (q[1] - p[1]) * f, v: p[2] + (q[2] - p[2]) * f };
      }
    }
    return { u: path[0][1], v: path[0][2] };
  }

  // Abilities showing at time t: spawned by t and not yet closed (an unclosed one lasts the round).
  // Scheduled pulses last through the final pop, even past close, but never past the round's end.
  // A brief one (Regrowth's heal pulse lives 0.3 s) stays for ABILITY_MIN_S, fading after its close.
  var ABILITY_MIN_S = 1.0;

  // When an ability is gone: its close, or for a Shear its raised wall's (the trap row closes as the wall rises, and
  // `raised` = [up, down | null] carries the wall on); null for the round's end.
  function closeOf(a) {
    if (a.raised && a.raised.length === 2) return a.raised[1] === null || a.raised[1] === undefined ? null : Math.max(a.raised[1], a.t1);
    return a.t1 === null || a.t1 === undefined ? null : a.t1;
  }

  function abilitiesAt(abilities, t, tEnd) {
    return (abilities || []).filter(function (a) {
      var close = closeOf(a);
      var until = close === null ? tEnd : Math.max(close, a.t0 + ABILITY_MIN_S);
      var pop = a.kind === "Projectile" || a.kind === "Bomb" || !a.name ? undefined : abilityStyle(a).pop;
      if (pop !== undefined) until = popTimesTimed(a) ? Math.min(tEnd, popUntil(a, pop)) : Math.min(until, popUntil(a, pop));
      // Shot and destroyed before its object closed (a camera, a trip): going off never counts.
      if (typeof a.gone === "number") until = Math.min(until, a.gone + GONE_S);
      return a.t0 <= t && t <= until;
    });
  }

  var GONE_S = 0.6;
  var INTERCEPT_LINE_S = 1.0;   // how long the line to what an Interceptor stopped stays, fading

  // Placed sentinel utility that dies with its owner (the control engine's Q71 set: Cypher's trip and
  // camera, Killjoy's turret and alarmbot, Chamber's trap). Drawn grey from the owner's death on.
  var DIES_WITH_OWNER = /^(Gumshoe_4_TripWire|Gumshoe_E_PossessableCamera|Killjoy_E_Turret|Killjoy_Q_StealthAlarmbot|Deadeye_E_Trap)$/;

  function utilDownAt(a, alive, t, tEnd) {
    if (a.slot === null || a.slot === undefined || !DIES_WITH_OWNER.test(a.code + "_" + a.name)) return false;
    return !aliveAt((alive || {})[String(a.slot)], t, tEnd);
  }

  // A placed device (Cypher's trips and camera, Killjoy's turret and alarmbot, Chamber's trap) is off while its owner
  // is suppressed, and back on when that ends (the engine's rule, app/control/engine.py RoundInputs._suppressed_spans):
  // KAY/O's `suppressed` statuses, Undercut's Fragile (Suppress for the same 4 s), and Tejo's Stealth Drone pulse
  // (its reveal row; Suppress 8 s). Kill Contract's arena is utilInArenaAt, below.
  var SUPPRESSIBLE = /^(Gumshoe_4_TripWire|Gumshoe_4_TripWire_SecondWire|Gumshoe_E_PossessableCamera|Killjoy_E_Turret|Killjoy_Q_StealthAlarmbot|Deadeye_E_Trap)$/;
  var SUPPRESSING_STATUS = /^Sequoia_Q_FragileMissile_TrajectoryWarning$/;
  var SUPPRESSING_REVEAL_S = { Cashew_4_SonarPing: 8.0 };

  function utilSuppressedAt(a, statuses, t, reveals) {
    if (a.slot === null || a.slot === undefined || !SUPPRESSIBLE.test(a.code + "_" + a.name)) return false;
    var byStatus = statusesAt(statuses, t).some(function (st) {
      return st.target === a.slot && (st.status === "suppressed" || SUPPRESSING_STATUS.test(st.code + "_" + st.name));
    });
    return byStatus || (reveals || []).some(function (rv) {
      var s = condOwn(SUPPRESSING_REVEAL_S, rv.code + "_" + rv.name);
      return s !== undefined && rv.target === a.slot && rv.t0 <= t && t < rv.t0 + s;
    });
  }

  // Placed util is off while its owner is inside Iso's Kill Contract, the same as while suppressed. The duel's arena
  // is off the map: both duellists' tracks jump to a segment at z ~ -4990 from 1.33 s after the cast (17 of 17 casts
  // that caught someone in four live matches, 2026-11-14; a miss has none), the loser's ending at their death and
  // Iso's about 2.5 s later. Any tracked z below ARENA_Z is that arena.
  var ARENA_Z = -2500;     // world dm: the engine's ARENA_Z_M (-250 m)

  // Whether a slot's track puts it in the Kill Contract arena at t (a live sample only, not last-known).
  function inArenaAt(segments, t) {
    for (var s = 0; s < (segments || []).length; s++) {
      var seg = segments[s];
      if (!seg.length || t < seg[0].t || t > seg[seg.length - 1].t) continue;
      var lo = 0, hi = seg.length - 1;
      while (hi - lo > 1) {
        var mid = (lo + hi) >> 1;
        if (seg[mid].t <= t) lo = mid; else hi = mid;
      }
      return typeof seg[lo].z === "number" && seg[lo].z < ARENA_Z;
    }
    return false;
  }

  // Where a slot shows on the map at t: trackAt, except that inside the Kill Contract arena (whose tracked place is
  // off the map) it is the last place they stood on the map before the duel took them, flagged `arena`. Their death
  // X in the duel goes there too. Null when trackAt is, or when nothing on the map came before the arena.
  function mapPlaceAt(segments, t) {
    var at = trackAt(segments, t);
    if (!at) return null;
    var latest = null, before = null;      // the latest sample at or before t, and the latest on the map before it
    (segments || []).forEach(function (seg) {
      seg.forEach(function (p) {
        if (p.t > t) return;
        if (!latest || p.t >= latest.t) latest = p;
      });
    });
    if (!latest || typeof latest.z !== "number" || latest.z >= ARENA_Z) return at;
    (segments || []).forEach(function (seg) {
      seg.forEach(function (p) {
        if (p.t <= latest.t && !(typeof p.z === "number" && p.z < ARENA_Z) && (!before || p.t >= before.t)) before = p;
      });
    });
    if (!before) return null;
    return { u: before.u, v: before.v, yaw: before.yaw, live: at.live, arena: true };
  }

  function utilInArenaAt(a, tracks, t) {
    if (a.slot === null || a.slot === undefined || !SUPPRESSIBLE.test(a.code + "_" + a.name)) return false;
    return inArenaAt((tracks || {})[String(a.slot)], t);
  }

  // True when times come from the style's pulse schedule, even when close clips every pulse.
  function popTimesTimed(a) {
    return !(a.fx && a.fx.length) && !!(a.name && abilityStyle(a).pulses);
  }

  // Recorded effects take precedence; otherwise use the clipped pulse schedule, or spawn for an untimed pop.
  function popTimes(a) {
    if (a.fx && a.fx.length) return a.fx;
    if (popTimesTimed(a)) {
      var close = closeOf(a);
      // Stored times have millisecond precision; allow only addition's rounding error at close.
      return abilityStyle(a).pulses.map(function (offset) { return a.t0 + offset; })
        .filter(function (t) { return close === null || t <= close + 1e-6; });
    }
    return [a.t0];
  }

  function popUntil(a, pop) {
    var pops = popTimes(a);
    if (pops.length) return pops[pops.length - 1] + pop;
    var close = closeOf(a);
    return close === null ? a.t0 : close;
  }

  // The statuses on players at t (concussed, hindered, suppressed, fragile, tethered, decayed, slowed, netted, ...).
  function statusesAt(statuses, t) {
    return (statuses || []).filter(function (st) {
      return st.t0 <= t && t <= (typeof st.t1 === "number" ? st.t1 : st.t0 + 1);
    });
  }

  // ------------------------------------------------------------ player conditions as [t0, t1) (pure; tested in node)
  // A line-for-line mirror of app/replays/status_intervals.py (normalize_conditions; see its docstring). The
  // fallback durations are the engine's (CONDITION_POLICY == status_intervals.POLICY, checked by
  // tests/replays/test_replay_viewer.py), so the browser and map control can't drift apart.
  var CONDITION_POLICY = {
    flash_full_s: { phoenix: 1.5, yoru: 1.5, breach: 2.25, kayo: 2.25, skye: 2.25 },
    flash_default_s: 1.5, flash_fuse_s: 0.5, nearsight_s: { omen_paranoia: 2.0 },
    nearsight_default_s: 1.0, status_default_s: 1.0
  };
  var CONDITION_OF_KIND = { flash: "blinded", nearsight: "nearsighted" };

  function condNum(x) { return typeof x === "number" && isFinite(x) ? x : null; }
  function condSlot(x) { return typeof x === "number" && Number.isInteger(x) && x >= 0 && x <= 9 ? x : null; }
  function condIsRow(e) { return e !== null && typeof e === "object" && !Array.isArray(e); }
  function condOwn(table, key) { return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined; }

  function flashFallbackS(ability) {
    var head = (typeof ability === "string" ? ability : "").split("_")[0];
    var s = condOwn(CONDITION_POLICY.flash_full_s, head);
    return s === undefined ? CONDITION_POLICY.flash_default_s : s;
  }

  function nearsightFallbackS(ability) {
    var s = typeof ability === "string" ? condOwn(CONDITION_POLICY.nearsight_s, ability) : undefined;
    return s === undefined ? CONDITION_POLICY.nearsight_default_s : s;
  }

  function condSameBy(a, b) {
    if (a == null || b == null) return a == null && b == null;
    return typeof a !== "boolean" && typeof b !== "boolean" && a === b;
  }

  function condRaw(util) {
    var out = [];
    (Array.isArray(util) ? util : []).forEach(function (e) {
      if (!condIsRow(e)) return;
      var k = e.k;
      if (k === "flash" || k === "nearsight") {
        var c = CONDITION_OF_KIND[k];
        if (Array.isArray(e.hits)) {
          e.hits.forEach(function (hit) {
            if (!Array.isArray(hit) || hit.length !== 3) return;
            var slot = condSlot(hit[0]), t = condNum(hit[1]), dur = hit[2];
            if (slot === null || t === null) return;
            if (dur === null || dur === undefined) {
              var fallback = k === "flash" ? flashFallbackS(e.ability) : CONDITION_POLICY.nearsight_default_s;
              out.push([slot, c, t, t + fallback, true, e]);
            } else if (condNum(dur) !== null && dur > 0) {
              out.push([slot, c, t, t + dur, false, e]);
            }
          });
          return;
        }
        var t0 = condNum(e.t);
        if (t0 === null) return;
        var start, len;
        if (k === "flash") {
          start = t0 + CONDITION_POLICY.flash_fuse_s;
          for (var i = 0; i < util.length; i++) {
            var a = util[i];
            if (condIsRow(a) && a.k === "ability" && condSameBy(a.by, e.by) && condIsRow(a.thrown) &&
                condNum(a.thrown.t0) === t0 && condNum(a.t) !== null) { start = a.t; break; }
          }
          len = flashFallbackS(e.ability);
        } else {
          start = t0;
          len = nearsightFallbackS(e.ability);
        }
        (Array.isArray(e.targets) ? e.targets : []).forEach(function (target) {
          if (condSlot(target) !== null) out.push([target, c, start, start + len, true, e]);
        });
      } else if (k === "status") {
        var slot = condSlot(e.target), t = condNum(e.t), status = e.status;
        if (slot === null || t === null || typeof status !== "string" || !status) return;
        if (e.t1 === null || e.t1 === undefined) {
          out.push([slot, status, t, t + CONDITION_POLICY.status_default_s, true, e]);
        } else if (condNum(e.t1) !== null && e.t1 > t) {
          out.push([slot, status, t, e.t1, false, e]);
        }
      }
    });
    return out;
  }

  function condAbility(e) {
    if (typeof e.ability === "string" && e.ability) return e.ability;
    var code = e.code, name = e.name;
    return typeof code === "string" && code && typeof name === "string" && name ? code + "_" + name : null;
  }

  // [alive at t0, the end of that life or null when open]. Unknown lives cut nothing.
  function condLifeEnd(alive, slot, t0) {
    if (!condIsRow(alive) || !Array.isArray(condOwn(alive, String(slot)))) return [true, null];
    var lives = alive[String(slot)];
    for (var i = 0; i < lives.length; i++) {
      var life = lives[i];
      if (!Array.isArray(life) || life.length < 2 || condNum(life[0]) === null) continue;
      var end = condNum(life[1]);
      if (life[0] <= t0 && (end === null || t0 < end)) return [true, end];
    }
    return [false, null];
  }

  // {slot: [{c, t0, t1, est, src:[{k, by, ability, t0, t1, est}]}]}: each slot's conditions, cut at the end of the
  // life they start in and at tEnd, same-condition overlaps merged for display.
  function normalizeConditions(util, alive, tEnd) {
    var groups = {}, order = [];
    condRaw(util).forEach(function (r) {
      var slot = r[0], c = r[1], t0 = r[2], t1 = r[3], est = r[4], e = r[5];
      var life = condLifeEnd(alive, slot, t0);
      if (!life[0]) return;
      if (life[1] !== null) t1 = Math.min(t1, life[1]);
      if (condNum(tEnd) !== null) t1 = Math.min(t1, tEnd);
      if (t1 <= t0) return;
      var key = slot + "|" + c;
      if (!condOwn(groups, key)) { groups[key] = { slot: slot, c: c, sources: [] }; order.push(key); }
      groups[key].sources.push({ k: e.k === undefined ? null : e.k, by: condSlot(e.by) !== null ? e.by : null,
                                 ability: condAbility(e), t0: t0, t1: t1, est: est });
    });
    var out = {};
    order.forEach(function (key) {
      var g = groups[key];
      g.sources.sort(function (x, y) { return x.t0 - y.t0 || x.t1 - y.t1; });
      var merged = [];
      g.sources.forEach(function (s) {
        var cur = merged[merged.length - 1];
        if (cur && s.t0 <= cur.t1) {
          cur.t1 = Math.max(cur.t1, s.t1);
          cur.est = cur.est || s.est;
          cur.src.push(s);
        } else {
          merged.push({ c: g.c, t0: s.t0, t1: s.t1, est: s.est, src: [s] });
        }
      });
      out[g.slot] = (out[g.slot] || []).concat(merged);
    });
    Object.keys(out).forEach(function (slot) {
      out[slot].sort(function (x, y) {
        return x.t0 - y.t0 || (x.c < y.c ? -1 : x.c > y.c ? 1 : 0) || x.t1 - y.t1;
      });
    });
    return out;
  }

  // Each status's colour and its label (drawn beside the colour, never colour alone).
  var STATUS_STYLES = {
    concussed: { color: "#f2c230", label: "CONCUSSED" }, hindered: { color: "#4da3ff", label: "HINDERED" },
    suppressed: { color: "#b06cff", label: "SUPPRESSED" }, fragile: { color: "#ff5ea8", label: "FRAGILE" },
    tethered: { color: "#2cd5c4", label: "TETHERED" }, decayed: { color: "#c0463f", label: "DECAYED" },
    slowed: { color: "#7cc9ff", label: "SLOWED" }, hit: { color: "#e8e8e8", label: "HIT" },
    netted: { color: "#8fd14f", label: "NETTED" }, cocooned: { color: "#e07b39", label: "COCOONED" },
    blinded: { color: "#ffffff", label: "BLINDED" }, nearsighted: { color: "#a78bfa", label: "NEARSIGHTED" }
  };

  function statusStyle(name) {
    return STATUS_STYLES[name] || { color: "#e8e8e8", label: String(name || "status").toUpperCase() };
  }

  // How opaque an ability is at t: fading in over its first 0.25 s, and out after its close
  // while it lingers (see abilitiesAt). Scheduled pulses stay opaque past close until their last pop ends.
  function abilityAlpha(a, t) {
    var alpha = Math.min(1, Math.max(0, (t - a.t0) / 0.25)), close = closeOf(a);
    if (close !== null && t > close && !popTimesTimed(a)) {
      alpha *= Math.max(0, 1 - (t - close) / Math.max(0.2, a.t0 + ABILITY_MIN_S - close));
    }
    return alpha;
  }

  // How much of a timed ability's life is left at t: runLeft over its `full` run (the longest of its kind in the
  // match, from extras), never its own close, which would tell a smoke shot down early before it is. null when there
  // is no fixed run to show: no `full` (rows stored before it), no close (it lasts the round), `on` spans (Viper's
  // toggles, so its close says nothing ahead), or once it has closed.
  function timeLeft(a, t) {
    if (a.on || typeof a.t1 !== "number" || !(a.t1 > a.t0) || t > a.t1) return null;
    return typeof a.full === "number" ? runLeft(a.t0, a.full, t) : null;
  }

  // How much of a fixed run of `life` seconds from `from` is left at t: 1 as it starts, 0 at its end; null outside it.
  // A unit's full run (a style's `life`), whatever its row's close says: one cut short is gone before it runs out.
  function runLeft(from, life, t) {
    if (typeof from !== "number" || !(life > 0) || t < from || t > from + life) return null;
    return (from + life - t) / life;
  }

  // A turret's facing at t: its last `yaws` sample at or before t, the first before any (the engine's _yaw_at),
  // else its placed yaw; null with neither.
  function yawAt(a, t) {
    var yaws = a.yaws;
    if (yaws && yaws.length) {
      var yaw = yaws[0][1];
      for (var i = 0; i < yaws.length && yaws[i][0] <= t; i++) yaw = yaws[i][1];
      return yaw;
    }
    return typeof a.yaw === "number" ? a.yaw : null;
  }

  // A Killjoy turret or alarmbot switched off at t (Killjoy out of its range): inside one of its `off` spans.
  function deviceOffAt(a, t) {
    return (a.off || []).some(function (sp) { return sp[0] <= t && (sp[1] === null || sp[1] === undefined || t < sp[1]); });
  }

  // Clove's Not Dead Yet: a life that starts within CLOVE_REVIVE_S of her death (a life ended "kill", not a
  // reconnect) is her ult, and it runs out CLOVE_ULT_S after it starts unless she gets a kill or an assist first
  // (14.11, 14.12 and 14.13 s in the three local exports where it ran out, 2026-10-18). The 3 s is inferred: the
  // three Sage revives seen in live replays came over 5 s after the death, which sets no floor on a Sage revive.
  // Assists are the kill's `assists` (the match's own kill rows, linked by the page); without them, an assist that
  // saved her leaves the timer running out with her still alive.
  var CLOVE_ULT_S = 14.1, CLOVE_REVIVE_S = 3.0;

  // The ults on players at t, each drawn as a timer round its owner: rows whose style is `carried` (NULL/cmd, Run it
  // Back) while open and their owner alive, and Clove's Not Dead Yet from her lives. [{slot, left, until, full, agent,
  // ability}]: `left` as runLeft over `full` seconds, `until` when it ends (sooner when cut short).
  function carriedAt(abilities, blob, t) {
    var out = [], alive = blob.alive || {};
    (abilities || []).forEach(function (a) {
      if (a.kind === "Projectile" || a.kind === "Bomb" || !a.name || a.slot === null || a.slot === undefined) return;
      var style = abilityStyle(a);
      if (!style.carried) return;
      var close = closeOf(a), left = runLeft(a.t0, style.carried, t);
      if (left === null || (close !== null && t > close) || !aliveAt(alive[String(a.slot)], t, blob.t_end)) return;
      out.push({ slot: a.slot, left: left, until: close === null ? a.t0 + style.carried : Math.min(close, a.t0 + style.carried),
                 full: style.carried, agent: style.agent, ability: style.ability });
    });
    (blob.players || []).forEach(function (p) {
      if (p.agent !== "Clove") return;
      var lives = alive[String(p.slot)] || [];
      for (var i = 1; i < lives.length; i++) {
        var died = lives[i - 1][1], from = lives[i][0];
        if (typeof died !== "number" || lives[i - 1][2] !== "kill" || from - died > CLOVE_REVIVE_S) continue;
        var until = from + CLOVE_ULT_S;
        if (typeof lives[i][1] === "number") until = Math.min(until, lives[i][1]);
        (blob.kills || []).forEach(function (k) {
          var hers = (k.killer === p.slot || (k.assists || []).indexOf(p.slot) >= 0) && k.victim !== p.slot;
          if (hers && k.t >= from && k.t < until) until = k.t;
        });
        if (t >= from && t <= until) {
          out.push({ slot: p.slot, left: runLeft(from, CLOVE_ULT_S, t), until: until, full: CLOVE_ULT_S, agent: "Clove",
                     ability: "Not Dead Yet" });
        }
      }
    });
    return out;
  }

  // A signed number with an explicit sign (U+2212 for minus), never colour alone.
  function signed(value) {
    if (value === null || value === undefined || isNaN(value)) return "";
    var n = Math.round(value);
    return n > 0 ? "+" + n : n < 0 ? "−" + Math.abs(n) : "0";
  }

  // Stage 4: the players alive per team at t, from the page's steps [[t, team-1, team-2], ...].
  function aliveCountAt(steps, t) {
    var now = null;
    (steps || []).forEach(function (step) { if (step[0] <= t) now = step; });
    return now ? [now[1], now[2]] : null;
  }

  // The latest analysis state at or before t (state_replay's man-advantage states).
  function stateAt(annotations, t) {
    var now = null;
    ((annotations && annotations.states) || []).forEach(function (s) { if (s.t <= t) now = s; });
    return now;
  }

  // Kills, deaths and assists up to t, per slot, from the blob's kills (assists: the page's
  // `assists` slots on each kill, from the match's own kill rows).
  function tallyAt(kills, t) {
    var out = {};
    var row = function (slot) { return (out[slot] = out[slot] || { k: 0, d: 0, a: 0 }); };
    (kills || []).forEach(function (k) {
      if (k.t > t) return;
      if (k.killer !== k.victim) row(k.killer).k += 1;
      row(k.victim).d += 1;
      (k.assists || []).forEach(function (slot) { if (slot !== k.killer && slot !== k.victim) row(slot).a += 1; });
    });
    return out;
  }

  // Each slot's Impact from kills and deaths up to t (the per-kill split: the killer gains `gain`,
  // the victim loses `loss`), or null when the round's kills carry no split.
  function impactAt(kills, t) {
    var out = {}, any = false;
    (kills || []).forEach(function (k) {
      if (typeof k.gain !== "number") return;
      any = true;
      if (k.t > t) return;
      if (k.killer !== k.victim) out[k.killer] = (out[k.killer] || 0) + k.gain;
      out[k.victim] = (out[k.victim] || 0) - k.loss;
    });
    return any ? out : null;
  }

  // "Next kill": 1 s before the first kill that starts after t (so pressing it again moves on), or null.
  var NEXT_KILL_LEAD_S = 1;

  function nextKillTime(kills, t) {
    var next = null;
    (kills || []).forEach(function (k) {
      var at = Math.max(0, k.t - NEXT_KILL_LEAD_S);
      if (at > t + 0.05 && (next === null || at < next)) next = at;
    });
    return next;
  }

  // "Previous kill": 1 s before the last kill whose lead-in starts before t (so pressing it again
  // keeps going back), or null before the round's first kill.
  function prevKillTime(kills, t) {
    var prev = null;
    (kills || []).forEach(function (k) {
      var at = Math.max(0, k.t - NEXT_KILL_LEAD_S);
      if (at < t - 0.05 && (prev === null || at > prev)) prev = at;
    });
    return prev;
  }

  // The spike at t, from its ability row (kind "Bomb": spawned at the plant, with `defuses`
  // [[from, to | null, slot, finished]]): {plantedAt, slot, left (s to detonation), exploded,
  // halved, defusing: {slot, elapsed, needed, frac} | null, defused: {slot, t} | null}, or null
  // before the plant. A defuse takes DEFUSE_S; once one is held HALF_DEFUSE_S the next needs half.
  var SPIKE_S = 45, DEFUSE_S = 7, HALF_DEFUSE_S = 3.5;

  function spikeAt(abilities, t) {
    var spike = (abilities || []).filter(function (a) { return a.kind === "Bomb" && a.t0 <= t; })[0];
    if (!spike) return null;
    var out = { plantedAt: spike.t0, slot: spike.slot, left: Math.max(0, SPIKE_S - (t - spike.t0)),
                exploded: false, halved: false, defusing: null, defused: null };
    (spike.defuses || []).forEach(function (d) {
      var from = d[0], to = d[1] === null || d[1] === undefined ? Infinity : d[1];
      if (from > t || out.defused) return;
      if (d[3] && to <= t) { out.defused = { slot: d[2], t: to }; return; }
      var held = Math.min(t, to) - from;
      if (t <= to) {
        var needed = out.halved ? HALF_DEFUSE_S : DEFUSE_S;
        out.defusing = { slot: d[2], elapsed: held, needed: needed, frac: Math.min(1, held / needed) };
      }
      if (held >= HALF_DEFUSE_S) out.halved = true;
    });
    out.exploded = !out.defused && t - spike.t0 >= SPIKE_S;
    if (out.defused || out.exploded) out.defusing = null;
    return out;
  }

  // ------------------------------------------------------------ player state at t (pure; tested in node)
  // The round blob's optional `player_state` (app/replays/player_state.py, version 1). validatePlayerState mirrors
  // player_state.validate line for line: an unsupported version or malformed legacy part is unavailable (null),
  // a malformed overheal/decay part is dropped alone, as is a bad entry. indexRoundState indexes one loaded round
  // once (fetchRound) into frozen, sorted arrays
  // that the selectors binary-search, so a frame never rescans the round and no other round's data can reach it.
  // Selectors are right-continuous: the latest entry at or before t, or linear between decay knots of one life.
  // vitalsAt, overhealAt, decayAt, damagedBy, playerSpikeAt and healthPct mirror the Python queries; the parity
  // test in tests/replays/test_viewer_player_state.py runs both.
  var PLAYER_STATE = {
    version: 1, spike_states: ["unknown", "carried", "dropped", "planting", "planted", "defused", "detonated"],
    t_min: -200, t_max: 1000, value_max: 1000, life_max: 63, max_events: 512, max_spike: 128, uv_max: 10000,
    ult_max: 20, max_orbs: 16, max_plants: 32, orb_ends: ["taken", "plant", "round"], charge_keys: ["C", "Q", "E", "X"], charge_max: 9
  };
  var PS_VITAL_KEYS = ["hp", "sh", "mhp", "msh"];

  function psNum(x, lo, hi) { return typeof x === "number" && isFinite(x) && x >= lo && x <= hi ? x : null; }
  function psInt(x, lo, hi) { return typeof x === "number" && Number.isInteger(x) && x >= lo && x <= hi; }
  function psHas(row, key) { return Object.prototype.hasOwnProperty.call(row, key); }
  function psSlotKey(key) { return /^[0-9]$/.test(key); }

  function psVital(e) {
    if (!condIsRow(e)) return null;
    var t = psNum(e.t, PLAYER_STATE.t_min, PLAYER_STATE.t_max);
    if (t === null || !psInt(e.life, 0, PLAYER_STATE.life_max)) return null;
    var out = { t: t, life: e.life };
    for (var i = 0; i < PS_VITAL_KEYS.length; i++) {
      var key = PS_VITAL_KEYS[i];
      if (!psHas(e, key)) return null;
      if (e[key] === null) {
        if (key !== "sh" && key !== "msh") return null;
        out[key] = null;
        continue;
      }
      var value = psNum(e[key], 0, PLAYER_STATE.value_max);
      if (value === null || (key === "mhp" && value <= 0)) return null;
      out[key] = value;
    }
    if ((out.sh === null) !== (out.msh === null)) return null;
    if (psHas(e, "q")) {
      if (e.q !== "start") return null;
      out.q = e.q;
    }
    return out;
  }

  // Revision 32: an overheal point or combined decay knot, including its life.
  function psHealthPoint(e, key) {
    if (!condIsRow(e)) return null;
    var t = psNum(e.t, PLAYER_STATE.t_min, PLAYER_STATE.t_max);
    var value = psNum(e[key], 0, PLAYER_STATE.value_max);
    if (t === null || !psInt(e.life, 0, PLAYER_STATE.life_max) || value === null) return null;
    var out = { t: t, life: e.life };
    out[key] = value;
    if (key === "dec") {
      if (typeof e.unk !== "boolean") return null;
      out.unk = e.unk;
    }
    return out;
  }

  function psSpike(e) {
    if (!condIsRow(e) || PLAYER_STATE.spike_states.indexOf(e.s) < 0) return null;
    var t = psNum(e.t, PLAYER_STATE.t_min, PLAYER_STATE.t_max);
    if (t === null) return null;
    var out = { t: t, s: e.s };
    if (e.slot !== null && e.slot !== undefined) {
      if (!psInt(e.slot, 0, 9)) return null;
      out.slot = e.slot;
    }
    var hasU = e.u !== null && e.u !== undefined, hasV = e.v !== null && e.v !== undefined;
    if (hasU || hasV) {
      if (!psInt(e.u, 0, PLAYER_STATE.uv_max) || !psInt(e.v, 0, PLAYER_STATE.uv_max)) return null;
      out.u = e.u;
      out.v = e.v;
    }
    return out;
  }

  // Time order, source order within a time, except that a completed plant goes after any planting or carried entry
  // of its own time; two records of the winning state naming different slots close the time `unknown`.
  function psSpikeOrder(entries) {
    entries = entries.slice().sort(function (a, b) { return a.t - b.t; });      // stable
    var out = [], i = 0;
    while (i < entries.length) {
      var j = i;
      while (j < entries.length && entries[j].t === entries[i].t) j++;
      var group = entries.slice(i, j);
      if (group.some(function (e) { return e.s === "planted"; })) {
        var early = function (e) { return e.s === "planting" || e.s === "carried"; };
        group = group.filter(early).concat(group.filter(function (e) { return !early(e); }));
      }
      var last = group[group.length - 1];
      if (psHas(last, "slot") && group.some(function (e) {
        return e.s === last.s && psHas(e, "slot") && e.slot !== last.slot;
      })) group = group.concat([{ t: last.t, s: "unknown" }]);
      out = out.concat(group);
      i = j;
    }
    return out;
  }

  // A normalized copy of a `player_state` subsection, or null when it is unavailable.
  function psUltPoint(e) {
    if (!condIsRow(e)) return null;
    var t = psNum(e.t, PLAYER_STATE.t_min, PLAYER_STATE.t_max);
    return t !== null && psInt(e.n, 0, PLAYER_STATE.ult_max) ? { t: t, n: e.n } : null;
  }

  // An ability's charges at t (revision 21): {t, n}.
  function psChargePoint(e) {
    if (!condIsRow(e)) return null;
    var t = psNum(e.t, PLAYER_STATE.t_min, PLAYER_STATE.t_max);
    return t !== null && psInt(e.n, 0, PLAYER_STATE.charge_max) ? { t: t, n: e.n } : null;
  }

  function psOrb(e) {
    if (!condIsRow(e) || PLAYER_STATE.orb_ends.indexOf(e.end) < 0) return null;
    if (!psInt(e.u, 0, PLAYER_STATE.uv_max) || !psInt(e.v, 0, PLAYER_STATE.uv_max)) return null;
    var t0 = psNum(e.t0, PLAYER_STATE.t_min, PLAYER_STATE.t_max);
    var t1 = e.t1 === null || e.t1 === undefined ? null : psNum(e.t1, PLAYER_STATE.t_min, PLAYER_STATE.t_max);
    if (t0 === null || (e.t1 !== null && e.t1 !== undefined && (t1 === null || t1 < t0))) return null;
    var out = { u: e.u, v: e.v, t0: t0, t1: t1, end: e.end };
    if (e.end === "taken" && e.slot !== null && e.slot !== undefined) {
      if (!psInt(e.slot, 0, 9)) return null;
      out.slot = e.slot;
    }
    if (Array.isArray(e.tries)) {
      var tries = e.tries.map(psOrbTry).filter(function (x) { return x !== null; });
      if (tries.length) out.tries = tries;
    }
    return out;
  }

  // A capture started on an orb and let go: [t, t1 (null: never seen let go), slot].
  function psOrbTry(e) {
    if (!Array.isArray(e) || e.length !== 3) return null;
    var t = psNum(e[0], PLAYER_STATE.t_min, PLAYER_STATE.t_max);
    var t1 = e[1] === null ? null : psNum(e[1], PLAYER_STATE.t_min, PLAYER_STATE.t_max);
    if (t === null || !psInt(e[2], 0, 9) || (e[1] !== null && (t1 === null || t1 < t))) return null;
    return [t, t1, e[2]];
  }

  function validatePlayerState(obj) {
    if (!condIsRow(obj) || obj.version !== PLAYER_STATE.version) return null;
    if ((psHas(obj, "vitals") && !condIsRow(obj.vitals)) || (psHas(obj, "damage_taken") && !condIsRow(obj.damage_taken)) ||
        (psHas(obj, "spike") && !Array.isArray(obj.spike)) || (psHas(obj, "ult") && !condIsRow(obj.ult)) ||
        (psHas(obj, "orbs") && !Array.isArray(obj.orbs)) || (psHas(obj, "plants") && !Array.isArray(obj.plants)) ||
        (psHas(obj, "charges") && !condIsRow(obj.charges))) return null;
    var out = { version: PLAYER_STATE.version };
    if (psHas(obj, "vitals")) {
      out.vitals = {};
      Object.keys(obj.vitals).forEach(function (slot) {
        var events = obj.vitals[slot];
        if (!psSlotKey(slot) || !Array.isArray(events) || events.length > PLAYER_STATE.max_events) return;
        var kept = events.map(psVital).filter(function (e) { return e !== null; });
        out.vitals[slot] = kept.sort(function (a, b) { return a.t - b.t; });  // stable: source order within a time
      });
    }
    [{ part: "overheal", key: "oh" }, { part: "decay", key: "dec" }].forEach(function (pair) {
      var part = pair.part, key = pair.key;
      if (!psHas(obj, part) || !condIsRow(obj[part])) return;
      var lines = {};
      Object.keys(obj[part]).forEach(function (slot) {
        var events = obj[part][slot];
        if (!psSlotKey(slot) || !Array.isArray(events) || events.length > PLAYER_STATE.max_events) return;
        lines[slot] = events.map(function (e) { return psHealthPoint(e, key); })
          .filter(function (e) { return e !== null; }).sort(function (a, b) { return a.t - b.t; });
      });
      out[part] = lines;
    });
    if (psHas(obj, "damage_taken")) {
      out.damage_taken = {};
      Object.keys(obj.damage_taken).forEach(function (slot) {
        var times = obj.damage_taken[slot];
        if (!psSlotKey(slot) || !Array.isArray(times) || times.length > PLAYER_STATE.max_events) return;
        var kept = [];
        times.forEach(function (x) {
          var t = psNum(x, PLAYER_STATE.t_min, PLAYER_STATE.t_max);
          if (t !== null && kept.indexOf(t) < 0) kept.push(t);
        });
        out.damage_taken[slot] = kept.sort(function (a, b) { return a - b; });
      });
    }
    if (psHas(obj, "spike") && obj.spike.length <= PLAYER_STATE.max_spike) {
      out.spike = psSpikeOrder(obj.spike.map(psSpike).filter(function (e) { return e !== null; }));
    }
    if (psHas(obj, "ult")) {
      out.ult = {};
      Object.keys(obj.ult).forEach(function (slot) {
        var line = obj.ult[slot];
        if (!psSlotKey(slot) || !Array.isArray(line) || line.length > PLAYER_STATE.max_events) return;
        out.ult[slot] = line.map(psUltPoint).filter(function (e) { return e !== null; })
          .sort(function (a, b) { return a.t - b.t; });
      });
    }
    if (psHas(obj, "orbs") && obj.orbs.length <= PLAYER_STATE.max_orbs) {
      out.orbs = obj.orbs.map(psOrb).filter(function (e) { return e !== null; }).sort(function (a, b) { return a.t0 - b.t0; });
    }
    if (psHas(obj, "plants") && obj.plants.length <= PLAYER_STATE.max_plants) {
      out.plants = obj.plants.map(psOrbTry).filter(function (e) { return e !== null; }).sort(function (a, b) { return a[0] - b[0]; });
    }
    if (psHas(obj, "charges")) {
      out.charges = {};
      Object.keys(obj.charges).forEach(function (slot) {
        var keys = obj.charges[slot];
        if (!psSlotKey(slot) || !condIsRow(keys)) return;
        var lines = {};
        Object.keys(keys).forEach(function (key) {
          var line = keys[key];
          if (PLAYER_STATE.charge_keys.indexOf(key) < 0 || !Array.isArray(line) || line.length > PLAYER_STATE.max_events) return;
          lines[key] = line.map(psChargePoint).filter(function (e) { return e !== null; })
            .sort(function (a, b) { return a.t - b.t; });
        });
        out.charges[slot] = lines;
      });
    }
    return out;
  }

  // The number of entries at or before t (bisect_right).
  function psBisect(times, t) {
    var lo = 0, hi = times.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (times[mid] <= t) lo = mid + 1; else hi = mid;
    }
    return lo;
  }

  function psTimeline(events, key) {
    return { t: events.map(function (e) { return key ? e[key] : e; }), ev: events };
  }

  function psLifeTimelines(part) {
    if (!part) return null;
    var out = {};
    Object.keys(part).forEach(function (slot) {
      var lives = {};
      part[slot].forEach(function (e) { (lives[e.life] = lives[e.life] || []).push(e); });
      Object.keys(lives).forEach(function (life) { lives[life] = psTimeline(lives[life], "t"); });
      out[slot] = { all: psTimeline(part[slot], "t"), lives: lives };
    });
    return out;
  }

  function psFreeze(x) {
    if (x !== null && typeof x === "object" && !Object.isFrozen(x)) {
      Object.keys(x).forEach(function (k) { psFreeze(x[k]); });
      Object.freeze(x);
    }
    return x;
  }

  // One loaded round's state index: its validated player_state as sorted timelines, its lives (copied from
  // `alive`), its conditions (normalizeConditions, once) and its planted spike's ability rows (`abilities`, the
  // extras' rows, kept by reference for spikeAt and never frozen or changed). Never throws: anything malformed
  // is unavailable.
  function indexRoundState(blob, abilities) {
    blob = condIsRow(blob) ? blob : {};
    var ps = validatePlayerState(blob.player_state);
    var vitals = psLifeTimelines(ps && ps.vitals), overheal = psLifeTimelines(ps && ps.overheal);
    var decay = psLifeTimelines(ps && ps.decay);
    var damage = null, spike = null, alive = null, conditions = {}, starts = {};
    if (ps && ps.damage_taken) damage = ps.damage_taken;
    if (ps && ps.spike) spike = psTimeline(ps.spike, "t");
    var ult = null, orbs = null, plants = null;
    if (ps && ps.ult) {
      ult = {};
      Object.keys(ps.ult).forEach(function (slot) { ult[slot] = psTimeline(ps.ult[slot], "t"); });
    }
    if (ps && ps.orbs) orbs = ps.orbs;
    if (ps && ps.plants) plants = ps.plants;
    if (condIsRow(blob.alive)) {
      alive = {};
      Object.keys(blob.alive).forEach(function (slot) {
        if (!Array.isArray(blob.alive[slot])) return;
        alive[slot] = blob.alive[slot].map(function (iv) {
          return Array.isArray(iv) && iv.length >= 2 ? [condNum(iv[0]), condNum(iv[1])] : [null, null];
        });
      });
    }
    var tEnd = condNum(blob.t_end);
    try { conditions = normalizeConditions(blob.util, blob.alive, tEnd); } catch (e) { conditions = {}; }
    Object.keys(conditions).forEach(function (slot) { starts[slot] = psTimeline(conditions[slot], "t0"); });
    var bombs = (Array.isArray(abilities) ? abilities : []).filter(function (a) {
      return condIsRow(a) && a.kind === "Bomb" && typeof a.t0 === "number";
    });
    return Object.freeze({
      available: ps !== null, vitals: psFreeze(vitals), damage: psFreeze(damage), spike: psFreeze(spike),
      alive: psFreeze(alive), tEnd: tEnd, conditions: psFreeze(starts), bombs: Object.freeze(bombs),
      ult: psFreeze(ult), orbs: psFreeze(orbs), plants: psFreeze(plants), overheal: psFreeze(overheal), decay: psFreeze(decay)
    });
  }

  // Each agent's ult cost, from wiki.playvalorant.com/en-us/Abilities (2026-10-18). Agreed with the replays: a full ult
  // is cast at this many points. Hush's 8 was read from the two Hush replays (2026-11-15: the caster's
  // NumUltimatePoints went 8 -> 0 at each of the 7 Suspension casts) and agrees with
  // wiki.playvalorant.com/en-us/Suspension (fetched 2026-11-15).
  var ULT_COST = {
    Astra: 7, Breach: 8, Brimstone: 8, Chamber: 8, Clove: 8, Cypher: 7, Deadlock: 7, Fade: 8, Gekko: 8, Harbor: 7,
    Iso: 7, Jett: 8, "KAY/O": 8, Killjoy: 9, Miks: 8, Neon: 8, Omen: 7, Phoenix: 7, Raze: 8, Reyna: 7, Sage: 7,
    Skye: 8, Sova: 8, Tejo: 9, Veto: 7, Viper: 9, Vyse: 8, Waylay: 8, Yoru: 8,
    Hush: 8
  };

  // Veto's colour is a stand-in pending the owner's in-game colour (D2).
  var UTIL_AGENT_COLORS = {
    "Astra": "#b07cff", "Breach": "#ff8a3d", "Brimstone": "#ff9b54", "Chamber": "#e3c36a", "Clove": "#f07bd8",
    "Cypher": "#e9edf2", "Deadlock": "#dbe7f5", "Fade": "#7f6ab8", "Gekko": "#b4f05a", "Harbor": "#26c2d0",
    "Hush": "#ff9fc8", "Iso": "#9a6bff", "Jett": "#f4f7fb", "KAY/O": "#4a95ff", "Killjoy": "#ffd84a",
    "Miks": "#ff6fb1", "Neon": "#46d2ff", "Omen": "#7a5ad6", "Phoenix": "#ff7b2e", "Raze": "#ff8f3f",
    "Reyna": "#c35be6", "Sage": "#5fe0d0", "Skye": "#7fe07a", "Sova": "#5fb4ff", "Tejo": "#ffb347",
    "Veto": "#7fc8b8",
    "Viper": "#4fe07a", "Vyse": "#b18cff", "Waylay": "#ffd1e6", "Yoru": "#3d7bff"
  };
  var UTIL_ABILITY_COLORS = {
    "Sky Smoke": "#c9b08a", "Stim Beacon": "#ff9b54", "Dark Cover": "#5c46a8",
    "Nebula  / Dissipate": "#c98bff", "Gravity Well": "#9b6bff", "Cyber Cage": "#d9dee6", "Barrier Orb": "#8ff0e4"
  };

  function utilColorOf(a, style) {
    return condOwn(UTIL_ABILITY_COLORS, style.ability) || condOwn(UTIL_AGENT_COLORS, a.agent || style.agent) || null;
  }

  // Owner colours may come from CSS rather than the fixed utility palette.
  function utilColorChannels(color) {
    if (typeof color !== "string") return null;
    var hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(color.trim());
    if (hex) {
      var digits = hex[1];
      if (digits.length === 3) digits = digits.split("").map(function (c) { return c + c; }).join("");
      var n = parseInt(digits, 16);
      return [n >> 16 & 255, n >> 8 & 255, n & 255];
    }
    var rgb = /^rgb\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\)$/i.exec(color.trim());
    if (!rgb) return null;
    var channels = rgb.slice(1).map(Number);
    return channels.every(function (c) { return Number.isFinite(c) && c >= 0 && c <= 255; }) ? channels : null;
  }

  function withAlpha(color, a) {
    var channels = utilColorChannels(color);
    return channels ? "rgba(" + channels.join(", ") + ", " + a + ")" : color;
  }

  function lighten(color, f) {
    var channels = utilColorChannels(color);
    if (!channels) return color;
    return "#" + channels.map(function (c) {
      return Math.round(c + (255 - c) * f).toString(16).padStart(2, "0");
    }).join("");
  }

  var utilNoise = null;
  function noiseCanvas() {
    if (typeof document === "undefined") return null;
    if (!utilNoise) {
      utilNoise = document.createElement("canvas");
      utilNoise.width = utilNoise.height = 64;
      var ctx = utilNoise.getContext("2d"), pixels = ctx.createImageData(64, 64);
      for (var i = 0; i < pixels.data.length; i += 4) {
        pixels.data[i] = pixels.data[i + 1] = pixels.data[i + 2] = Math.random() < 0.5 ? 0 : 255;
        pixels.data[i + 3] = Math.floor(Math.random() * 50);
      }
      ctx.putImageData(pixels, 0, 0);
    }
    return utilNoise;
  }

  // A slot's ult points at t, or null when the round has no ult points for it (an old blob, or before its first).
  function ultAt(index, slot, t) {
    var line = index && index.ult ? condOwn(index.ult, String(slot)) : undefined;
    if (!line) return null;
    var i = psBisect(line.t, t);
    return i ? line.ev[i - 1].n : null;
  }

  // The orbs lying at t: appeared by t and not yet gone. An orb taken in the last ORB_TAKEN_S stays, marked taken,
  // so its pickup shows.
  var ORB_TAKEN_S = 1.0;
  var ORB_CAPTURE_S = 2.0;    // capturing is a 2 s channel (wiki)
  var PLANT_S = 4.0;          // planting takes 4 s (extras.PLANT_MS)

  function orbsAt(index, t) {
    return ((index && index.orbs) || []).filter(function (o) {
      return o.t0 <= t && (o.t1 === null || t < o.t1 || (o.end === "taken" && t < o.t1 + ORB_TAKEN_S));
    });
  }

  // The life index holding t (the interval in `alive`, ends inclusive, an open end the round's), null while dead,
  // or undefined when the slot's lives are unknown (no `alive` row).
  function lifeIndexAt(index, slot, t) {
    var lives = index && index.alive ? condOwn(index.alive, String(slot)) : undefined;
    if (!Array.isArray(lives)) return undefined;
    for (var i = 0; i < lives.length; i++) {
      var lo = lives[i][0], hi = lives[i][1] === null ? (index.tEnd === null ? Infinity : index.tEnd) : lives[i][1];
      if (lo !== null && lo <= t && t <= hi) return i;
    }
    return null;
  }

  // The slot's latest vitals event at or before t, or null; with `life`, only that life's events.
  function vitalsAt(index, slot, t, life) {
    var entry = index && index.vitals ? condOwn(index.vitals, String(slot)) : undefined;
    if (!entry) return null;
    var line = life === null || life === undefined ? entry.all : condOwn(entry.lives, String(life));
    if (!line) return null;
    var i = psBisect(line.t, t);
    return i ? line.ev[i - 1] : null;
  }

  function psLifeLine(part, slot, life) {
    var entry = part ? condOwn(part, String(slot)) : undefined;
    if (!entry) return null;
    return life === null || life === undefined ? entry.all : condOwn(entry.lives, String(life));
  }

  // The latest overheal point at or before t, or null; with life, only that life's points.
  function overhealAt(index, slot, t, life) {
    var line = psLifeLine(index && index.overheal, slot, life);
    if (!line) return null;
    var i = psBisect(line.t, t);
    return i ? line.ev[i - 1] : null;
  }

  // Combined decay: linear within a life, the preceding knot's unknown flag, later knot at a jump.
  // Null before the first knot or after the closing 0/false knot.
  function decayAt(index, slot, t, life) {
    var line = psLifeLine(index && index.decay, slot, life);
    if (!line) return null;
    var i = psBisect(line.t, t);
    if (!i) return null;
    var previous = line.ev[i - 1], following = line.ev[i], value = previous.dec;
    if (following && following.life === previous.life) {
      value += (following.dec - value) * ((t - previous.t) / (following.t - previous.t));
    } else if (t > previous.t && value === 0 && !previous.unk) return null;
    return { dec: value, unk: previous.unk };
  }

  // Whether the slot took confirmed damage at or before t this round.
  function damagedBy(index, slot, t) {
    var times = index && index.damage ? condOwn(index.damage, String(slot)) : undefined;
    return !!(times && times.length && times[0] <= t);
  }

  // player_state's own spike transition in effect at t, or null (unknown).
  function playerSpikeAt(index, t) {
    if (!index || !index.spike) return null;
    var i = psBisect(index.spike.t, t);
    return i ? index.spike.ev[i - 1] : null;
  }

  // 100 * (hp + sh) / (mhp + msh), clamped to 0..100, or null (unavailable) when a value is missing or null.
  function healthPct(event) {
    if (!event || PS_VITAL_KEYS.some(function (k) { return event[k] === null || event[k] === undefined; })) return null;
    var total = event.mhp + event.msh;
    if (total <= 0) return null;
    return Math.max(0, Math.min(100, 100 * (event.hp + event.sh) / total));
  }

  // The health bar's input for a slot at t: {state, visible, pct, hp, sh, mhp, msh, life, at}. `state` is "none"
  // (the round has no damage timeline: nothing to show), "dead", "undamaged" (no confirmed damage yet this round),
  // "known" (pct from the current life's latest hit, as of that hit) or "unavailable" (damaged, but no proven
  // percentage: no vitals in this life, or the shield isn't proven). The bar is visible for "known" and
  // "unavailable" only: it appears with the round's first damage, whichever life, and stays at full.
  function healthAt(index, slot, t) {
    var out = { state: "none", visible: false, pct: null, hp: null, sh: null, mhp: null, msh: null, life: null,
                at: null };
    if (!index || !index.damage) return out;
    var life = lifeIndexAt(index, slot, t);
    if (life === null) { out.state = "dead"; return out; }
    if (life !== undefined) out.life = life;
    if (!damagedBy(index, slot, t)) { out.state = "undamaged"; return out; }
    out.visible = true;
    var event = vitalsAt(index, slot, t, life);
    if (event) {
      if (life === undefined) out.life = event.life;
      out.hp = event.hp; out.sh = event.sh; out.mhp = event.mhp; out.msh = event.msh; out.at = event.t;
      out.pct = healthPct(event);
    }
    out.state = out.pct === null ? "unavailable" : "known";
    return out;
  }

  // The panel keeps HP and shield evidence separately. Total is HP after shown decay + shield + overheal only
  // when HP and shield are both proven. hpPct draws HP after decay; shieldPct and ohPct are out of 50.
  // An undamaged life has FULL_HP (the condenser's MAX_HP) even without shield evidence; missing parts stay null.
  var FULL_HP = 100, FULL_SHIELD = 50;

  function splitPct(hp, mhp, sh) {
    var clamp = function (x) { return Math.max(0, Math.min(100, x)); };
    return { hpPct: typeof hp === "number" && mhp > 0 ? clamp(100 * hp / mhp) : null,
             shieldPct: typeof sh === "number" ? clamp(100 * sh / FULL_SHIELD) : null };
  }

  // The first event of a known life that carries both maxima ({mhp, msh}), or null. Only with a life index: across
  // lives the shield bought can differ.
  function laterMaxima(index, slot, life) {
    if (life === null || life === undefined) return null;
    var entry = index && index.vitals ? condOwn(index.vitals, String(slot)) : undefined;
    var line = entry ? condOwn(entry.lives, String(life)) : undefined;
    var ev = line ? line.ev.filter(function (e) { return typeof e.mhp === "number" && e.mhp > 0 && typeof e.msh === "number"; })[0]
      : undefined;
    return ev ? { mhp: ev.mhp, msh: ev.msh } : null;
  }

  function hudVitals(index, slot, t) {
    var h = healthAt(index, slot, t), life = lifeIndexAt(index, slot, t);
    var out = { dead: h.state === "dead" || life === null, pct: h.pct, total: null, armor: null,
                hpPct: null, shieldPct: null, ohPct: index && index.overheal ? 0 : null, decay: null };
    if (out.dead) { out.pct = 0; return out; }
    var oh = overhealAt(index, slot, t, life), dec = decayAt(index, slot, t, life);
    var overheal = oh ? oh.oh : 0;
    if (out.ohPct !== null) out.ohPct = 100 * overheal / FULL_SHIELD;
    var hp = h.hp, mhp = h.mhp, sh = h.sh, msh = h.msh;
    if (h.state === "undamaged") {
      var seed = vitalsAt(index, slot, t, life);
      var proven = !!seed && healthPct(seed) !== null;
      // No round-start seed: the shield bought is fixed for the life, and nothing has hit them yet, so they are at
      // full; this life's first later hit proves the maxima.
      if (!proven) seed = laterMaxima(index, slot, life) || seed;
      hp = mhp = seed ? seed.mhp : FULL_HP;
      sh = msh = seed ? seed.msh : null;
      out.pct = 100;
    }
    if (dec && (dec.dec > 0 || dec.unk)) {
      var amount = typeof hp === "number" ? Math.min(dec.dec, Math.max(0, hp - 1)) : dec.dec;
      out.decay = { hp: amount, pct: mhp > 0 ? 100 * amount / mhp : null, unk: dec.unk };
    }
    var effectiveHp = typeof hp === "number" ? hp - (out.decay ? out.decay.hp : 0) : null;
    var split = splitPct(effectiveHp, mhp, sh);
    out.hpPct = split.hpPct; out.shieldPct = split.shieldPct; out.armor = msh;
    if (typeof effectiveHp === "number" && typeof sh === "number") out.total = Math.round(effectiveHp + sh + overheal);
    return out;
  }

  // The players panel's shield badge for hudVitals' output: "left/bought" (e.g. 26/50; the left drops as they take
  // damage); empty with no shield bought or none proven (`armor` and `shieldPct` are proven
  // together).
  function armorBadge(v) {
    if (!v || !v.armor || v.shieldPct === null || v.shieldPct === undefined) return "";
    var left = Math.round(v.shieldPct * FULL_SHIELD / 100);
    return '<span class="replay-pl-armor" title="Shield left ' + left + " of " + v.armor + ' bought">' + left + "/" + v.armor + "</span>";
  }

  // With hold rows, the latest switch in the current life gives {gun, held: true} or {ability, held: true};
  // a closing row or no switch gives null. The optional round state index supplies the same life boundaries as
  // hudVitals. Without hold rows, preserve the shot-based estimate: latest shot ({gun, fired: true}), else first
  // shot ({gun, fired: false}).
  function gunAt(shots, slot, t, holds, index, agent, table, heldTable) {
    if (holds && holds.length) {
      var life = lifeIndexAt(index, slot, t);
      if (life === null) return null;
      var from = life === undefined ? -Infinity : index.alive[String(slot)][life][0];
      var latest = null;
      holds.forEach(function (hold) {
        if (hold.slot === slot && hold.t >= from && hold.t <= t && (!latest || hold.t >= latest.t)) latest = hold;
      });
      // Name whatever is out as specifically as the row allows (the owner); an unknown item shows nothing and
      // condense reports it to Site health.
      if (!latest || latest.cat === "other") return null;
      if (latest.cat === "defuser") return { ability: HELD_DEFUSER_LABEL, held: true };
      if (latest.cat === "flex") {
        return { ability: latest.name ? latest.name + " " + HELD_FLEX_LABEL.toLowerCase() : HELD_FLEX_LABEL, held: true };
      }
      if (latest.cat === "ability") {
        var label = heldAbilityLabel(latest, agent, table, heldTable);
        return label === null ? null : { ability: label, held: true };   // null: a passive, nothing to name
      }
      if (latest.cat === "spike") return { ability: HELD_SPIKE_LABEL, held: true };
      return { gun: latest.cat === "melee" ? "Knife" : (latest.gun || "?"), held: true };
    }
    var last = null, first = null;
    (shots || []).forEach(function (sh) {
      if (sh.slot !== slot || !sh.gun) return;
      if (sh.t <= t) { if (!last || sh.t >= last.t) last = sh; }
      else if (!first || sh.t < first.t) first = sh;
    });
    if (last) return { gun: last.gun, fired: true };
    return first ? { gun: first.gun, fired: false } : null;
  }

  // The util a slot is looking through or flying at t, from its ability rows' `possessed` spans (a camera or drone;
  // an open span runs to the row's t1): {label: "Watching Spycam" | "Flying Owl Drone" | ...}, or null.
  function possessingAt(abilities, slot, t) {
    var found = null;
    (abilities || []).forEach(function (a) {
      if (found || a.slot !== slot || !a.possessed) return;
      a.possessed.forEach(function (span) {
        var end = span[1] === null || span[1] === undefined ? a.t1 : span[1];
        if (!found && span[0] <= t && (end === null || end === undefined || t <= end)) {
          var name = abilityStyle(a).ability || a.name;
          found = { label: (/Camera/.test(a.name) ? "Watching " : "Flying ") + name };
        }
      });
    });
    return found;
  }

  // The players panel's gun: its silhouette (static/img/weapons/, scripts/vendor_weapon_icons.py; a mask filled with
  // the text colour, so it reads in either theme) and its name. A gun with no icon (Chamber's) is the name alone.
  // A hold row (CONDENSE 30) names the knife "Knife"; the icon table calls it "Melee".
  function gunHtml(held, table, assetUrl) {
    if (!held) return "";
    table = table || {};
    var url = table[held.gun] || (held.gun === "Knife" ? table.Melee : null);
    if (url && assetUrl) url = assetUrl(url);
    var icon = url ? '<span class="replay-pl-gun-icon" style="--gun-icon:url(\'' + escapeHtml(url) + '\')"></span>' : "";
    return '<span class="replay-pl-gun' + (held.held || held.fired ? "" : " is-unfired") + '" title="' + escapeHtml(held.held
      ? "Held now" : held.fired
      ? "Gun of their latest shot (the replay records no live loadout)"
      : "Not fired yet: the gun of their first shot this round") + '">' + icon + escapeHtml(held.gun) + "</span>";
  }

  // An agent's abilities in key order, C, Q, E and then the ult X, from the icon table: each icon's file name says its
  // slot (static/img/abilities/<agent>/grenade|ability1|ability2|ultimate.png, scripts/vendor_ability_icons.py).
  var ICON_KEYS = { grenade: "C", ability1: "Q", ability2: "E", ultimate: "X" };

  function abilitySlots(table, agent) {
    var own = (table || {})[agent] || {};
    return Object.keys(own).map(function (name) {
      var file = String(own[name]).split("/").pop().replace(/\.\w+$/, "");
      return { key: ICON_KEYS[file], name: name, url: own[name] };
    }).filter(function (k) { return k.key; }).sort(function (a, b) {
      return "CQEX".indexOf(a.key) - "CQEX".indexOf(b.key);
    });
  }

  // A held ability's kit name, from static/data/held_abilities.json (app/replays/held_names.py): the row's slot
  // letter is the replay's, not the key pressed (Omen's smoke is "C/Smoke", Dark Cover on E), so it never picks
  // the name. Null for a known item that is no ability (a passive). An item missing from the table shows as
  // "Ability": that is a bug, reported to Site health as held_ability_unnamed when the replay is stored.
  function heldAbilityLabel(hold, agent, table, heldTable) {
    // No code: an ability gun named by the shots (Neon's Overdrive), shown in the kit's spelling when it is the
    // agent's kit name whatever its capitals (the shots say "Tour de Force", Chamber's kit "Tour De Force").
    if (!hold.code) {
      var wanted = String(hold.name || "").toLowerCase();
      var kitName = abilitySlots(table, agent).filter(function (k) { return k.name.toLowerCase() === wanted; })[0];
      return kitName ? kitName.name : "Ability";
    }
    var kit = (heldTable || {})[hold.code], key = (hold.key || "") + "/" + (hold.name || "");
    if (kit && Object.prototype.hasOwnProperty.call(kit, key)) return kit[key];
    return "Ability";
  }

  // The ult ring: `cost` arcs round the icon with a small gap between, the first `points` of them filled.
  function ultRing(points, cost) {
    var r = 15, c = 18, gap = 0.18, step = 2 * Math.PI / cost, arcs = "";
    for (var i = 0; i < cost; i++) {
      var a0 = -Math.PI / 2 + i * step + gap / 2, a1 = a0 + step - gap;
      var x0 = c + r * Math.cos(a0), y0 = c + r * Math.sin(a0), x1 = c + r * Math.cos(a1), y1 = c + r * Math.sin(a1);
      arcs += '<path class="' + (i < points ? "is-on" : "") + '" d="M' + x0.toFixed(2) + " " + y0.toFixed(2) + "A" + r + " " + r +
        " 0 0 1 " + x1.toFixed(2) + " " + y1.toFixed(2) + '"/>';
    }
    return '<svg class="replay-pl-ring" viewBox="0 0 36 36" aria-hidden="true">' + arcs + "</svg>";
  }

  // How many times each slot used each ability by t, from the round's utility list (utilItems): {slot: {ability: n}}.
  // Only its `cast` rows count (not a reveal's or a status's own row, nor a later stage of a placed one). A typed cast
  // (`typed`: a flash or nearsight cast) within CAST_SAME_S of an object of the same ability and player is that
  // object's use seen twice (an Arc Rose) and counts once; objects never merge (Brimstone drops his smokes together).
  // Only what the replay records: a dash or a self-buff leaves no object, so it never counts.
  var CAST_SAME_S = 0.5;

  function abilityUses(items, t) {
    var out = {}, objects = {};
    var counted = (items || []).filter(function (it) {
      return it.cast && it.slot !== null && it.slot !== undefined && it.ability && it.t <= t;
    });
    counted.forEach(function (it) {
      if (!it.typed) (objects[it.slot + "|" + it.ability] = objects[it.slot + "|" + it.ability] || []).push(it.t);
    });
    counted.forEach(function (it) {
      var seen = objects[it.slot + "|" + it.ability] || [];
      if (it.typed && seen.some(function (o) { return Math.abs(o - it.t) <= CAST_SAME_S; })) return;
      var mine = out[it.slot] = out[it.slot] || {};
      mine[it.ability] = (mine[it.ability] || 0) + 1;
    });
    return out;
  }

  // The spike at t as one explicit state: {state, slot, u, v, since, source, hud}. From the plant on, the ability
  // row decides, exactly as the planted HUD does (`hud` is spikeAt's result; source "ability"): planted, defused
  // or detonated. Before it, the latest held player_state plant attempt in the planter's same life is planting
  // (attempt: true), even without spike transitions. An attempt with no stop lasts at most PLANT_S.
  // Otherwise player_state's proven transitions (source "player_state"): unknown, carried (slot
  // null when the carrier isn't proven), dropped (at the carrier's death place when the drop follows one death, D5), planting, or a post-plant state the
  // ability row hasn't reached. A carrier or planter who is dead at t with no later row: dropped, no slot, no
  // position; the same once they are revived (a later life). No player_state spike or held attempt: "unknown",
  // source "none" (an old round: only the HUD's result). Only a held attempt carries the `attempt` key.
  function spikeStateAt(index, t) {
    var bombs = index && index.bombs ? index.bombs : [];
    var hud = spikeAt(bombs, t);
    if (hud) {
      var bomb = bombs.filter(function (a) { return a.t0 <= t; })[0];
      return {
        state: hud.defused ? "defused" : hud.exploded ? "detonated" : "planted",
        slot: hud.defused ? hud.defused.slot : (hud.slot === undefined ? null : hud.slot),
        u: psNum(bomb.u, 0, UV), v: psNum(bomb.v, 0, UV),
        since: hud.defused ? hud.defused.t : hud.exploded ? hud.plantedAt + SPIKE_S : hud.plantedAt,
        source: "ability", hud: hud
      };
    }
    var out = { state: "unknown", slot: null, u: null, v: null, since: null, source: "none", hud: null };
    var plants = index && index.plants ? index.plants : [];
    for (var i = plants.length - 1; i >= 0; i--) {
      var a = plants[i];
      if (a[0] > t || t >= (a[1] === null ? a[0] + PLANT_S : a[1])) continue;
      var now = lifeIndexAt(index, a[2], t), then = lifeIndexAt(index, a[2], a[0]);
      if ((typeof now === "number" && now === then) || (now === undefined && then === undefined)) {
        return { state: "planting", slot: a[2], u: null, v: null, since: a[0],
                 source: "player_state", hud: null, attempt: true };
      }
      break;
    }
    if (!index || !index.spike) return out;
    out.source = "player_state";
    var e = playerSpikeAt(index, t);
    if (!e) return out;
    out.state = e.s;
    out.since = e.t;
    if (psHas(e, "slot")) out.slot = e.slot;
    if (psHas(e, "u")) { out.u = e.u; out.v = e.v; }
    // A carrier who died after the row dropped the spike, even if revived since (a new life never carries it on).
    var lifeNow = out.slot === null ? undefined : lifeIndexAt(index, out.slot, t);
    var lifeThen = out.slot === null ? undefined : lifeIndexAt(index, out.slot, e.t);
    if ((e.s === "carried" || e.s === "planting") && out.slot !== null &&
        (lifeNow === null || (typeof lifeThen === "number" && lifeNow !== lifeThen))) {
      out.state = "dropped";
      out.slot = null;
      out.u = out.v = null;
    }
    return out;
  }

  // The slot's conditions active at t, [t0, t1) (normalizeConditions' intervals, estimated ones marked `est`).
  function playerConditionsAt(index, slot, t) {
    var line = index && index.conditions ? condOwn(index.conditions, String(slot)) : undefined;
    if (!line) return [];
    return line.ev.slice(0, psBisect(line.t, t)).filter(function (x) { return t < x.t1; });
  }

  // Whether Viper's wall is up at t, from its `on` spans [[from, to | null], ...].
  function wallUp(ability, t) {
    return (ability.on || []).some(function (span) { return span[0] <= t && (span[1] === null || t <= span[1]); });
  }

  // The reveals showing at t (a reveal without an end shows for 2 s).
  function revealsAt(reveals, t) {
    return (reveals || []).filter(function (r) {
      return r.t0 <= t && t <= (r.t1 === null || r.t1 === undefined ? r.t0 + 2 : r.t1);
    });
  }

  // The page's site data for one round (its `rounds[n]`: DB outcome, stats, alive steps,
  // annotations, and per-kill fields by the kill's index) merged onto the stored blob.
  function withSiteData(site, blob) {
    if (!site) return blob;
    blob.db = site.db;
    blob.stats = site.stats;
    blob.alive_steps = site.alive_steps;
    blob.annotations = site.annotations;
    (blob.kills || []).forEach(function (k) {
      var extra = site.kills && site.kills[String(k.i)];
      if (extra) Object.keys(extra).forEach(function (key) { k[key] = extra[key]; });
    });
    return blob;
  }

  // Map control's table (Stage 4), from /replays/{uuid}/control/players.json: one list of rows per
  // team, and each team's redundant control. `scope` is "round" (round `n`) or "match";
  // groupTeam maps the summaries' side groups (A/B) to "team-1" / "team-2". Null when the round has
  // no stored control.
  function controlRows(tables, scope, n, groupTeam) {
    var src = scope === "match" ? tables && tables.match : tables && tables.rounds && tables.rounds[String(n)];
    if (!src || (scope !== "match" && src.status !== "ok")) return null;
    var out = { "team-1": [], "team-2": [], redundant: {}, stale: !!src.stale };
    Object.keys(src.players || {}).sort(function (a, b) { return a - b; }).forEach(function (slot) {
      var p = src.players[slot], team = groupTeam[p.team] || (p.team === "B" ? "team-2" : "team-1");
      var lost = null;
      if (scope === "match") {
        // Per death on average, and the summed loss over the summed area held (a ratio of sums).
        lost = p.deaths ? { m2: p.lost_mean_m2, share: p.lost_share, deaths: p.deaths } : null;
      } else if ((p.lost || []).length) {
        var shared = 0, held = 0;
        lost = { m2: 0, share: null, deaths: p.lost.length };
        p.lost.forEach(function (d) {
          lost.m2 += d.control_m2 || 0;
          if (d.share_of_team) { shared += d.control_m2 || 0; held += (d.control_m2 || 0) / d.share_of_team; }
        });
        if (held > 0) lost.share = shared / held;
      }
      out[team].push({ slot: Number(slot), control: p.control_m2, active: p.active_m2, passive: p.passive_m2,
                       ratio: p.active_ratio, lost: lost, alive: p.alive_s,
                       taken: scope === "match" ? p.taken_per_round_m2 : p.taken_m2 });
    });
    Object.keys(src.redundant_m2 || {}).forEach(function (group) {
      out.redundant[groupTeam[group] || (group === "B" ? "team-2" : "team-1")] = src.redundant_m2[group];
    });
    return out;
  }

  // ------------------------------------------------------------ painted areas (pure; tested in node)

  function decodeAreaCells(rle, grid) {
    var cells = new Uint32Array(grid * grid), at = 0;
    rle.forEach(function (run) {
      if (!Number.isInteger(run[0]) || run[0] < 0 || !Number.isInteger(run[1]) || run[1] <= 0 ||
          at + run[1] > cells.length) throw new Error("invalid area cells");
      cells.fill(run[0], at, at + run[1]);
      at += run[1];
    });
    if (at !== cells.length) throw new Error("area cells differ from grid size");
    return cells;
  }

  // One label per occupied name, in replay UV units, at the mean of its cell centres.
  function areaLabelPoints(cells, names, grid) {
    var sums = {};
    cells.forEach(function (id, cell) {
      if (!id) return;
      var sum = sums[id] || (sums[id] = { x: 0, y: 0, n: 0 });
      sum.x += cell % grid + 0.5; sum.y += Math.floor(cell / grid) + 0.5; sum.n++;
    });
    return names.filter(function (name) { return !!sums[name.id]; }).map(function (name) {
      var sum = sums[name.id];
      return { id: name.id, name: name.name, u: sum.x / sum.n / grid * UV, v: sum.y / sum.n / grid * UV };
    });
  }

  // Heights are world decimetres. Interpolate only within a recorded segment, never across a gap.
  function zAt(samples, t) {
    if (!samples || !samples.length || t < samples[0].t || t > samples[samples.length - 1].t) return null;
    var lo = 0, hi = samples.length - 1;
    while (hi - lo > 1) {
      var mid = (lo + hi) >> 1;
      if (samples[mid].t <= t) lo = mid; else hi = mid;
    }
    var a = samples[lo], b = samples[hi];
    if (t === a.t) return Number.isFinite(a.z) ? a.z : null;
    if (t === b.t) return Number.isFinite(b.z) ? b.z : null;
    return Number.isFinite(a.z) && Number.isFinite(b.z) ? a.z + (b.z - a.z) * (t - a.t) / (b.t - a.t) : null;
  }

  function bandName(bands, cell, z) {
    if (!Number.isFinite(z)) return null;
    var rows = bands[String(cell)] || [];
    for (var i = 0; i < rows.length; i++) {
      if (rows[i][0] <= z && z <= rows[i][1]) return rows[i][2];
    }
    return null;
  }

  // ------------------------------------------------------------ the viewer

  var LAYERS = ["names", "abilities", "projectiles", "tracers", "cones", "aim", "control", "bar", "areas", "gaps", "features"];
  var AREA_GRID = 128;     // control_format.GRID; area payload cells cover the full grid
  var AREA_COLORS = ["#e6194b", "#3cb44b", "#ffe119", "#4363d8", "#f58231", "#911eb4",
                     "#42d4f4", "#f032e6", "#bfef45", "#fabed4", "#469990", "#dcbeff"];
  var CONTROL_KEEP = 3;    // rounds of decoded control kept: the current one and its neighbours
  var CONTROL_PX = 512;    // the layer's offscreen image (4 px a cell)
  var CONTROL_PALETTES = {
    "green-red": ["#5ccf8f", "#d9534f"],
    "blue-orange": ["#3987e5", "#d95926"],
    "purple-yellow": ["#9b6bff", "#f2c230"],
    "teal-coral": ["#1fb8c9", "#ff7a59"]
  };
  function controlPaletteName(name) {
    return Object.prototype.hasOwnProperty.call(CONTROL_PALETTES, name) ? name : "green-red";
  }
  function sideColorOf(paletteName, team, group) {
    var palette = CONTROL_PALETTES[controlPaletteName(paletteName)];
    if (team === "team-1" || (!team && group === "A")) return palette[0];
    if (team === "team-2" || (!team && group === "B")) return palette[1];
    return null;
  }
  var CONTROL_STATUS = {
    not_ready: "Map control isn't ready for this round yet.",
    failed: "Map control couldn't be computed for this round.",
    unavailable: "Map control isn't available for this round.",
    error: "Map control couldn't be loaded."
  };

  function controlApi() {
    if (global.ReplayControl) return global.ReplayControl;
    return typeof require === "function" ? require("./replay_control.js") : null;
  }

  // Timing gaps (docs/superpowers/plans/2026-10-04-timing-gaps-viewer.md, section 3): the logic is in
  // replay_gaps.js; this file only hooks it in.
  var GAPS_STATUS = {
    not_computed: "Gaps: not computed for this round yet.",
    failed: "Gaps: couldn't be computed for this round.",
    stale: "Gaps: stale, computed under older rules.",
    error: "Gaps couldn't be loaded."
  };

  function gapsApi() {
    if (global.ReplayGaps) return global.ReplayGaps;
    return typeof require === "function" ? require("./replay_gaps.js") : null;
  }
  var TRACER_S = 0.25;     // a shot's tracer fades over this long
  var KILL_LINE_S = 1.5;   // a kill's killer-to-victim line fades over this long

  function ReplayViewer(root, options) {
    this.root = root;
    this.options = options;
    this.turns = ((options.rotation | 0) % 4 + 4) % 4;
    this.linked = options.linked || null;          // {players: {slot: {name, team}}, uvPerUnit}
    this.rounds = options.rounds;                  // [1, 2, ...]
    this.cache = {};                               // round -> Promise of {blob, tracks}
    this.speed = 1;
    this.t = 0;
    this.until = null;
    this.playing = false;
    this.current = null;
    this.icons = {};
    this.layers = { names: true, abilities: true, projectiles: true, tracers: true, cones: true, aim: true, control: false,
                    gaps: false, features: true, areas: false, bar: true };
    this.areas = null;
    this.areasPromise = null;
    this.areasPaint = null;
    // Timing gaps: off by default; the page sets options.gaps when it offers the layer.
    this.gaps = !!(options.gaps && options.loadGaps && gapsApi());
    this.gapsCache = {};                           // round -> Promise of {status, stale, rows, chokes}
    this.gapsReady = {};                           // round -> that value, once loaded
    this.gapsFlickers = false;                     // the "show flickers" switch
    this.gapsHover = null;                         // the seq of the list row under the pointer
    // Map control (Stage 4): off by default; the page's match.control says the map has it.
    this.control = options.control && options.loadControl && controlApi() ? options.control : null;
    this.controlCache = this.control ? new (controlApi().ControlCache)(options.loadControl, CONTROL_KEEP) : null;
    this.controlPaint = null;                      // what the offscreen images show
    this.controlScope = "round";
    this.controlTables = null;                     // the players.json answer, once loaded
    this.highlight = null;                         // the slot whose control is highlighted
    this.canvas = root.querySelector("[data-replay-canvas]");
    this.ctx = this.canvas.getContext("2d");
    fitMapToWindow(root);
    this.map = new Image();
    this.view = { k: 1, ox: 0, oy: 0 };          // canvas px = (display px - o) * k
    this.mapDark = null;                          // the minimap with its floor darkened (darkenMap), once loaded
    this.outlines = null;                         // wall and box outlines from the sight mask, once loaded
    this.map.onload = (function () {
      this.mapDark = this.darkMap();
      this.fitView(); this.draw(); if (this.heat) this.paintHeatmap();
    }).bind(this);
    this.map.src = options.mapImage;
    this.hover = null;
    this.loadSightMask();
    this.bindControls();
    this.bindHeatmap();
    this.lastFrame = null;
    this.tick = this.tick.bind(this);
    requestAnimationFrame(this.tick);
  }

  // A frozen round with no controls, animation loop, or bindings to the live viewer.
  function clipViewer(options, round, extra) {
    if (!options.themeRoot) throw new Error("clipViewer requires options.themeRoot");
    extra = extra || {};
    var v = Object.create(ReplayViewer.prototype);
    var control = extra.control && extra.control.status === "ok" ? extra.control : null;
    Object.assign(v, {
      root: options.themeRoot, options: options, turns: ((options.rotation | 0) % 4 + 4) % 4,
      linked: options.linked || null, current: round, number: round.blob.round, t: 0,
      icons: {}, hover: null, highlight: null, view: {k: 1, ox: 0, oy: 0},
      canvas: {width: 1024, height: 1024}, ui: {}, _offscreen: true,
      layers: Object.assign({names: true, abilities: true, projectiles: true, tracers: true,
        cones: true, aim: true, control: false, gaps: false, features: true, areas: false, bar: true}, extra.layers),
      control: control ? (options.control || {}) : null,
      controlCache: {ready: function (n) { return n === v.number ? control : null; }},
      controlPaint: null, controlScope: "round", unknownView: extra.unknownView || "both",
      controlBorders: !!extra.controlBorders, controlView: extra.controlView || "true",
      gaps: false, gapsReady: {}, gapsHover: null, gapsFlickers: false,
      areas: null, areasPaint: null, mapDark: null, sight: null, outlines: null
    });
    function image(url, optional) {
      return new Promise(function (resolve, reject) {
        var img = new Image();
        img.onload = function () {
          if (!img.naturalWidth) { reject(new Error("Image failed: " + url)); return; }
          resolve(img);
        };
        img.onerror = function () {
          if (optional) resolve(null);
          else reject(new Error("Image failed: " + url));
        };
        img.src = url;
      });
    }
    var pending = [image(options.mapImage).then(function (img) {
      v.map = img; v.mapDark = v.darkMap(); v.fitView();
    })];
    if (options.sightMask) pending.push(image(options.sightMask, true).then(function (img) {
      if (img) decodeSightMask(v, img);
    }));
    var requested = {};
    function icon(key, url) {
      if (!url || requested[key]) return;
      requested[key] = true;
      pending.push(image(url).then(function (img) { v.icons[key] = img; }));
    }
    function ability(agent, name) {
      var table = options.abilityIcons || {}, url = agent && name && table[agent] && table[agent][name];
      if (!url && agent === "Iso" && name === "Kill Contract") url = "/static/img/abilities/iso/ultimate.png";
      icon(url, url && v.assetSrc(url));
    }
    round.blob.players.forEach(function (p) { icon(p.agent, options.agentIcon && options.agentIcon(p.agent)); });
    round.extras.abilities.concat(round.extras.reveals || []).forEach(function (a) {
      var style = abilityStyle(Object.assign({kind: "GameObject"}, a));
      ability(style.agent || v.agentOf(a.slot), style.ability);
    });
    castUtil(round.blob.util).forEach(function (u) { var style = utilAbility(u.ability); ability(style.agent, style.ability); });
    if (round.arena || round.extras.abilities.some(function (a) { return a.code === "Sequoia" && a.name === "X_LineCapture"; })) ability("Iso", "Kill Contract");
    v.ready = Promise.all(pending).then(function () { return v; });
    return v;
  }

  // The stylesheet's wide replay layout (style.css, "Replay viewer, linked mode"): the same query, in em so a larger
  // browser text size falls back to the stacked layout.
  var WIDE_LAYOUT = "(min-width: 87.5em)";
  // Refits in a row that each changed the map's size: a refit can rewrap the controls under the map, which changes
  // the room again. That settles in one or two; past the cap the fit rests for REFIT_REST_MS, so a flip-flop
  // between two sizes stops instead of looping.
  var MAX_REFITS = 4, REFIT_REST_MS = 1000;

  // The linked page's map in the wide layout is as tall as the window has room for: from where the map starts on
  // the page (below the site's nav and any coach strip, whatever their height) to the window's bottom, less the
  // playback controls and timeline under it and a small margin, so the map and its controls fit on one screen with
  // the page at the top. Sets --replay-map-h, which the stylesheet sizes the map and the columns beside it from.
  // Outside the wide layout it clears it, so the stylesheet's own sizing applies there. Re-measured when the window
  // is resized or crosses the breakpoint, once everything has loaded, and whenever what sits above or under the map
  // changes height (the controls fill in once the first round loads, and a new map width can rewrap them).
  function fitMapToWindow(root) {
    if (!root.classList.contains("is-linked")) return;
    var stage = root.querySelector(".replay-stage"), below = root.querySelector(".replay-scrub-wrap");
    if (!stage) return;
    var wide = window.matchMedia ? window.matchMedia(WIDE_LAYOUT) : null;
    var pending = false, resting = false, missed = false, refits = 0;
    function fit() {
      pending = false;
      if (!wide || !wide.matches) { root.style.removeProperty("--replay-map-h"); refits = 0; return; }
      var s = stage.getBoundingClientRect();
      var under = below ? Math.max(0, below.getBoundingClientRect().bottom - s.bottom) : 0;
      var room = window.innerHeight - (s.top + window.scrollY) - under - 12;
      var value = Math.max(280, Math.floor(room)) + "px";
      if (root.style.getPropertyValue("--replay-map-h") === value) { refits = 0; return; }   // settled
      refits += 1;
      root.style.setProperty("--replay-map-h", value);
    }
    function refit() {                 // a layout change: one fit per frame
      if (pending || resting) return;
      if (refits >= MAX_REFITS) {
        resting = true;
        setTimeout(function () {
          resting = false;
          refits = 0;
          if (missed) { missed = false; refit(); }   // the window changed while resting: fit its final size
        }, REFIT_REST_MS);
        return;
      }
      pending = true;
      requestAnimationFrame(fit);
    }
    function windowChanged() {         // resized, loaded or crossed the breakpoint: always gets a fit
      if (resting) { missed = true; return; }
      refits = 0;
      refit();
    }
    fit();
    window.addEventListener("resize", windowChanged);
    window.addEventListener("load", windowChanged);
    if (wide && wide.addEventListener) wide.addEventListener("change", windowChanged);
    if (window.ResizeObserver) {
      var observer = new ResizeObserver(refit);
      [root.querySelector(".replay-controls"), below, root.querySelector(".replay-body > .replay-header"),
       root.querySelector("[data-replay-banner]")].forEach(function (el) { if (el) observer.observe(el); });
    }
  }

  // The minimap darkened (darkenMap) on a canvas of its own size; null when it can't be read (the plain map is drawn).
  ReplayViewer.prototype.darkMap = function () {
    try {
      var w = this.map.naturalWidth, h = this.map.naturalHeight;
      if (!w || !h) return null;
      var c = document.createElement("canvas"), cctx = c.getContext("2d");
      c.width = w; c.height = h;
      cctx.drawImage(this.map, 0, 0);
      var img = cctx.getImageData(0, 0, w, h);
      darkenMap(img.data);
      cctx.putImageData(img, 0, 0);
      return c;
    } catch (err) { return null; }
  };

  // The smallest square around the minimap's opaque pixels, with a margin: the view the
  // canvas shows, so the map fills it instead of floating in the image's empty border.
  ReplayViewer.prototype.fitView = function () {
    var size = this.canvas.width, n = 256;
    try {
      var off = document.createElement("canvas");
      off.width = off.height = n;
      var octx = off.getContext("2d");
      octx.drawImage(this.map, 0, 0, n, n);
      var data = octx.getImageData(0, 0, n, n).data;
      this.mapAlpha = new Uint8Array(n * n);
      for (var i = 0; i < n * n; i++) this.mapAlpha[i] = data[i * 4 + 3];
      var x0 = n, y0 = n, x1 = -1, y1 = -1;
      for (var y = 0; y < n; y++) {
        for (var x = 0; x < n; x++) {
          if (data[(y * n + x) * 4 + 3] > 16) {
            if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y;
          }
        }
      }
      if (x1 < 0) return;
      var a = rotatePoint(x0, y0, n, this.turns), b = rotatePoint(x1, y1, n, this.turns);
      x0 = Math.min(a.x, b.x); y0 = Math.min(a.y, b.y);
      x1 = Math.max(a.x, b.x); y1 = Math.max(a.y, b.y);
      var scale = size / n, pad = 0.04 * n;
      var side = Math.max(x1 - x0, y1 - y0) + 2 * pad;
      var cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
      var k = Math.min(3, n / side);
      this.view = { k: k, ox: Math.max(0, (cx - side / 2)) * scale, oy: Math.max(0, (cy - side / 2)) * scale };
    } catch (err) {
      this.view = { k: 1, ox: 0, oy: 0 };   // a tainted or unreadable image: show it whole
    }
    var room = this.options.arenaRoom && this.options.arenaRoom.centre ? this.options.arenaRoom : ARENA_ROOM;
    this.arenaBox = placeInset(this.mapAlpha, n, Object.assign({size: size}, this.view), room.size_m[0] / room.size_m[1]);
  };

  ReplayViewer.prototype.css = function (name, fallback) {
    return getComputedStyle((this.options && this.options.themeRoot) || this.root).getPropertyValue(name).trim() || fallback;
  };

  // Linked: the DB team's colour (team-1 / team-2, like the match page). Unlinked: the side group.
  ReplayViewer.prototype.slotColor = function (slot, side) {
    var p = this.linked && this.linked.players[String(slot)];
    if (p) return this.css(p.team === "team-1" ? "--replay-team-1" : "--replay-team-2", "#bbbbbb");
    return this.color(side);
  };

  ReplayViewer.prototype.color = function (side) {
    var name = side === "A" ? "--replay-side-a" : side === "B" ? "--replay-side-b" : "--replay-neutral";
    return this.css(name, "#bbbbbb");
  };

  ReplayViewer.prototype.nameOf = function (slot) {
    var p = this.linked && this.linked.players[String(slot)];
    if (p) return p.name;
    var row = this.current && this.current.blob.players.filter(function (q) { return q.slot === slot; })[0];
    return row ? row.agent + " (slot " + slot + ")" : "slot " + slot;
  };

  ReplayViewer.prototype.icon = function (agent) {
    if (!this.options.agentIcon) return null;
    if (!(agent in this.icons)) {
      var url = this.options.agentIcon(agent);
      var img = null;
      if (url) {
        img = new Image();
        img.onload = this.draw.bind(this);
        img.src = url;
      }
      this.icons[agent] = img;
    }
    var found = this.icons[agent];
    return found && found.complete && found.naturalWidth ? found : null;
  };

  // Stored rounds (Stage 2) carry abilities, shots and held guns as `util` kinds "ability", "shot" and "hold"
  // (app/replays/extras.py util_entries); the envelope's t/by were the row's t0|t / slot.
  var CAST_KINDS = { flash: true, nearsight: true };

  function extrasFromUtil(util) {
    var abilities = [], shots = [], holds = [], reveals = [], statuses = [];
    var into = { ability: abilities, reveal: reveals, status: statuses };
    (util || []).forEach(function (u) {
      if (u.k !== "shot" && u.k !== "hold" && !into[u.k]) return;
      var row = {};
      Object.keys(u).forEach(function (key) { if (key !== "k" && key !== "t" && key !== "by") row[key] = u[key]; });
      row.slot = u.by;
      if (u.k === "shot") { row.t = u.t; shots.push(row); }
      else if (u.k === "hold") { row.t = u.t; holds.push(row); }
      else { row.t0 = u.t; into[u.k].push(row); }
    });
    var out = { abilities: abilities, shots: shots };
    if (holds.length) out.holds = holds;
    if (reveals.length) out.reveals = reveals;
    if (statuses.length) out.statuses = statuses;
    return out;
  }

  function castUtil(util) {
    return (util || []).filter(function (u) { return CAST_KINDS[u.k]; });
  }

  function prepareRound(blob) {
    var extras = blob.extras || extrasFromUtil(blob.util);
    // Index the original abilities before adding the derived fragment zones.
    var traces = traceWalls(extras.abilities), state = indexRoundState(blob, extras.abilities);
    extras = Object.assign({}, extras, { abilities: extras.abilities.concat(fragmentZones(extras.abilities)) });
    return { blob: blob, tracks: decodeRound(blob), arena: decodeArena(blob), extras: extras,
             traces: traces, state: state };
  }

  ReplayViewer.prototype.fetchRound = function (n) {
    if (!this.cache[n]) {
      this.cache[n] = Promise.resolve(this.options.loadRound(n)).then(prepareRound);
    }
    return this.cache[n];
  };

  // Every load takes a new token; a load that is no longer the latest (the user picked another round, or
  // paused, while it was fetching) shows nothing when it lands.
  ReplayViewer.prototype.showRound = function (n, t) {
    var self = this;
    var token = this.loadSeq = (this.loadSeq || 0) + 1;
    this.autoPlay = null;
    return this.fetchRound(n).then(function (round) {
      if (token !== self.loadSeq) return round;
      if (n !== self.number || (self.until != null && (t || 0) >= self.until)) self.until = null;
      self.current = round;
      self.number = n;
      self.t = t || 0;
      self.playing = false;
      self.lastFrame = null;               // the first frame after a load never jumps by the load's time
      self.renderStrip();
      self.renderTicks();
      self.renderBanner();
      self.renderFeed();
      self.renderMapFeatureEvents();
      self.renderAnalysis();
      self.renderUtilList();
      self.controlPaint = null;
      self.refreshControl();
      self.renderControlTable();
      self.gapsHover = null;
      self.refreshGaps();
      self.updateControls();
      self.draw();
      var next = self.rounds[self.rounds.indexOf(n) + 1];
      if (next !== undefined) self.fetchRound(next);
      return round;
    });
  };

  // A round number in the strip: that round from its start, playing (the current one restarts). Previous and
  // next keep showing a round paused.
  ReplayViewer.prototype.playRound = function (n, t) {
    var self = this;
    var shown = this.showRound(n, t);
    var token = this.autoPlay = this.loadSeq;      // cleared by a pause, replaced by any later load
    return shown.then(function (round) {
      if (token === self.loadSeq && self.autoPlay === token) {
        self.autoPlay = null;
        self.playing = true;
        self.updateControls();
      }
      return round;
    }, function (error) {
      // a round that didn't load: stay on the one shown, stopped
      if (token === self.loadSeq) {
        self.autoPlay = null;
        self.playing = false;
        self.updateControls();
      }
      throw error;
    });
  };

  // Round n from time t, playing: playRound's load-sequence guard (only the latest request is shown and sought; a
  // pause pressed while it loads leaves it paused at t).
  ReplayViewer.prototype.playFrom = function (n, t) {
    return this.playRound(n, t);
  };

  // The round after the one shown, or undefined on the last.
  ReplayViewer.prototype.nextRound = function () {
    var i = this.rounds.indexOf(this.number);
    return i < 0 ? undefined : this.rounds[i + 1];
  };

  // Playback reached the round's end: the next listed round starts playing; the last one stops.
  ReplayViewer.prototype.finishRound = function () {
    this.playing = false;
    var next = this.nextRound();
    if (next === undefined) return null;
    return this.playRound(next).catch(function () { return null; });
  };

  ReplayViewer.prototype.setUntil = function (t) {
    this.until = this.current && typeof t === "number" && Number.isFinite(t) &&
      t > this.t && t <= this.current.blob.t_end ? t : null;
  };

  ReplayViewer.prototype.seek = function (t) {
    if (!this.current) return;
    this.t = Math.max(0, Math.min(this.current.blob.t_end, t));
    if (typeof this.until === "number" && this.t >= this.until) this.until = null;
    this.updateControls();
    this.draw();
  };

  // Jumps to 1 s before the next kill in this round, keeping play or pause as it was.
  ReplayViewer.prototype.nextKill = function () {
    if (!this.current) return;
    var at = nextKillTime(this.current.blob.kills, this.t);
    if (at !== null) this.seek(at);
  };

  // Jumps to 1 s before the previous kill in this round.
  ReplayViewer.prototype.prevKill = function () {
    if (!this.current) return;
    var at = prevKillTime(this.current.blob.kills, this.t);
    if (at !== null) this.seek(at);
  };

  ReplayViewer.prototype.toggle = function () {
    if (!this.current) return;
    if (this.autoPlay !== null && this.autoPlay !== undefined) {
      this.autoPlay = null;                // paused while the next round loads: it arrives paused
      this.updateControls();
      return;
    }
    if (!this.playing && this.t >= this.current.blob.t_end) this.t = 0;
    this.playing = !this.playing;
    this.updateControls();
  };

  ReplayViewer.prototype.tick = function (now) {
    if (this.playing && this.current && this.lastFrame !== null) {
      this.t += (now - this.lastFrame) / 1000 * this.speed;
      var reachedUntil = typeof this.until === "number" && this.t >= this.until;
      if (reachedUntil) {
        this.t = this.until;
        this.until = null;
        this.playing = false;
      }
      var ended = !reachedUntil && this.t >= this.current.blob.t_end;
      if (ended) this.t = this.current.blob.t_end;
      this.updateControls();
      this.draw();
      if (ended) this.finishRound();
    }
    this.lastFrame = now;
    requestAnimationFrame(this.tick);
  };

  // Space plays or pauses from anywhere on the page, except while typing or choosing in a field. A held
  // key (repeat) and a key with a modifier are left alone.
  function isEditable(target) {
    if (!target || !target.tagName) return false;
    if (target.isContentEditable) return true;
    var tag = String(target.tagName).toUpperCase();
    if (tag === "TEXTAREA" || tag === "SELECT") return true;
    if (tag !== "INPUT") return false;
    var type = String(target.type || "text").toLowerCase();
    return !/^(checkbox|radio|range|button|submit|reset|image|color|file)$/.test(type);
  }

  function spaceToggles(e) {
    if (!e || (e.key !== " " && e.code !== "Space")) return false;
    if (e.repeat || e.ctrlKey || e.altKey || e.metaKey) return false;
    return !isEditable(e.target);
  }

  // A focused button, link or checkbox would also act on Space when the key comes up: that keyup is
  // swallowed once, so one press is one toggle.
  function actsOnSpace(target) {
    if (!target || !target.tagName) return false;
    var tag = String(target.tagName).toUpperCase();
    return tag === "BUTTON" || tag === "SUMMARY" || tag === "INPUT" || tag === "A"
      || (target.getAttribute && /^(button|tab|checkbox|switch)$/.test(target.getAttribute("role") || ""));
  }

  ReplayViewer.prototype.onSpaceDown = function (e) {
    if (!spaceToggles(e)) return false;
    e.preventDefault();                    // no page scroll
    this.swallowSpaceUp = actsOnSpace(e.target);
    this.toggle();
    return true;
  };

  ReplayViewer.prototype.onSpaceUp = function (e) {
    if (!this.swallowSpaceUp || !e || (e.key !== " " && e.code !== "Space")) return false;
    this.swallowSpaceUp = false;
    e.preventDefault();
    return true;
  };

  var clipExportLoading = null;
  function loadClipExport() {
    if (!clipExportLoading) {
      function script(src) {
        return new Promise(function (resolve, reject) {
          var tag = document.createElement("script");
          tag.src = src; tag.onload = resolve;
          tag.onerror = function () { tag.remove(); reject(new Error("Could not load " + src)); };
          document.head.appendChild(tag);
        });
      }
      clipExportLoading = script("/static/vendor/mp4-muxer-5.2.2.js")
        .then(function () { return script("/static/js/clip_export.js"); })
        .catch(function (e) { clipExportLoading = null; throw e; });
    }
    return clipExportLoading;
  }
  ReplayViewer.prototype.openExport = function (prefill) {
    var self = this, panel = this.root.querySelector("[data-clip-panel]");
    if (!panel) return Promise.resolve(null);
    return loadClipExport().then(function () { return global.ClipExport.openPanel(self, prefill); })
      .catch(function (e) {
        panel.hidden = false;
        panel.querySelector("#clip-message").textContent = e.message;
        return null;
      });
  };

  ReplayViewer.prototype.bindControls = function () {
    var self = this;
    var q = function (sel) { return self.root.querySelector(sel); };
    var exportButton = q("[data-replay-export]");
    if (exportButton) exportButton.addEventListener("click", function () { self.openExport(); });
    this.ui = {
      play: q("[data-replay-play]"), speed: q("[data-replay-speed]"), scrub: q("[data-replay-scrub]"),
      clock: q("[data-replay-clock]"), strip: q("[data-replay-strip]"), ticks: q("[data-replay-ticks]"),
      prev: q("[data-replay-prev]"), next: q("[data-replay-next]"), state: q("[data-replay-state]"),
      feed: q("[data-replay-feed]"), board: q("[data-replay-board]"), banner: q("[data-replay-banner]"),
      badge: q("[data-replay-badge]"), analysis: q("[data-replay-analysis]"),
      tip: q("[data-replay-tip]"), util: q("[data-replay-util]"), hud: q("[data-replay-hud]"),
      nextKill: q("[data-replay-nextkill]"), prevKill: q("[data-replay-prevkill]"),
      controlStatus: q("[data-replay-control-status]"), controlLegend: q("[data-replay-control-legend]"),
      controlTable: q("[data-replay-control-table]"), controlReasons: q("[data-replay-control-reasons]"),
      featuresStatus: q("[data-replay-features-status]"), featuresState: q("[data-replay-features-state]"),
      featuresEvents: q("[data-replay-features-events]"), ctlBar: q("[data-replay-ctlbar]"),
      preset: q("[data-replay-preset]")
    };
    if (this.ui.controlReasons) {
      var toReason = function (e) {
        var row = e.target.closest && e.target.closest("[data-reason-t]");
        if (!row || (e.type === "keydown" && e.key !== "Enter")) return;
        if (e.type === "keydown") e.preventDefault();
        self.seek(Number(row.getAttribute("data-reason-t")));     // to the event's own time: never past it
      };
      this.ui.controlReasons.addEventListener("click", toReason);
      this.ui.controlReasons.addEventListener("keydown", toReason);
    }
    SPEEDS.forEach(function (s) {
      var option = document.createElement("option");
      option.value = String(s);
      option.textContent = s + "×";
      if (s === 1) option.selected = true;
      self.ui.speed.appendChild(option);
    });
    this.ui.play.addEventListener("click", function () { self.toggle(); });
    this.ui.speed.addEventListener("change", function () { self.speed = Number(self.ui.speed.value); });
    this.ui.scrub.addEventListener("input", function () {
      if (self.current) self.seek(self.current.blob.t_end * Number(self.ui.scrub.value) / 1000);
    });
    this.ui.prev.addEventListener("click", function () { self.step(-1); });
    if (this.ui.nextKill) this.ui.nextKill.addEventListener("click", function () { self.nextKill(); });
    if (this.ui.prevKill) this.ui.prevKill.addEventListener("click", function () { self.prevKill(); });
    this.ui.next.addEventListener("click", function () { self.step(1); });
    var page = this.root.ownerDocument || global.document;
    if (page && page.addEventListener) {
      page.addEventListener("keydown", function (e) { self.onSpaceDown(e); });
      page.addEventListener("keyup", function (e) { self.onSpaceUp(e); });
    }
    this.root.addEventListener("keydown", function (e) {
      if (e.key === " ") return;           // the page's listener above
      if (e.target && /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
      if (e.key === "ArrowLeft") { e.preventDefault(); self.seek(self.t - STEP_S); }
      else if (e.key === "ArrowRight") { e.preventDefault(); self.seek(self.t + STEP_S); }
      else if (e.key === "n" || e.key === "N") { e.preventDefault(); self.nextKill(); }
      else if (e.key === "b" || e.key === "B") { e.preventDefault(); self.prevKill(); }
      else if (e.key === "Escape" && self.highlight !== null) { e.preventDefault(); self.setHighlight(null); }
    });
    LAYERS.forEach(function (name) {
      var box = q('[data-replay-layer="' + name + '"]');
      if (!box) return;
      try {
        var saved = global.localStorage && global.localStorage.getItem("replay-layer-" + name);
        if (saved !== null && saved !== undefined) self.layers[name] = saved === "1";
      } catch (err) { /* storage unavailable: keep the default */ }
      box.checked = self.layers[name];
      box.addEventListener("change", function () {
        self.layers[name] = box.checked;
        self.presetChanged();
        try { global.localStorage.setItem("replay-layer-" + name, box.checked ? "1" : "0"); } catch (err) { /* ignore */ }
        if (name === "control") self.refreshControl();
        if (name === "areas") self.refreshAreas();
        if (name === "gaps") self.refreshGaps();
        self.draw();
      });
    });
    if (!this.control) this.layers.control = false;
    if (!this.gaps) this.layers.gaps = false;
    if (!this.options.loadAreas) this.layers.areas = false;
    this.refreshAreas();
    this.bindGaps();
    this.ui.controlPalette = q("[data-replay-control-palette]");
    this.ui.controlPaletteWrap = q("[data-replay-control-palette-wrap]");
    var palette = null;
    try { palette = global.localStorage.getItem("replay.controlPalette"); } catch (err) { /* use the default */ }
    this.setControlPalette(palette);
    if (this.ui.controlPaletteWrap) this.ui.controlPaletteWrap.hidden = !this.layers.control;
    if (this.ui.controlPalette) {
      this.ui.controlPalette.addEventListener("change", function () {
        self.setControlPalette(self.ui.controlPalette.value);
        try { global.localStorage.setItem("replay.controlPalette", self.controlPalette); } catch (err) { /* ignore */ }
        self.draw();
      });
    }
    // Borders between owners and around unknown: on unless the viewer turned them off.
    this.ui.controlBorders = q("[data-replay-control-borders]");
    this.ui.controlBordersWrap = q("[data-replay-control-borders-wrap]");
    this.controlBorders = true;
    try { this.controlBorders = global.localStorage.getItem("replay.controlBorders") !== "off"; } catch (err) { /* on */ }
    if (this.ui.controlBorders) {
      this.ui.controlBorders.checked = this.controlBorders;
      this.ui.controlBorders.addEventListener("change", function () {
        self.controlBorders = !!self.ui.controlBorders.checked;
        self.controlPaint = null;
        try { global.localStorage.setItem("replay.controlBorders", self.controlBorders ? "on" : "off"); } catch (err) { /* ignore */ }
        self.draw();
      });
    }
    if (this.ui.controlBordersWrap) this.ui.controlBordersWrap.hidden = !this.layers.control;
    this.controlView = "true";
    this.ui.controlView = q("[data-replay-control-view]");
    this.ui.controlViewWrap = q("[data-replay-control-view-wrap]");
    if (this.ui.controlView) {
      this.ui.controlView.addEventListener("change", function () {
        self.controlView = self.ui.controlView.value;
        self.presetChanged();
        self.controlPaint = null;
        self.refreshControl();
        self.draw();
      });
    }
    this.unknownView = "both";
    this.ui.controlUnknown = q("[data-replay-control-unknown]");
    this.ui.controlUnknownWrap = q("[data-replay-control-unknown-wrap]");
    if (this.ui.controlUnknown) {
      this.ui.controlUnknown.addEventListener("change", function () {
        self.unknownView = self.ui.controlUnknown.value;
        self.presetChanged();
        self.controlPaint = null;
        self.draw();
      });
    }
    this.bindPresets();
    Array.prototype.forEach.call(this.root.querySelectorAll("[data-replay-control-scope]"), function (button) {
      button.addEventListener("click", function () {
        self.controlScope = button.getAttribute("data-replay-control-scope");
        Array.prototype.forEach.call(self.root.querySelectorAll("[data-replay-control-scope]"), function (b) {
          var on = b === button;
          b.classList.toggle("is-active", on);
          b.setAttribute("aria-pressed", on ? "true" : "false");
        });
        self.renderControlTable();
      });
    });
    if (this.ui.controlTable) {
      var pick = function (e) {
        var row = e.target.closest("[data-control-slot]");
        if (!row || (e.type === "keydown" && e.key !== "Enter")) return;
        if (e.type === "keydown") e.preventDefault();
        self.setHighlight(Number(row.getAttribute("data-control-slot")));
      };
      this.ui.controlTable.addEventListener("click", pick);
      this.ui.controlTable.addEventListener("keydown", pick);
    }
    this.canvas.addEventListener("click", function (e) { self.onCanvasClick(e); });
    [this.ui.feed, this.ui.util, this.ui.analysis, this.ui.featuresEvents].forEach(function (list) {
      if (!list) return;
      var go = function (e) {
        var row = e.target.closest("[data-seek-t]");
        if (!row || (e.type === "keydown" && e.key !== "Enter")) return;
        if (e.type === "keydown") e.preventDefault();
        self.seek(Number(row.getAttribute("data-seek-t")));
      };
      list.addEventListener("click", go);
      list.addEventListener("keydown", go);
    });
    Array.prototype.forEach.call(this.root.querySelectorAll("[data-replay-tab]"), function (tab) {
      tab.addEventListener("click", function () { self.showTab(tab.getAttribute("data-replay-tab")); });
    });
    this.canvas.addEventListener("mousemove", function (e) { self.onHover(e); });
    this.canvas.addEventListener("mouseleave", function () { self.hover = null; self.hideTip(); });
  };

  ReplayViewer.prototype.showTab = function (name) {
    Array.prototype.forEach.call(this.root.querySelectorAll("[data-replay-tab]"), function (tab) {
      var on = tab.getAttribute("data-replay-tab") === name;
      tab.setAttribute("aria-selected", on ? "true" : "false");
      tab.classList.toggle("is-active", on);
    });
    Array.prototype.forEach.call(this.root.querySelectorAll("[data-replay-panel]"), function (panel) {
      panel.hidden = panel.getAttribute("data-replay-panel") !== name;
    });
    this.tab = name;
    if (name === "control") this.loadControlTables();
    if (name === "gaps") this.refreshGaps();
    if (name === "moments") this.loadMoments();
    if (name === "critutil") this.loadCritUtil();
    if (name === "highlights") this.loadHighlights();
  };

  // Highlights: fetched the first time the tab opens; a failed fetch is asked again next time.
  ReplayViewer.prototype.loadHighlights = function () {
    var self = this;
    var panel = this.root.querySelector('[data-replay-panel="highlights"]');
    if (!panel || !this.options.loadHighlights || !global.Highlights) return;
    if (!this.highlightsPromise) {
      panel.textContent = "Loading…";
      this.highlightsPromise = Promise.resolve().then(function () { return self.options.loadHighlights(); }).then(function (payload) {
        global.Highlights.render(panel, payload, {
          jump: function (item) { self.playFrom(item.round, item.t_start).catch(function () { return null; }); },
          exportClip: function (item) {
            var scores = (self.options.replayData || {}).round_scores || {};
            var score = scores[String(item.round)];
            var names = (self.options.replayData || {}).clip_names || {};
            var name = names[item.slot] || item.player;
            var prefill = {
              round: item.round, t_in: item.t_start, t_out: item.t_end,
              segments: (item.segments || []).map(function (s) { return s.slice(); }),
              caption: (name ? name + " · " : "") + (item.summary || "")
            };
            if (score) prefill.score = score.slice();
            return self.openExport(prefill);
          }
        });
      }).catch(function () {
        self.highlightsPromise = null;
        panel.textContent = "Could not load the highlights. Open the tab again to retry.";
      });
    }
  };

  // Critical Util: fetched the first time the tab opens, like Critical Moments.
  ReplayViewer.prototype.loadCritUtil = function () {
    var self = this;
    var panel = this.root.querySelector("[data-replay-critutil]");
    if (!panel || !this.options.loadCritUtil || !window.ReplayCritUtil) return;
    if (!this.critUtilPromise) {
      panel.textContent = "Loading…";
      this.critUtilPromise = Promise.resolve().then(function () { return self.options.loadCritUtil(); }).then(function (payload) {
        var slot = window.ReplayCritUtil.defaultSlot(payload, self.options.momentsViewerSlot);
        window.ReplayCritUtil.render(panel, payload, slot, self);
      }).catch(function () {
        self.critUtilPromise = null;
        panel.textContent = "Could not load the utility. Open the tab again to retry.";
      });
    }
  };

  // Critical Moments: fetched the first time the tab opens; a failed fetch is asked again next time.
  ReplayViewer.prototype.loadMoments = function () {
    var self = this;
    var panel = this.root.querySelector("[data-replay-moments]");
    if (!panel || !this.options.loadMoments || !window.ReplayMoments) return;
    if (!this.momentsPromise) {
      panel.textContent = "Loading…";
      this.momentsPromise = Promise.resolve().then(function () { return self.options.loadMoments(); }).then(function (payload) {
        var slot = window.ReplayMoments.defaultSlot(payload, self.options.momentsViewerSlot);
        window.ReplayMoments.render(panel, payload, slot, self);
      }).catch(function () {
        self.momentsPromise = null;
        panel.textContent = "Could not load the moments. Open the tab again to retry.";
      });
    }
  };

  ReplayViewer.prototype.step = function (delta) {
    var i = this.rounds.indexOf(this.number) + delta;
    if (i >= 0 && i < this.rounds.length) this.showRound(this.rounds[i]);
  };

  ReplayViewer.prototype.renderStrip = function () {
    var self = this;
    this.ui.strip.innerHTML = "";
    this.rounds.forEach(function (n) {
      var button = document.createElement("button");
      button.type = "button";
      button.textContent = String(n);
      var winner = self.options.roundWinner ? self.options.roundWinner(n) : null;
      button.className = "replay-round" + (n === self.number ? " is-current" : "") +
        (winner ? " won-" + winner : "");
      button.setAttribute("aria-label", "Round " + n + (winner ? ", won by " + winner.replace("-", " ") : ""));
      if (n === self.number) button.setAttribute("aria-current", "true");
      button.addEventListener("click", function () { self.playRound(n); });
      self.ui.strip.appendChild(button);
    });
    this.ui.prev.disabled = this.rounds.indexOf(this.number) <= 0;
    this.ui.next.disabled = this.rounds.indexOf(this.number) >= this.rounds.length - 1;
  };

  ReplayViewer.prototype.renderTicks = function () {
    var blob = this.current.blob, self = this;
    var ticks = this.ui.ticks;
    ticks.innerHTML = "";
    var add = function (t, cls, title, color) {
      var mark = document.createElement("span");
      mark.className = cls;
      mark.style.left = (100 * t / blob.t_end) + "%";
      if (color) mark.style.background = color;
      mark.title = title;
      ticks.appendChild(mark);
    };
    blob.kills.forEach(function (k) {
      add(k.t, "replay-tick", self.nameOf(k.killer) + " killed " + self.nameOf(k.victim) + " at " + k.t.toFixed(1) + " s",
        self.linked ? self.slotColor(k.killer) : null);
    });
    if (blob.db && typeof blob.db.plant === "number") {
      add(blob.db.plant, "replay-tick replay-tick-plant", "spike planted at " + blob.db.plant.toFixed(1) + " s");
    }
    if (blob.db && typeof blob.db.defuse === "number") {
      add(blob.db.defuse, "replay-tick replay-tick-plant", "spike defused at " + blob.db.defuse.toFixed(1) + " s");
    }
    if (typeof blob.t_decided === "number" && blob.t_decided < blob.t_end) {
      add(blob.t_decided, "replay-tick replay-tick-decided", "round decided at " + blob.t_decided.toFixed(1) + " s");
    }
  };

  ReplayViewer.prototype.renderBanner = function () {
    var banner = this.ui.banner, blob = this.current.blob;
    if (!banner) return;
    var db = blob.db;
    if (!db) { banner.textContent = "Round " + blob.round; return; }
    var winner = db.winner === "team-1" ? "Team 1" : db.winner === "team-2" ? "Team 2" : "?";
    var how = (db.outcome || "").replace(/^Team [AB] /, "").replace(/ Win$/, "");
    var parts = ["Round " + blob.round + ": " + winner + " won" + (how ? " (" + how.toLowerCase() + ")" : "")];
    if (typeof db.plant === "number") parts.push("spike planted at " + db.plant.toFixed(1) + " s");
    if (db.defused) parts.push("defused" + (typeof db.defuse === "number" ? " at " + db.defuse.toFixed(1) + " s" : ""));
    if (db.exploded) parts.push("detonated");
    banner.textContent = parts.join(" · ");
    banner.className = "replay-banner" + (db.winner ? " won-" + db.winner : "");
  };

  // Stage 4: the round's analysis panel: state_replay's man-advantage states on the replay clock,
  // the ending at its own DB time, or why the round is excluded from the analysis.
  ReplayViewer.prototype.renderAnalysis = function () {
    var panel = this.ui.analysis, blob = this.current.blob;
    if (!panel) return;
    var a = blob.annotations;
    if (!a) { panel.innerHTML = '<li class="replay-feed-empty">No analysis for this round.</li>'; return; }
    if (a.excluded) {
      panel.innerHTML = '<li class="replay-feed-empty">Not analysed: ' + escapeHtml(a.excluded.replace(/_/g, " ")) + ".</li>";
      return;
    }
    var rows = a.states.map(function (s) {
      var note = s.post_plant ? " · post-plant" : "";
      if (s.decided_by) note += " · decided (" + s.decided_by + ")";
      return '<li class="replay-feed-row" data-kill-t="' + s.t + '" data-seek-t="' + Math.max(0, s.t - 1) + '" tabindex="0">' +
        '<span class="replay-feed-t">' + s.t.toFixed(1) + 's</span><span class="replay-feed-state">' +
        '<span class="team-name-team-1">' + s.alive[0] + '</span>v<span class="team-name-team-2">' + s.alive[1] +
        "</span></span>" + escapeHtml(note) + "</li>";
    });
    if (a.ending && a.ending.cause !== "elimination") {
      rows.push('<li class="replay-feed-row"' + (typeof a.ending.t === "number" ? ' data-kill-t="' + a.ending.t +
        '" data-seek-t="' + Math.max(0, a.ending.t - 1) + '" tabindex="0"' : "") + '><span class="replay-feed-t">' +
        (typeof a.ending.t === "number" ? a.ending.t.toFixed(1) + "s" : "") + "</span>Round ends: " +
        escapeHtml(a.ending.cause) + "</li>");
    }
    panel.innerHTML = rows.join("");
  };

  ReplayViewer.prototype.personHtml = function (slot) {
    var p = this.linked && this.linked.players[String(slot)];
    var team = p ? p.team : "";
    return '<span class="replay-person team-' + escapeHtml(team.replace("team-", "")) + '">' +
      escapeHtml(this.nameOf(slot)) + "</span>";
  };

  ReplayViewer.prototype.renderFeed = function () {
    var feed = this.ui.feed, blob = this.current.blob, self = this;
    if (!feed) return;
    if (!blob.kills.length) { feed.innerHTML = '<li class="replay-feed-empty">No kills this round.</li>'; return; }
    feed.innerHTML = blob.kills.map(function (k) {
      var impact = "";
      if (typeof k.gain === "number") {
        impact = '<span class="replay-impact"><span class="pos" title="Killer\'s Impact from this kill">' +
          signed(k.gain) + '</span> <span class="neg" title="Victim\'s Impact from this death">' +
          signed(-k.loss) + "</span></span>";
      }
      var state = k.state ? '<span class="replay-feed-state" title="Players alive before the kill (killer\'s side v victim\'s side)">' +
        k.state[0] + "v" + k.state[1] + "</span>" : "";
      if (k.post_decision) state += ' <span class="replay-feed-post" title="After the round was decided">after the round</span>';
      return '<li class="replay-feed-row" data-kill-t="' + k.t + '" data-seek-t="' + (k.t - 3) + '" data-kill-i="' + k.i + '" tabindex="0">' +
        '<span class="replay-feed-t">' + k.t.toFixed(1) + "s</span>" +
        '<span class="replay-feed-who">' + self.personHtml(k.killer) +
        ' <span class="replay-feed-gun">' + escapeHtml(k.weapon || (k.killer === k.victim ? "self" : "?")) + "</span> " +
        self.personHtml(k.victim) + "</span>" + state + impact + "</li>";
    }).join("");
  };

  ReplayViewer.prototype.renderBoard = function () {
    var board = this.ui.board, blob = this.current.blob, self = this, t = this.t;
    if (!board || !this.linked) return;
    var tally = tallyAt(blob.kills, t);
    var live = impactAt(blob.kills, t), over = t >= blob.t_end;
    var stats = blob.stats || {}, icons = this.options.abilityIcons || {};
    // The round's utility list is fixed once the round loads; counted up to t on every frame.
    if (!this.current.utilList) this.current.utilList = this.utilItems();
    var uses = abilityUses(this.current.utilList, t);
    var money = function (n) { return typeof n === "number" ? n.toLocaleString("en-US") : "–"; };
    var rows = { "team-1": [], "team-2": [] }, alive = { "team-1": 0, "team-2": 0 };
    var impactTitle = live && !over
      ? "Impact from kills and deaths so far this round; at the round's end, the stored round Impact (adding damage, assists and trade credit)"
      : "Stored Impact for the whole round";
    blob.players.forEach(function (p) {
      var info = self.linked.players[String(p.slot)] || {}, team = rows[info.team] ? info.team : "team-1";
      var life = aliveAt(blob.alive[String(p.slot)], t, blob.t_end);
      var s = stats[String(p.slot)] || {};
      var mine = tally[p.slot] || { k: 0, d: 0, a: 0 };
      if (life) alive[team] += 1;
      // Live: the kills' and deaths' Impact so far; at the round's end, the stored round Impact
      // (which adds damage, assists and trade credit). Without a per-kill split: the stored value.
      var value = live && !over ? (live[p.slot] || 0) : s.impact;
      var impact = typeof value === "number"
        ? '<span class="replay-pl-impact ' + (value > 0 ? "pos" : value < 0 ? "neg" : "") + '" title="' +
          escapeHtml(impactTitle) + '">' + signed(value) + "</span>" : "";
      var v = life ? hudVitals(self.current.state, p.slot, t)
        : { dead: true, pct: 0, total: null, armor: null, hpPct: null, shieldPct: null, ohPct: null, decay: null };
      var fill = v.hpPct !== null && v.hpPct !== undefined ? v.hpPct : v.pct;
      // The orange line above the bar: the shield left, out of heavy shield's 50; empty with no shield left.
      var shieldKnown = life && v.shieldPct !== null && v.shieldPct !== undefined;
      var shieldLeft = shieldKnown ? Math.round(v.shieldPct * FULL_SHIELD / 100) : null;
      var shield = shieldKnown
        ? '<span class="replay-pl-shield" title="Shield ' + shieldLeft + " of " +
          (v.armor || 0) + ' bought"><span style="width:' + v.shieldPct.toFixed(1) + '%"></span></span>'
        : '<span class="replay-pl-shield is-unknown"></span>';
      // Overheal shares the bar with HP: while present, its width represents the game's 150 HP cap.
      var scale = v.ohPct > 0 ? 100 / 150 : 1;
      var decay = v.decay, decayTitle = [];
      if (decay && decay.hp > 0) decayTitle.push("Decayed " + Math.round(decay.hp) + " (wiki figures)");
      if (decay && decay.unk) decayTitle.push("Decayed (amount not in the wiki)");
      var hpTitle = decay && decay.unk ? "Decayed (amount not in the wiki)" : "Health";
      var bar = shield + '<span class="replay-pl-bar' + (fill === null ? ' is-unknown' : '') + '" title="' +
        (fill === null ? 'Health not proven since the last hit' : 'Health') + '">' +
        '<span class="replay-pl-hp-fill' + (decay && decay.unk ? ' is-decayed' : '') + '" title="' + hpTitle +
        '" style="width:' + ((fill || 0) * scale).toFixed(1) + '%"></span>' +
        '<span class="replay-pl-decay" title="' + decayTitle.join("; ") + '" style="width:' +
        ((decay && decay.pct || 0) * scale).toFixed(1) + '%"></span>' +
        '<span class="replay-pl-overheal" title="Overheal ' + Math.round((v.ohPct || 0) * FULL_SHIELD / 100) +
        '" style="width:' + ((v.ohPct || 0) * FULL_SHIELD / 100 * scale).toFixed(1) + '%"></span></span>';
      var armor = life ? armorBadge(v) : "";
      var held = life ? gunAt(self.current.extras.shots, p.slot, t, self.current.extras.holds, self.current.state, p.agent, icons,
        self.options.heldAbilities) : null;
      // Looking through a camera or flying a drone takes priority over the held item.
      var using = life ? possessingAt(self.current.extras.abilities, p.slot, t) : null;
      var gun = using ? '<span class="replay-pl-gun is-util" title="Using util now">' + escapeHtml(using.label) + "</span>"
        : held && held.ability ? '<span class="replay-pl-gun is-util">' + escapeHtml(held.ability) + " out</span>"
        : gunHtml(held, self.options.gunIcons, self.assetSrc.bind(self));
      var hp = '<span class="replay-pl-hp" title="Health after decay, plus shield and overheal">' + (v.total === null ? "" : v.total) + "</span>";
      var used = uses[p.slot] || {}, kit = abilitySlots(icons, p.agent);
      var abilities = kit.filter(function (k) { return k.key !== "X"; }).map(function (k) {
        var n = used[k.name] || 0;
        return '<span class="replay-pl-ability' + (n ? " is-used" : "") + '" title="' + escapeHtml(k.key + " · " + k.name +
          " · used " + n + "× so far (as the replay records it)") + '"><img src="' + escapeHtml(self.assetSrc(k.url)) + '" alt=""><b>' + n + "</b></span>";
      }).join("");
      var ult = kit.filter(function (k) { return k.key === "X"; })[0];
      var points = ultAt(self.current.state, p.slot, t), cost = ULT_COST[p.agent];
      var ultHtml = "";
      if (ult) {
        var full = points !== null && cost !== undefined && points >= cost;
        var about = ult.name + (points !== null && cost !== undefined ? " · " + Math.min(points, cost) + " of " + cost + " points"
          : "") + (full ? " · ready" : "") + (used[ult.name] ? " · cast this round" : "");
        ultHtml = '<span class="replay-pl-ult' + (full ? " is-ready" : "") + (used[ult.name] ? " is-used" : "") +
          (points === null || cost === undefined ? " is-unknown" : "") + '" title="' + escapeHtml(about) + '">' +
          (points === null || cost === undefined ? "" : ultRing(Math.min(points, cost), cost)) +
          '<img src="' + escapeHtml(self.assetSrc(ult.url)) + '" alt=""></span>';
      }
      var portrait = self.options.agentIcon ? self.options.agentIcon(p.agent) : null;
      rows[team].push(
        '<div class="replay-pl-row' + (life ? "" : " is-dead") + '">' +
        '<span class="replay-pl-agent" style="border-color:' + self.slotColor(p.slot) + '">' +
        (portrait ? '<img src="' + escapeHtml(portrait) + '" alt="">' : "") + "</span>" +
        '<div class="replay-pl-main"><div class="replay-pl-top"><span class="replay-pl-name" title="' +
        escapeHtml((info.name || p.agent) + " · " + p.agent) + '">' + escapeHtml((info.name || p.agent).split("#")[0]) + "</span>" +
        (life ? armor + hp : '<span class="replay-pl-dead">dead</span>') + "</div>" + bar + "</div>" +
        '<div class="replay-pl-kit">' + abilities + ultHtml + gun + "</div>" +
        '<div class="replay-pl-nums"><span title="Kills / deaths / assists so far this round">' + mine.k + "/" + mine.d + "/" +
        mine.a + "</span>" + impact + '<span class="replay-pl-money" title="Loadout value and credits left at the round&#39;s ' +
        'start (tracker.gg): the replay has no live weapon or credits">¤ ' + money(s.loadout) + " · " + money(s.remaining) +
        " left</span></div></div>");
    });
    var html = ["team-1", "team-2"].map(function (team) {
      return '<div class="replay-pl-team team-' + team.slice(-1) + '"><h3 class="replay-pl-head">Team ' + team.slice(-1) +
        ' <span>' + alive[team] + " alive</span></h3>" + rows[team].join("") + "</div>";
    }).join("");
    // Every frame calls this; the DOM is replaced only when what it shows changed (health, a use, a kill, a death).
    if (html !== this.boardHtml) {
      board.innerHTML = html;
      this.boardHtml = html;
    }
  };

  // The round's utility, in time order: placed objects (one row per trapwire, none for hidden
  // parts) and flash / nearsight casts. Each row: time, the ability's glyph on its owner's
  // colour, who, and what. A click seeks to 1 s before it.
  ReplayViewer.prototype.utilItems = function () {
    var self = this, blob = this.current.blob, items = [];
    (this.current.extras.abilities || []).forEach(function (a) {
      var style = abilityStyle(a);
      if (style.shape === "hidden" || style.shape === "spike" || style.shape === "projectile" || style.small ||
          style.unlisted) return;
      // `cast`: a use of the ability for the players panel's counts, unless the object is a later stage of one already
      // placed (`part`: a Cyber Cage going up from its trap).
      items.push({ t: a.thrown ? a.thrown.t0 : a.t0, slot: a.slot, agent: style.agent, ability: style.ability,
        label: style.label, guess: a.owner_by === "nearest", reveals: style.shape === "reveal" ? [] : null,
        cast: !style.part });
    });
    // Reveals: named on the revealing ability's row (the same owner and agent, cast up to 5 s
    // before), or a row of their own (a dart, Neural Theft).
    (this.current.extras.reveals || []).forEach(function (rv) {
      var agent = self.agentOf(rv.slot);
      var row = items.filter(function (it) {
        return it.reveals && it.slot === rv.slot && it.agent === agent && it.t <= rv.t0 && rv.t0 - it.t <= 5;
      }).pop();
      if (!row) {
        var style = abilityStyle({ kind: "GameObject", code: rv.code, name: rv.name, agent: agent });
        row = { t: rv.t0, slot: rv.slot, agent: style.agent, ability: style.ability, label: style.label, reveals: [] };
        items.push(row);
      }
      if (row.reveals.indexOf(rv.target) < 0) row.reveals.push(rv.target);
    });
    // Statuses: named on the ability's row (the same owner and ability, up to 6 s before), or a row
    // of their own.
    (this.current.extras.statuses || []).forEach(function (st) {
      var agent = self.agentOf(st.slot);
      var style = abilityStyle({ kind: "GameObject", code: st.code, name: st.name, agent: agent });
      var row = items.filter(function (it) {
        return it.slot === st.slot && it.ability === style.ability && it.t <= st.t0 + 0.05 && st.t0 - it.t <= 6;
      }).pop();
      if (!row) {
        row = { t: st.t0, slot: st.slot, agent: style.agent, ability: style.ability, label: style.label };
        items.push(row);
      }
      row.statuses = row.statuses || {};
      var hit = row.statuses[st.status] = row.statuses[st.status] || [];
      if (hit.indexOf(st.target) < 0) hit.push(st.target);
    });
    items.forEach(function (it) {
      var notes = [];
      if (it.reveals && it.reveals.length) {
        notes.push("revealed " + it.reveals.map(function (slot) { return self.nameOf(slot).split("#")[0]; }).join(", "));
      }
      Object.keys(it.statuses || {}).forEach(function (status) {
        notes.push(status + " " + it.statuses[status].map(function (slot) { return self.nameOf(slot).split("#")[0]; }).join(", "));
      });
      if (notes.length) it.note = notes.join(" · ");
    });
    castUtil(blob.util).forEach(function (u) {
      var which = utilAbility(u.ability);
      var hit = (u.targets || []).length;
      items.push({ t: u.t, slot: u.by, agent: which.agent, ability: which.ability, label: which.ability, cast: true, typed: true,
        note: u.k === "flash" ? (hit ? "flashed " + hit : "flashed nobody") : (hit ? "nearsighted " + hit : "hit nobody") });
    });
    return items.sort(function (a, b) { return a.t - b.t; });
  };

  ReplayViewer.prototype.renderUtilList = function () {
    var list = this.ui.util, self = this;
    if (!list) return;
    var items = this.utilItems();
    if (!items.length) { list.innerHTML = '<li class="replay-feed-empty">No utility decoded this round.</li>'; return; }
    var table = this.options.abilityIcons || {};
    list.innerHTML = items.map(function (it) {
      var url = it.agent && it.ability && table[it.agent] && table[it.agent][it.ability];
      var icon = '<span class="replay-util-icon" style="background:' + self.ownerColor(it.slot) + '">' +
        (url ? '<img src="' + escapeHtml(self.assetSrc(url)) + '" alt="">' : "") + "</span>";
      var who = it.slot === null || it.slot === undefined ? '<span class="replay-person">owner unknown</span>'
        : self.personHtml(it.slot);
      return '<li class="replay-feed-row replay-util-row" data-kill-t="' + it.t + '" data-seek-t="' + (it.t - 1) + '" tabindex="0">' +
        '<span class="replay-feed-t">' + Math.max(0, it.t).toFixed(1) + "s</span>" + icon +
        '<span class="replay-feed-who">' + who + ' <span class="replay-feed-gun">' + escapeHtml(it.label) +
        (it.note ? " · " + escapeHtml(it.note) : "") + (it.guess ? " · owner a guess" : "") + "</span></span></li>";
    }).join("");
  };

  ReplayViewer.prototype.updateControls = function () {
    if (!this.current) return;
    var blob = this.current.blob, t = this.t;
    this.ui.scrub.value = String(Math.round(1000 * t / blob.t_end));
    this.ui.play.textContent = this.playing ? "Pause" : "Play";
    this.ui.play.setAttribute("aria-pressed", this.playing ? "true" : "false");
    this.ui.clock.textContent = "Round " + blob.round + " · " + t.toFixed(1) + " s";
    this.renderReasons();
    if (this.ui.feed) {
      Array.prototype.forEach.call(this.root.querySelectorAll("[data-kill-t]"), function (row) {
        var kt = Number(row.getAttribute("data-kill-t"));
        row.classList.toggle("is-future", kt > t);
        row.classList.toggle("is-recent", kt <= t && t - kt < 3);
      });
    }
    this.renderBoard();
    this.renderHud();
    if (this.tab === "control" && this.controlScope === "round" && this.controlTables) {
      var value = this.controlCache && this.controlCache.ready(this.number);
      var nowTick = value ? controlApi().tickAt(value.parsed.times, t) : null;
      if (nowTick !== this.controlNowTick) { this.controlNowTick = nowTick; this.renderControlTable(); }
    }
    this.markOpenGaps();
    if (this.ui.nextKill) this.ui.nextKill.disabled = nextKillTime(blob.kills, t) === null;
    if (this.ui.prevKill) this.ui.prevKill.disabled = prevKillTime(blob.kills, t) === null;
    if (this.ui.badge) {
      var alive = aliveCountAt(blob.alive_steps, t);
      this.ui.badge.hidden = !alive;
      if (alive) {
        this.ui.badge.innerHTML = '<span class="team-name-team-1">' + alive[0] + '</span> v <span class="team-name-team-2">' +
          alive[1] + "</span>" + (t > blob.t_decided ? ' <span class="replay-badge-note">decided</span>' : "");
      }
    }
  };

  // How many players are drawn live at time t (and last-known), for tests and the page's summary.
  ReplayViewer.prototype.snapshot = function (t) {
    var blob = this.current.blob, tracks = this.current.tracks;
    var live = 0, lastKnown = 0;
    blob.players.forEach(function (p) {
      var life = aliveAt(blob.alive[String(p.slot)], t, blob.t_end);
      var at = trackAt(tracks[String(p.slot)], t);
      if (at && at.live && life) live += 1;
      else if (at) lastKnown += 1;
    });
    return { round: blob.round, t: t, live: live, lastKnown: lastKnown };
  };

  ReplayViewer.prototype.uvRadius = function (worldUnits) {
    return worldUnits * ((this.linked && this.linked.uvPerUnit) || 0.75);
  };

  ReplayViewer.prototype.assetSrc = function (url) {
    return this.options.assetUrl ? this.options.assetUrl(url) : url;
  };

  // An ability's glyph (white on transparency, static/img/abilities/), or null until it loads.
  ReplayViewer.prototype.abilityIcon = function (agent, ability) {
    var table = this.options.abilityIcons || {};
    var url = agent && ability && table[agent] && table[agent][ability];
    if (!url && agent === "Iso" && ability === "Kill Contract") url = "/static/img/abilities/iso/ultimate.png";
    if (!url) return null;
    if (!(url in this.icons)) {
      var img = new Image();
      img.onload = this.draw.bind(this);
      img.src = this.assetSrc(url);
      this.icons[url] = img;
    }
    var found = this.icons[url];
    return found.complete && found.naturalWidth ? found : null;
  };

  ReplayViewer.prototype.ownerColor = function (slot) {
    return slot === null || slot === undefined ? this.css("--replay-unknown", "#77787f") : this.slotColor(slot);
  };

  // Draw a map-anchored label or icon in the display frame. Save the caller's transform too: a caller may
  // already be inside a screen-space pass. Zero turns deliberately adds no canvas calls (the pinned baseline).
  ReplayViewer.prototype.upright = function (ctx, x, y, fn) {
    if (!this.turns) return fn(x, y);
    var point = rotatePoint(x, y, this.canvas.width, this.turns), view = this.view;
    ctx.save();
    ctx.setTransform(view.k, 0, 0, view.k, -view.ox * view.k, -view.oy * view.k);
    try { return fn(point.x, point.y); }
    finally { ctx.restore(); }
  };

  ReplayViewer.prototype.utilColor = function (a, style) {
    return utilColorOf(a, style) || this.ownerColor(a.slot);
  };

  ReplayViewer.prototype.sideColor = function (slot) {
    var linked = this.linked && this.linked.players && this.linked.players[String(slot)];
    var players = this.current && this.current.blob && this.current.blob.players || [];
    var player = players.find(function (p) { return String(p.slot) === String(slot); });
    return sideColorOf(this.controlPalette, linked && linked.team, player && player.side) ||
      this.css("--replay-unknown", "#77787f");
  };

  // A team-coloured disc with the ability's white glyph and a dark surface ring, valoplant-style.
  ReplayViewer.prototype.drawBadge = function (ctx, x, y, radius, color, glyph, alpha) {
    this.upright(ctx, x, y, function (x, y) {
      ctx.save();
      ctx.globalAlpha = alpha === undefined ? 1 : alpha;
      ctx.beginPath(); ctx.arc(x, y, radius + 2, 0, 2 * Math.PI);
      ctx.fillStyle = "rgba(12, 12, 16, 0.85)"; ctx.fill();
      ctx.beginPath(); ctx.arc(x, y, radius, 0, 2 * Math.PI);
      ctx.fillStyle = color; ctx.fill();
      if (glyph) {
        var g = radius * 1.35;
        ctx.drawImage(glyph, x - g / 2, y - g / 2, g, g);
      } else {
        ctx.fillStyle = "#ffffff";
        ctx.beginPath(); ctx.arc(x, y, radius * 0.3, 0, 2 * Math.PI); ctx.fill();
      }
      ctx.restore();
    });
  };

  var UTIL_SIDE_RING = 1 / 3;   // The owner's "faint", 2026-11-20.

  // Ability colour identifies the piece; the thin ring identifies its side.
  ReplayViewer.prototype.drawUtilBadge = function (ctx, side, x, y, radius, color, glyph, alpha) {
    this.upright(ctx, x, y, function (x, y) {
    ctx.save();
    ctx.globalAlpha = alpha === undefined ? 1 : alpha;
    ctx.beginPath(); ctx.arc(x, y, radius, 0, 2 * Math.PI);
    ctx.fillStyle = "#151922"; ctx.fill();
    ctx.globalAlpha *= UTIL_SIDE_RING;
    ctx.strokeStyle = side; ctx.lineWidth = 2; ctx.stroke();
    ctx.globalAlpha = alpha === undefined ? 1 : alpha;
    if (glyph) {
      var g = radius * 1.3;
      ctx.drawImage(glyph, x - g / 2, y - g / 2, g, g);
    } else {
      ctx.fillStyle = color;
      ctx.beginPath(); ctx.arc(x, y, radius * 0.38, 0, 2 * Math.PI); ctx.fill();
    }
    ctx.restore();
    });
  };

  // Stroke the current path as a solid bar, preserving its caller's canvas state.
  ReplayViewer.prototype.utilBar = function (ctx, color, w, alpha) {
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = "rgba(10, 12, 18, 0.55)"; ctx.lineWidth = w + 2; ctx.stroke();
    ctx.strokeStyle = withAlpha(color, 0.92); ctx.lineWidth = w; ctx.stroke();
    ctx.globalAlpha = 0.6 * alpha;
    ctx.strokeStyle = lighten(color, 0.45); ctx.lineWidth = w / 4; ctx.stroke();
    ctx.restore();
  };

  // The time left on a timed ability (timeLeft): a light arc from twelve o'clock, clockwise, that runs down to
  // nothing as it closes, over a dark under-stroke so it reads on any floor.
  ReplayViewer.prototype.drawTimer = function (ctx, x, y, radius, left, width, alpha) {
    if (left === null || left <= 0) return;
    this.upright(ctx, x, y, function (x, y) {
      ctx.save();
      ctx.globalAlpha = alpha; ctx.lineCap = "round";
      ctx.beginPath(); ctx.arc(x, y, radius, -Math.PI / 2, -Math.PI / 2 + 2 * Math.PI * left);
      ctx.strokeStyle = "rgba(12, 12, 16, 0.6)"; ctx.lineWidth = width + 2; ctx.stroke();
      ctx.strokeStyle = this.css("--replay-timer", "rgba(240, 242, 248, 0.95)"); ctx.lineWidth = width; ctx.stroke();
      ctx.restore();
    }.bind(this));
  };

  // Where an ability is drawn at t: a moving pawn follows its path, anything else stays put.
  ReplayViewer.prototype.abilityPoint = function (a, t, s) {
    var at = a.path ? pathAt(a.path, t) : null;
    return at ? { x: at.u * s, y: at.v * s } : { x: a.u * s, y: a.v * s };
  };

  // One path for circular and capsule areas. Scale about the centre, padding only the radius for side rings.
  function utilAreaPath(ctx, x, y, rad, seg, scale, pad) {
    scale = scale === undefined ? 1 : scale;
    var radius = rad * scale + (pad || 0);
    ctx.beginPath();
    if (!seg) { ctx.arc(x, y, radius, 0, 2 * Math.PI); return; }
    var cx = (seg[0][0] + seg[1][0]) / 2, cy = (seg[0][1] + seg[1][1]) / 2;
    var x0 = cx + (seg[0][0] - cx) * scale, y0 = cy + (seg[0][1] - cy) * scale;
    var x1 = cx + (seg[1][0] - cx) * scale, y1 = cy + (seg[1][1] - cy) * scale;
    var angle = Math.atan2(seg[1][1] - seg[0][1], seg[1][0] - seg[0][0]);
    var dx = -Math.sin(angle) * radius, dy = Math.cos(angle) * radius;
    ctx.arc(x0, y0, radius, angle + Math.PI / 2, angle + 3 * Math.PI / 2);
    ctx.lineTo(x1 - dx, y1 - dy);
    ctx.arc(x1, y1, radius, angle - Math.PI / 2, angle + Math.PI / 2);
    ctx.lineTo(x0 + dx, y0 + dy); ctx.closePath();
  }

  // An ability picks a look by name and settings in ABILITY_STYLES: two fires can share a look with different
  // flicker. A new picture is one function here plus a look on the entry.
  var UTIL_LOOKS = {
    glass: function (ctx, g, color, strength, settings) {
      var cx = g.cx, cy = g.cy, rad = g.rad, extent = g.extent;
      var grad = ctx.createRadialGradient(cx, cy, 0, cx, cy, extent);
      grad.addColorStop(0, withAlpha(color, 0.75));
      grad.addColorStop(0.55, withAlpha(color, 0.45));
      grad.addColorStop(1, withAlpha(color, 0.3));
      ctx.fillStyle = grad; ctx.fillRect(cx - extent, cy - extent, extent * 2, extent * 2);
      var glow = ctx.createRadialGradient(cx - rad * 0.3, cy - rad * 0.3, 0, cx - rad * 0.3, cy - rad * 0.3, rad);
      glow.addColorStop(0, "rgba(255, 255, 255, 0.28)");
      glow.addColorStop(1, "rgba(255, 255, 255, 0)");
      ctx.fillStyle = glow; ctx.fillRect(cx - extent, cy - extent, extent * 2, extent * 2);
    },
    grain: function (ctx, g, color, strength, settings) {
      var cx = g.cx, cy = g.cy, extent = g.extent;
      var grad = ctx.createRadialGradient(cx, cy, 0, cx, cy, extent);
      grad.addColorStop(0, withAlpha(color, 0.7));
      grad.addColorStop(0.6, withAlpha(color, 0.5));
      grad.addColorStop(1, withAlpha(color, 0.12));
      ctx.fillStyle = grad; ctx.fillRect(cx - extent, cy - extent, extent * 2, extent * 2);
      var noise = noiseCanvas();
      if (noise) {
        ctx.fillStyle = ctx.createPattern(noise, "repeat");
        ctx.fillRect(cx - extent, cy - extent, extent * 2, extent * 2);
      }
    }
  };

  // Shared clipped patch, including the dim body between pops. A look only fills inside this path.
  function drawUtilAreaPatch(ctx, x, y, rad, seg, color, strength, look, shape) {
    var cx = seg ? (seg[0][0] + seg[1][0]) / 2 : x;
    var cy = seg ? (seg[0][1] + seg[1][1]) / 2 : y;
    var extent = rad + (seg ? Math.hypot(seg[1][0] - seg[0][0], seg[1][1] - seg[0][1]) / 2 : 0);
    var paint = Object.prototype.hasOwnProperty.call(UTIL_LOOKS, look.kind) && UTIL_LOOKS[look.kind];
    if (typeof paint !== "function") paint = UTIL_LOOKS[shape === "smoke" ? "glass" : "grain"];
    ctx.save(); ctx.globalAlpha = strength;
    utilAreaPath(ctx, x, y, rad, seg); ctx.clip();
    paint(ctx, { x: x, y: y, rad: rad, seg: seg, cx: cx, cy: cy, extent: extent }, color, strength, look.settings);
    ctx.restore();
  }

  ReplayViewer.prototype.drawAbilities = function (ctx, s, r, hits) {
    var blob = this.current.blob, t = this.t, self = this;
    var showing = abilitiesAt(this.current.extras.abilities, t, blob.t_end);
    var all = this.current.extras.abilities;
    // Areas first, so badges sit on top of them. The spike (shape "spike") is not drawn here: drawSpikeGround and
    // the carrier badge own it, outside the abilities toggle.
    var upu = (self.linked && self.linked.uvPerUnit) || 0.75;
    ["wall", "lanes", "box", "cone", "smoke", "area", "reveal", "mesh", "shear", "line", "wire", "badge"].forEach(function (pass) {
      showing.forEach(function (a) {
        var style = abilityStyle(a);
        if (style.shape !== pass) return;
        var at = self.abilityPoint(a, t, s), x = at.x, y = at.y;
        var color = self.utilColor(a, style), side = self.sideColor(a.slot);
        var glyph = self.abilityIcon(style.agent, style.ability);
        var text = self.abilityText(a, style);
        var watching = true;   // a sentinel device that is neither down nor off
        if (utilDownAt(a, blob.alive, t, blob.t_end)) {
          color = side = self.css("--replay-util-down", "#7d828c");   // its owner is dead: it went down with them
          text += " · down (owner dead)";
          watching = false;
        } else if (utilSuppressedAt(a, self.current.extras.statuses, t, self.current.extras.reveals)) {
          color = side = self.css("--replay-util-down", "#7d828c");   // off while its owner is suppressed
          text += " · off (owner suppressed)";
          watching = false;
        } else if (utilInArenaAt(a, self.current.tracks, t)) {
          color = side = self.css("--replay-util-down", "#7d828c");   // off while its owner is in Iso's Kill Contract
          text += " · off (owner in Kill Contract)";
          watching = false;
        } else if (deviceOffAt(a, t)) {
          color = side = self.css("--replay-util-down", "#7d828c");   // Killjoy walked out of its range
          text += " · off (Killjoy out of range)";
          watching = false;
        }
        var age = t - a.t0, fadeIn = abilityAlpha(a, t);
        // A timer on what stays up for a run (smokes, mollies, walls), not on a pop or a placed device.
        var left = style.pop === undefined && !style.untimed && pass !== "badge" && pass !== "wire" && pass !== "shear"
          ? timeLeft(a, t) : null;
        if (pass === "shear" && a.raised && typeof a.raised[1] === "number" && a.raised[1] > a.raised[0] && t >= a.raised[0]) {
          // A Shear's timer runs only while its wall is up: a set trap has no close ahead of it.
          left = Math.min(1, Math.max(0, (a.raised[1] - t) / (a.raised[1] - a.raised[0])));
        }
        var tw = Math.max(2.5, r / 4.5);
        if (left !== null && pass === "shear") text += " · " + (left * (a.raised[1] - a.raised[0])).toFixed(1) + " s left";
        else if (left !== null) text += " · " + (left * a.full).toFixed(1) + " s of its " + a.full.toFixed(1) + " s left";
        ctx.save();
        if ((pass === "smoke" || pass === "area") && style.pop !== undefined) {
          // Windup, then a dim area with a full-shape flash and an opening ring at each pop.
          var prad = self.uvRadius(style.r) * s, pops = popTimes(a);
          var capsule = style.capsule ? capsuleEnds(a, style, upu) : null;
          var seg = capsule && capsule.map(function (pt) { return [pt[0] * s, pt[1] * s]; });
          ctx.strokeStyle = color; ctx.fillStyle = color;
          if (!pops.length || t < pops[0]) {
            ctx.globalAlpha = 0.7 * fadeIn; ctx.lineWidth = 2; ctx.setLineDash([r / 3, r / 4]);
            utilAreaPath(ctx, x, y, prad, seg); ctx.stroke(); ctx.setLineDash([]);
          } else {
            drawUtilAreaPatch(ctx, x, y, prad, seg, color, 0.4 * fadeIn, style.look, style.shape);
          }
          pops.forEach(function (p) {
            if (t < p || t > p + style.pop) return;
            var f = (t - p) / style.pop;
            ctx.globalAlpha = 0.55 * (1 - f); utilAreaPath(ctx, x, y, prad, seg); ctx.fill();
            ctx.globalAlpha = 1 - f; ctx.lineWidth = Math.max(2.5, r / 4);
            utilAreaPath(ctx, x, y, prad, seg, 0.35 + 0.65 * f); ctx.stroke();
          });
          utilAreaPath(ctx, x, y, prad, seg, 1, 1.5);
          ctx.strokeStyle = side; ctx.lineWidth = 1.5; ctx.globalAlpha = 0.75 * fadeIn * UTIL_SIDE_RING; ctx.stroke();
          ctx.restore(); ctx.save();
          var popFade = Math.min(1, Math.max(0, (popUntil(a, style.pop) - t) / 0.3));
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.52, color, glyph, 0.9 * fadeIn * popFade);
          var popped = pops.filter(function (p) { return p <= t; });
          var popHit = { x: x, y: y, r: seg ? prad : Math.max(prad, r * 0.6), area: true,
            text: text + (popped.length ? " · went off at " + popped.map(function (p) { return p.toFixed(1); }).join(", ") +
              " s" + (popTimesTimed(a) ? " (timed from the ability, not recorded)" : "") : "") };
          if (seg) popHit.seg = seg;
          hits.push(popHit);
        } else if (pass === "smoke" || pass === "area") {
          var rad = self.uvRadius(style.r) * s;
          var body = (style.faint ? 0.45 : 1) * fadeIn;
          ctx.globalAlpha = body;
          drawUtilAreaPatch(ctx, x, y, rad, null, color, body, style.look, style.shape);
          ctx.beginPath(); ctx.arc(x, y, rad, 0, 2 * Math.PI);
          if (style.faint) ctx.setLineDash([r / 3, r / 4]);
          if (pass === "smoke") {
            ctx.strokeStyle = lighten(color, 0.45); ctx.lineWidth = 1.5; ctx.stroke();
            ctx.beginPath(); ctx.arc(x, y, rad, -1.2, 0.35);
            ctx.strokeStyle = "#ffffff"; ctx.lineWidth = 2.5; ctx.globalAlpha = 0.5 * body; ctx.stroke();
          }
          ctx.beginPath(); ctx.arc(x, y, rad + 1.5, 0, 2 * Math.PI);
          ctx.strokeStyle = side; ctx.lineWidth = 1.5; ctx.globalAlpha = 0.75 * fadeIn * UTIL_SIDE_RING;
          ctx.stroke();
          ctx.restore(); ctx.save();
          self.drawTimer(ctx, x, y, Math.max(tw, rad - tw / 2 - 1), left, tw, fadeIn);
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.44, color, glyph, 0.9 * fadeIn);
          hits.push({ x: x, y: y, r: Math.max(rad, r * 0.6), text: text, area: true });
        } else if (pass === "wall") {
          // A traced wall (High Tide) stands as far as its orb has flown, and stays up until it closes.
          var trace = self.current.traces && self.current.traces[all.indexOf(a)];
          var pts = a.points || (trace || []).filter(function (p) { return p[0] <= t; }).map(function (p) { return [p[1], p[2]]; });
          var up = trace && !a.on ? true : wallUp(a, t);
          if (pts.length > 1) {
            ctx.globalAlpha = fadeIn; ctx.lineCap = "round"; ctx.lineJoin = "round";
            ctx.beginPath(); ctx.moveTo(pts[0][0] * s, pts[0][1] * s);
            pts.slice(1).forEach(function (pt) { ctx.lineTo(pt[0] * s, pt[1] * s); });
            if (up) {
              self.utilBar(ctx, color, Math.max(8, r * 1.1), fadeIn);
            } else {
              // Down: where it would rise, a thin dashed line.
              ctx.strokeStyle = color; ctx.globalAlpha = 0.7 * fadeIn; ctx.lineWidth = Math.max(2, r / 6);
              ctx.setLineDash([r / 3, r / 4]); ctx.stroke(); ctx.setLineDash([]);
            }
          }
          ctx.restore(); ctx.save();
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.5, color, glyph, fadeIn);
          self.drawTimer(ctx, x, y, r * 0.5 + 2 + tw / 2 + 1, left, tw * 0.8, fadeIn);
          hits.push({ x: x, y: y, r: r * 0.7, text: text + (up ? " · up now" : " · down now") });
        } else if (pass === "cone") {
          // Bassquake: a wedge `angle` wide and `r` long from the object along its yaw; a `sweep` fills it out to
          // its edge, then it fades with its pop.
          var cshown = fadeIn * Math.min(1, Math.max(0, (popUntil(a, style.pop) - t) / 0.4));
          if (a.yaw !== null && a.yaw !== undefined) {
            var reachPx = self.uvRadius(style.r) * s, mid = a.yaw * Math.PI / 180, halfAng = style.angle * Math.PI / 360;
            var wedge = function (rad) {
              ctx.beginPath(); ctx.moveTo(x, y); ctx.arc(x, y, rad, mid - halfAng, mid + halfAng); ctx.closePath();
            };
            ctx.globalAlpha = 0.16 * cshown; ctx.fillStyle = color; wedge(reachPx); ctx.fill();
            ctx.globalAlpha = 0.85 * cshown; ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.lineJoin = "round"; ctx.stroke();
            var cf = Math.min(1, Math.max(0, (t - a.t0) / style.sweep));
            if (cf > 0) { ctx.globalAlpha = 0.24 * cshown; wedge(reachPx * cf); ctx.fill(); }
          }
          ctx.restore(); ctx.save();
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.5, color, glyph, cshown);
          hits.push({ x: x, y: y, r: r * 0.7, text: text });
        } else if (pass === "box" || pass === "lanes") {
          // Out to where it pops, then gone over 0.4 s.
          var shown = fadeIn * (style.pop === undefined ? 1 : Math.min(1, Math.max(0, (popUntil(a, style.pop) - t) / 0.4)));
          var full = boxCorners(a, style, upu);
          var outline = function (c) {
            ctx.beginPath(); ctx.moveTo(c[0][0] * s, c[0][1] * s);
            for (var k = 1; k < 4; k++) ctx.lineTo(c[k][0] * s, c[k][1] * s);
            ctx.closePath();
          };
          if (full && pass === "box" && style.reach) {
            // A reach, dashed: Fault Line's farthest extent (the charge isn't recorded), Armageddon's target strip.
            // With a `pop`, a flash at each.
            ctx.globalAlpha = 0.08 * shown; ctx.fillStyle = color; outline(full); ctx.fill();
            ctx.globalAlpha = 0.8 * shown; ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.setLineDash([r / 3, r / 4]);
            ctx.stroke(); ctx.setLineDash([]);
            if (style.pop !== undefined) popTimes(a).forEach(function (p) {
              if (t < p || t > p + style.pop) return;
              ctx.globalAlpha = 0.35 * (1 - (t - p) / style.pop) * shown; outline(full); ctx.fill();
            });
          } else if (full && pass === "box") {
            ctx.globalAlpha = 0.16 * shown; ctx.fillStyle = color; outline(full); ctx.fill();
            ctx.globalAlpha = 0.85 * shown; ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.lineJoin = "round"; ctx.stroke();
            if (style.sweep) {
              // The ground the wave has crossed, deeper, and its front as a bright bar.
              var f = Math.min(1, Math.max(0, (t - a.t0) / style.sweep));
              if (f > 0) { ctx.globalAlpha = 0.24 * shown; outline(boxCorners(a, style, upu, 0, f)); ctx.fill(); }
              if (f > 0 && f < 1) {
                var front = boxCorners(a, style, upu, f, f);
                ctx.globalAlpha = shown; ctx.lineWidth = Math.max(3, r / 3.5); ctx.lineCap = "round";
                ctx.beginPath(); ctx.moveTo(front[0][0] * s, front[0][1] * s); ctx.lineTo(front[3][0] * s, front[3][1] * s); ctx.stroke();
              }
            }
          } else if (full) {
            // Fast Lane: its two long sides, drawn as solid bars.
            ctx.globalAlpha = shown; ctx.lineCap = "round";
            [[full[0], full[1]], [full[3], full[2]]].forEach(function (side) {
              ctx.beginPath(); ctx.moveTo(side[0][0] * s, side[0][1] * s); ctx.lineTo(side[1][0] * s, side[1][1] * s);
              self.utilBar(ctx, color, Math.max(6, r * 0.7), shown);
            });
          }
          ctx.restore(); ctx.save();
          if (!style.bare) {
            // A bare piece (an Armageddon strike) is part of its cast's drawing: no badge or timer of its own.
            if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.5, color, glyph, shown);
            self.drawTimer(ctx, x, y, r * 0.5 + 2 + tw / 2 + 1, left, tw * 0.8, shown);
          }
          hits.push({ x: x, y: y, r: r * 0.7, text: text });
        } else if (pass === "reveal") {
          var reach = self.uvRadius(style.r) * s, pulse = (age % 1.2) / 1.2;
          ctx.globalAlpha = 0.8 * (1 - pulse); ctx.lineWidth = 2.5; ctx.strokeStyle = color;
          ctx.beginPath(); ctx.arc(x, y, reach * (0.15 + 0.85 * pulse), 0, 2 * Math.PI); ctx.stroke();
          ctx.restore(); ctx.save();
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.6, color, glyph);
          hits.push({ x: x, y: y, r: r * 0.8, text: text });
        } else if (pass === "mesh" || pass === "shear") {
          // Deadlock's mesh: an arm from the root to each standing node while solid, dashed before it forms.
          // Vyse's Shear: dashed while set, solid while raised.
          var segs = [], solid = true;
          if (pass === "mesh") {
            segs = meshArmsAt(a, t).map(function (n) { return [[a.u, a.v], n]; });
            if (!segs.length && !(a.on || []).some(function (sp) { return sp[0] <= t; })) {
              segs = (a.arms || []).map(function (arm) { return [[a.u, a.v], [arm[0], arm[1]]]; });
              solid = false;
            }
          } else {
            var state = shearAt(a, t);
            if (state) { segs = [a.line]; solid = state === "raised"; }
          }
          ctx.globalAlpha = fadeIn; ctx.strokeStyle = color; ctx.lineCap = "round";
          ctx.lineWidth = solid ? Math.max(3, r / 3) : Math.max(1.5, r / 7);
          if (!solid) ctx.setLineDash([r / 3, r / 4]);
          segs.forEach(function (sg) {
            ctx.beginPath(); ctx.moveTo(sg[0][0] * s, sg[0][1] * s); ctx.lineTo(sg[1][0] * s, sg[1][1] * s);
            if (solid) self.utilBar(ctx, color, Math.max(3, r / 3), fadeIn);
            else ctx.stroke();
          });
          ctx.setLineDash([]);
          ctx.restore(); ctx.save();
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.5, color, glyph, fadeIn);
          self.drawTimer(ctx, x, y, r * 0.5 + 2 + tw / 2 + 1, left, tw * 0.8, fadeIn);
          hits.push({ x: x, y: y, r: r * 0.7, text: text + (pass === "shear" ? (solid ? " · raised" : " · set") :
            (solid ? " · " + segs.length + " arm" + (segs.length === 1 ? "" : "s") + " up" : " · forming")) });
        } else if (pass === "line" && a.segments) {
          // Sage's wall, segment by segment: the ones still standing (a broken one leaves a gap).
          var standing = sageSegmentsAt(a, t), sizeUv = 173 * ((self.linked && self.linked.uvPerUnit) || 0.75) / 2;
          var dir = standing.length > 1 ? [standing[1][0] - standing[0][0], standing[1][1] - standing[0][1]] : null;
          if (!dir && a.segments.length > 1) dir = [a.segments[1][0] - a.segments[0][0], a.segments[1][1] - a.segments[0][1]];
          var len = dir ? Math.hypot(dir[0], dir[1]) : 0;
          ctx.lineCap = "butt";
          standing.forEach(function (c) {
            var du = len ? dir[0] / len * sizeUv : sizeUv, dv = len ? dir[1] / len * sizeUv : 0;
            ctx.beginPath(); ctx.moveTo((c[0] - du) * s, (c[1] - dv) * s); ctx.lineTo((c[0] + du) * s, (c[1] + dv) * s);
            self.utilBar(ctx, color, Math.max(4, r / 2.2), fadeIn);
          });
          ctx.restore(); ctx.save();
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.5, color, glyph, fadeIn);
          self.drawTimer(ctx, x, y, r * 0.5 + 2 + tw / 2 + 1, left, tw * 0.8, fadeIn);
          hits.push({ x: x, y: y, r: r * 0.7, text: text + " · " + standing.length + " of " + a.segments.length + " standing" });
        } else if (pass === "line") {
          var ends = lineEnds(a, style, (self.linked && self.linked.uvPerUnit) || 0.75);
          if (ends) {
            var x0 = ends[0][0] * s, y0 = ends[0][1] * s, x1 = ends[1][0] * s, y1 = ends[1][1] * s;
            ctx.globalAlpha = fadeIn; ctx.strokeStyle = color; ctx.lineCap = "round";
            if (style.aim) {
              // An aim: dashed from the caster, with an arrowhead where the object spawned.
              ctx.lineWidth = Math.max(2, r / 5); ctx.setLineDash([r / 3, r / 4]);
              ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke(); ctx.setLineDash([]);
              var ang = Math.atan2(y1 - y0, x1 - x0), head = r * 0.7;
              var tail = Math.hypot(x1 - x0, y1 - y0) * 2.5;
              var tx = x1 + tail * Math.cos(ang), ty = y1 + tail * Math.sin(ang);
              if (style.tail) {
                // Past the arrowhead, fading: where an aim of unknown reach may carry on.
                var fadeTail = ctx.createLinearGradient(x1, y1, tx, ty);
                fadeTail.addColorStop(0, color); fadeTail.addColorStop(1, "rgba(0, 0, 0, 0)");
                ctx.save(); ctx.strokeStyle = fadeTail; ctx.setLineDash([r / 3, r / 4]);
                ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(tx, ty); ctx.stroke(); ctx.restore();
              }
              ctx.fillStyle = color; ctx.beginPath(); ctx.moveTo(x1, y1);
              ctx.lineTo(x1 - head * Math.cos(ang - 0.45), y1 - head * Math.sin(ang - 0.45));
              ctx.lineTo(x1 - head * Math.cos(ang + 0.45), y1 - head * Math.sin(ang + 0.45));
              ctx.closePath(); ctx.fill();
            } else {
              ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1);
              self.utilBar(ctx, color, Math.max(4, r / 2.2), fadeIn);
            }
            if (style.pop !== undefined) {
              // Where it goes off (Fault Line's fissure, Rolling Thunder's wave): a burst at each pop.
              popTimes(a).forEach(function (p) {
                if (t < p || t > p + style.pop) return;
                var f = (t - p) / style.pop;
                ctx.save(); ctx.globalAlpha = 1 - f; ctx.lineWidth = Math.max(2.5, r / 4); ctx.setLineDash([]);
                ctx.beginPath(); ctx.arc(x1, y1, r * (0.8 + 2.4 * f), 0, 2 * Math.PI); ctx.stroke(); ctx.restore();
              });
            }
          }
          ctx.restore(); ctx.save();
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.5, color, glyph, fadeIn);
          self.drawTimer(ctx, x, y, r * 0.5 + 2 + tw / 2 + 1, left, tw * 0.8, fadeIn);
          hits.push({ x: x, y: y, r: r * 0.7, text: text });
        } else if (pass === "wire") {
          // The far end comes only from the placement's stored endpoint.
          var other = a.end ? { u: a.end[0], v: a.end[1] } : null;
          ctx.strokeStyle = color; ctx.lineWidth = Math.max(2.5, r / 4.5);
          if (other) {
            if (a.long === true) ctx.setLineDash([r / 3, r / 4]);
            ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(other.u * s, other.v * s); ctx.stroke();
            ctx.setLineDash([]);
            ctx.fillStyle = color; ctx.beginPath(); ctx.arc(other.u * s, other.v * s, r * 0.22, 0, 2 * Math.PI); ctx.fill();
          }
          if (typeof a.gone === "number" && t >= a.gone && other) {
            // It was shot and destroyed: a burst across the wire as it goes.
            var f = Math.min(1, (t - a.gone) / GONE_S), mx = (x + other.u * s) / 2, my = (y + other.v * s) / 2;
            ctx.globalAlpha = 1 - f; ctx.lineWidth = Math.max(2.5, r / 4);
            ctx.beginPath(); ctx.arc(mx, my, r * (0.8 + 2.2 * f), 0, 2 * Math.PI); ctx.stroke();
          }
          ctx.restore(); ctx.save();
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, r * 0.56, color, glyph);
          hits.push({ x: x, y: y, r: r * 0.75, text: text + (typeof a.gone === "number" ? " · gone at " + a.gone.toFixed(1) + " s" : "") });
        } else if (pass === "badge") {
          var radius = r * (style.small ? 0.42 : 0.62);
          if (style.trip) {
            // A device's trigger radius: dashed, the owner's colour while it watches, grey while it is down or off.
            var tripPx = self.uvRadius(style.trip) * s;
            ctx.beginPath(); ctx.arc(x, y, tripPx, 0, 2 * Math.PI);
            ctx.globalAlpha = 0.12 * fadeIn; ctx.fillStyle = color; ctx.fill();
            ctx.globalAlpha = 0.8 * fadeIn; ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.setLineDash([r / 3, r / 4]);
            ctx.stroke(); ctx.setLineDash([]); ctx.globalAlpha = 1;
          }
          var facing = style.cone ? yawAt(a, t) : null;
          if (facing !== null && watching) {
            // A turret's view: a wedge along its facing at t, fading out (it sees as far as its line of sight).
            var conePx = self.uvRadius(style.coneLen) * s, mid = facing * Math.PI / 180, half = style.cone * Math.PI / 180;
            var fadeCone = ctx.createRadialGradient(x, y, radius, x, y, conePx);
            fadeCone.addColorStop(0, color); fadeCone.addColorStop(1, "rgba(0, 0, 0, 0)");
            ctx.beginPath(); ctx.moveTo(x, y); ctx.arc(x, y, conePx, mid - half, mid + half); ctx.closePath();
            ctx.globalAlpha = 0.3 * fadeIn; ctx.fillStyle = fadeCone; ctx.fill(); ctx.globalAlpha = 1;
          }
          if (style.activeFor && typeof a.active === "number") {
            // Interceptor: a line to each enemy utility it stopped (inferred), fading over INTERCEPT_LINE_S.
            (a.intercepts || []).forEach(function (hit) {
              if (t < hit[0] || t > hit[0] + INTERCEPT_LINE_S) return;
              var f = (t - hit[0]) / INTERCEPT_LINE_S, hx = hit[1] * s, hy = hit[2] * s;
              ctx.save(); ctx.globalAlpha = 1 - f; ctx.strokeStyle = color; ctx.lineWidth = Math.max(2, r / 5); ctx.lineCap = "round";
              ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(hx, hy); ctx.stroke();
              ctx.beginPath(); ctx.arc(hx, hy, r * (0.25 + 0.5 * f), 0, 2 * Math.PI); ctx.stroke(); ctx.restore();
            });
            if (t >= a.active) text += " · set off at " + a.active.toFixed(1) + " s";
            var stopped = (a.intercepts || []).filter(function (hit) { return hit[0] <= t; }).length;
            if (stopped) text += " · stopped " + stopped + " enemy utility (inferred: cut short in its range)";
          }
          if (style.burst !== undefined && a.fx && a.fx.length) {
            // A badge that goes off and stays (Arc Rose): a ring opening from it at each `fx`.
            a.fx.forEach(function (p) {
              if (t < p || t > p + style.burst) return;
              var f = (t - p) / style.burst;
              ctx.save(); ctx.globalAlpha = 1 - f; ctx.strokeStyle = color; ctx.lineWidth = Math.max(2.5, r / 4);
              ctx.beginPath(); ctx.arc(x, y, radius * (1.2 + 3 * f), 0, 2 * Math.PI); ctx.stroke(); ctx.restore();
            });
            var went = a.fx.filter(function (p) { return p <= t; });
            if (went.length) text += " · went off at " + went.map(function (p) { return p.toFixed(1); }).join(", ") + " s";
          }
          if (a.path) {
            // The trail of the last 3 s behind a drone or Trailblazer.
            ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.globalAlpha = 0.55; ctx.setLineDash([r / 4, r / 5]);
            ctx.beginPath();
            var started = false;
            a.path.forEach(function (pt) {
              if (pt[0] < t - 3 || pt[0] > t) return;
              if (!started) { ctx.moveTo(pt[1] * s, pt[2] * s); started = true; } else ctx.lineTo(pt[1] * s, pt[2] * s);
            });
            if (started) { ctx.lineTo(x, y); ctx.stroke(); }
            ctx.setLineDash([]); ctx.globalAlpha = 1;
          }
          if (style.badge !== false) self.drawUtilBadge(ctx, side, x, y, radius, color, glyph, fadeIn);
          // A unit's full run from its spawn, or a device's from when it was set off.
          var run = style.life ? runLeft(a.t0, style.life, t)
            : style.activeFor && typeof a.active === "number" ? runLeft(a.active, style.activeFor, t) : null;
          self.drawTimer(ctx, x, y, radius + 2 + tw * 0.4 + 1, run, tw * 0.8, fadeIn);
          if (run !== null) text += " · " + (run * (style.life || style.activeFor)).toFixed(1) + " s of its " +
            (style.life || style.activeFor) + " s left";
          hits.push({ x: x, y: y, r: radius * 1.4, text: text });
        }
        ctx.restore();
      });
    });
  };

  // The ult orbs lying at t (player_state `orbs`): a small black orb with a white shine; one just taken, a ring in the
  // taker's colour opening out from it as it fades.
  ReplayViewer.prototype.drawOrbs = function (ctx, s, r, hits, index) {
    var t = this.t, self = this, gold = this.css("--replay-orb", "#f2c94c");
    orbsAt(index, t).forEach(function (o) {
      var x = o.u * s, y = o.v * s, k = Math.max(4, r * 0.32);
      var taken = o.end === "taken" && o.t1 !== null && t >= o.t1;
      ctx.save();
      if (taken) {
        var f = Math.min(1, (t - o.t1) / ORB_TAKEN_S);
        ctx.globalAlpha = 1 - f; ctx.lineWidth = Math.max(2, r / 5);
        ctx.strokeStyle = o.slot === undefined ? gold : self.slotColor(o.slot);
        ctx.beginPath(); ctx.arc(x, y, k * (1 + 2.5 * f), 0, 2 * Math.PI); ctx.stroke();
      }
      ctx.globalAlpha = taken ? 1 - Math.min(1, (t - o.t1) / ORB_TAKEN_S) : 1;
      // The orb as the game draws it: a black sphere with a faint rim and a white four-point shine.
      var body = ctx.createRadialGradient(x - k * 0.3, y - k * 0.3, 0, x, y, k + 1);
      body.addColorStop(0, "#2a2a30"); body.addColorStop(1, "#000");
      ctx.beginPath(); ctx.arc(x, y, k + 1, 0, 2 * Math.PI); ctx.fillStyle = body; ctx.fill();
      ctx.lineWidth = 1; ctx.strokeStyle = "rgba(255, 255, 255, 0.35)"; ctx.stroke();
      var sx = x - k * 0.15, sy = y - k * 0.15, sl = k * 0.85, sw = k * 0.16;
      ctx.save();
      ctx.shadowColor = "rgba(255, 255, 255, 0.9)"; ctx.shadowBlur = k * 0.8; ctx.fillStyle = "#fff";
      ctx.beginPath();
      ctx.moveTo(sx, sy - sl); ctx.lineTo(sx + sw, sy - sw); ctx.lineTo(sx + sl, sy); ctx.lineTo(sx + sw, sy + sw);
      ctx.lineTo(sx, sy + sl); ctx.lineTo(sx - sw, sy + sw); ctx.lineTo(sx - sl, sy); ctx.lineTo(sx - sw, sy - sw);
      ctx.closePath(); ctx.fill();
      ctx.beginPath(); ctx.arc(sx, sy, sw * 1.4, 0, 2 * Math.PI); ctx.fill();
      ctx.restore();
      // A capture: a 2 s channel (wiki), a ring in the capturer's colour filling until it's theirs or let go,
      // drawn outside a player's marker (the capturer stands on the orb, over it).
      function channel(from, slot) {
        var f = Math.min(1, (t - from) / ORB_CAPTURE_S);
        ctx.strokeStyle = slot === undefined ? gold : self.slotColor(slot); ctx.lineWidth = Math.max(2.5, r / 5);
        ctx.beginPath(); ctx.arc(x, y, Math.max(k + 5, r * 1.35), -Math.PI / 2, -Math.PI / 2 + 2 * Math.PI * f); ctx.stroke();
      }
      if (o.end === "taken" && o.t1 !== null && t < o.t1 && t >= o.t1 - ORB_CAPTURE_S) channel(o.t1 - ORB_CAPTURE_S, o.slot);
      (o.tries || []).forEach(function (a) {
        if (t >= a[0] && t < (a[1] === null ? a[0] + ORB_CAPTURE_S : a[1])) channel(a[0], a[2]);
      });
      ctx.restore();
      var text = "Ult orb";
      if (o.end === "taken" && o.t1 !== null && t >= o.t1) {
        text += " · taken" + (o.slot === undefined ? "" : " by " + self.nameOf(o.slot)) + " at " + o.t1.toFixed(1) + " s";
      }
      (o.tries || []).forEach(function (a) {
        if (t >= (a[1] === null ? a[0] : a[1])) text += " · " + self.nameOf(a[2]) + " let go a capture at " + a[0].toFixed(1) + " s";
      });
      hits.push({ x: x, y: y, r: k * 1.6, text: text });
    });
  };

  // The one spike glyph: a red diamond, k its half-height. `outline` is the stroke round it (white when planted,
  // dark for a dropped spike so it reads as lying on the ground).
  ReplayViewer.prototype.spikeGlyph = function (ctx, x, y, k, outline, width) {
    ctx.fillStyle = this.css("--brand", "#ff4655"); ctx.strokeStyle = outline; ctx.lineWidth = width;
    ctx.beginPath(); ctx.moveTo(x, y - k); ctx.lineTo(x + k * 0.7, y); ctx.lineTo(x, y + k); ctx.lineTo(x - k * 0.7, y);
    ctx.closePath(); ctx.fill(); ctx.stroke();
  };

  // The spike on the ground, from the one spike state (spikeStateAt): the planted marker (today's style, shown while
  // its Bomb row shows, with the detonation and defuse rings) or a dropped spike where the data places it. Drawn
  // over map control and utility, under the players, whatever the abilities toggle says. A carried spike is the
  // carrier's badge (drawAnnotations), so there is never more than one glyph.
  ReplayViewer.prototype.drawSpikeGround = function (ctx, s, r, hits, spike) {
    var t = this.t, self = this;
    if (spike.source === "ability") {
      var a = this.current.extras.abilities.filter(function (b) { return b.kind === "Bomb" && b.t0 <= t; })[0];
      if (!a || !abilitiesAt([a], t, this.current.blob.t_end).length) return;
      var x = a.u * s, y = a.v * s;
      var k = r * 0.7, beat = 0.5 + 0.5 * Math.sin((t - a.t0) * Math.PI * 2);
      ctx.save();
      this.upright(ctx, x, y, function (x, y) {
        ctx.fillStyle = this.css("--brand", "#ff4655");
        ctx.globalAlpha = 0.35 * beat; ctx.beginPath(); ctx.arc(x, y, k * 2.2, 0, 2 * Math.PI); ctx.fill();
        ctx.globalAlpha = 1;
        this.spikeGlyph(ctx, x, y, k, "#ffffff", 2);
      }.bind(this));
      var state = spike.hud;
      if (state && !state.defused && !state.exploded) {
        // The time left to detonation, as a draining ring.
        ctx.lineWidth = Math.max(2, r / 5); ctx.strokeStyle = this.css("--brand", "#ff4655"); ctx.globalAlpha = 0.9;
        this.upright(ctx, x, y, function (x, y) {
          ctx.beginPath(); ctx.arc(x, y, k * 1.9, -Math.PI / 2, -Math.PI / 2 + 2 * Math.PI * state.left / SPIKE_S); ctx.stroke();
        });
      }
      if (state && state.defusing) {
        // A defuse: a thick ring filling in the defuser's colour, and a line from the defuser.
        var dcolor = this.ownerColor(state.defusing.slot);
        var from = trackAt(this.current.tracks[String(state.defusing.slot)], t);
        if (from) {
          ctx.globalAlpha = 0.9; ctx.strokeStyle = dcolor; ctx.lineWidth = Math.max(2, r / 5);
          ctx.beginPath(); ctx.moveTo(from.u * s, from.v * s); ctx.lineTo(x, y); ctx.stroke();
        }
        this.upright(ctx, x, y, function (x, y) {
          ctx.globalAlpha = 0.35; ctx.lineWidth = Math.max(5, r / 2); ctx.strokeStyle = "#ffffff";
          ctx.beginPath(); ctx.arc(x, y, k * 2.7, 0, 2 * Math.PI); ctx.stroke();
          ctx.globalAlpha = 1; ctx.strokeStyle = dcolor;
          ctx.beginPath(); ctx.arc(x, y, k * 2.7, -Math.PI / 2, -Math.PI / 2 + 2 * Math.PI * state.defusing.frac); ctx.stroke();
        });
      }
      ctx.restore();
      hits.push({ x: x, y: y, r: k * 1.4, text: "Spike planted" + (a.slot !== null ? " by " + self.nameOf(a.slot) : "") +
        " at " + a.t0.toFixed(1) + " s" + (state && state.halved ? " · half defused" : "") });
      return;
    }
    if (spike.state === "dropped" && spike.u !== null && spike.v !== null) {
      var dx = spike.u * s, dy = spike.v * s, dk = r * 0.55;
      ctx.save();
      this.upright(ctx, dx, dy, function (x, y) {
        self.spikeGlyph(ctx, x, y, dk, "rgba(10, 10, 12, 0.9)", Math.max(2, r / 6));
      });
      ctx.restore();
      hits.push({ x: dx, y: dy, r: dk * 1.4, text: "Spike dropped here at " + clock(spike.since) });
    }
  };

  // A throw in flight: a dashed line from the thrower to where it lands, with the glyph riding
  // it, then a short fade after it lands.
  ReplayViewer.prototype.drawThrows = function (ctx, s, r) {
    var t = this.t, self = this;
    (this.current.extras.abilities || []).forEach(function (a) {
      var th = a.thrown;
      if (!th || t < th.t0 || t > th.t1 + 0.6) return;
      var style = abilityStyle(a);
      if (style.shape === "hidden") return;
      if (self.layers.projectiles && throwShownAsProjectile(a, self.current.extras.abilities)) return;
      var x0 = th.u * s, y0 = th.v * s, x1 = a.u * s, y1 = a.v * s;
      var f = th.t1 > th.t0 ? Math.min(1, (t - th.t0) / (th.t1 - th.t0)) : 1;
      var color = self.ownerColor(a.slot);
      ctx.save();
      ctx.globalAlpha = t > th.t1 ? 1 - (t - th.t1) / 0.6 : 0.9;
      ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.setLineDash([r / 3, r / 4]);
      ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x0 + (x1 - x0) * f, y0 + (y1 - y0) * f); ctx.stroke();
      ctx.restore();
      if (t <= th.t1) {
        self.drawBadge(ctx, x0 + (x1 - x0) * f, y0 + (y1 - y0) * f, r * 0.34, color,
          self.abilityIcon(style.agent, style.ability));
      }
    });
  };

  ReplayViewer.prototype.abilityText = function (a, style) {
    var owner = a.slot === null ? "owner unknown" : this.nameOf(a.slot) +
      (a.owner_by === "nearest" ? " (nearest " + a.agent + ", a guess)" : "");
    return (style.agent ? style.agent + " · " : "") + style.label + " · " + owner + " · " + a.t0.toFixed(1) + "–" +
      (a.t1 === null || a.t1 === undefined ? "end" : a.t1.toFixed(1)) + " s";
  };

  ReplayViewer.prototype.agentOf = function (slot) {
    var row = this.current && this.current.blob.players.filter(function (q) { return q.slot === slot; })[0];
    return row ? row.agent : null;
  };

  // A revealed player: a ring in the revealer's colour pulsing out from them, with the revealing
  // ability's badge at their shoulder, while the reveal lasts.
  ReplayViewer.prototype.drawReveals = function (ctx, s, r, hits) {
    var t = this.t, tracks = this.current.tracks, self = this;
    revealsAt(this.current.extras.reveals, t).forEach(function (rv) {
      var at = trackAt(tracks[String(rv.target)], t);
      if (!at) return;
      var x = at.u * s, y = at.v * s, color = self.ownerColor(rv.slot);
      var style = abilityStyle({ kind: "GameObject", code: rv.code, name: rv.name, agent: self.agentOf(rv.slot) });
      var pulse = ((t - rv.t0) % 0.8) / 0.8;
      ctx.save();
      ctx.strokeStyle = color; ctx.lineWidth = Math.max(3, r / 3.5);
      ctx.beginPath(); ctx.arc(x, y, r * 1.45, 0, 2 * Math.PI); ctx.stroke();
      ctx.globalAlpha = 0.8 * (1 - pulse); ctx.lineWidth = Math.max(2, r / 5);
      ctx.beginPath(); ctx.arc(x, y, r * (1.45 + 1.3 * pulse), 0, 2 * Math.PI); ctx.stroke();
      ctx.restore();
      self.drawBadge(ctx, x + r * 1.15, y - r * 1.15, r * 0.42, color, self.abilityIcon(style.agent, style.ability));
      hits.push({ x: x, y: y, r: r * 1.5, text: self.nameOf(rv.target) + " revealed by " + self.nameOf(rv.slot) +
        "'s " + style.label + " · " + rv.t0.toFixed(1) + "–" + (typeof rv.t1 === "number" ? rv.t1.toFixed(1) : "?") + " s" });
    });
  };

  // An ult its owner carries (carriedAt: NULL/cmd, Run it Back, Not Dead Yet): a timer round them, as a smoke's
  // runs, over its full length; one cut short goes with it.
  ReplayViewer.prototype.drawCarried = function (ctx, s, r, hits) {
    var t = this.t, tracks = this.current.tracks, self = this;
    carriedAt(this.current.extras.abilities, this.current.blob, t).forEach(function (c) {
      var at = trackAt(tracks[String(c.slot)], t);
      if (!at || !at.live) return;
      var x = at.u * s, y = at.v * s, w = Math.max(2.5, r / 4);
      self.drawTimer(ctx, x, y, r * 1.25 + w / 2, c.left, w, 1);
      // The time left on the ult itself, not to `until`: that would tell of a death still to come.
      hits.push({ x: x, y: y, r: r * 1.5, text: self.nameOf(c.slot) + " · " + c.ability + " · " +
        (c.left * c.full).toFixed(1) + " s of its " + c.full + " s left" +
        (c.ability === "Not Dead Yet" ? " to get a kill or assist" : "") });
    });
  };

  // ------------------------------------------------------------ player annotations (P05)
  // One layout per player: the circle, its condition chips above it, the spike carrier's badge at its upper right
  // and the health/name block below it. Every box is in map pixels (the zoom transform's input), recorded in
  // this.layout as {kind: "chip" | "badge" | "block", slot, x, y, w, h, px, py} (a block also has `moved`), and
  // its tooltip hit uses the same box. Chips and badges are reserved first; blocks then avoid them and each
  // other, moving down with a leader back to their player. Boxes clamp inside the visible map.

  // m:ss of a round time (never negative).
  function clock(t) {
    var whole = Math.floor(Math.max(0, t));
    var sec = whole % 60;
    return Math.floor(whole / 60) + ":" + (sec < 10 ? "0" : "") + sec;
  }

  function boxesOverlap(a, b) {
    return a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
  }

  // The order of a player's chips: blinded, then nearsighted, then the rest as they started.
  function chipOrder(conditions) {
    var rank = function (c) { return c.c === "blinded" ? 0 : c.c === "nearsighted" ? 1 : 2; };
    return conditions.map(function (c, i) { return [rank(c), i, c]; })
      .sort(function (a, b) { return a[0] - b[0] || a[1] - b[1]; })
      .map(function (x) { return x[2]; });
  }

  // The visible part of the map, in display-frame pixels.
  ReplayViewer.prototype.viewBounds = function () {
    var v = this.view, size = this.canvas.width;
    return { x0: v.ox, y0: v.oy, x1: v.ox + size / v.k, y1: v.oy + size / v.k };
  };

  // The shift that keeps box b inside the view, when its player is in view ([dx, dy]).
  function clampShift(b, view, px, py) {
    if (px < view.x0 || px > view.x1 || py < view.y0 || py > view.y1) return [0, 0];
    var x = Math.min(Math.max(b.x, view.x0), view.x1 - b.w), y = Math.min(Math.max(b.y, view.y0), view.y1 - b.h);
    return [x - b.x, y - b.y];
  }

  ReplayViewer.prototype.conditionText = function (slot, c) {
    var self = this, look = c.c.charAt(0).toUpperCase() + c.c.slice(1);
    var by = [];
    c.src.forEach(function (src) {
      var who = src.by === null ? "an unknown owner" : self.nameOf(src.by);
      var text = who + (src.ability ? " (" + src.ability + ")" : "");
      if (by.indexOf(text) < 0) by.push(text);
    });
    return this.nameOf(slot) + " · " + look + " by " + by.join(", ") + " · " + clock(c.t0) + "–" + clock(c.t1) +
      (c.est ? " (estimated)" : "");
  };

  // Conditions on the living players at t (playerConditionsAt: blinded, nearsighted and the recorded statuses), for
  // everyone, whatever the abilities toggle says: a dashed ring per condition turning around the player, a burst
  // when it lands, and one labelled chip each above the player (several stack). Dimmed like the player.
  ReplayViewer.prototype.drawStatuses = function (ctx, s, r, hits, marks, layout) {
    var t = this.t, self = this, view = this.viewBounds();
    marks.forEach(function (m) {
      var list = chipOrder(m.conditions);
      if (!list.length) return;
      var x = m.x, y = m.y;
      ctx.save();
      ctx.font = "700 " + Math.round(r * 0.62) + "px system-ui, sans-serif";
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      var chips = list.map(function (c, i) {
        var row = i + 1, look = statusStyle(c.c);
        var w = ctx.measureText(look.label).width + r * 0.5, h = r * 0.85, cy = y - r * (1.35 + 0.95 * row);
        return { c: c, look: look, row: row, box: { x: x - w / 2, y: cy - h / 2, w: w, h: h } };
      });
      // The stack clamps as one, so it stays in order.
      var all = chips.reduce(function (acc, ch) {
        var b = ch.box;
        if (!acc) return { x: b.x, y: b.y, w: b.w, h: b.h };
        var x0 = Math.min(acc.x, b.x), y0 = Math.min(acc.y, b.y);
        return { x: x0, y: y0, w: Math.max(acc.x + acc.w, b.x + b.w) - x0, h: Math.max(acc.y + acc.h, b.y + b.h) - y0 };
      }, null);
      var shift = clampShift(all, view, x, y);
      chips.forEach(function (ch) {
        var look = ch.look, b = ch.box, c = ch.c;
        b.x += shift[0]; b.y += shift[1];
        ctx.globalAlpha = m.dim;
        ctx.strokeStyle = look.color; ctx.lineWidth = Math.max(2.5, r / 4.5);
        ctx.setLineDash([r / 2.5, r / 4]); ctx.lineDashOffset = -(t * r * 2);
        ctx.beginPath(); ctx.arc(x, y, r * (1.25 + 0.3 * ch.row), 0, 2 * Math.PI); ctx.stroke(); ctx.setLineDash([]);
        var age = t - c.t0;
        if (age < 0.5) {
          ctx.globalAlpha = m.dim * (1 - age / 0.5); ctx.lineWidth = Math.max(3, r / 3);
          ctx.beginPath(); ctx.arc(x, y, r * (1.2 + 2 * age / 0.5), 0, 2 * Math.PI); ctx.stroke();
        }
        ctx.globalAlpha = m.dim;
        ctx.fillStyle = "rgba(10, 10, 12, 0.85)"; ctx.fillRect(b.x, b.y, b.w, b.h);
        ctx.fillStyle = look.color; ctx.fillRect(b.x, b.y, r * 0.18, b.h);
        ctx.fillText(look.label, b.x + b.w / 2 + r * 0.05, b.y + b.h / 2 + r * 0.03);
        layout.push({ kind: "chip", slot: m.slot, x: b.x, y: b.y, w: b.w, h: b.h, px: x, py: y });
        hits.push({ x: b.x + b.w / 2, y: b.y + b.h / 2, r: Math.max(b.w, b.h) / 2, box: b, slot: null,
                    text: self.conditionText(m.slot, c) });
      });
      ctx.restore();
    });
  };

  // A held plant attempt: a 4 s progress ring around the planter in their marker's colour.
  ReplayViewer.prototype.drawPlantRing = function (ctx, r, marks, spike) {
    if (spike.state !== "planting" || spike.attempt !== true || spike.slot === null) return;
    var m = marks.filter(function (q) { return q.slot === spike.slot; })[0];
    if (!m) return;
    var p = this.current.blob.players.filter(function (q) { return q.slot === spike.slot; })[0];
    var f = Math.min(1, (this.t - spike.since) / PLANT_S);
    ctx.save();
    ctx.globalAlpha = m.dim;
    ctx.strokeStyle = this.slotColor(spike.slot, p && p.side);
    ctx.lineWidth = Math.max(2.5, r / 5);
    ctx.beginPath(); ctx.arc(m.x, m.y, r * 1.35, -Math.PI / 2, -Math.PI / 2 + 2 * Math.PI * f); ctx.stroke();
    ctx.restore();
  };

  // The spike carrier's badge at the upper right of their circle: a dark disc holding the spike glyph. Shown for a
  // proven carrier or planter only (spikeStateAt), over the circles.
  ReplayViewer.prototype.drawCarrier = function (ctx, r, hits, marks, layout, spike) {
    if ((spike.state !== "carried" && spike.state !== "planting") || spike.slot === null) return;
    var m = marks.filter(function (q) { return q.slot === spike.slot; })[0];
    if (!m) return;
    var rb = r * 0.45, half = r * 0.5;
    var box = { x: m.x + r * 1.15 - half, y: m.y - r * 1.15 - half, w: 2 * half, h: 2 * half };
    var shift = clampShift(box, this.viewBounds(), m.x, m.y);
    box.x += shift[0]; box.y += shift[1];
    var cx = box.x + half, cy = box.y + half;
    ctx.save();
    ctx.globalAlpha = m.dim;
    ctx.beginPath(); ctx.arc(cx, cy, rb, 0, 2 * Math.PI);
    ctx.fillStyle = "rgba(12, 12, 16, 0.85)"; ctx.fill();
    this.spikeGlyph(ctx, cx, cy, rb * 0.75, "#ffffff", 1.5);
    ctx.restore();
    layout.push({ kind: "badge", slot: m.slot, x: box.x, y: box.y, w: box.w, h: box.h, px: m.x, py: m.y });
    hits.push({ x: cx, y: cy, r: half, box: box, slot: null, text: this.nameOf(m.slot) +
      (spike.state === "planting" ? " is planting the spike" : " is carrying the spike") +
      (spike.since !== null ? " (since " + clock(spike.since) + ")" : "") });
  };

  // The health colour: green, then yellow below half, red below a quarter.
  function healthColor(pct) {
    return pct > 50 ? "#4ade80" : pct > 25 ? "#facc15" : "#f87171";
  }

  // D10 (changed 2026-10-09): an idea of low or healthy, never a number. The same bands as the colour.
  function healthWord(pct) {
    return pct > 50 ? "healthy" : pct > 25 ? "hurt" : "low";
  }

  // Full health normally needs no bar, but overheal and decay still need an annotation. Unknown HP keeps its "?".
  function healthShown(health, overheal, decay) {
    return health.state !== "dead" && (!!(overheal && overheal.oh > 0) || !!(decay && (decay.dec > 0 || decay.unk)) ||
      (health.visible && !(health.state === "known" && health.pct >= 99.5)));
  }

  // Both map hit areas describe the same effects, including statuses whose amount is unavailable.
  function healthEffectsText(overheal, decay) {
    var text = "";
    if (overheal && overheal.oh > 0) text += ", overheal " + Math.round(overheal.oh);
    if (decay && (decay.dec > 0 || decay.unk)) text += ", decayed" + (decay.dec > 0 ? " " + Math.round(decay.dec) : "");
    return text;
  }

  // Each player's health/name block below their circle: a thin health bar coloured by band, no number (or a
  // neutral "?" when the health after a hit isn't known) above the name, on a dark plate. The bar shows while the
  // player is below full after a confirmed hit, or has overheal or decay; the name with the names toggle.
  // Either part alone keeps the same place under the circle.
  ReplayViewer.prototype.drawBlocks = function (ctx, r, hits, marks, layout, opts) {
    var self = this, view = this.viewBounds();
    var reserved = layout.slice(), placed = [];
    var barLen = r * 1.6, hb = r * 0.75, hn = r * 1.05;
    ctx.save();
    marks.forEach(function (m) {
      var hv = (!opts || opts.health !== false) && healthShown(m.health, m.overheal, m.decay) ? m.health : null;
      var name = null;
      if ((self.linked || (opts && opts.nameOf)) && self.layers.names) {
        name = (self.nameOf(m.slot) || "").split("#")[0] || null;
        if (name && !(opts && opts.nameOf)) name = name.length > 14 ? name.slice(0, 13) + "…" : name;
      }
      if (!hv && name === null) return;
      ctx.font = "700 " + Math.round(r * 0.6) + "px system-ui, sans-serif";
      var known = hv && (hv.state === "known" || hv.state === "undamaged");
      var pct = hv && hv.state === "undamaged" ? 100 : hv && hv.pct;
      var hw = hv ? r * 0.25 + barLen + (known ? 0 : r * 0.2 + ctx.measureText("?").width) + r * 0.25 : 0;
      ctx.font = "600 " + Math.round(r * 0.8) + "px system-ui, sans-serif";
      var nw = name !== null ? ctx.measureText(name).width + r * 0.5 : 0;
      var w = Math.max(hw, nw), h = (hv ? hb : 0) + (name !== null ? hn : 0);
      var b = { x: m.x - w / 2, y: m.y + r * 1.25, w: w, h: h };
      var shift = clampShift(b, view, m.x, m.y);
      b.x += shift[0]; b.y += shift[1];
      var start = b.y, moved = false;
      // Stacked players: a block that would cover an earlier block, a chip or a badge moves below it.
      for (var guard = 0; guard < 40; guard++) {
        var clash = placed.concat(reserved).filter(function (o) { return boxesOverlap(b, o); })[0];
        if (!clash) break;
        b.y = clash.y + clash.h + r * 0.05;
        moved = true;
      }
      if (moved) {
        var again = clampShift(b, view, m.x, m.y);
        b.x += again[0]; b.y += again[1];
        ctx.globalAlpha = m.dim;
        ctx.strokeStyle = "rgba(255, 255, 255, 0.35)"; ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(m.x, m.y + r * 1.05); ctx.lineTo(m.x, b.y); ctx.stroke();
      }
      ctx.globalAlpha = m.dim;
      ctx.fillStyle = "rgba(10, 10, 12, 0.78)";
      ctx.fillRect(b.x, b.y, b.w, b.h);
      var cx = b.x + b.w / 2;
      if (hv) {
        var bx = cx - hw / 2 + r * 0.25, by = b.y + hb / 2 - r * 0.11;
        ctx.fillStyle = "#3a3a42"; ctx.fillRect(bx, by, barLen, r * 0.22);
        if (known) {
          ctx.fillStyle = healthColor(pct); ctx.fillRect(bx, by, barLen * pct / 100, r * 0.22);
        } else {
          ctx.font = "700 " + Math.round(r * 0.6) + "px system-ui, sans-serif";
          ctx.textAlign = "left"; ctx.textBaseline = "middle";
          ctx.fillStyle = "#a0a0a8";
          ctx.fillText("?", bx + barLen + r * 0.2, b.y + hb / 2);
        }
        var why = known ? healthWord(pct) + (hv.state === "undamaged" ? "" : ", as of the last hit at " + clock(hv.at)) :
          "health unknown: " + (hv.at === null ? "not hit in this life" : "the hit at " + clock(hv.at) +
          " doesn't record the shield");
        why += healthEffectsText(m.overheal, m.decay);
        hits.push({ x: cx, y: b.y + b.h / 2, r: Math.max(b.w, b.h) / 2, box: b, slot: null,
                    text: self.nameOf(m.slot) + " · " + why });
      }
      if (name !== null) {
        ctx.font = "600 " + Math.round(r * 0.8) + "px system-ui, sans-serif";
        ctx.textAlign = "center"; ctx.textBaseline = "top";
        ctx.fillStyle = "#ffffff";
        ctx.fillText(name, cx, b.y + (hv ? hb : 0) + r * 0.1);
      }
      placed.push(b);
      layout.push({ kind: "block", slot: m.slot, x: b.x, y: b.y, w: b.w, h: b.h, px: m.x, py: m.y,
                    moved: moved || b.y !== start });
    });
    ctx.restore();
  };

  // The spike panel over the map: time to detonation, "half defused", and a defuse in progress
  // with its defuser, time held of time needed and a bar; then "Defused" or "Detonated".
  ReplayViewer.prototype.renderHud = function () {
    var hud = this.ui.hud;
    if (!hud || !this.current) return;
    var state = spikeAt(this.current.extras.abilities, this.t);
    if (!state) { hud.hidden = true; return; }
    hud.hidden = false;
    var parts = [];
    if (state.defused) {
      parts.push('<span class="replay-hud-row"><strong class="replay-hud-done">Defused</strong> by ' +
        this.personHtml(state.defused.slot) + " at " + state.defused.t.toFixed(1) + " s</span>");
    } else if (state.exploded) {
      parts.push('<span class="replay-hud-row"><strong class="replay-hud-boom">Detonated</strong></span>');
    } else {
      parts.push('<span class="replay-hud-row"><span class="replay-hud-label">Spike</span> <strong class="replay-hud-time' +
        (state.left <= 10 ? " is-low" : "") + '">' + state.left.toFixed(1) + " s</strong> to detonation" +
        (state.halved ? ' <span class="replay-hud-half">half defused</span>' : "") + "</span>");
    }
    if (state.defusing) {
      var d = state.defusing, late = state.left < d.needed - d.elapsed;
      parts.push('<span class="replay-hud-row replay-hud-defuse"><span class="replay-hud-label">Defusing</span> ' +
        this.personHtml(d.slot) + ' <strong class="replay-hud-time">' + d.elapsed.toFixed(1) + " / " + d.needed.toFixed(1) +
        " s</strong>" + (late ? ' <span class="replay-hud-late">too late: it detonates first</span>' : "") + "</span>" +
        '<span class="replay-hud-bar"><span style="width:' + (100 * d.frac).toFixed(1) + "%;background:" +
        this.ownerColor(d.slot) + '"></span></span>');
    }
    hud.innerHTML = parts.join("");
  };

  // Where a shot's tracer ends (the 2026-10-05 review, item 11): from (u, v) along its recorded direction (towards
  // u1, v1) to the first pixel of the sight mask that stops it (walls), or the map's edge. `mask` is
  // `size` x `size` bytes, non-zero stops a shot. A shooter standing against (or just inside) an obstacle starts
  // past it: blocking pixels are skipped until the ray is first in the open, for at most START_SKIP_PX.
  var START_SKIP_PX = 12;

  function tracerEnd(mask, size, u, v, u1, v1) {
    var k = size / 10000, x = u * k, y = v * k, dx = (u1 - u) * k, dy = (v1 - v) * k;
    var len = Math.hypot(dx, dy);
    if (!(len > 1e-6)) return null;
    dx /= len; dy /= len;
    var open = false, steps = 0;
    while (true) {
      var px = Math.floor(x), py = Math.floor(y);
      if (px < 0 || py < 0 || px >= size || py >= size) break;
      var blocked = mask[py * size + px] !== 0;
      if (!blocked) open = true;
      else if (open || steps >= START_SKIP_PX) break;
      x += dx; y += dy; steps++;
    }
    return { u: (x - dx) / k, v: (y - dy) / k, steps: steps };
  }

  // The darker floor: the minimap's grey turned down to a dark blue-grey so team colours and the outlines read
  // over it; the sites' yellow tint keeps its hue, darkened. Transparent pixels (off the map) stay transparent.
  var MAP_DIM = 0.42, SITE_TINT = 22;
  function darkenMap(rgba) {
    for (var o = 0; o < rgba.length; o += 4) {
      if (!rgba[o + 3]) continue;
      var r = rgba[o], g = rgba[o + 1], b = rgba[o + 2];
      if (r - b > SITE_TINT) { rgba[o] = r * 0.55; rgba[o + 1] = g * 0.55; rgba[o + 2] = b * 0.45; continue; }
      var l = (r + g + b) / 3 * MAP_DIM;
      rgba[o] = l * 0.9; rgba[o + 1] = l * 0.95; rgba[o + 2] = Math.min(255, l * 1.12);
    }
    return rgba;
  }

  // Wall and box outlines from the sight mask (`size` x `size` bytes, non-zero blocks sight): every blocking
  // pixel within OUTLINE_R2 (squared px) of open floor, painted opaque into `rgba`; the rest stays transparent.
  var OUTLINE_R2 = 10, OUTLINE_RGB = [222, 232, 244];
  function outlinePixels(mask, size, rgba) {
    var r = Math.floor(Math.sqrt(OUTLINE_R2));
    for (var y = 0; y < size; y++) {
      for (var x = 0; x < size; x++) {
        var k = y * size + x, edge = false;
        if (!mask[k]) continue;
        for (var dy = -r; dy <= r && !edge; dy++) {
          var yy = y + dy;
          if (yy < 0 || yy >= size) continue;
          for (var dx = -r; dx <= r; dx++) {
            var xx = x + dx;
            if (xx < 0 || xx >= size || dx * dx + dy * dy > OUTLINE_R2) continue;
            if (!mask[yy * size + xx]) { edge = true; break; }
          }
        }
        if (!edge) continue;
        var o = k * 4;
        rgba[o] = OUTLINE_RGB[0]; rgba[o + 1] = OUTLINE_RGB[1]; rgba[o + 2] = OUTLINE_RGB[2]; rgba[o + 3] = 255;
      }
    }
    return rgba;
  }

  // The Show bar's View presets (the owner's picks, 2026-11-20): a team's coach sees the true positions with the
  // enemy's unknown, i.e. where their own team could be that the enemy can't rule out ("Team 2's" for team 1); All
  // adds names and both teams' unknown. `groupTeam` is {A: "team-1", B: "team-2"} from the linked players.
  // Returns null for "custom" (nothing changes) or a name it doesn't know.
  function viewPreset(name, groupTeam) {
    if (name !== "team-1" && name !== "team-2" && name !== "all") return null;
    var layers = { names: name === "all", abilities: true, projectiles: true, tracers: true, cones: true, aim: true,
      areas: false, features: true, control: true, bar: true, gaps: false };
    var unknown = "both";
    if (name !== "all") {
      var enemy = name === "team-1" ? "team-2" : "team-1";
      unknown = "AB".split("").filter(function (g) { return (groupTeam || {})[g] === enemy; })[0] ||
        (enemy === "team-2" ? "B" : "A");
    }
    return { layers: layers, view: "true", unknown: unknown };
  }

  // How far along a ray (from u,v, unit direction du,dv) its line of sight runs before a smoke stops it, in uv; null
  // when no smoke is in the way. A ray starting inside a smoke stops where it leaves that smoke.
  function smokeCut(smokes, u, v, du, dv) {
    var best = null;
    (smokes || []).forEach(function (c) {
      var ox = u - c.u, oy = v - c.v;
      var b = ox * du + oy * dv, q = ox * ox + oy * oy - c.r * c.r;
      var disc = b * b - q;
      if (disc < 0) return;
      var root = Math.sqrt(disc), d = q <= 0 ? -b + root : -b - root;
      if (d < 0) return;   // behind the ray (outside the smoke and facing away)
      if (best === null || d < best) best = d;
    });
    return best;
  }

  // The smokes up at t as circles in uv ({u, v, r}): what an aim line stops at.
  ReplayViewer.prototype.smokesAt = function (t) {
    var self = this, blob = this.current.blob;
    return abilitiesAt(this.current.extras.abilities, t, blob.t_end).filter(function (a) {
      return abilityStyle(a).shape === "smoke";
    }).map(function (a) {
      var at = self.abilityPoint(a, t, 1);
      return { u: at.x, v: at.y, r: self.uvRadius(abilityStyle(a).r) };
    });
  };

  // The map's sight mask as bytes (1 blocks sight), from its image; null while loading, without one, or on failure.
  function decodeSightMask(viewer, img) {
    var n = 1024, off = document.createElement("canvas");
    off.width = off.height = n;
    var octx = off.getContext("2d");
    octx.drawImage(img, 0, 0, n, n);
    var data = octx.getImageData(0, 0, n, n).data, mask = new Uint8Array(n * n);
    for (var i = 0; i < n * n; i++) mask[i] = data[i * 4] > 127 ? 1 : 0;
    viewer.sight = { mask: mask, size: n };
    var lines = document.createElement("canvas"), lctx = lines.getContext("2d");
    lines.width = lines.height = n;
    var paint = lctx.createImageData(n, n);
    outlinePixels(mask, n, paint.data);
    lctx.putImageData(paint, 0, 0);
    viewer.outlines = lines;
  }

  ReplayViewer.prototype.loadSightMask = function () {
    var self = this, url = this.options.sightMask;
    this.sight = null;
    if (!url || typeof Image === "undefined" || typeof document === "undefined") return;
    var img = new Image();
    img.onload = function () {
      try {
        try { decodeSightMask(self, img); }
        catch (err) { self.outlines = null; if (!self.sight) throw err; }
        self.draw();
      } catch (err) { self.sight = null; }     // unreadable: fixed-length aim and tracers stay
    };
    img.onerror = function () { self.sight = null; };
    img.src = url;
  };

  ReplayViewer.prototype.drawTracers = function (ctx, s, r) {
    var t = this.t, self = this, sight = this.sight;
    (this.current.extras.shots || []).forEach(function (shot) {
      var age = t - shot.t;
      if (age < 0 || age > TRACER_S || shot.u1 === undefined) return;
      // to the first wall when the map's sight mask is loaded; else the stored fixed length
      var end = sight ? tracerEnd(sight.mask, sight.size, shot.u, shot.v, shot.u1, shot.v1) : null;
      var eu = end ? end.u : shot.u1, ev = end ? end.v : shot.v1;
      // A shot reads apart from an aim line (thin, the player's colour): a wide glow in the shooter's colour with a
      // bright, near-white core down it.
      var fade = 1 - age / TRACER_S;
      ctx.save();
      ctx.lineCap = "round";
      ctx.globalAlpha = 0.55 * fade;
      ctx.strokeStyle = self.slotColor(shot.slot);
      ctx.lineWidth = Math.max(4, r / 3);
      ctx.beginPath(); ctx.moveTo(shot.u * s, shot.v * s); ctx.lineTo(eu * s, ev * s); ctx.stroke();
      ctx.globalAlpha = fade;
      ctx.strokeStyle = self.css("--replay-tracer-core", "#fff8dc");
      ctx.lineWidth = Math.max(1.5, r / 8);
      ctx.beginPath(); ctx.moveTo(shot.u * s, shot.v * s); ctx.lineTo(eu * s, ev * s); ctx.stroke();
      ctx.restore();
    });
  };

  // Projectiles in flight (their own layer): a small util-coloured mark with a faint side ring where the recorded
  // flight has it, with the last 0.3 s behind it; a wide one (Paranoia) as a band across its travel. A flash's flight
  // from its cast row (`path`) and its pop (`pop`, where the export places it) are drawn here too.
  ReplayViewer.prototype.drawProjectiles = function (ctx, s, r, hits) {
    var t = this.t, self = this, uvPerUnit = (this.linked && this.linked.uvPerUnit) || 0.75;
    var abilities = this.current.extras.abilities || [];
    abilities.forEach(function (a, index) {
      if (a.kind !== "Projectile") return;
      if (a.code + "_" + a.name === "Grenadier_Q_SemtexBasic" && a.flight && a.flight.length &&
          t > a.flight[a.flight.length - 1][0] && abilities.some(function (zone) { return zone.zoneOf === index; })) return;
      var at = projectileAt(a, t);
      if (!at) return;
      var style = projectileStyle(a), color = self.utilColor(a, style);
      ctx.save();
      ctx.strokeStyle = color; ctx.fillStyle = color; ctx.lineCap = "round";
      if (at.moving) {
        var back = pathAt(a.flight, Math.max(a.flight[0][0], t - 0.3)) || at;
        ctx.globalAlpha = 0.55;
        ctx.lineWidth = style.width ? Math.max(4, style.width * uvPerUnit * s) : Math.max(1.5, r / 6);
        ctx.beginPath(); ctx.moveTo(back.u * s, back.v * s); ctx.lineTo(at.u * s, at.v * s); ctx.stroke();
      }
      ctx.globalAlpha = 0.95;
      ctx.beginPath(); ctx.arc(at.u * s, at.v * s, r * 0.22, 0, 2 * Math.PI); ctx.fill();
      ctx.globalAlpha = 0.95 * UTIL_SIDE_RING;
      ctx.strokeStyle = self.sideColor(a.slot); ctx.lineWidth = 1.5; ctx.stroke();
      ctx.restore();
      hits.push({ x: at.u * s, y: at.v * s, r: r * 0.5, text: (style.agent ? style.agent + " · " : "") + style.label +
        " · " + self.nameOf(a.slot) + (at.moving ? "" : " · thrown here (no flight recorded)") });
    });
    castUtil(this.current.blob.util).forEach(function (u) {
      if (u.k !== "flash") return;
      var color = self.ownerColor(u.by);
      if (u.path && u.path.length > 1) {
        var stop = u.pop ? u.pop.t : u.path[u.path.length - 1][0];
        var here = t <= stop ? pathAt(u.path, t) : null;
        if (here) {
          ctx.save(); ctx.fillStyle = "#ffffff"; ctx.strokeStyle = color; ctx.lineWidth = 2;
          ctx.beginPath(); ctx.arc(here.u * s, here.v * s, r * 0.26, 0, 2 * Math.PI); ctx.fill(); ctx.stroke(); ctx.restore();
        }
      }
      if (u.pop && typeof u.pop.u === "number" && t >= u.pop.t && t <= u.pop.t + 0.45) {
        var f = (t - u.pop.t) / 0.45;
        ctx.save(); ctx.globalAlpha = 1 - f; ctx.strokeStyle = "#ffffff"; ctx.lineWidth = 3;
        ctx.beginPath(); ctx.arc(u.pop.u * s, u.pop.v * s, r * (0.5 + 2 * f), 0, 2 * Math.PI); ctx.stroke(); ctx.restore();
        var which = utilAbility(u.ability);
        hits.push({ x: u.pop.u * s, y: u.pop.v * s, r: r, text: which.ability + " went off at " + u.pop.t.toFixed(2) + " s" });
      }
    });
  };

  ReplayViewer.prototype.drawUtil = function (ctx, s, r, hits) {
    // W-e flash and nearsight casts: the ability's badge with an expanding ring for 1.2 s at the
    // cast point, and a dashed line to each player it hit.
    var blob = this.current.blob, t = this.t, tracks = this.current.tracks, self = this;
    castUtil(blob.util).forEach(function (u) {
      var age = t - u.t;
      if (age < 0 || age > 1.2 || u.u === undefined) return;
      var x = u.u * s, y = u.v * s, color = self.ownerColor(u.by), fade = 1 - age / 1.2;
      var which = utilAbility(u.ability);
      ctx.save();
      ctx.globalAlpha = fade;
      ctx.strokeStyle = u.k === "flash" ? "#ffffff" : color;
      ctx.lineWidth = 2.5;
      ctx.beginPath(); ctx.arc(x, y, r * (0.7 + 2.2 * (age / 1.2)), 0, 2 * Math.PI); ctx.stroke();
      (u.targets || []).forEach(function (slot) {
        var at = trackAt(tracks[String(slot)], u.t);
        if (!at) return;
        ctx.setLineDash([r / 3, r / 4]);
        ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(at.u * s, at.v * s); ctx.stroke();
      });
      ctx.restore();
      self.drawBadge(ctx, x, y, r * 0.5, color, self.abilityIcon(which.agent, which.ability), fade);
      var hitNames = (u.targets || []).map(function (slot) { return self.nameOf(slot); });
      hits.push({ x: x, y: y, r: r * 0.8, text: (which.agent ? which.agent + " · " : "") + which.ability + " · " +
        self.nameOf(u.by) + " at " + u.t.toFixed(1) + " s" + (hitNames.length ? " · hit " + hitNames.join(", ") : " · hit nobody") });
    });
  };

  // ------------------------------------------------------------ painted area layer

  ReplayViewer.prototype.refreshAreas = function () {
    if (!this.layers.areas || !this.options.loadAreas) return Promise.resolve(null);
    if (!this.areasPromise) {
      var self = this;
      this.areasPromise = Promise.resolve().then(function () { return self.options.loadAreas(); }).then(function (data) {
        self.areas = { approximate: !!data.approximate, names: data.names, bands: data.bands || {},
                       cells: decodeAreaCells(data.cells, AREA_GRID) };
        self.areasPaint = null;
        self.draw();
        return self.areas;
      }).catch(function () { self.areasPromise = null; return null; }); // retry on the next enable
    }
    return this.areasPromise;
  };

  ReplayViewer.prototype.drawAreas = function (ctx, size) {
    if (!this.layers.areas || !this.areas) return;
    var data = this.areas, z = null;
    if (this.highlight !== null && this.highlight !== undefined) {
      var segments = this.current.tracks[String(this.highlight)] || [];
      for (var s = 0; s < segments.length; s++) {
        z = zAt(segments[s], this.t);
        if (z !== null) break;
      }
    }
    var bandCells = Object.keys(data.bands), chosen = bandCells.map(function (cell) { return bandName(data.bands, cell, z); });
    var key = [data.approximate, chosen.join(":")].join("/");
    if (!this.areasPaint || this.areasPaint.key !== key) {
      var canvas = document.createElement("canvas");
      canvas.width = canvas.height = CONTROL_PX;
      var paint = canvas.getContext("2d"), cells = data.cells.slice(), step = CONTROL_PX / AREA_GRID;
      bandCells.forEach(function (cell, i) { cells[Number(cell)] = chosen[i] === null ? 0 : chosen[i]; });
      paint.globalAlpha = data.approximate ? 0.15 : 0.35;
      cells.forEach(function (id, cell) {
        if (!id) return;
        paint.fillStyle = AREA_COLORS[(id - 1) % AREA_COLORS.length];
        paint.fillRect(cell % AREA_GRID * step, Math.floor(cell / AREA_GRID) * step, step, step);
      });
      paint.strokeStyle = "#d5dce7"; paint.lineWidth = 1;
      paint.beginPath();
      bandCells.forEach(function (cell, i) {
        if (chosen[i] !== null) return;
        var x = Number(cell) % AREA_GRID * step, y = Math.floor(Number(cell) / AREA_GRID) * step;
        paint.moveTo(x, y + step); paint.lineTo(x + step, y);
      });
      paint.stroke();
      this.areasPaint = { key: key, canvas: canvas, labels: areaLabelPoints(cells, data.names, AREA_GRID) };
    }
    ctx.save();
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(this.areasPaint.canvas, 0, 0, size, size);
    ctx.font = "bold " + (12 / Math.sqrt(this.view.k)) + "px sans-serif";
    ctx.textAlign = "center"; ctx.textBaseline = "middle";
    ctx.lineWidth = 3 / Math.sqrt(this.view.k); ctx.strokeStyle = "#111"; ctx.fillStyle = "#fff";
    this.areasPaint.labels.forEach(function (label) {
      var x = label.u / UV * size, y = label.v / UV * size;
      this.upright(ctx, x, y, function (x, y) {
        ctx.strokeText(label.name, x, y); ctx.fillText(label.name, x, y);
      });
    }, this);
    if (data.approximate) {
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.font = "bold 12px sans-serif"; ctx.textAlign = "left"; ctx.textBaseline = "top"; ctx.lineWidth = 3;
      ctx.strokeText("approximate", 8, 8); ctx.fillText("approximate", 8, 8);
    }
    ctx.restore();
  };

  // ------------------------------------------------------------ map control (Stage 4)

  ReplayViewer.prototype.setControlStatus = function (text) {
    if (this.ui.controlStatus) this.ui.controlStatus.textContent = text || "";
  };

  // Loads the current round's control when the layer or a highlight needs it, keeps only this
  // round and its neighbours, and prefetches the next round while the layer is on.
  ReplayViewer.prototype.refreshControl = function () {
    if (this.ui.controlPaletteWrap) this.ui.controlPaletteWrap.hidden = !this.layers.control;
    if (this.ui.controlBordersWrap) this.ui.controlBordersWrap.hidden = !this.layers.control;
    if (!this.control || !this.current) return;
    var self = this, n = this.number, i = this.rounds.indexOf(n);
    var prev = this.rounds[i - 1], next = this.rounds[i + 1];
    if (this.ui.controlLegend) this.ui.controlLegend.hidden = !this.layers.control;
    if (this.ui.controlViewWrap && !this.layers.control) this.ui.controlViewWrap.hidden = true;
    if (this.ui.controlUnknownWrap && !this.layers.control) this.ui.controlUnknownWrap.hidden = true;
    this.controlCache.keep([prev, n, next]);
    if (!this.layers.control && this.highlight === null) { this.setControlStatus(""); return; }
    if (!this.controlCache.ready(n)) this.setControlStatus("Loading map control…");
    this.controlCache.get(n).then(function (value) {
      if (self.number !== n || value.status === "aborted") return;
      var text = value.status === "ok"
        ? controlApi().revisionNote(value)
        : CONTROL_STATUS[value.status] || CONTROL_STATUS.unavailable;
      self.showControlViews(value);
      var knowing = value.status === "ok" ? self.knowingGroup(value) : null;
      if (knowing) {
        text = (text ? text + " " : "") + "Showing what " + self.groupName(knowing) + " knew: enemies it saw are " +
          "exact; others could be anywhere they could have run to unseen. The table and highlight stay true.";
      }
      if (value.status === "ok" && self.highlight !== null) {
        text = (text ? text + " " : "") + "Showing " + self.nameOf(self.highlight).split("#")[0] +
          "'s control (filled) and coverage (outlined): click them again or press Esc to clear.";
      }
      self.setControlStatus(text);
      self.renderReasons();
      self.draw();
    });
    if (next !== undefined && this.layers.control) this.controlCache.get(next);
  };

  // "Team 1" / "Team 2" for a side group, from the linked players; else "side A" / "side B".
  ReplayViewer.prototype.groupName = function (group) {
    var team = controlApi().groupTeams(this.linked && this.linked.players)[group];
    return team ? team.replace("team-", "Team ") : "side " + group;
  };

  // The Show bar's View picker (viewPreset): a preset sets the Show bar's own boxes and pickers, through their
  // change events, so each keeps its usual effect and saved setting. Any other change to them shows "Custom".
  // The choice is remembered per browser and applied again on the next page.
  ReplayViewer.prototype.bindPresets = function () {
    var self = this, select = this.ui.preset;
    this.applyingPreset = false;
    if (!select) return;
    select.addEventListener("change", function () {
      try { global.localStorage.setItem("replay-preset", select.value); } catch (err) { /* ignore */ }
      self.applyPreset(select.value);
    });
    var saved = null;
    try { saved = global.localStorage && global.localStorage.getItem("replay-preset"); } catch (err) { /* ignore */ }
    if (saved && select.querySelector('option[value="' + saved + '"]')) {
      select.value = saved;
      this.applyPreset(saved);
    }
  };

  ReplayViewer.prototype.applyPreset = function (name) {
    var preset = viewPreset(name, controlApi() ? controlApi().groupTeams(this.linked && this.linked.players) : {});
    if (!preset) return;
    var self = this, root = this.root;
    var set = function (el, prop, value) {
      if (!el || el[prop] === value) return;
      el[prop] = value;
      el.dispatchEvent(new Event("change", { bubbles: true }));
    };
    this.applyingPreset = true;
    try {
      Object.keys(preset.layers).forEach(function (name) {
        set(root.querySelector('[data-replay-layer="' + name + '"]'), "checked", preset.layers[name]);
      });
      set(self.ui.controlView, "value", preset.view);
      set(self.ui.controlUnknown, "value", preset.unknown);
    } finally {
      this.applyingPreset = false;
    }
  };

  // A Show-bar change the user made (not a preset's): the picker says "Custom".
  ReplayViewer.prototype.presetChanged = function () {
    var select = this.ui && this.ui.preset;
    if (!select || this.applyingPreset || select.value === "custom") return;
    select.value = "custom";
    try { global.localStorage.setItem("replay-preset", "custom"); } catch (err) { /* ignore */ }
  };

  // The control bar beside the map: team 1's share of the walkable floor from the bottom, team 2's from the top,
  // contested and unheld ground grey between (controlShares). `shares` null hides it.
  ReplayViewer.prototype.renderCtlBar = function (shares) {
    if (this._offscreen) return;
    var bar = this.ui && this.ui.ctlBar;
    if (!bar) return;
    if (!shares || !shares.total || !this.layers.control || !this.layers.bar) { bar.hidden = true; return; }
    var teams = controlApi().groupTeams(this.linked && this.linked.players);
    var one = teams.B === "team-1" ? "b" : "a", two = one === "a" ? "b" : "a";
    var pct = function (n) { return Math.round(100 * n / shares.total); };
    var p1 = pct(shares[one]), p2 = pct(shares[two]), pc = pct(shares.contested), rest = Math.max(0, 100 - p1 - p2);
    var key = [p1, p2, pc].join(":");
    bar.hidden = false;
    if (bar.getAttribute("data-shown") === key) return;
    bar.setAttribute("data-shown", key);
    bar.querySelector("[data-ctlbar-t2]").style.flexGrow = p2;
    bar.querySelector("[data-ctlbar-mid]").style.flexGrow = rest;
    bar.querySelector("[data-ctlbar-t1]").style.flexGrow = p1;
    bar.querySelector("[data-ctlbar-n1]").textContent = p1;
    bar.querySelector("[data-ctlbar-n2]").textContent = p2;
    var text = "Map control now: Team 1 " + p1 + "% · Team 2 " + p2 + "% · contested " + pc + "% · nobody " +
      Math.max(0, rest - pc) + "% of the walkable floor";
    bar.setAttribute("title", text);
    bar.setAttribute("aria-label", text);
  };

  // The "as ... knew it" picker: shown only for a round stored with the knowledge streams.
  ReplayViewer.prototype.showControlViews = function (value) {
    var wrap = this.ui.controlViewWrap, select = this.ui.controlView, self = this;
    if (!wrap || !select) return;
    var has = !!(value && value.status === "ok" && value.parsed.knew_a && value.parsed.knew_b);
    wrap.hidden = !has || !this.layers.control;
    Array.prototype.forEach.call(select.querySelectorAll("[data-knew-group]"), function (option) {
      option.textContent = self.groupName(option.getAttribute("data-knew-group")) + " knew it";
    });
    var uwrap = this.ui.controlUnknownWrap, uselect = this.ui.controlUnknown;
    if (uwrap && uselect) {
      var hasUnknown = !!(value && value.status === "ok" && value.parsed.unknown_a && value.parsed.unknown_b);
      uwrap.hidden = !hasUnknown || !this.layers.control;
      Array.prototype.forEach.call(uselect.querySelectorAll("[data-unknown-group]"), function (option) {
        option.textContent = self.groupName(option.getAttribute("data-unknown-group")) + "'s";
      });
    }
  };

  ReplayViewer.prototype.setControlPalette = function (name) {
    this.controlPalette = controlPaletteName(name);
    var colors = CONTROL_PALETTES[this.controlPalette];
    if (this.ui.controlPalette) this.ui.controlPalette.value = this.controlPalette;
    if (this.root.style) {
      this.root.style.setProperty("--replay-ctl-1", colors[0]);
      this.root.style.setProperty("--replay-ctl-2", colors[1]);
    }
    this.controlPaint = null;
  };

  // Group A/B -> its team's palette colour; unlinked groups use the pair in order.
  ReplayViewer.prototype.controlColors = function () {
    var C = controlApi(), teams = C.groupTeams(this.linked && this.linked.players), out = {};
    var palette = CONTROL_PALETTES[controlPaletteName(this.controlPalette)];
    "AB".split("").forEach(function (group) {
      var first = teams[group] ? teams[group] === "team-1" : group === "A";
      out[group.toLowerCase()] = C.hexRgb(palette[first ? 0 : 1]);
    });
    return out;
  };

  ReplayViewer.prototype.controlCanvas = function (key) {
    this.controlImages = this.controlImages || {};
    if (!this.controlImages[key]) {
      var c = document.createElement("canvas");
      c.width = c.height = CONTROL_PX;
      this.controlImages[key] = { canvas: c, ctx: c.getContext("2d"), data: null };
    }
    return this.controlImages[key];
  };

  // Paints the layer (and the highlight) for the tick at t into offscreen images, only when the
  // round, the tick, the highlight or the switches change, then draws them over the map.
  ReplayViewer.prototype.drawControl = function (ctx, size, hits) {
    if (!this.control || (!this.layers.control && this.highlight === null)) { if (!this._offscreen) this.renderCtlBar(null); return; }
    var value = this.controlCache.ready(this.number);
    if (!value) { if (!this._offscreen) this.renderCtlBar(null); return; }
    var C = controlApi(), parsed = value.parsed, tick = C.tickAt(parsed.times, this.t);
    if (tick < 0) { if (!this._offscreen) this.renderCtlBar(null); return; }
    var knowing = this.knowingGroup(value);
    var borders = !!this.controlBorders;
    var key = [this.number, tick, this.layers.control, this.highlight, knowing, this.unknownView, borders].join(":");
    var showUnknown = !!(this.layers.control && this.unknownView !== "off" && parsed.unknown_a && parsed.unknown_b);
    if (this.controlPaint !== key) {
      this.controlPaint = key;
      var colors = this.controlColors();
      if (this.layers.control) {
        var img = this.controlCanvas("states");
        img.data = img.data || img.ctx.createImageData(CONTROL_PX, CONTROL_PX);
        var codes = knowing ? value.cursor.knew("knew_" + knowing.toLowerCase(), tick) : value.cursor.states(tick);
        C.paintStates(img.data.data, CONTROL_PX, parsed.walk, codes, colors, borders);
        img.ctx.putImageData(img.data, 0, 0);
        this.controlShares = C.controlShares(codes);   // the bar counts the picture the map shows
      } else {
        this.controlShares = null;
      }
      if (showUnknown) {
        var uk = this.controlCanvas("unknown");
        uk.data = uk.data || uk.ctx.createImageData(CONTROL_PX, CONTROL_PX);
        C.paintUnknown(uk.data.data, CONTROL_PX, parsed.walk, value.cursor.unknown("unknown_a", tick),
          value.cursor.unknown("unknown_b", tick), colors, this.unknownView, borders);
        uk.ctx.putImageData(uk.data, 0, 0);
      }
      if (this.highlight !== null) {
        var hl = this.controlCanvas("highlight"), slot = this.highlight;
        var group = (this.current.blob.players.filter(function (p) { return p.slot === slot; })[0] || {}).side;
        hl.data = hl.data || hl.ctx.createImageData(CONTROL_PX, CONTROL_PX);
        C.paintHighlight(hl.data.data, CONTROL_PX, parsed.walk, value.cursor.mask("control", slot, tick),
          value.cursor.mask("coverage", slot, tick), colors[String(group || "A").toLowerCase()] || colors.a);
        hl.ctx.putImageData(hl.data, 0, 0);
      }
    }
    if (!this._offscreen) this.renderCtlBar(this.layers.control ? this.controlShares : null);
    ctx.save();
    ctx.imageSmoothingEnabled = false;
    if (this.layers.control) ctx.drawImage(this.controlCanvas("states").canvas, 0, 0, size, size);
    if (showUnknown) ctx.drawImage(this.controlCanvas("unknown").canvas, 0, 0, size, size);
    if (this.highlight !== null) ctx.drawImage(this.controlCanvas("highlight").canvas, 0, 0, size, size);
    ctx.restore();
    if (knowing && this.layers.control) this.drawLostEnemies(ctx, size, value, knowing, hits || []);
  };

  // The side group whose picture the layer shows ("A" / "B"), or null for the true positions (also
  // for a row stored without the knowledge streams).
  ReplayViewer.prototype.knowingGroup = function (value) {
    if (!this.controlView || this.controlView === "true") return null;
    var parsed = value && value.parsed;
    return parsed && parsed["knew_" + this.controlView.toLowerCase()] ? this.controlView : null;
  };

  // In a team's picture: each enemy it just lost sight of, as a dashed diamond at the last-seen point
  // fading over the header's knew_fade_s.
  ReplayViewer.prototype.drawLostEnemies = function (ctx, size, value, group, hits) {
    var header = value.parsed.header, fade = header.knew_fade_s || 3, s = size / UV, self = this;
    var r = size / 48 / Math.sqrt(this.view.k);
    controlApi().lostAt((header.knew || {})[group], this.t, fade).forEach(function (lost) {
      var x = lost.u * s, y = lost.v * s, k = r * 1.1;
      ctx.save();
      ctx.globalAlpha = Math.max(0.15, 1 - lost.age / fade);
      ctx.strokeStyle = self.slotColor(lost.slot);
      ctx.lineWidth = Math.max(2, r / 4);
      ctx.setLineDash([r / 3, r / 4]);
      ctx.beginPath(); ctx.moveTo(x, y - k); ctx.lineTo(x + k, y); ctx.lineTo(x, y + k); ctx.lineTo(x - k, y); ctx.closePath();
      ctx.stroke();
      ctx.restore();
      hits.push({ x: x, y: y, r: k, text: self.nameOf(lost.slot) + " last seen here " +
        lost.age.toFixed(1) + " s ago" });
    });
  };

  // A click on a player (their dot on the map, or their row in the Control tab) highlights them;
  // the same click again clears it.
  ReplayViewer.prototype.setHighlight = function (slot) {
    if (!this.control && !this.options.loadAreas) return;
    this.highlight = slot === null || slot === this.highlight ? null : slot;
    this.controlPaint = null;
    this.refreshControl();
    this.renderControlTable();
    this.draw();
  };

  ReplayViewer.prototype.onCanvasClick = function (e) {
    if ((!this.control && !this.options.loadAreas) || !this.hits) return;
    var rect = this.canvas.getBoundingClientRect(), scale = this.canvas.width / rect.width, v = this.view;
    var x = (e.clientX - rect.left) * scale / v.k + v.ox, y = (e.clientY - rect.top) * scale / v.k + v.oy;
    var map = unrotatePoint(x, y, this.canvas.width, this.turns);
    var best = null;
    this.hits.forEach(function (h) {
      if (h.slot === undefined || h.slot === null) return;   // annotations never select
      var d = Math.hypot(h.x - map.x, h.y - map.y);
      if (d <= h.r && (!best || d < best.d)) best = { slot: h.slot, d: d };
    });
    if (best) this.setHighlight(best.slot);
  };

  ReplayViewer.prototype.loadControlTables = function () {
    if (!this.control || !this.options.loadControlPlayers || this.controlTablesAsked) return;
    var self = this;
    this.controlTablesAsked = true;
    if (this.ui.controlTable) this.ui.controlTable.innerHTML = '<p class="replay-feed-empty">Loading…</p>';
    Promise.resolve(this.options.loadControlPlayers()).then(function (tables) {
      self.controlTables = tables;
      self.renderControlTable();
    }, function () {
      self.controlTablesAsked = false;   // ask again next time the tab opens
      if (self.ui.controlTable) self.ui.controlTable.innerHTML = '<p class="replay-feed-empty">Control numbers couldn\'t be loaded.</p>';
    });
  };

  // ------------------------------------------------------------ timing gaps (hooks; logic in replay_gaps.js)

  ReplayViewer.prototype.bindGaps = function () {
    var self = this, q = function (sel) { return self.root.querySelector(sel); };
    this.ui.gapsList = q("[data-replay-gaps-list]");
    this.ui.gapsLegend = q("[data-replay-gaps-legend]");
    this.ui.gapsFlickers = q("[data-replay-gaps-flickers]");
    if (!this.gaps) return;
    if (this.ui.gapsFlickers) {
      this.ui.gapsFlickers.checked = false;
      this.ui.gapsFlickers.addEventListener("change", function () {
        self.gapsFlickers = self.ui.gapsFlickers.checked;
        self.renderGapsList();
        self.draw();
      });
    }
    var list = this.ui.gapsList;
    if (!list) return;
    var go = function (e) {
      var row = e.target.closest("[data-gap-seq]");
      if (!row || (e.type === "keydown" && e.key !== "Enter")) return;
      if (e.type === "keydown") e.preventDefault();
      self.setLayer("gaps", true);
      // Exactly t_open, not a little before: a predicted gap is drawn only from t_open, so a paused viewer
      // lands on the moment it opened with the gap on the map.
      self.seek(Number(row.getAttribute("data-seek-t")));
    };
    list.addEventListener("click", go);
    list.addEventListener("keydown", go);
    var hover = function (e) {
      var row = e.target.closest && e.target.closest("[data-gap-seq]");
      var seq = row ? Number(row.getAttribute("data-gap-seq")) : null;
      if (seq !== self.gapsHover) { self.gapsHover = seq; self.draw(); }
    };
    list.addEventListener("mouseover", hover);
    list.addEventListener("focusin", hover);
    list.addEventListener("mouseleave", function () { if (self.gapsHover !== null) { self.gapsHover = null; self.draw(); } });
    list.addEventListener("focusout", function (e) {
      if (!list.contains(e.relatedTarget) && self.gapsHover !== null) { self.gapsHover = null; self.draw(); }
    });
  };

  // Turns a layer on or off as its checkbox would, remembering it the same way.
  ReplayViewer.prototype.setLayer = function (name, on) {
    var box = this.root.querySelector('[data-replay-layer="' + name + '"]');
    if (box) box.checked = on;
    if (this.layers[name] === on) return;
    this.layers[name] = on;
    this.presetChanged();                       // a layer changed from code is a manual change too (no-op while a preset applies)
    try { global.localStorage.setItem("replay-layer-" + name, on ? "1" : "0"); } catch (err) { /* ignore */ }
    if (name === "gaps") this.refreshGaps();
    if (name === "areas") this.refreshAreas();
    this.draw();
  };

  ReplayViewer.prototype.setGapsStatus = function (text) {
    Array.prototype.forEach.call(this.root.querySelectorAll("[data-replay-gaps-status]"), function (el) {
      el.textContent = text || "";
    });
  };

  ReplayViewer.prototype.loadGapsFor = function (n) {
    var self = this;
    if (!this.gapsCache[n]) {
      // a synchronous throw in loadGaps becomes a rejection, so it can't escape into showRound
      this.gapsCache[n] = new Promise(function (resolve) { resolve(self.options.loadGaps(n)); }).then(function (value) {
        value = value || { status: "not_computed", rows: [], chokes: {} };
        self.gapsReady[n] = value;
        return value;
      }, function () {
        delete self.gapsCache[n];               // ask again next time
        return { status: "error", rows: [], chokes: {} };
      });
    }
    return this.gapsCache[n];
  };

  // Loads the current round's gaps when the layer is on or the Gaps tab is open, then the status line and
  // the list follow.
  ReplayViewer.prototype.refreshGaps = function () {
    if (!this.gaps || !this.current) return;
    if (this.ui.gapsLegend) this.ui.gapsLegend.hidden = !this.layers.gaps;
    if (!this.layers.gaps && this.tab !== "gaps") return;
    var self = this, n = this.number;
    // re-render the list only when this round's gaps weren't drawn into it yet: a row clicked or entered
    // (which turns the layer on) keeps its focus
    var fresh = !this.gapsReady[n] || this.gapsListed !== n;
    if (!this.gapsReady[n]) {
      this.setGapsStatus("Loading gaps…");
      if (this.ui.gapsList) this.ui.gapsList.innerHTML = "";
    }
    this.loadGapsFor(n).then(function (value) {
      if (self.number !== n) return;
      var status = value.status === "ok" && value.stale ? "stale" : value.status;
      self.setGapsStatus(status === "ok" ? "" : GAPS_STATUS[status] || GAPS_STATUS.error);
      if (fresh || self.gapsListed !== n) { self.renderGapsList(); self.gapsListed = n; }
      self.draw();
    });
  };

  ReplayViewer.prototype.renderGapsList = function () {
    var list = this.ui.gapsList, value = this.gapsReady[this.number], self = this;
    if (!list || !value) return;
    var G = gapsApi(), chokes = value.chokes || {};
    var rows = G.listRows(value.rows, this.gapsFlickers);
    if (!rows.length) {
      var none = value.status === "ok" || value.status === "stale"
        ? ((value.rows || []).length ? "Only flickers (open under 1 s) in this round." : "No gaps in this round.") : "";
      list.innerHTML = none ? '<p class="replay-feed-empty">' + none + "</p>" : "";
      return;
    }
    var nameOf = function (slot) { return self.nameOf(slot).split("#")[0]; };
    // One block per gap (the side panel is too narrow for six columns): a heading line, then each field
    // with its plain-words label.
    var field = function (label, text) {
      return '<div class="replay-gaps-field"><span class="replay-gaps-label">' + label + "</span> " + escapeHtml(text) + "</div>";
    };
    this.gapsOpenKey = null;
    list.innerHTML = '<ol class="replay-gaps-items">' + rows.map(function (row) {
      var d = G.describe(row, nameOf, chokes), mark = G.markOf(row);
      return '<li class="replay-gaps-row is-' + mark + (row.flicker ? " is-flicker" : "") + '" data-gap-seq="' + row.seq +
        '" data-seek-t="' + row.t_open + '" tabindex="0" title="' + escapeHtml(G.summary(row, nameOf, chokes)) + '">' +
        '<div class="replay-gaps-head">' + escapeHtml(d.when) + " after the barriers dropped · exposed: " + escapeHtml(d.who) +
        ' <span class="replay-gaps-kind replay-gaps-kind-' + mark + '">' + escapeHtml(d.kind) + "</span></div>" +
        field("Could have been:", d.could) + field("Route (chokes crossed):", d.route) +
        field("Why it opened:", d.why) + field("What happened:", d.happened) + "</li>";
    }).join("") + "</ol>";
    this.markOpenGaps();
  };

  // The list rows whose gap is open at the current time get .is-open.
  ReplayViewer.prototype.markOpenGaps = function () {
    var list = this.ui && this.ui.gapsList, value = this.gaps && this.gapsReady[this.number];
    if (!list || !value) return;
    var open = {}, key = [];
    gapsApi().openAt(value.rows, this.t, this.gapsFlickers).forEach(function (row) { open[row.seq] = true; key.push(row.seq); });
    key = this.number + ":" + key.join(",");
    if (key === this.gapsOpenKey) return;          // every frame while playing: touch the DOM only on a change
    this.gapsOpenKey = key;
    Array.prototype.forEach.call(list.querySelectorAll("[data-gap-seq]"), function (el) {
      el.classList.toggle("is-open", !!open[el.getAttribute("data-gap-seq")]);
    });
  };

  // The gaps open now (when the layer is on), and the list row under the pointer at full strength
  // whether or not it is open now, with its chokes named.
  ReplayViewer.prototype.drawGaps = function (ctx, size, hits) {
    if (!this.gaps || !this.current) return;
    var value = this.gapsReady[this.number];
    if (!value || !(value.rows || []).length) return;
    var G = gapsApi(), self = this, t = this.t, hoverSeq = this.gapsHover;
    var shown = this.layers.gaps ? G.openAt(value.rows, t, this.gapsFlickers) : [];
    var hover = hoverSeq === null ? null : value.rows.filter(function (row) { return row.seq === hoverSeq; })[0] || null;
    if (hover && shown.indexOf(hover) < 0) shown = shown.concat([hover]);
    var r = size / 48 / Math.sqrt(this.view.k);
    var colors = {
      used: this.css("--replay-gap-used", "#ef4b4b"), unused: this.css("--replay-gap-unused", "#e8b04a"),
      backshot: this.css("--replay-gap-backshot", "#e04fd8")
    };
    shown.forEach(function (row) {
      self.drawGap(ctx, size, r, row, value.chokes || {}, colors, hover && row !== hover ? 0.35 : 1, hits || []);
    });
  };

  ReplayViewer.prototype.drawGap = function (ctx, size, r, row, chokes, colors, alpha, hits) {
    var G = gapsApi(), self = this, mark = G.markOf(row), color = colors[mark];
    var px = function (xy) { return G.toCanvas(xy, size); };
    var pieces = (row.route || []).map(function (piece) {
      return piece.map(function (pt) { return px([pt[1], pt[2]]); });
    }).filter(function (piece) { return piece.length; });
    var nameOf = function (slot) { return self.nameOf(slot).split("#")[0]; };
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineJoin = "round"; ctx.lineCap = "round";
    // The victim's back: a wedge from their dot (live now if the gap is open now, else at its opening).
    var open = G.openAt([row], this.t, true).length > 0;
    var at = trackAt(this.current.tracks[String(row.victim_slot)], open ? this.t : row.t_open);
    if (at) {
      var vx = at.u * size / UV, vy = at.v * size / UV, arc = G.rearArc(at.yaw);
      ctx.save();
      ctx.globalAlpha = alpha * 0.22;
      ctx.beginPath(); ctx.moveTo(vx, vy); ctx.arc(vx, vy, r * 3.2, arc[0], arc[1]); ctx.closePath(); ctx.fill();
      ctx.restore();
    }
    // The route (a predicted gap's modelled route; a back-shot's real path, piece by piece).
    ctx.lineWidth = Math.max(2, r / 5);
    ctx.setLineDash(mark === "unused" ? [r / 2, r / 3] : []);
    pieces.forEach(function (piece) {
      ctx.beginPath();
      ctx.moveTo(piece[0][0], piece[0][1]);
      piece.slice(1).forEach(function (p) { ctx.lineTo(p[0], p[1]); });
      ctx.stroke();
    });
    ctx.setLineDash([]);
    if (mark === "backshot" && pieces.length && pieces[pieces.length - 1].length >= 2) {   // one point: no direction
      var last = pieces[pieces.length - 1], tip = last[last.length - 1], from = last[Math.max(0, last.length - 2)];
      var ang = Math.atan2(tip[1] - from[1], tip[0] - from[0]), k = r * 0.8;
      ctx.beginPath();
      ctx.moveTo(tip[0], tip[1]);
      ctx.lineTo(tip[0] - k * Math.cos(ang - 0.45), tip[1] - k * Math.sin(ang - 0.45));
      ctx.lineTo(tip[0] - k * Math.cos(ang + 0.45), tip[1] - k * Math.sin(ang + 0.45));
      ctx.closePath(); ctx.fill();
    }
    // Each choke crossed: a short bar across the route and its name.
    var flat = [].concat.apply([], pieces);
    (row.choke_seq || []).forEach(function (id) {
      var c = chokes[String(id)];
      if (!c) return;
      var p = px([c.x, c.y]), dir = 0, best = Infinity;
      flat.forEach(function (q, i) {
        var d = Math.hypot(q[0] - p[0], q[1] - p[1]);
        if (d < best) {
          best = d;
          var a = flat[Math.max(0, i - 1)], b = flat[Math.min(flat.length - 1, i + 1)];
          dir = Math.atan2(b[1] - a[1], b[0] - a[0]);
        }
      });
      var nx = -Math.sin(dir) * r * 0.7, ny = Math.cos(dir) * r * 0.7;
      ctx.lineWidth = Math.max(3, r / 3);
      ctx.beginPath(); ctx.moveTo(p[0] - nx, p[1] - ny); ctx.lineTo(p[0] + nx, p[1] + ny); ctx.stroke();
      var label = G.chokeName(id, chokes);
      ctx.font = "600 " + Math.round(r * 0.7) + "px system-ui, sans-serif";
      ctx.textAlign = "left"; ctx.textBaseline = "middle";
      var w = ctx.measureText(label).width + r * 0.4;
      self.upright(ctx, p[0], p[1], function (x, y) {
        ctx.fillStyle = "rgba(10, 10, 12, 0.78)";
        ctx.fillRect(x + r * 0.8, y - r * 0.45, w, r * 0.9);
        ctx.fillStyle = "#ffffff";
        ctx.fillText(label, x + r, y);
      });
      ctx.fillStyle = color;
    });
    // An x where a teammate stopped watching (route_released).
    if (row.released_xy) {
      var rx = px(row.released_xy), e = r * 0.55;
      ctx.lineWidth = Math.max(2.5, r / 4);
      ctx.beginPath();
      ctx.moveTo(rx[0] - e, rx[1] - e); ctx.lineTo(rx[0] + e, rx[1] + e);
      ctx.moveTo(rx[0] + e, rx[1] - e); ctx.lineTo(rx[0] - e, rx[1] + e);
      ctx.stroke();
    }
    // The spot (for a back-shot, the shooter's cell): a ring, and the tooltip.
    var spot = px(row.spot_xy);
    ctx.lineWidth = Math.max(2.5, r / 4);
    ctx.setLineDash(mark === "unused" ? [r / 3, r / 4] : []);
    ctx.beginPath(); ctx.arc(spot[0], spot[1], r * 0.9, 0, 2 * Math.PI); ctx.stroke();
    ctx.restore();
    hits.push({ x: spot[0], y: spot[1], r: r * 1.2, text: G.summary(row, nameOf, chokes) });
  };

  function num(value) {
    return typeof value === "number" ? String(Math.round(value)) : "—";
  }

  function signedCell(value) {
    if (typeof value !== "number") return '<td class="num">—</td>';
    var cls = value > 0.5 ? "pos" : value < -0.5 ? "neg" : "";
    return '<td class="num ' + cls + '">' + (signed(value) || "0") + "</td>";
  }

  ReplayViewer.prototype.renderControlTable = function () {
    var box = this.ui.controlTable, self = this;
    if (!box || !this.controlTables || !this.current) return;
    var scope = this.controlScope, groupTeam = controlApi().groupTeams(this.linked && this.linked.players);
    var rows = controlRows(this.controlTables, scope, this.number, groupTeam);
    if (!rows) {
      box.innerHTML = '<p class="replay-feed-empty">No map control stored for this round yet.</p>';
      return;
    }
    var now = scope === "round" ? this.controlNow() : null;
    var head = "<thead><tr><th>Player</th>" +
      '<th class="num" title="Average m² the team would lose if this player died, while alive (signed)">Control</th>' +
      (now ? '<th class="num" title="Control at this moment (m²)">Now</th>' : "") +
      '<th class="num" title="What the team lost at this player&#39;s death' + (scope === "match"
        ? "s: m² per death on average, and all of it as a share of what the team held at those deaths"
        : ": m², and as a share of what the team held then") +
      '. The share can pass 100%: ground that flips to the enemy counts twice, and ground the enemy gains that the team never held counts too.">' +
      (scope === "match" ? "Lost/death" : "Lost") + "</th>" +
      '<th class="num" title="Average m² in their held cone / of passive vision and their own live utility">Cover a/p</th>' +
      '<th class="num" title="Active coverage ÷ (active + passive)">Act %</th>' +
      '<th class="num" title="Space taken: ground that was the enemy&#39;s or nobody&#39;s and became the team&#39;s while this player saw it (m²' +
      (scope === "match" ? ", per round" : "") + ')">Taken</th></tr></thead>';
    box.innerHTML = (rows.stale ? '<p class="replay-side-note">Out of date for some rounds: queued for recompute.</p>' : "") +
      ["team-1", "team-2"].map(function (team) {
        var body = rows[team].map(function (r) {
          // The stored share, shown even past 100% (the tooltip says why).
          var lost = r.lost ? Math.round(r.lost.m2) + (typeof r.lost.share === "number"
            ? ' <span class="replay-control-share">' + Math.round(100 * r.lost.share) + "%</span>" : "") : "—";
          var nowValue = now ? now[r.slot] : undefined;
          return '<tr data-control-slot="' + r.slot + '" tabindex="0" class="replay-control-row' +
            (self.highlight === r.slot ? " is-highlighted" : "") + '" aria-pressed="' + (self.highlight === r.slot) + '">' +
            '<td class="replay-board-name" title="' + escapeHtml(self.nameOf(r.slot)) + (scope === "match" && r.lost
              ? " · " + r.lost.deaths + " deaths" : "") + '"><span class="replay-dot" style="background:' + self.slotColor(r.slot) +
            '"></span>' + escapeHtml(self.nameOf(r.slot).split("#")[0]) + "</td>" + signedCell(r.control) +
            (now ? (typeof nowValue === "number" ? signedCell(nowValue) : '<td class="num">—</td>') : "") +
            '<td class="num">' + lost + "</td>" + '<td class="num">' + num(r.active) + " / " + num(r.passive) + "</td>" +
            '<td class="num">' + (typeof r.ratio === "number" ? Math.round(100 * r.ratio) + "%" : "—") + "</td>" +
            '<td class="num">' + num(r.taken) + "</td></tr>";
        }).join("");
        var redundant = rows.redundant[team];
        var foot = '<tr class="replay-control-redundant"><td title="The team&#39;s own area minus its players&#39; control: space two or more of them hold at once, or none alone">Redundant</td>' +
          signedCell(redundant) + '<td colspan="' + (now ? 5 : 4) + '"></td></tr>';
        return '<table class="replay-board-team replay-control-team team-' + team.slice(-1) + '">' + head +
          "<tbody>" + body + foot + "</tbody></table>";
      }).join("");
  };

  // The Control panel's "why the unknown changed" list (W21): the stored reasons at or before now, newest first.
  // Rebuilt only when what it shows changes (the same rows), so playing doesn't touch the DOM every frame.
  var REASON_WINDOW_S = 10, REASON_LIMIT = 12;

  ReplayViewer.prototype.renderReasons = function () {
    var list = this.ui.controlReasons, self = this;
    if (!list || !this.controlCache || !this.current) return;
    var value = this.controlCache.ready(this.number);
    var got = value && value.status === "ok"
      ? controlApi().reasonsAt(value.parsed.header, this.t, REASON_WINDOW_S, REASON_LIMIT) : null;
    var key = this.number + "|" + (got ? got.status + "|" + got.rows.map(function (r) { return r.side + r.t + ":" + r.slot + r.reason; }).join(",") : "none");
    if (key === this.reasonsKey) return;
    this.reasonsKey = key;
    if (!got) { list.innerHTML = '<li class="replay-feed-empty">Turn Map control on to load this round\'s reasons.</li>'; return; }
    if (got.status === "unavailable") {
      list.innerHTML = '<li class="replay-feed-empty">Not recorded for this round (it was computed before reasons were stored).</li>';
      return;
    }
    if (!got.rows.length) { list.innerHTML = '<li class="replay-feed-empty">Nothing learnt in the last 10 seconds.</li>'; return; }
    list.innerHTML = got.rows.map(function (r) {
      return '<li class="replay-feed-row" data-reason-t="' + r.t + '" tabindex="0">' +
        '<span class="replay-feed-time">' + r.t.toFixed(1) + "s</span> " +
        escapeHtml(self.groupName(r.side)) + " on " + escapeHtml(self.nameOf(r.slot).split("#")[0]) + ": " +
        escapeHtml(r.text) + "</li>";
    }).join("");
  };

  // Each alive slot's control (m²) at the current tick, from the round's stored header, or null.
  ReplayViewer.prototype.controlNow = function () {
    var value = this.controlCache && this.controlCache.ready(this.number);
    if (!value) return null;
    var tick = controlApi().tickAt(value.parsed.times, this.t), out = {};
    if (tick < 0) return null;
    (value.parsed.header.control_m2 || []).forEach(function (series, slot) {
      if (series && typeof series[tick] === "number") out[slot] = series[tick];
    });
    return out;
  };

  // ------------------------------------------------------------ the match heatmap (Stage 5)

  var HEAT_LABELS = { attack: "Attack", defense: "Defense", "team-1": "Team 1", "team-2": "Team 2" };

  ReplayViewer.prototype.bindHeatmap = function () {
    var box = this.root.querySelector("[data-replay-heatmap]");
    if (!box || !this.control || !this.options.loadHeatmap) return;
    var self = this, q = function (sel) { return box.querySelector(sel); };
    var canvas = q("[data-replay-heatmap-canvas]");
    this.heat = { box: box, view: q("[data-replay-heatmap-view]"), mode: q("[data-replay-heatmap-mode]"),
                  section: q("[data-replay-heatmap-section]"), canvas: canvas, ctx: canvas.getContext("2d"),
                  tip: q("[data-replay-heatmap-tip]"), legend: q("[data-replay-heatmap-legend]"), data: {}, shown: null };
    box.addEventListener("toggle", function () { if (box.open) self.loadHeatmap(); });
    this.heat.view.addEventListener("change", function () { self.loadHeatmap(); });
    this.heat.mode.addEventListener("change", function () { self.paintHeatmap(); });
    this.heat.section.addEventListener("change", function () { self.paintHeatmap(); });
    canvas.addEventListener("mousemove", function (e) { self.heatTip(e); });
    canvas.addEventListener("mouseleave", function () { self.heat.tip.hidden = true; });
    if (box.open) this.loadHeatmap();
  };

  ReplayViewer.prototype.loadHeatmap = function () {
    var heat = this.heat, self = this, view = heat.view.value, C = controlApi();
    if (heat.data[view]) { this.showHeatmap(view); return; }
    heat.legend.textContent = "Loading…";
    Promise.resolve(this.options.loadHeatmap(view)).then(function (body) {
      if (!body || body.status !== "ok" || !body.sections.length) {
        heat.legend.textContent = "No map control is stored for this match yet.";
        return;
      }
      var walk = C.walkCells({ walk: body.walk });
      heat.data[view] = {
        labels: body.labels, walk: walk, index: C.cellIndex(walk), used: body.rounds_used, skipped: body.rounds_skipped,
        sections: body.sections.map(function (s) {
          return { key: s.key, label: s.label, seconds: s.seconds, rounds: s.rounds,
                   x: C.base64Bytes(s.x), y: C.base64Bytes(s.y), contested: C.base64Bytes(s.contested) };
        })
      };
      if (heat.view.value === view) self.showHeatmap(view);
    }, function () { heat.legend.textContent = "The heatmap couldn't be loaded."; });
  };

  ReplayViewer.prototype.showHeatmap = function (view) {
    var heat = this.heat, data = heat.data[view], was = heat.section.value;
    heat.shown = view;
    heat.section.innerHTML = data.sections.map(function (s) {
      return '<option value="' + escapeHtml(s.key) + '">' + escapeHtml(s.label) + " (" + s.rounds + " round" +
        (s.rounds === 1 ? "" : "s") + ")</option>";
    }).join("");
    if (was && data.sections.some(function (s) { return s.key === was; })) heat.section.value = was;
    heat.mode.querySelector("[data-label-x]").textContent = HEAT_LABELS[data.labels.x] || data.labels.x;
    heat.mode.querySelector("[data-label-y]").textContent = HEAT_LABELS[data.labels.y] || data.labels.y;
    this.paintHeatmap();
  };

  ReplayViewer.prototype.heatColors = function (labels) {
    var C = controlApi(), self = this, pick = function (label) {
      var name = label === "attack" ? "--replay-attack" : label === "defense" ? "--replay-defense"
        : label === "team-1" ? "--replay-team-1" : "--replay-team-2";
      return C.hexRgb(self.css(name, "#bbbbbb"));
    };
    return { x: pick(labels.x), y: pick(labels.y) };
  };

  ReplayViewer.prototype.heatSection = function () {
    var data = this.heat && this.heat.shown && this.heat.data[this.heat.shown];
    if (!data) return null;
    var key = this.heat.section.value;
    return { data: data, section: data.sections.filter(function (s) { return s.key === key; })[0] || data.sections[0] };
  };

  ReplayViewer.prototype.paintHeatmap = function () {
    var heat = this.heat, found = this.heatSection();
    if (!found) return;
    var C = controlApi(), data = found.data, sec = found.section, mode = heat.mode.value;
    var colors = this.heatColors(data.labels);
    var img = this.controlCanvas("heat");
    img.data = img.data || img.ctx.createImageData(CONTROL_PX, CONTROL_PX);
    C.paintHeatmap(img.data.data, CONTROL_PX, data.walk, sec, mode, colors);
    img.ctx.putImageData(img.data, 0, 0);
    var ctx = heat.ctx, size = heat.canvas.width, v = this.view;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, size, size);
    ctx.setTransform.apply(ctx, viewMatrix(v, this.turns, size));
    if (this.map.complete && this.map.naturalWidth) ctx.drawImage(this.map, 0, 0, size, size);
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(img.canvas, 0, 0, size, size);
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    var name = function (label) { return HEAT_LABELS[label] || label; };
    var keys = mode === "lead" ? ["x", "y", "contested"] : [mode];
    heat.legend.innerHTML = keys.map(function (k) {
      var cls = k === "contested" ? "replay-key replay-key-heat-contested" : "replay-key";
      var style = k === "contested"
        ? ' style="--kx:rgb(' + colors.x.join(",") + ");--ky:rgb(" + colors.y.join(",") + ')"'
        : ' style="--key:rgb(' + colors[k].join(",") + ')"';
      return '<span class="' + cls + ' replay-key-heat"' + style + ">" + (k === "contested" ? "Contested" : name(data.labels[k])) + "</span>";
    }).join("") + '<span class="replay-heatmap-sample">' + (mode === "lead" ? "Colour: who held each cell longest; stronger = longer. "
      : "Stronger = a larger share of the time. ") + sec.seconds.toFixed(0) + " s over " + sec.rounds + " round" +
      (sec.rounds === 1 ? "" : "s") + (data.skipped.length ? "; " + data.skipped.length + " round(s) left out (older map geometry)" : "") + ".</span>";
    heat.canvas.setAttribute("aria-label", "Match heatmap, " + sec.label + ", " + (mode === "lead" ? "who held each part longest" : mode));
  };

  ReplayViewer.prototype.heatTip = function (e) {
    var heat = this.heat, found = this.heatSection();
    if (!found) return;
    var rect = heat.canvas.getBoundingClientRect(), scale = heat.canvas.width / rect.width, v = this.view;
    var displayX = (e.clientX - rect.left) * scale / v.k + v.ox;
    var displayY = (e.clientY - rect.top) * scale / v.k + v.oy;
    var map = unrotatePoint(displayX, displayY, heat.canvas.width, this.turns);
    var x = map.x / heat.canvas.width * controlApi().GRID;
    var y = map.y / heat.canvas.height * controlApi().GRID;
    var cell = Math.floor(y) * controlApi().GRID + Math.floor(x), k = found.data.index[cell];
    if (!(x >= 0 && y >= 0 && x < controlApi().GRID && y < controlApi().GRID) || k < 0) { heat.tip.hidden = true; return; }
    var sec = found.section, labels = found.data.labels;
    var pct = function (b) { return Math.round(100 * b / 255) + "%"; };
    var nobody = Math.max(0, 255 - sec.x[k] - sec.y[k] - sec.contested[k]);
    heat.tip.textContent = (HEAT_LABELS[labels.x] || labels.x) + " " + pct(sec.x[k]) + " · " + (HEAT_LABELS[labels.y] || labels.y) +
      " " + pct(sec.y[k]) + " · contested " + pct(sec.contested[k]) + " · nobody " + pct(nobody);
    heat.tip.hidden = false;
    var stage = heat.tip.parentNode.getBoundingClientRect();
    heat.tip.style.left = Math.max(4, Math.min(e.clientX - rect.left + 14, stage.width - heat.tip.offsetWidth - 4)) + "px";
    heat.tip.style.top = Math.max(4, e.clientY - rect.top - heat.tip.offsetHeight - 10) + "px";
  };

  function mapFeatureState(feature, t) {
    if (feature.mode === 'reducer_trace') {
      var current = { state: feature.initial || 'unknown', closure: null, modeled: false,
        pending: !feature.initial || feature.initial === 'unknown', blocks_movement: !!feature.initial_blocks_movement };
      var motion = null;
      (feature.events || []).forEach(function (event) {
        if (event.t > t) return;
        current.state = event.state; current.modeled = !!event.moving;
        current.blocks_movement = !!event.blocks_movement;
        current.pending = event.state === 'unknown';
        motion = event.motion || null;
      });
      if (feature.sliding) {
        var slide = feature.sliding;
        if (motion && motion.duration > 0 &&
            ((motion.from === slide.open_state && motion.to === slide.closed_state) ||
             (motion.from === slide.closed_state && motion.to === slide.open_state))) {
          var progress = Math.min(1, Math.max(0, (t - motion.start) / motion.duration));
          current.closure = motion.to === slide.closed_state ? progress : 1 - progress;
        } else if (current.state === slide.open_state) current.closure = 0;
        else if (current.state === slide.closed_state) current.closure = 1;
        if (current.closure !== null && Number.isFinite(slide.movement_cutoff)) {
          current.blocks_movement = current.closure > slide.movement_cutoff;
        }
      }
      if (feature.movement_geometry === 'rotating_panel') {
        current.movement_geometry = feature.movement_geometry;
        current.blocks_movement = null;
      }
      return current;
    }
    var state = feature.initial || "unknown", began = null, terminal = state === "broken";
    var reversedMotion = false, duration = feature.closing_s;
    var usableDuration = Number.isFinite(duration) && duration > 0;
    function motionClosure(at) {
      if (began === null || !usableDuration || at - began > duration + .25) return null;
      var progress = Math.min(1, Math.max(0, (at - began) / duration));
      return state === "opening" ? 1 - progress : progress;
    }
    (feature.events || []).forEach(function (event) {
      if (event.t > t || terminal) return;
      if ((state === "opening" && event.state === "closing") || (state === "closing" && event.state === "opening")) {
        // Done on the source's 6-decimal clock (ascent_features._motion_done): 8.008 - 3.008 is 4.999999999999999.
        var elapsed = began === null ? NaN : Math.round((event.t - began) * 1e6) / 1e6;
        if (!(usableDuration && elapsed >= duration && elapsed <= duration + .25)) reversedMotion = true;
      }
      if (event.state === "open" || event.state === "closed" || event.state === "broken") reversedMotion = false;
      state = event.state; terminal = state === "broken";
      began = state === "closing" || state === "opening" ? event.t : null;
    });
    var closure = state === "open" ? 0 : state === "closed" ? 1 : null;
    var modeled = state === "closing" || state === "opening";
    if (modeled && !reversedMotion) closure = motionClosure(t);
    return { state: state, closure: closure, modeled: modeled, pending: reversedMotion || state === "unknown" || (modeled && closure === null) };
  }

  ReplayViewer.prototype.mapFeatureName = function (feature) {
    var names = this.options && this.options.control && this.options.control.feature_names || {};
    var name = names[feature.key];
    return typeof name === "string" && name.trim() ? name : feature.name || feature.key;
  };

  ReplayViewer.prototype.renderMapFeatureEvents = function () {
    if (this._offscreen) return;
    var panel = this.ui && this.ui.featuresEvents, data = this.current.blob.map_features, rows = [], self = this;
    var computed = this.controlCache && this.controlCache.ready(this.number);
    var applied = computed && computed.status === 'ok' && computed.parsed.header.map_features;
    if (applied && applied.features) data = {v: 1, status: 'decoded', features: applied.features};
    if (!panel) return;
    if (!data || data.v !== 1 || data.status === "unavailable") {
      panel.innerHTML = '<li class="replay-feed-empty">This replay needs to be parsed again with map-message capture enabled.</li>'; return;
    }
    (data.features || []).forEach(function (feature) {
      (feature.events || []).forEach(function (event) { rows.push({ name: self.mapFeatureName(feature), event: event }); });
    });
    rows.sort(function (a, b) { return a.event.t - b.event.t; });
    panel.innerHTML = rows.length ? rows.map(function (row) {
      return '<li class="replay-feed-row" data-seek-t="' + row.event.t + '" tabindex="0"><span class="replay-feed-t">' + row.event.t.toFixed(3) + 's</span> ' + escapeHtml(row.name) + ' · ' + escapeHtml(row.event.state) + '</li>';
    }).join("") : '<li class="replay-feed-empty">No captured transitions in this round.</li>';
  };

  ReplayViewer.prototype.drawMapFeatures = function (ctx, scale, radius, hits) {
    var data = this.current.blob.map_features, panel = !this._offscreen && this.ui.featuresState, self = this;
    var computed = this.controlCache && this.controlCache.ready(this.number);
    var applied = computed && computed.status === 'ok' && computed.parsed.header.map_features;
    if (applied && applied.features) data = {v: 1, status: 'decoded', features: applied.features};
    if (!this._offscreen && this._featureApplied !== applied) {
      this._featureApplied = applied;
      this.renderMapFeatureEvents();
    }
    var appliedNames = applied && (data && data.features || []).filter(function (feature) { return applied.keys.indexOf(feature.key) >= 0; }).map(function (feature) { return self.mapFeatureName(feature); });
    var calculation = applied ? 'includes ' + (appliedNames.join(', ') || 'tagged map features') : data && data.calculation || 'pending geometry';
    if (!this._offscreen && this.ui.featuresStatus) this.ui.featuresStatus.textContent = !data || data.v !== 1 || data.status === "unavailable" ? "Map states unavailable in this stored replay." :
      (data.status === "decoded" ? "Replay states recovered. " : "Replay evidence is incomplete. ") + "Control: " + calculation + ".";
    var stateRows = [], t = this.t;
    if (data && data.v === 1 && data.status !== "unavailable") (data.features || []).forEach(function (feature) {
      var sampled = mapFeatureState(feature, t), state = sampled.state;
      var detail = state + (sampled.modeled && sampled.closure !== null ? " · " + Math.round(100 * sampled.closure) + "% closed (model)" : "") + (sampled.pending ? " · unresolved" : "");
      if (sampled.movement_geometry) detail += ' · movement follows rotating panel';
      else if (feature.mode === 'reducer_trace') detail += sampled.blocks_movement ? ' · passage blocked' : ' · passage clear';
      var name = self.mapFeatureName(feature);
      stateRows.push('<p><strong>' + escapeHtml(name) + '</strong>: ' + escapeHtml(detail) + '</p>');
      if (!self.layers.features || !feature.uv) return;
      var x = feature.uv[0] * scale, y = feature.uv[1] * scale;
      var emphasized = state === "closing" || state === "opening" || state === "closed" || state === "broken" || sampled.blocks_movement;
      var color = state === "broken" ? "#ff4d5f" : state === "open" ? "#7dd3a8" : state === "unknown" ? "#aaa" : "#ffe54f";
      if (feature.mode === 'reducer_trace' && !sampled.movement_geometry && !sampled.blocks_movement && !sampled.pending && state !== 'broken') color = '#7dd3a8';
      var width = Math.max(emphasized ? 3 : 2, radius / (emphasized ? 4 : 5));
      ctx.save(); ctx.globalAlpha = 1; ctx.lineJoin = "round";
      ctx.setLineDash(state === "open" || state === "unknown" ? [radius / 3, radius / 4] : []);
      if (emphasized) {
        ctx.fillStyle = "rgba(8, 10, 18, 0.8)";
        ctx.fillRect(x - radius * .7, y - radius * .25, radius * 1.4, radius * .5);
      }
      ctx.beginPath(); ctx.rect(x - radius * .7, y - radius * .25, radius * 1.4, radius * .5);
      if (state === "broken") {
        ctx.moveTo(x-radius*.5,y-radius*.4); ctx.lineTo(x+radius*.5,y+radius*.4);
        ctx.moveTo(x+radius*.5,y-radius*.4); ctx.lineTo(x-radius*.5,y+radius*.4);
      }
      ctx.strokeStyle = "rgba(8, 10, 18, 0.95)"; ctx.lineWidth = width + 3; ctx.stroke();
      ctx.strokeStyle = color; ctx.lineWidth = width; ctx.stroke();
      ctx.restore(); hits.push({ x: x, y: y, r: radius, text: name + " · " + detail + " · approximate map marker" });
    });
    var html = stateRows.join("");
    if (panel && panel.innerHTML !== html) panel.innerHTML = html;
  };

  // Shared portrait and facing cone, in whichever coordinate frame the caller has selected.
  ReplayViewer.prototype.drawPlayerMarker = function (ctx, p, x, y, r, yaw, cone, dim) {
    var color = this.slotColor(p.slot, p.side), rad = yaw * Math.PI / 180;
    ctx.fillStyle = color;
    if (cone) {
      ctx.globalAlpha = 0.35 * dim;
      ctx.beginPath(); ctx.moveTo(x, y); ctx.arc(x, y, r * 2.4, rad - 0.4, rad + 0.4); ctx.closePath(); ctx.fill();
    }
    ctx.globalAlpha = dim;
    ctx.beginPath(); ctx.arc(x, y, r, 0, 2 * Math.PI); ctx.fill();
    var img = this.icon(p.agent);
    if (img) {
      ctx.save();
      ctx.beginPath(); ctx.arc(x, y, r * 0.86, 0, 2 * Math.PI); ctx.clip();
      ctx.drawImage(img, x - r * 0.86, y - r * 0.86, r * 1.72, r * 1.72);
      ctx.restore();
    } else {
      ctx.fillStyle = "#ffffff";
      ctx.font = "600 " + Math.round(r * 0.95) + "px system-ui, sans-serif";
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.fillText(p.agent.slice(0, 2), x, y);
    }
  };

  ReplayViewer.prototype.drawArena = function (ctx, t, hits) {
    var arena = this.current.arena;
    if (!arena) return;
    var spans = [];
    Object.keys(arena).forEach(function (slot) {
      arena[slot].forEach(function (seg) {
        if (seg.length) spans.push({slot: slot, seg: seg, t0: seg[0].t, t1: seg[seg.length - 1].t});
      });
    });
    // Overlapping segments belong to one duel, including the survivor's longer return delay.
    spans.sort(function (a, b) { return a.t0 - b.t0; });
    var duels = [];
    spans.forEach(function (span) {
      var d = duels[duels.length - 1];
      if (!d || span.t0 > d.t1) duels.push({t0: span.t0, t1: span.t1, spans: [span]});
      else { d.t1 = Math.max(d.t1, span.t1); d.spans.push(span); }
    });
    // The inset closes when the survivor is back on the map and can move (the owner: "as soon as iso can move
    // back in the real game"): the duel's last arena sample, with no grace after it. A dead duellist's track
    // ends at the death, so the survivor's return delay is shown with the kill's cross.
    var duel = null;
    duels.forEach(function (d) { if (d.t0 <= t && t < d.t1) duel = d; });
    if (!duel) return;
    var room = this.options.arenaRoom && this.options.arenaRoom.centre ? this.options.arenaRoom : ARENA_ROOM;
    if (!this.arenaBox) this.arenaBox = placeInset(this.mapAlpha, 256,
      Object.assign({size: this.canvas.width}, this.view), room.size_m[0] / room.size_m[1]);
    var box = this.arenaBox, self = this, blob = this.current.blob;
    var r = Math.min(box.w, box.h) / 12;
    // Every room element uses exactly this frame. The panel clip contains glyphs at its edges.
    function point(x, y) {
      return arenaPoint(x, y, box, room);
    }
    var kills = (blob.kills || []).filter(function (k) {
      return k.t >= duel.t0 && k.t <= duel.t1 && k.t <= t && typeof k.ax === "number" && typeof k.ay === "number" &&
        duel.spans.some(function (s) { return s.slot === String(k.victim); });
    });
    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.globalAlpha = 1;
    ctx.beginPath(); ctx.rect(box.x, box.y, box.w, box.h); ctx.clip();
    ctx.fillStyle = box.over_map ? "#101118" : "rgba(16,17,24,0.94)";
    ctx.fillRect(box.x, box.y, box.w, box.h);
    ctx.strokeStyle = "#8b8c96"; ctx.lineWidth = 1.5;
    if (Array.isArray(room.outline) && room.outline.length) {
      ctx.beginPath();
      room.outline.forEach(function (xy, i) {
        var p = point(room.centre[0] + xy[0] * 10, room.centre[1] + xy[1] * 10);
        if (i) ctx.lineTo(p.x, p.y); else ctx.moveTo(p.x, p.y);
      });
      ctx.closePath(); ctx.stroke();
    }
    Object.keys(room.starts).forEach(function (key) {
      var xy = room.starts[key], p = point(xy[0], xy[1]);
      ctx.beginPath(); ctx.arc(p.x, p.y, r / 3, 0, Math.PI * 2); ctx.stroke();
    });
    // One position per slot: a current span, otherwise the most recently ended span.
    var selected = {};
    duel.spans.forEach(function (span) {
      if (t < span.t0) return;
      var previous = selected[span.slot];
      if (!previous || span.t1 >= t || (previous.t1 < t && span.t1 > previous.t1)) selected[span.slot] = span;
    });
    Object.keys(selected).forEach(function (slot) {
      var span = selected[slot];
      if (kills.some(function (k) { return String(k.victim) === span.slot; })) return;
      var player = blob.players.filter(function (p) { return String(p.slot) === span.slot; })[0];
      if (!player || !aliveAt(blob.alive[span.slot], t, blob.t_end)) return;
      var seg = span.seg, at = seg[seg.length - 1];
      for (var i = 1; i < seg.length; i++) {
        if (seg[i].t >= t) {
          var a = seg[i - 1], b = seg[i], f = Math.max(0, (t - a.t) / (b.t - a.t));
          at = {x: a.x + (b.x - a.x) * f, y: a.y + (b.y - a.y) * f, yaw: lerpYaw(a.yaw, b.yaw, f)};
          break;
        }
      }
      var p = point(at.x, at.y), rad = at.yaw * Math.PI / 180;
      var c = arenaPoint(room.centre[0], room.centre[1], box, room);
      var d = arenaPoint(room.centre[0] + Math.cos(rad) * 10, room.centre[1] + Math.sin(rad) * 10, box, room);
      var yaw = Math.atan2(d.y - c.y, d.x - c.x) * 180 / Math.PI;
      self.drawPlayerMarker(ctx, player, p.x, p.y, r, yaw, self.layers.cones, 1);
      hits.push({x: p.x / self.view.k + self.view.ox, y: p.y / self.view.k + self.view.oy,
        r: r / self.view.k, slot: player.slot, text: self.nameOf(player.slot) + " · in Iso's duel"});
    });
    kills.forEach(function (k) {
      var p = point(k.ax, k.ay);
      ctx.strokeStyle = "rgba(230,230,230,0.85)"; ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(p.x - r * 0.6, p.y - r * 0.6); ctx.lineTo(p.x + r * 0.6, p.y + r * 0.6);
      ctx.moveTo(p.x + r * 0.6, p.y - r * 0.6); ctx.lineTo(p.x - r * 0.6, p.y + r * 0.6); ctx.stroke();
    });
    ctx.restore();
  };

  ReplayViewer.prototype.paint = function (ctx, t, opts) {
    var size = 1024, s = size / UV, view = this.view;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, size, size);
    ctx.setTransform.apply(ctx, viewMatrix(view, this.turns, size));
    if (this.map.complete && this.map.naturalWidth) ctx.drawImage(this.mapDark || this.map, 0, 0, size, size);
    if (!this.current) {
      if (this.outlines) ctx.drawImage(this.outlines, 0, 0, size, size);
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      return;
    }
    var blob = this.current.blob, tracks = this.current.tracks, self = this;
    var r = size / 48 / Math.sqrt(view.k);   // zoomed marks grow, but only by the square root
    var hits = [];

    this.drawControl(ctx, size, hits);   // map control: under everything else
    this.drawAreas(ctx, size);          // named walk cells, under utility and players
    this.drawGaps(ctx, size, hits);      // timing gaps: over control, under utility and players
    // Walls and boxes outlined over control, areas and gaps, so a box never vanishes under a team's colour.
    if (this.outlines) ctx.drawImage(this.outlines, 0, 0, size, size);

    if (this.layers.abilities) {
      this.drawAbilities(ctx, s, r, hits);
      this.drawThrows(ctx, s, r);
      this.drawUtil(ctx, s, r, hits);
    }
    if (this.layers.projectiles) this.drawProjectiles(ctx, s, r, hits);
    if (this.layers.tracers) this.drawTracers(ctx, s, r);
    this.drawMapFeatures(ctx, s, r, hits);  // feature markers stay readable above smoke and utility

    // The spike's one state at t (planted from its Bomb row, else player_state's proven transitions).
    if (!this.current.state) this.current.state = indexRoundState(blob, this.current.extras.abilities);
    var index = this.current.state;
    var spike = spikeStateAt(index, t);
    this.drawOrbs(ctx, s, r, hits, index);
    this.drawSpikeGround(ctx, s, r, hits, spike);   // planted or placed on the ground: under the players

    blob.kills.forEach(function (k) {
      if (k.t > t || k.u === null) return;
      // A death in Iso's duel arena is marked where the victim was taken from, not off the map.
      var taken = mapPlaceAt(tracks[String(k.victim)], k.t);
      var place = taken && taken.arena ? taken : k;
      var x = place.u * s, y = place.v * s, age = t - k.t;
      if (age <= KILL_LINE_S && k.killer !== k.victim) {
        var from = mapPlaceAt(tracks[String(k.killer)], k.t);
        if (from) {
          ctx.save();
          ctx.globalAlpha = 1 - age / KILL_LINE_S;
          ctx.strokeStyle = self.slotColor(k.killer);
          ctx.lineWidth = Math.max(2, r / 4);
          ctx.beginPath(); ctx.moveTo(from.u * s, from.v * s); ctx.lineTo(x, y); ctx.stroke();
          ctx.restore();
        }
      }
      ctx.strokeStyle = "rgba(230, 230, 230, 0.85)";
      ctx.lineWidth = Math.max(2, r / 5);
      ctx.beginPath();
      ctx.moveTo(x - r * 0.6, y - r * 0.6); ctx.lineTo(x + r * 0.6, y + r * 0.6);
      ctx.moveTo(x + r * 0.6, y - r * 0.6); ctx.lineTo(x - r * 0.6, y + r * 0.6);
      ctx.stroke();
      var gain = typeof k.gain === "number" ? " (" + signed(k.gain) + " / " + signed(-k.loss) + " Impact)" : "";
      hits.push({ x: x, y: y, r: r, text: self.nameOf(k.killer) + " killed " + self.nameOf(k.victim) +
        (k.weapon ? " with " + k.weapon : "") + " at " + k.t.toFixed(1) + " s" + gain });
    });

    var marks = [], smokes;   // smokes: the smokes up now, read once on the first aim line
    // In a team's picture (R3.3) the true enemy dots are dimmed: that team didn't see them all.
    var knowing = this.layers.control && this.controlCache ? this.knowingGroup(this.controlCache.ready(this.number)) : null;
    blob.players.forEach(function (p) {
      var slot = String(p.slot);
      var at = mapPlaceAt(tracks[slot], t);    // in Iso's duel: where the duel took them from
      if (!at) return;
      var life = aliveAt(blob.alive[slot], t, blob.t_end);
      var x = at.u * s, y = at.v * s, color = self.slotColor(p.slot, p.side);
      var dim = knowing && p.side !== knowing ? 0.35 : 1;
      ctx.globalAlpha = dim;
      ctx.fillStyle = color;
      ctx.strokeStyle = color;
      ctx.lineWidth = Math.max(2, r / 5);
      if (!(life && (at.live || at.arena))) {
        ctx.beginPath(); ctx.arc(x, y, r, 0, 2 * Math.PI); ctx.stroke();
        return;
      }
      var rad = at.yaw * Math.PI / 180;
      if (self.layers.cones && !at.arena) {
        ctx.globalAlpha = 0.35 * dim;
        ctx.beginPath(); ctx.moveTo(x, y); ctx.arc(x, y, r * 2.4, rad - 0.4, rad + 0.4); ctx.closePath(); ctx.fill();
        ctx.globalAlpha = dim;
      }
      if (self.layers.aim && !at.arena) {
        var cos = Math.cos(rad), sin = Math.sin(rad), sight = self.sight;
        var end = sight ? tracerEnd(sight.mask, sight.size, at.u, at.v, at.u + cos * 20000, at.v + sin * 20000) : null;
        // Uv length: to the sight wall, or three cone radii without a mask; a smoke on the way stops it sooner.
        var reach = end ? Math.hypot(end.u - at.u, end.v - at.v) : r * 2.4 * 3 / s;
        if (smokes === undefined) smokes = self.smokesAt(t);
        var cut = smokeCut(smokes, at.u, at.v, cos, sin);
        if (cut !== null && cut < reach) reach = cut;
        ctx.save();
        ctx.globalAlpha = 0.8 * dim;
        ctx.lineWidth = Math.max(1, r / 10);
        ctx.beginPath(); ctx.moveTo(x, y);
        ctx.lineTo(x + cos * reach * s, y + sin * reach * s);
        ctx.stroke();
        ctx.restore();
      }
      ctx.beginPath(); ctx.arc(x, y, r, 0, 2 * Math.PI); ctx.fill();
      var img = self.icon(p.agent);
      self.upright(ctx, x, y, function (x, y) {
        if (img) {
          ctx.save();
          ctx.beginPath(); ctx.arc(x, y, r * 0.86, 0, 2 * Math.PI); ctx.clip();
          ctx.drawImage(img, x - r * 0.86, y - r * 0.86, r * 1.72, r * 1.72);
          ctx.restore();
        } else {
          ctx.fillStyle = "#ffffff";
          ctx.font = "600 " + Math.round(r * 0.95) + "px system-ui, sans-serif";
          ctx.textAlign = "center"; ctx.textBaseline = "middle";
          ctx.fillText(p.agent.slice(0, 2), x, y);
        }
      });
      if (at.arena) {
        ctx.save();
        ctx.strokeStyle = color; ctx.setLineDash([r / 3, r / 4]); ctx.lineDashOffset = -t * r;
        ctx.beginPath(); ctx.arc(x, y, r * 1.5, 0, 2 * Math.PI); ctx.stroke();
        var badge = self.abilityIcon("Iso", "Kill Contract");
        self.drawBadge(ctx, x + r * 1.1, y - r * 1.1, r * 0.5, color, badge, dim);
        ctx.restore();
        hits.push({x: x, y: y, r: r * 1.5, slot: p.slot, text: self.nameOf(p.slot) + " · in Iso's duel"});
        return;
      }
      if (life.flags.length) {
        // An unobserved or uncertain life: a dashed ring says the evidence is incomplete.
        ctx.save();
        ctx.setLineDash([r / 3, r / 4]);
        ctx.strokeStyle = "#ffffff";
        ctx.beginPath(); ctx.arc(x, y, r * 1.35, 0, 2 * Math.PI); ctx.stroke();
        ctx.restore();
      }
      if (self.highlight === p.slot) {
        ctx.save();
        ctx.strokeStyle = "#ffffff"; ctx.lineWidth = Math.max(2.5, r / 4);
        ctx.beginPath(); ctx.arc(x, y, r * 1.6, 0, 2 * Math.PI); ctx.stroke();
        ctx.restore();
      }
      var health = healthAt(index, p.slot, t), conditions = playerConditionsAt(index, p.slot, t);
      var currentLife = lifeIndexAt(index, p.slot, t);
      var overheal = overhealAt(index, p.slot, t, currentLife), decay = decayAt(index, p.slot, t, currentLife);
      marks.push({ slot: p.slot, x: x, y: y, dim: dim, health: health, overheal: overheal, decay: decay,
                   conditions: conditions });
      var about = [];
      if (healthShown(health, overheal, decay)) about.push((health.state === "undamaged" ? "healthy" :
        health.state === "known" ? healthWord(health.pct) : "health unknown") + healthEffectsText(overheal, decay));
      if (conditions.length) about.push(chipOrder(conditions).map(function (c) { return c.c; }).join(", "));
      if (spike.slot === p.slot && spike.state === "carried") about.push("carrying the spike");
      if (spike.slot === p.slot && spike.state === "planting") about.push("planting the spike");
      hits.push({ x: x, y: y, r: r * 1.2, slot: p.slot, text: self.nameOf(p.slot) + " · " + p.agent +
        (life.flags.length ? " · " + life.flags.join(", ") : "") + (about.length ? " · " + about.join(" · ") : "") +
        (self.control ? " · click to show their control" : "") });
    });
    ctx.globalAlpha = 1;

    if (this.layers.abilities) {
      this.drawReveals(ctx, s, r, hits);
      this.drawCarried(ctx, s, r, hits);
    }

    // The player annotations last, over the circles, whatever the abilities toggle says: condition chips, the
    // carrier's badge, then the health/name blocks on dark plates so they read over any part of the map.
    var layout = [];
    var annotationStart = hits.length;
    if (this.turns) {
      marks.forEach(function (m) {
        var point = rotatePoint(m.x, m.y, size, self.turns);
        m.x = point.x; m.y = point.y;
      });
      ctx.setTransform(view.k, 0, 0, view.k, -view.ox * view.k, -view.oy * view.k);
    }
    this.drawStatuses(ctx, s, r, hits, marks, layout);
    this.drawPlantRing(ctx, r, marks, spike);
    this.drawCarrier(ctx, r, hits, marks, layout, spike);
    this.drawBlocks(ctx, r, hits, marks, layout, opts);
    if (this.turns) {
      for (var hi = annotationStart; hi < hits.length; hi++) hits[hi].disp = true;
      ctx.setTransform.apply(ctx, viewMatrix(view, this.turns, size));
    }
    this.drawArena(ctx, t, hits);

    ctx.setTransform(1, 0, 0, 1, 0, 0);
    return {hits: hits, layout: layout, spike: spike, snap: this.snapshot(t)};
  };

  ReplayViewer.prototype.draw = function () {
    var frame = this.paint(this.ctx, this.t, null);
    if (!frame) return;
    this.hits = frame.hits;
    this.layout = frame.layout;
    if (this._offscreen) return;
    this.ui.state.textContent = frame.snap.live + " players on the map" + this.spikeText(frame.spike);
    this.canvas.setAttribute("aria-label", "Minimap, round " + this.current.blob.round + " at " + this.t.toFixed(1) + " s: " +
      frame.snap.live + " players shown");
    if (this.hover) this.showTip(this.hover);
  };

  // Sub-draws read the viewer's time and settings. Restore even when a sub-draw throws;
  // the export's control rasters must never overwrite the live viewer's warm buffers.
  ReplayViewer.prototype.drawAt = function (t, ctx, opts) {
    opts = opts || {};
    var self = this, saved = {}, fields = ["t", "nameOf", "controlPaint", "controlImages", "controlShares", "_offscreen"];
    fields.forEach(function (key) {
      saved[key] = {own: Object.prototype.hasOwnProperty.call(self, key), value: self[key]};
    });
    var control = this.layers.control, names = this.layers.names;
    var store = this._clipControl || (this._clipControl = {controlImages: {}, controlPaint: null, controlShares: null});
    try {
      this.t = t;
      this._offscreen = true;
      ["controlImages", "controlPaint", "controlShares"].forEach(function (key) { self[key] = store[key]; });
      if (opts.control !== undefined) this.layers.control = opts.control;
      if (opts.names !== undefined) this.layers.names = opts.names;
      if (opts.nameOf !== undefined) this.nameOf = opts.nameOf;
      this.paint(ctx, t, opts);
    } finally {
      ["controlImages", "controlPaint", "controlShares"].forEach(function (key) { store[key] = self[key]; });
      this.layers.control = control;
      this.layers.names = names;
      fields.forEach(function (key) {
        if (saved[key].own) self[key] = saved[key].value;
        else delete self[key];
      });
    }
  };

  // The spike's state for the replay's state text (" · spike carried by …"), or "" when it isn't known.
  ReplayViewer.prototype.spikeText = function (spike) {
    var who = spike.slot === null ? "" : " by " + this.nameOf(spike.slot);
    if (spike.state === "carried") return " · spike carried" + who;
    if (spike.state === "planting") return " · spike being planted" + who;
    if (spike.state === "dropped") return " · spike dropped" + (spike.u === null ? ", position unknown" : "");
    if (spike.state === "planted" || spike.state === "defused" || spike.state === "detonated") {
      return " · spike " + spike.state;
    }
    return "";
  };

  ReplayViewer.prototype.onHover = function (e) {
    var rect = this.canvas.getBoundingClientRect();
    var scale = this.canvas.width / rect.width;
    var v = this.view;
    this.hover = { x: (e.clientX - rect.left) * scale / v.k + v.ox, y: (e.clientY - rect.top) * scale / v.k + v.oy,
                   px: e.clientX - rect.left, py: e.clientY - rect.top };
    var map = unrotatePoint(this.hover.x, this.hover.y, this.canvas.width, this.turns);
    this.hover.mx = map.x; this.hover.my = map.y;
    this.showTip(this.hover);
  };

  // Hits stay in the map frame unless `disp` marks a display-frame annotation.
  function hitHolds(h, x, y, mx, my) {
    if (!h.disp) { x = mx; y = my; }
    if (h.box) return x >= h.box.x && x <= h.box.x + h.box.w && y >= h.box.y && y <= h.box.y + h.box.h;
    if (h.seg) {
      var a = h.seg[0], b = h.seg[1], dx = b[0] - a[0], dy = b[1] - a[1];
      var len2 = dx * dx + dy * dy;
      var f = len2 ? Math.min(1, Math.max(0, ((x - a[0]) * dx + (y - a[1]) * dy) / len2)) : 0;
      return Math.hypot(x - a[0] - f * dx, y - a[1] - f * dy) <= h.r;
    }
    return Math.hypot(h.x - x, h.y - y) <= h.r;
  }

  // The tooltip names the smallest mark under the pointer (a player over a smoke wins).
  ReplayViewer.prototype.showTip = function (hover) {
    var tip = this.ui.tip;
    if (!tip) return;
    var map = typeof hover.mx === "number" && typeof hover.my === "number"
      ? { x: hover.mx, y: hover.my } : unrotatePoint(hover.x, hover.y, this.canvas.width, this.turns);
    var best = null;
    (this.hits || []).forEach(function (h) {
      if (hitHolds(h, hover.x, hover.y, map.x, map.y) && (!best || (best.area && !h.area) || (best.area === h.area && h.r < best.r))) best = h;
    });
    if (!best) { this.hideTip(); return; }
    tip.textContent = best.text;
    tip.hidden = false;
    var stage = tip.parentNode.getBoundingClientRect();
    var left = Math.min(hover.px + 14, stage.width - tip.offsetWidth - 4);
    tip.style.left = Math.max(4, left) + "px";
    tip.style.top = Math.max(4, hover.py - tip.offsetHeight - 10) + "px";
  };

  ReplayViewer.prototype.hideTip = function () {
    if (this.ui.tip) this.ui.tip.hidden = true;
  };

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function momentLink(uuid, round, tIn, tOut) {
    return "/replays/" + uuid + "?round=" + round + "&t=" + tIn.toFixed(2) +
      (tOut == null ? "" : "&until=" + tOut.toFixed(2));
  }

  var api = {
    clipViewer: clipViewer, prepareRound: prepareRound, momentLink: momentLink,
    ABILITY_STYLES: ABILITY_STYLES, PROJECTILE_STYLES: PROJECTILE_STYLES,
    UTIL_ABILITY_COLORS: UTIL_ABILITY_COLORS, CONTROL_PALETTES: CONTROL_PALETTES, UV: UV,
    rotatePoint: rotatePoint, unrotatePoint: unrotatePoint, rotateYaw: rotateYaw, viewMatrix: viewMatrix,
    UTIL_LOOKS: UTIL_LOOKS, utilLookOf: utilLookOf,
    withAlpha: withAlpha, lighten: lighten, capsuleEnds: capsuleEnds,
    utilColorOf: utilColorOf, sideColorOf: sideColorOf, UTIL_AGENT_COLORS: UTIL_AGENT_COLORS,
    decodeArena: decodeArena, placeInset: placeInset, arenaPoint: arenaPoint, ARENA_ROOM: ARENA_ROOM,
    decodeAreaCells: decodeAreaCells, areaLabelPoints: areaLabelPoints, zAt: zAt, bandName: bandName,
    decodeSegment: decodeSegment, decodeRound: decodeRound, trackAt: trackAt, aliveAt: aliveAt,
    lerpYaw: lerpYaw, ReplayViewer: ReplayViewer, SUPPORTED_VERSIONS: SUPPORTED_VERSIONS,
    darkenMap: darkenMap, outlinePixels: outlinePixels, viewPreset: viewPreset, OUTLINE_RGB: OUTLINE_RGB,
    abilityStyle: abilityStyle, lineEnds: lineEnds, boxCorners: boxCorners, traceWalls: traceWalls, abilitiesAt: abilitiesAt, abilityAlpha: abilityAlpha, timeLeft: timeLeft, closeOf: closeOf, signed: signed, tallyAt: tallyAt, aliveCountAt: aliveCountAt, stateAt: stateAt,
    runLeft: runLeft, yawAt: yawAt, deviceOffAt: deviceOffAt, carriedAt: carriedAt, CLOVE_ULT_S: CLOVE_ULT_S,
    utilAbility: utilAbility, pathAt: pathAt, extrasFromUtil: extrasFromUtil, castUtil: castUtil,
    impactAt: impactAt, nextKillTime: nextKillTime, prevKillTime: prevKillTime, spikeAt: spikeAt, wallUp: wallUp, revealsAt: revealsAt,
    popTimes: popTimes, popUntil: popUntil, popTimesTimed: popTimesTimed, fragmentZones: fragmentZones,
    statusesAt: statusesAt, statusStyle: statusStyle, utilDownAt: utilDownAt,
    utilSuppressedAt: utilSuppressedAt, normalizeConditions: normalizeConditions, CONDITION_POLICY: CONDITION_POLICY,
    PLAYER_STATE: PLAYER_STATE, validatePlayerState: validatePlayerState, indexRoundState: indexRoundState,
    lifeIndexAt: lifeIndexAt, vitalsAt: vitalsAt, damagedBy: damagedBy, playerSpikeAt: playerSpikeAt,
    overhealAt: overhealAt, decayAt: decayAt,
    healthPct: healthPct, healthAt: healthAt, healthShown: healthShown, hudVitals: hudVitals, armorBadge: armorBadge, gunAt: gunAt, heldAbilityLabel: heldAbilityLabel, gunHtml: gunHtml, inArenaAt: inArenaAt, mapPlaceAt: mapPlaceAt, possessingAt: possessingAt,
    utilInArenaAt: utilInArenaAt, abilitySlots: abilitySlots, abilityUses: abilityUses, ultAt: ultAt, orbsAt: orbsAt, ULT_COST: ULT_COST, spikeStateAt: spikeStateAt, playerConditionsAt: playerConditionsAt,
    controlRows: controlRows, withSiteData: withSiteData,
    isEditable: isEditable, spaceToggles: spaceToggles, actsOnSpace: actsOnSpace,
    projectileStyle: projectileStyle, projectileAt: projectileAt, throwShownAsProjectile: throwShownAsProjectile,
    meshArmsAt: meshArmsAt, sageSegmentsAt: sageSegmentsAt, shearAt: shearAt, LAYERS: LAYERS,
    tracerEnd: tracerEnd, smokeCut: smokeCut, START_SKIP_PX: START_SKIP_PX,
    mapFeatureState: mapFeatureState
  };
  global.Replay = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
