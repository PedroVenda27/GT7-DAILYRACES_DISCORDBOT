import os
import re
import json
from datetime import datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import aiohttp
import discord
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from discord.ext import commands, tasks

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))
TIMEZONE = ZoneInfo(os.getenv("TZ", "Europe/Lisbon"))
CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "30"))

DG_EDGE_EVENTS_URL = "https://www.dg-edge.com/events"
DG_EDGE_LOGO_URL = "https://media.discordapp.net/attachments/992888070565281952/1479538750148051094/icon.png?ex=69b5a1d6&is=69b45056&hm=df2b4bca62aa793dcda78097a8238860c4defbaf57f6907e1e0ad31b227ff819&=&format=webp&quality=lossless&width=375&height=375"
STATE_FILE = "state.json"

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


def load_state():
    if not os.path.exists(STATE_FILE):
        return {"last_announced_week": None}

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"last_announced_week": None}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def normalize_week(text: str) -> str:
    text = clean_text(text)
    return re.sub(r"\s*/\s*", "/", text)


def parse_event_details_line(text: str):
    text = clean_text(text)
    match = re.search(r"(\d+)\s+(x\d+)\s+(x\d+)", text, re.IGNORECASE)
    if not match:
        return None, None, None

    return match.group(1), match.group(2).lower(), match.group(3).lower()


async def fetch_html(url: str) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; GT7DailyDiscordBot/2.4)"
    }

    timeout = aiohttp.ClientTimeout(total=20)

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            return await response.text()


async def extract_current_daily_links():
    html = await fetch_html(DG_EDGE_EVENTS_URL)
    soup = BeautifulSoup(html, "html.parser")

    page_text = clean_text(soup.get_text("\n", strip=True))

    week = None
    match = re.search(r"Current\s+(\d{1,2}\s*/\s*\d{4})", page_text, re.IGNORECASE)
    if match:
        week = normalize_week(match.group(1))

    daily_entries = []

    for a in soup.find_all("a", href=True):
        href = a.get("href", "").strip()
        text = clean_text(a.get_text(" ", strip=True))

        if "/events/dailies/" not in href:
            continue

        name_match = re.search(r"\bDaily\s+([ABC])\b", text, re.IGNORECASE)
        if not name_match:
            continue

        race_name = f"Daily {name_match.group(1).upper()}"

        if not week:
            w = re.search(r"Week\s+(\d{1,2}\s*/\s*\d{4})", text, re.IGNORECASE)
            if w:
                week = normalize_week(w.group(1))

        full_url = urljoin(DG_EDGE_EVENTS_URL, href)

        if not any(entry["url"] == full_url for entry in daily_entries):
            daily_entries.append({
                "name": race_name,
                "url": full_url
            })

    if not week:
        raise RuntimeError("Current week not found.")

    if len(daily_entries) < 3:
        raise RuntimeError("Could not find the 3 Daily Races on /events.")

    order = {"Daily A": 0, "Daily B": 1, "Daily C": 2}
    daily_entries.sort(key=lambda x: order.get(x["name"], 99))

    return week, daily_entries[:3]


