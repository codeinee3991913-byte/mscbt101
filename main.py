import asyncio
import logging
import os
import re
import shutil
import sys
from collections import deque
from dataclasses import dataclass

import discord
import spotipy
import yt_dlp
from discord import app_commands
from spotipy.oauth2 import SpotifyClientCredentials

log = logging.getLogger("musicbot")

TOKEN = os.environ.get("DISCORD_TOKEN")
if not TOKEN:
    sys.exit("DISCORD_TOKEN is not set. Add it as an environment variable in your host's panel.")

SPOTIFY_ID = os.environ.get("SPOTIFY_CLIENT_ID")
SPOTIFY_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET")
DJ_ROLE_NAME = "DJ"

SPOTIFY_TRACK_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z]+/)?track/([A-Za-z0-9]+)")

YDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch1",
    "skip_download": True,
}
_cookies = os.environ.get("YT_COOKIES_FILE")
if _cookies:
    YDL_OPTS["cookiefile"] = _cookies

FFMPEG_OPTS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}


def find_ffmpeg() -> str:
    """Use the system FFmpeg if present, otherwise the binary bundled with imageio-ffmpeg."""
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        log.warning("No FFmpeg found. Playback will fail until FFmpeg is available.")
        return "ffmpeg"


FFMPEG_EXE = find_ffmpeg()

sp = None
if SPOTIFY_ID and SPOTIFY_SECRET:
    sp = spotipy.Spotify(
        client_credentials_manager=SpotifyClientCredentials(
            client_id=SPOTIFY_ID, client_secret=SPOTIFY_SECRET
        )
    )


@dataclass
class Track:
    title: str
    source: str  # Page URL. Re-resolved to a fresh stream URL on playback.


class GuildPlayer:
    def __init__(self):
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.vc: discord.VoiceClient | None = None
        self.text_channel: discord.abc.Messageable | None = None
        self.lock = asyncio.Lock()


players: dict[int, GuildPlayer] = {}


def get_player(guild_id: int) -> GuildPlayer:
    return players.setdefault(guild_id, GuildPlayer())


def is_busy(player: GuildPlayer) -> bool:
    vc = player.vc
    return vc is not None and (vc.is_playing() or vc.is_paused())


def extract(query: str) -> dict:
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        info = ydl.extract_info(query, download=False)
    if info is None:
        raise RuntimeError("No result found.")
    if "entries" in info:
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise RuntimeError("No result found.")
        info = entries[0]
    return info


def resolve_sync(query: str) -> Track:
    match = SPOTIFY_TRACK_RE.search(query)
    if match:
        if sp is None:
            raise RuntimeError("Spotify credentials are not configured.")
        t = sp.track(match.group(1))
        artist = t["artists"][0]["name"] if t["artists"] else ""
        query = f"ytsearch1:{artist} {t['name']} audio"
    info = extract(query)
    source = info.get("webpage_url") or info.get("original_url") or query
    return Track(title=info.get("title", "Unknown title"), source=source)


def _on_finished(guild_id: int, error: Exception | None) -> None:
    if error:
        log.error("Playback error in guild %s: %s", guild_id, error)
    asyncio.run_coroutine_threadsafe(play_next(guild_id), client.loop)


async def play_next(guild_id: int) -> None:
    player = players.get(guild_id)
    if player is None:
        return
    async with player.lock:
        if is_busy(player) or player.vc is None or not player.vc.is_connected():
            return
        while player.queue:
            track = player.queue.popleft()
            try:
                info = await asyncio.to_thread(extract, track.source)
                stream_url = info["url"]
            except Exception:
                log.exception("Could not resolve %s", track.source)
                if player.text_channel:
                    await player.text_channel.send(
                        f"Skipping **{track.title}**: could not load audio."
                    )
                continue
            player.current = track
            audio = discord.FFmpegPCMAudio(stream_url, executable=FFMPEG_EXE, **FFMPEG_OPTS)
            player.vc.play(audio, after=lambda err: _on_finished(guild_id, err))
            if player.text_channel:
                await player.text_channel.send(f"Now playing: **{track.title}**")
            return
        player.current = None


async def ensure_voice(interaction: discord.Interaction) -> discord.VoiceClient | None:
    voice_state = interaction.user.voice
    if voice_state is None or voice_state.channel is None:
        await interaction.followup.send("Join a voice channel first.", ephemeral=True)
        return None
    player = get_player(interaction.guild_id)
    player.text_channel = interaction.channel
    channel = voice_state.channel
    if player.vc is not None and player.vc.is_connected():
        if player.vc.channel != channel:
            await player.vc.move_to(channel)
    else:
        player.vc = await channel.connect(self_deaf=True)
    return player.vc


