"""
BRO Ranking Bot
---------------
Commands (admin only unless noted):
  !signup              — Sign up for this weekend's 1v1 draw (anyone)
  !signout             — Remove yourself from the draw (anyone)
  !signups             — List current signups (anyone)
  !draw                — Run the seeded 1v1 draw and post matchups
  !result @winner @loser — Record a 1v1 match result
  !register_team <name> @p1 @p2 @p3 @p4 — Register a 4v4 team
  !teams               — List registered 4v4 teams (anyone)
  !draw4v4             — Run the seeded 4v4 draw
  !result4v4 <winning_team> <losing_team> — Record a 4v4 result
  !points [@user]      — Check points (anyone)
  !leaderboard         — Top 15 (anyone)
  !resetweek           — Clear signups + opponent history for new week
  !resetseason         — End season: halve all points, clear history
  !addpoints @user N   — Manually adjust points (admin)
"""

import discord
from discord.ext import commands
import json, os, math, random
from datetime import datetime

# ── Config ────────────────────────────────────────────────────────────────────
TOKEN        = os.environ.get("DISCORD_TOKEN", "YOUR_BOT_TOKEN_HERE")
ADMIN_ROLE   = "Admin"          # Discord role name that can run admin commands
DATA_FILE    = "data.json"      # Persistent storage

# Tier boundaries
TIER_ELITE    = 1000
TIER_OVERLORD = 2000

# Point formula constants
WIN_DECAY  = 1500   # slower decay → wins stay meaningful at high rank
LOSS_DECAY = 900    # faster decay → losses get painful quickly

# Seeded draw probabilities
SAME_TIER_PROB = 0.70   # 70% chance of same-tier pairing

# Max times two players can be matched per week
MAX_WEEKLY_REMATCHES = 2

# ── Intents ───────────────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

# ── Data helpers ──────────────────────────────────────────────────────────────
def load() -> dict:
    if not os.path.exists(DATA_FILE):
        return {"players": {}, "teams": {}, "signups_1v1": [], "signups_4v4": [], "week_matchups": {}}
    with open(DATA_FILE) as f:
        return json.load(f)

def save(data: dict):
    with open(DATA_FILE, "w") as f:
        json.dump(data, f, indent=2)

def default_player(user_id: str, name: str) -> dict:
    return {
        "id": user_id,
        "name": name,
        "points": 0,
        "matches_played": 0,
        "wins": 0,
        "losses": 0,
        "week_opponents": {}   # {opponent_id: count} resets each week
    }

def get_player(data: dict, user: discord.Member) -> dict:
    uid = str(user.id)
    if uid not in data["players"]:
        data["players"][uid] = default_player(uid, user.display_name)
    data["players"][uid]["name"] = user.display_name   # keep name fresh
    return data["players"][uid]

# ── Point formula ─────────────────────────────────────────────────────────────
def base_win(points: int) -> int:
    return max(1, round(50 * math.exp(-points / WIN_DECAY)))

def base_loss(points: int) -> int:
    return max(1, round(50 * (1 - math.exp(-points / LOSS_DECAY))))

def get_tier(points: int) -> str:
    if points >= TIER_OVERLORD: return "OVERLORD"
    if points >= TIER_ELITE:    return "ELITE"
    return "CHALLENGER"

def cross_tier_multiplier(winner_tier: str, loser_tier: str) -> tuple[float, float]:
    """Returns (winner_mult, loser_mult)"""
    tiers = {"CHALLENGER": 0, "ELITE": 1, "OVERLORD": 2}
    w, l = tiers[winner_tier], tiers[loser_tier]
    diff = l - w   # positive = underdog won
    if diff == 0:   return 1.0, 1.0          # same tier
    if diff == 2:   return 2.0, 2.0          # Chall beats Overlord (biggest upset)
    if diff == 1:   return 1.5, 1.5          # one-tier upset
    if diff == -1:                            # favourite beats underdog by one tier
        if winner_tier == "ELITE":   return 0.7, 0.6   # Elite beats Chall
        if winner_tier == "OVERLORD":return 0.6, 0.6   # Overlord beats Elite
    if diff == -2:  return 0.3, 0.5          # Overlord beats Chall (Chall protected)
    return 1.0, 1.0