async def extract_race_data(race_url: str) -> dict:
    html = await fetch_html(race_url)
    soup = BeautifulSoup(html, "html.parser")

    lines = [
        clean_text(line)
        for line in soup.get_text("\n", strip=True).splitlines()
        if clean_text(line)
    ]

    week = None
    for line in lines:
        m = re.fullmatch(r"Week\s+(\d{1,2}\s*/\s*\d{4})", line, re.IGNORECASE)
        if m:
            week = normalize_week(m.group(1))
            break

    race_name = None
    for line in lines:
        if re.fullmatch(r"Daily\s+[ABC]", line, re.IGNORECASE):
            race_name = clean_text(line)
            break

    if not race_name:
        raise RuntimeError(f"Could not find race name in {race_url}")

    idx = lines.index(race_name)

    track = None
    layout = None
    category = None

    candidates = []
    for line in lines[idx + 1: idx + 12]:
        if line in {"Event details", "Event stats", "Most used cars"}:
            break
        if line.startswith("Week "):
            continue
        candidates.append(line)

    if len(candidates) >= 1:
        track = candidates[0]
    if len(candidates) >= 2:
        layout = candidates[1]
    if len(candidates) >= 3:
        category = candidates[2]

    tyres = None
    laps = None
    desgaste_combustivel = None
    desgaste_pneus = None

    tyre_tokens = {"CS", "CM", "CH", "SS", "SM", "SH", "RS", "RM", "RH", "W", "IM"}

    for i, line in enumerate(lines):
        if line != "Event details":
            continue

        window = lines[i + 1:i + 12]
        details_index = None

        for idx2, item in enumerate(window):
            laps_tmp, fuel_tmp, pneus_tmp = parse_event_details_line(item)
            if laps_tmp:
                laps = laps_tmp
                desgaste_combustivel = fuel_tmp
                desgaste_pneus = pneus_tmp
                details_index = idx2
                break

        if not laps:
            for j in range(len(window) - 2):
                a = clean_text(window[j])
                b = clean_text(window[j + 1])
                c = clean_text(window[j + 2])

                if (
                    re.fullmatch(r"\d+", a)
                    and re.fullmatch(r"x\d+", b, re.IGNORECASE)
                    and re.fullmatch(r"x\d+", c, re.IGNORECASE)
                ):
                    laps = a
                    desgaste_combustivel = b.lower()
                    desgaste_pneus = c.lower()
                    details_index = j
                    break

        tyre_parts = []

        if details_index is not None:
            for item in window[:details_index]:
                parts = item.split()
                if parts and all(part in tyre_tokens for part in parts):
                    tyre_parts.extend(parts)

        if not tyre_parts:
            for item in window:
                parts = item.split()
                if parts and all(part in tyre_tokens for part in parts):
                    tyre_parts.extend(parts)

        if tyre_parts:
            seen = set()
            ordered = []
            for t in tyre_parts:
                if t not in seen:
                    seen.add(t)
                    ordered.append(t)
            tyres = " ".join(ordered)

        if not laps:
            tokens = []
            for item in window:
                tokens.extend(item.split())

            for j in range(len(tokens) - 2):
                a = tokens[j]
                b = tokens[j + 1]
                c = tokens[j + 2]

                if (
                    re.fullmatch(r"\d+", a)
                    and re.fullmatch(r"x\d+", b, re.IGNORECASE)
                    and re.fullmatch(r"x\d+", c, re.IGNORECASE)
                ):
                    laps = a
                    desgaste_combustivel = b.lower()
                    desgaste_pneus = c.lower()
                    break

        break

    image_url = None

    # 1) tenta apanhar imagem Open Graph
    og_image = soup.find("meta", property="og:image")
    if og_image and og_image.get("content"):
        image_url = urljoin(race_url, og_image["content"])

    # 2) fallback: primeira imagem "grande" útil
    if not image_url:
        for img in soup.find_all("img"):
            src = img.get("src") or img.get("data-src")
            if not src:
                continue

            src_lower = src.lower()

            if any(bad in src_lower for bad in ["logo", "icon", "avatar", "flag"]):
                continue

            image_url = urljoin(race_url, src)
            break

    return {
        "name": race_name,
        "category": category,
        "week": week,
        "track": track,
        "layout": layout,
        "tyres": tyres,
        "laps": laps,
        "desgaste_combustivel": desgaste_combustivel,
        "desgaste_pneus": desgaste_pneus,
        "image_url": image_url,
    }


async def get_current_daily_races() -> dict:
    week, entries = await extract_current_daily_links()

    races = []
    for entry in entries:
        race = await extract_race_data(entry["url"])
        if not race["week"]:
            race["week"] = week
        race["url"] = entry["url"]
        races.append(race)

    order = {"Daily A": 0, "Daily B": 1, "Daily C": 2}
    races.sort(key=lambda r: order.get(r["name"], 99))

    return {
        "week": week,
        "races": races
    }