def has_dj(member: discord.Member) -> bool:
    if member.guild_permissions.administrator:
        return True
    return any(role.name == DJ_ROLE_NAME for role in member.roles)


async def require_dj(interaction: discord.Interaction) -> bool:
    if isinstance(interaction.user, discord.Member) and has_dj(interaction.user):
        return True
    await interaction.response.send_message(
        f"You need the **{DJ_ROLE_NAME}** role to use this command.", ephemeral=True
    )
    return False


class MusicBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        if not discord.opus.is_loaded():
            log.warning("Opus library is not loaded. Voice playback will fail.")
        await self.tree.sync()


client = MusicBot()
tree = client.tree


@tree.command(name="play", description="Play a song from a URL or search text")
@app_commands.describe(query="YouTube, SoundCloud, Spotify, or direct audio URL, or search text")
@app_commands.guild_only()
async def play(interaction: discord.Interaction, query: str):
    if not await require_dj(interaction):
        return
    await interaction.response.defer()
    if await ensure_voice(interaction) is None:
        return
    try:
        track = await asyncio.to_thread(resolve_sync, query)
    except Exception as exc:
        log.exception("Resolve failed for %r", query)
        await interaction.followup.send(f"Could not load that: {exc}")
        return
    player = get_player(interaction.guild_id)
    player.queue.append(track)
    embed = discord.Embed(
        title="Added to queue",
        description=f"[{track.title}]({track.source})",
        color=discord.Color.blurple(),
    )
    await interaction.followup.send(embed=embed)
    await play_next(interaction.guild_id)


@tree.command(name="q", description="Queue a song to play next")
@app_commands.describe(query="YouTube, SoundCloud, Spotify, or direct audio URL, or search text")
@app_commands.guild_only()
async def q(interaction: discord.Interaction, query: str):
    if not await require_dj(interaction):
        return
    await interaction.response.defer()
    if await ensure_voice(interaction) is None:
        return
    try:
        track = await asyncio.to_thread(resolve_sync, query)
    except Exception as exc:
        log.exception("Resolve failed for %r", query)
        await interaction.followup.send(f"Could not load that: {exc}")
        return
    player = get_player(interaction.guild_id)
    player.queue.appendleft(track)
    embed = discord.Embed(
        title="Queued next",
        description=f"[{track.title}]({track.source})",
        color=discord.Color.green(),
    )
    await interaction.followup.send(embed=embed)
    await play_next(interaction.guild_id)


@tree.command(name="pause", description="Pause or resume the current song")
@app_commands.guild_only()
async def pause(interaction: discord.Interaction):
    if not await require_dj(interaction):
        return
    player = players.get(interaction.guild_id)
    vc = player.vc if player else None
    if vc is None or not vc.is_connected():
        message = "Nothing is playing."
    elif vc.is_playing():
        vc.pause()
        message = "Paused."
    elif vc.is_paused():
        vc.resume()
        message = "Resumed."
    else:
        message = "Nothing is playing."
    await interaction.response.send_message(message)


@tree.command(name="clearq", description="Clear the whole queue")
@app_commands.guild_only()
async def clearq(interaction: discord.Interaction):
    if not await require_dj(interaction):
        return
    player = players.get(interaction.guild_id)
    if player is None or not player.queue:
        await interaction.response.send_message("The queue is already empty.", ephemeral=True)
        return
    count = len(player.queue)
    player.queue.clear()
    await interaction.response.send_message(
        f"Cleared {count} song(s) from the queue. The current song keeps playing."
    )


@tree.command(name="dj", description="Give a member the DJ role")
@app_commands.describe(member="Member to give the DJ role to")
@app_commands.default_permissions(manage_roles=True)
@app_commands.guild_only()
async def dj(interaction: discord.Interaction, member: discord.Member):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.manage_roles:
        await interaction.response.send_message(
            "You need the Manage Roles permission to do that.", ephemeral=True
        )
        return
    guild = interaction.guild
    await interaction.response.defer(ephemeral=True)
    try:
        role = discord.utils.get(guild.roles, name=DJ_ROLE_NAME)
        if role is None:
            role = await guild.create_role(name=DJ_ROLE_NAME, reason="Music bot DJ role")
        if role in member.roles:
            await interaction.followup.send(f"{member.mention} is already a DJ.", ephemeral=True)
            return
        await member.add_roles(role, reason=f"DJ role granted by {interaction.user}")
    except discord.Forbidden:
        await interaction.followup.send(
            "I need Manage Roles permission, and my highest role must be above the DJ role.",
            ephemeral=True,
        )
        return
    await interaction.followup.send(f"{member.mention} is now a DJ.", ephemeral=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    client.run(TOKEN)