def apply_result(winner: dict, loser: dict, multiplier: float = 1.0):
    """Apply 1v1 points. Returns (pts_gained, pts_lost)."""
    gained = max(1, round(base_win(winner["points"])  * multiplier))
    lost   = max(1, round(base_loss(loser["points"])  * multiplier))
    winner["points"] += gained
    loser["points"]   = max(0, loser["points"] - lost)
    winner["wins"]   += 1
    loser["losses"]  += 1
    winner["matches_played"] += 1
    loser["matches_played"]  += 1
    return gained, lost

def apply_result_4v4(winner: dict, loser: dict, multiplier: float = 1.0):
    """Apply 4v4 points (2× base then cross-tier on top). Returns (gained, lost)."""
    gained = max(1, round(base_win(winner["points"])  * 2 * multiplier))
    lost   = max(1, round(base_loss(loser["points"]) * 2 * multiplier))
    winner["points"] += gained
    loser["points"]   = max(0, loser["points"] - lost)
    winner["wins"]   += 1
    loser["losses"]  += 1
    winner["matches_played"] += 1
    loser["matches_played"]  += 1
    return gained, lost

# ── Tier colour helper ─────────────────────────────────────────────────────────
TIER_EMOJI = {"CHALLENGER": "⚪", "ELITE": "🟠", "OVERLORD": "🟡"}

def tier_label(points: int) -> str:
    t = get_tier(points)
    return f"{TIER_EMOJI[t]} {t} ({points} pts)"

# ── Seeded draw ───────────────────────────────────────────────────────────────
def seeded_draw(players: list[dict], week_matchups: dict) -> list[tuple]:
    """
    Pair players with seeded randomness (70% same-tier, 30% cross-tier).
    Respects MAX_WEEKLY_REMATCHES. Returns list of (p1, p2) dicts.
    """
    pool    = sorted(players, key=lambda p: p["points"], reverse=True)
    paired  = set()
    matches = []

    def can_pair(a, b):
        aid, bid = a["id"], b["id"]
        if aid == bid: return False
        count = week_matchups.get(aid, {}).get(bid, 0)
        return count < MAX_WEEKLY_REMATCHES

    def find_partner(player, candidates, prefer_same_tier):
        tier = get_tier(player["points"])
        bucket = [c for c in candidates
                  if c["id"] not in paired
                  and can_pair(player, c)
                  and (get_tier(c["points"]) == tier) == prefer_same_tier]
        return random.choice(bucket) if bucket else None

    for player in pool:
        if player["id"] in paired:
            continue
        remaining = [p for p in pool if p["id"] not in paired and p["id"] != player["id"]]
        if not remaining:
            break

        same_tier = random.random() < SAME_TIER_PROB
        partner   = find_partner(player, remaining, prefer_same_tier=same_tier)
        if partner is None:
            partner = find_partner(player, remaining, prefer_same_tier=not same_tier)
        if partner is None:
            continue   # bye — odd player out

        paired.add(player["id"])
        paired.add(partner["id"])
        matches.append((player, partner))

        # track weekly matchup counts
        for a, b in [(player["id"], partner["id"]), (partner["id"], player["id"])]:
            week_matchups.setdefault(a, {})
            week_matchups[a][b] = week_matchups[a].get(b, 0) + 1

    return matches