def build_race_embed(race: dict) -> discord.Embed:
    embed = discord.Embed(
        title=race["name"],
        timestamp=datetime.now(TIMEZONE),
        url=race.get("url"),
        colour=discord.Colour.blue()
    )

    embed.add_field(name="Category", value=race["category"] or "-", inline=True)
    embed.add_field(name="Week", value=race["week"] or "-", inline=True)
    embed.add_field(name="Track", value=race["track"] or "-", inline=True)
    embed.add_field(name="Layout", value=race["layout"] or "-", inline=True)
    embed.add_field(name="Tyres", value=race["tyres"] or "-", inline=True)
    embed.add_field(name="Laps", value=race["laps"] or "-", inline=True)
    embed.add_field(name="Fuel wear", value=race["desgaste_combustivel"] or "-", inline=True)
    embed.add_field(name="Tyre wear", value=race["desgaste_pneus"] or "-", inline=True)

    if race.get("url"):
        embed.add_field(name="Link", value=race["url"], inline=False)

    # Logo DG Edge no canto
    embed.set_thumbnail(url=DG_EDGE_LOGO_URL)

    # Imagem da corrida no fundo
    if race.get("image_url"):
        embed.set_image(url=race["image_url"])

    embed.set_footer(text="Source: DG Edge")
    return embed


def build_all_embeds(data: dict):
    return [build_race_embed(race) for race in data["races"]]


@bot.event
async def on_ready():
    print(f"Bot connected as {bot.user}")

    try:
        synced = await bot.tree.sync()
        print(f"Slash commands synced: {len(synced)}")
    except Exception as e:
        print(f"Error syncing slash commands: {e}")

    if not check_for_updates.is_running():
        check_for_updates.start()


@bot.tree.command(name="daily", description="Show the current GT7 Daily Races")
async def daily(interaction: discord.Interaction):
    await interaction.response.defer()

    try:
        data = await get_current_daily_races()
        embeds = build_all_embeds(data)
        await interaction.followup.send(
            content=f"🏁 **GT7 Daily Races - Week {data['week']}**",
            embeds=embeds
        )
    except Exception as e:
        await interaction.followup.send(f"Error fetching races: {e}")


@bot.tree.command(name="daily_json", description="Show the current GT7 Daily Races as JSON")
async def daily_json(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    try:
        data = await get_current_daily_races()
        await interaction.followup.send(
            f"```json\n{json.dumps(data, ensure_ascii=False, indent=2)}\n```",
            ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"Error fetching races: {e}", ephemeral=True)


@bot.tree.command(name="announce_now", description="Force an announcement of the current Daily Races")
async def announce_now(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    try:
        data = await get_current_daily_races()
        channel = bot.get_channel(CHANNEL_ID)

        if channel is None:
            channel = await bot.fetch_channel(CHANNEL_ID)

        embeds = build_all_embeds(data)
        await channel.send(
            content=f"🏁 **GT7 Daily Races - Week {data['week']}**",
            embeds=embeds
        )
        await interaction.followup.send("Announcement sent successfully.", ephemeral=True)

    except Exception as e:
        await interaction.followup.send(f"Error announcing races: {e}", ephemeral=True)


@tasks.loop(minutes=CHECK_INTERVAL_MINUTES)
async def check_for_updates():
    try:
        data = await get_current_daily_races()
        current_week = data["week"]

        state = load_state()
        last_week = state.get("last_announced_week")

        if current_week != last_week:
            channel = bot.get_channel(CHANNEL_ID)
            if channel is None:
                channel = await bot.fetch_channel(CHANNEL_ID)

            embeds = build_all_embeds(data)
            await channel.send(
                content=f"🏁 **New GT7 Daily Races detected! Week {current_week}**",
                embeds=embeds
            )

            state["last_announced_week"] = current_week
            save_state(state)

            print(f"New week announced: {current_week}")
        else:
            print(f"No changes. Current week: {current_week}")

    except Exception as e:
        print(f"Error in automatic loop: {e}")


@check_for_updates.before_loop
async def before_check_for_updates():
    await bot.wait_until_ready()


def validate_env():
    if not DISCORD_TOKEN:
        raise RuntimeError("Missing DISCORD_TOKEN in .env")
    if not CHANNEL_ID:
        raise RuntimeError("Missing CHANNEL_ID in .env")


if __name__ == "__main__":
    validate_env()
    bot.run(DISCORD_TOKEN)