def seeded_draw_4v4(teams: list[dict], week_matchups: dict) -> list[tuple]:
    """Pair 4v4 teams with same seeded logic."""
    pool    = sorted(teams, key=lambda t: t["highest_points"], reverse=True)
    paired  = set()
    matches = []

    def can_pair(a, b):
        if a["name"] == b["name"]: return False
        count = week_matchups.get(a["name"], {}).get(b["name"], 0)
        return count < MAX_WEEKLY_REMATCHES

    def find_partner(team, candidates, prefer_same_tier):
        tier = get_tier(team["highest_points"])
        bucket = [c for c in candidates
                  if c["name"] not in paired
                  and can_pair(team, c)
                  and (get_tier(c["highest_points"]) == tier) == prefer_same_tier]
        return random.choice(bucket) if bucket else None

    for team in pool:
        if team["name"] in paired:
            continue
        remaining = [t for t in pool if t["name"] not in paired and t["name"] != team["name"]]
        if not remaining:
            break

        same_tier = random.random() < SAME_TIER_PROB
        partner   = find_partner(team, remaining, prefer_same_tier=same_tier)
        if partner is None:
            partner = find_partner(team, remaining, prefer_same_tier=not same_tier)
        if partner is None:
            continue

        paired.add(team["name"])
        paired.add(partner["name"])
        matches.append((team, partner))

        for a, b in [(team["name"], partner["name"]), (partner["name"], team["name"])]:
            week_matchups.setdefault(a, {})
            week_matchups[a][b] = week_matchups[a].get(b, 0) + 1

    return matches

# ── Permission check ──────────────────────────────────────────────────────────
def is_admin(ctx):
    return any(r.name == ADMIN_ROLE for r in ctx.author.roles)

def admin_only(ctx):
    if not is_admin(ctx):
        raise commands.CheckFailure("❌ Admin only.")
    return True

# ══════════════════════════════════════════════════════════════════════════════
# COMMANDS
# ══════════════════════════════════════════════════════════════════════════════

# ── Signup ────────────────────────────────────────────────────────────────────
@bot.command()
async def signup(ctx):
    """Sign up for this weekend's 1v1 draw."""
    data = load()
    uid  = str(ctx.author.id)
    get_player(data, ctx.author)   # ensure player exists
    if uid in data["signups_1v1"]:
        await ctx.send(f"⚠️ {ctx.author.mention} you're already signed up.")
        return
    data["signups_1v1"].append(uid)
    save(data)
    await ctx.send(f"✅ {ctx.author.mention} signed up for this weekend's 1v1 draw.")

@bot.command()
async def signout(ctx):
    """Remove yourself from the 1v1 draw."""
    data = load()
    uid  = str(ctx.author.id)
    if uid not in data["signups_1v1"]:
        await ctx.send(f"⚠️ {ctx.author.mention} you're not signed up.")
        return
    data["signups_1v1"].remove(uid)
    save(data)
    await ctx.send(f"✅ {ctx.author.mention} removed from the draw.")

@bot.command()
async def signups(ctx):
    """List everyone signed up for the 1v1 draw."""
    data    = load()
    players = data.get("players", {})
    ids     = data.get("signups_1v1", [])
    if not ids:
        await ctx.send("📋 No signups yet.")
        return
    lines = [f"{i+1}. **{players[uid]['name']}** — {tier_label(players[uid]['points'])}"
             for i, uid in enumerate(ids) if uid in players]
    await ctx.send(f"📋 **Signed up ({len(ids)}):**\n" + "\n".join(lines))

# ── 1v1 Draw ──────────────────────────────────────────────────────────────────
@bot.command()
@commands.check(admin_only)
async def draw(ctx):
    """Run the seeded 1v1 draw."""
    data    = load()
    ids     = data.get("signups_1v1", [])
    players = data.get("players", {})

    signed = [players[uid] for uid in ids if uid in players]
    if len(signed) < 2:
        await ctx.send("❌ Need at least 2 signups to draw.")
        return

    week_matchups = data.setdefault("week_matchups", {})
    matches = seeded_draw(signed, week_matchups)
    save(data)

    if not matches:
        await ctx.send("❌ Could not form any matchups (check opponent caps).")
        return

    lines = []
    for i, (a, b) in enumerate(matches, 1):
        ct = "⚡ Cross-tier" if get_tier(a["points"]) != get_tier(b["points"]) else ""
        lines.append(f"**Match {i}:** {a['name']} ({tier_label(a['points'])})  vs  {b['name']} ({tier_label(b['points'])})  {ct}")

    bye = [p["name"] for p in signed if not any(p["id"] in (a["id"], b["id"]) for a, b in matches)]

    embed = discord.Embed(title="🎲 This Weekend's 1v1 Matchups", color=0xff6600,
                          description="\n".join(lines),
                          timestamp=datetime.utcnow())
    if bye:
        embed.set_footer(text=f"BYE (odd player out): {', '.join(bye)}")
    await ctx.send(embed=embed)

# ── Record 1v1 result ─────────────────────────────────────────────────────────
@bot.command()
@commands.check(admin_only)
async def result(ctx, winner: discord.Member, loser: discord.Member):
    """Record a 1v1 result. Usage: !result @winner @loser"""
    if winner == loser:
        await ctx.send("❌ Winner and loser can't be the same person.")
        return
    data = load()
    w = get_player(data, winner)
    l = get_player(data, loser)

    wt, lt = get_tier(w["points"]), get_tier(l["points"])
    wm, lm = cross_tier_multiplier(wt, lt)

    gained, lost = apply_result(w, l, multiplier=wm)
    save(data)

    embed = discord.Embed(title="✅ Match Result Recorded", color=0x44ff88)
    embed.add_field(name=f"🏆 {winner.display_name}", value=f"+{gained} pts → **{w['points']} pts** ({get_tier(w['points'])})", inline=True)
    embed.add_field(name=f"💀 {loser.display_name}",  value=f"−{lost} pts → **{l['points']} pts** ({get_tier(l['points'])})", inline=True)
    if wt != lt:
        embed.set_footer(text=f"Cross-tier: {wt} beat {lt} — multipliers ×{wm} / ×{lm}")
    await ctx.send(embed=embed)

# ── 4v4 Team registration ─────────────────────────────────────────────────────
@bot.command()
@commands.check(admin_only)
async def register_team(ctx, team_name: str, p1: discord.Member, p2: discord.Member,
                         p3: discord.Member, p4: discord.Member):
    """Register a 4v4 team. Usage: !register_team TeamName @p1 @p2 @p3 @p4"""
    data    = load()
    members = [p1, p2, p3, p4]
    uids    = [str(m.id) for m in members]

    if len(set(uids)) < 4:
        await ctx.send("❌ All 4 members must be different players.")
        return

    if team_name in data.get("teams", {}):
        await ctx.send(f"❌ Team **{team_name}** already exists.")
        return

    # ensure all players exist
    for m in members:
        get_player(data, m)

    players        = data["players"]
    highest_points = max(players[uid]["points"] for uid in uids)

    data.setdefault("teams", {})[team_name] = {
        "name":           team_name,
        "members":        uids,
        "member_names":   [m.display_name for m in members],
        "highest_points": highest_points
    }
    save(data)

    tier = get_tier(highest_points)
    await ctx.send(f"✅ Team **{team_name}** registered! Tier: {TIER_EMOJI[tier]} **{tier}** (highest member: {highest_points} pts)")

@bot.command()
async def teams(ctx):
    """List all registered 4v4 teams."""
    data = load()
    ts   = data.get("teams", {})
    if not ts:
        await ctx.send("📋 No teams registered yet.")
        return
    lines = []
    for t in sorted(ts.values(), key=lambda x: x["highest_points"], reverse=True):
        tier = get_tier(t["highest_points"])
        members = ", ".join(t["member_names"])
        lines.append(f"{TIER_EMOJI[tier]} **{t['name']}** ({t['highest_points']} pts top) — {members}")
    await ctx.send("📋 **Registered 4v4 Teams:**\n" + "\n".join(lines))

# ── 4v4 Draw ──────────────────────────────────────────────────────────────────
@bot.command()
@commands.check(admin_only)
async def draw4v4(ctx):
    """Run the seeded 4v4 team draw."""
    data  = load()
    ts    = list(data.get("teams", {}).values())

    # refresh highest_points before draw
    for team in ts:
        pts = [data["players"][uid]["points"] for uid in team["members"] if uid in data["players"]]
        team["highest_points"] = max(pts) if pts else 0

    if len(ts) < 2:
        await ctx.send("❌ Need at least 2 registered teams.")
        return

    week_matchups = data.setdefault("week_matchups", {})
    matches = seeded_draw_4v4(ts, week_matchups)
    save(data)

    if not matches:
        await ctx.send("❌ Could not form any team matchups (check opponent caps).")
        return

    lines = []
    for i, (a, b) in enumerate(matches, 1):
        ta, tb = get_tier(a["highest_points"]), get_tier(b["highest_points"])
        ct = "⚡ Cross-tier" if ta != tb else ""
        lines.append(
            f"**Match {i}:** **{a['name']}** {TIER_EMOJI[ta]}  vs  **{b['name']}** {TIER_EMOJI[tb]}  {ct}\n"
            f"  ↳ {', '.join(a['member_names'])}  |  {', '.join(b['member_names'])}"
        )

    bye = [t["name"] for t in ts if not any(t["name"] in (a["name"], b["name"]) for a, b in matches)]

    embed = discord.Embed(title="🎲 This Weekend's 4v4 Matchups", color=0xff00cc,
                          description="\n".join(lines),
                          timestamp=datetime.utcnow())
    if bye:
        embed.set_footer(text=f"BYE: {', '.join(bye)}")
    await ctx.send(embed=embed)

# ── Record 4v4 result ─────────────────────────────────────────────────────────
@bot.command()
@commands.check(admin_only)
async def result4v4(ctx, winning_team: str, losing_team: str):
    """Record a 4v4 result. Usage: !result4v4 WinningTeam LosingTeam"""
    data = load()
    ts   = data.get("teams", {})

    if winning_team not in ts:
        await ctx.send(f"❌ Team **{winning_team}** not found.")
        return
    if losing_team not in ts:
        await ctx.send(f"❌ Team **{losing_team}** not found.")
        return

    wt_data = ts[winning_team]
    lt_data = ts[losing_team]

    wt_tier = get_tier(wt_data["highest_points"])
    lt_tier = get_tier(lt_data["highest_points"])
    wm, lm  = cross_tier_multiplier(wt_tier, lt_tier)

    lines_w, lines_l = [], []

    for uid in wt_data["members"]:
        if uid in data["players"]:
            p = data["players"][uid]
            gained, _ = apply_result_4v4(p, {"points": 0, "wins": 0, "losses": 0, "matches_played": 0}, multiplier=wm)
            # manual apply since we don't want to penalise a dummy
            gained = max(1, round(base_win(p["points"] - gained) * 2 * wm))
            p["points"] += gained
            p["wins"] += 1
            p["matches_played"] += 1
            lines_w.append(f"  +{gained} → **{p['name']}** ({p['points']} pts)")

    for uid in lt_data["members"]:
        if uid in data["players"]:
            p = data["players"][uid]
            lost = max(1, round(base_loss(p["points"]) * 2 * lm))
            p["points"] = max(0, p["points"] - lost)
            p["losses"] += 1
            p["matches_played"] += 1
            lines_l.append(f"  −{lost} → **{p['name']}** ({p['points']} pts)")

    save(data)

    embed = discord.Embed(title="✅ 4v4 Result Recorded", color=0xff00cc)
    embed.add_field(name=f"🏆 {winning_team}", value="\n".join(lines_w), inline=True)
    embed.add_field(name=f"💀 {losing_team}",  value="\n".join(lines_l), inline=True)
    if wt_tier != lt_tier:
        embed.set_footer(text=f"Cross-tier: {wt_tier} beat {lt_tier} — ×{wm} / ×{lm}")
    await ctx.send(embed=embed)

# ── Points & leaderboard ──────────────────────────────────────────────────────
@bot.command()
async def points(ctx, member: discord.Member = None):
    """Check your points or another player's. Usage: !points [@user]"""
    target = member or ctx.author
    data   = load()
    p      = get_player(data, target)
    save(data)

    win_rate = round(p["wins"] / p["matches_played"] * 100) if p["matches_played"] else 0
    embed = discord.Embed(title=f"📊 {p['name']}", color=0x00e5ff)
    embed.add_field(name="Tier",    value=tier_label(p["points"]), inline=False)
    embed.add_field(name="Record",  value=f"{p['wins']}W / {p['losses']}L ({win_rate}% WR)", inline=True)
    embed.add_field(name="Matches", value=str(p["matches_played"]), inline=True)
    await ctx.send(embed=embed)

@bot.command()
async def leaderboard(ctx):
    """Top 15 players on the ladder."""
    data    = load()
    players = sorted(data["players"].values(), key=lambda p: p["points"], reverse=True)[:15]
    if not players:
        await ctx.send("📋 No players yet.")
        return
    lines = []
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    for i, p in enumerate(players, 1):
        medal = medals.get(i, f"**{i}.**")
        lines.append(f"{medal} {p['name']} — {tier_label(p['points'])}  ({p['wins']}W/{p['losses']}L)")
    embed = discord.Embed(title="🏆 BRO Leaderboard", color=0xffdd00, description="\n".join(lines),
                          timestamp=datetime.utcnow())
    await ctx.send(embed=embed)

# ── Admin utilities ───────────────────────────────────────────────────────────
@bot.command()
@commands.check(admin_only)
async def addpoints(ctx, member: discord.Member, amount: int):
    """Manually add or remove points. Usage: !addpoints @user 50  or  !addpoints @user -50"""
    data = load()
    p    = get_player(data, member)
    old  = p["points"]
    p["points"] = max(0, p["points"] + amount)
    save(data)
    sign = "+" if amount >= 0 else ""
    await ctx.send(f"✅ **{member.display_name}**: {old} → **{p['points']} pts** ({sign}{amount})")

@bot.command()
@commands.check(admin_only)
async def resetweek(ctx):
    """Clear signups and weekly opponent history for a new week."""
    data = load()
    data["signups_1v1"]   = []
    data["signups_4v4"]   = []
    data["week_matchups"] = {}
    for p in data["players"].values():
        p["week_opponents"] = {}
    save(data)
    await ctx.send("✅ Weekly reset done. Signups cleared, opponent history wiped.")

@bot.command()
@commands.check(admin_only)
async def resetseason(ctx):
    """End the season: halve all points (floor), clear match history."""
    data = load()
    for p in data["players"].values():
        p["points"]        = math.floor(p["points"] / 2)
        p["wins"]          = 0
        p["losses"]        = 0
        p["matches_played"]= 0
        p["week_opponents"]= {}
    data["signups_1v1"]   = []
    data["signups_4v4"]   = []
    data["week_matchups"] = {}
    data["teams"]         = {}   # teams re-register each season
    save(data)
    await ctx.send("✅ Season reset complete. All points halved. Teams cleared. New season begins!")

# ── Help ──────────────────────────────────────────────────────────────────────
@bot.command(name="help")
async def help_cmd(ctx):
    admin = is_admin(ctx)
    embed = discord.Embed(title="BRO Bot Commands", color=0xff6600)
    embed.add_field(name="Anyone", value=
        "`!signup` — Join this weekend's 1v1 draw\n"
        "`!signout` — Leave the draw\n"
        "`!signups` — See who's signed up\n"
        "`!teams` — List 4v4 teams\n"
        "`!points [@user]` — Check points\n"
        "`!leaderboard` — Top 15", inline=False)
    if admin:
        embed.add_field(name="Admin", value=
            "`!draw` — Run 1v1 draw\n"
            "`!result @winner @loser` — Record 1v1\n"
            "`!register_team <name> @p1 @p2 @p3 @p4` — Register team\n"
            "`!draw4v4` — Run 4v4 draw\n"
            "`!result4v4 <winner> <loser>` — Record 4v4\n"
            "`!addpoints @user N` — Manual points adjust\n"
            "`!resetweek` — New week reset\n"
            "`!resetseason` — End season", inline=False)
    await ctx.send(embed=embed)

# ── Error handling ────────────────────────────────────────────────────────────
@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CheckFailure):
        await ctx.send("❌ You don't have permission to use that command.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"❌ Missing argument: `{error.param.name}`. Use `!help` for usage.")
    elif isinstance(error, commands.MemberNotFound):
        await ctx.send("❌ Member not found. Make sure you @mention them.")
    else:
        await ctx.send(f"❌ Error: {error}")

@bot.event
async def on_ready():
    print(f"BRO Bot online as {bot.user} (ID: {bot.user.id})")

bot.run(TOKEN)
