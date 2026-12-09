import os
import asyncio
import discord
from discord import app_commands
from dotenv import load_dotenv
import yt_dlp

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)

# cookies.txt (необов'язково) — якщо YouTube блокує сервер "Sign in to confirm you're not a bot"
COOKIES = {"cookiefile": "cookies.txt"} if os.path.exists("cookies.txt") else {}

queues = {}
music_owners = {}

YDL_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "extract_flat": False,
    "noplaylist": False,
    "ignoreerrors": True,
    **COOKIES,
}

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}


class ErrorLog:
    """Збирає помилки yt-dlp, щоб /play міг пояснити, чому треків немає."""

    def __init__(self):
        self.errors = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        print(msg)

    def error(self, msg):
        print(msg)
        self.errors.append(msg)


def get_tracks(url):
    tracks = []
    log = ErrorLog()

    with yt_dlp.YoutubeDL({**YDL_OPTIONS, "logger": log}) as ydl:
        info = ydl.extract_info(url, download=False)

        if not info:
            return tracks, log.errors

        if "entries" in info:
            for entry in info["entries"]:
                if entry and entry.get("webpage_url"):
                    tracks.append(entry["webpage_url"])
        else:
            tracks.append(url)

    return tracks, log.errors


def get_audio_url(url):
    with yt_dlp.YoutubeDL(
        {
            "format": "bestaudio/best",
            "quiet": True,
            **COOKIES,
        }
    ) as ydl:
        info = ydl.extract_info(url, download=False)
        return info["url"], info.get("title", "🎵 Невідомий трек")


async def play_next(interaction):
    guild_id = interaction.guild.id
    voice = interaction.guild.voice_client

    if not queues.get(guild_id):
        music_owners.pop(guild_id, None)
        return

    if not voice:
        queues.pop(guild_id, None)
        music_owners.pop(guild_id, None)
        return

    url = queues[guild_id].pop(0)
    try:
        audio_url, title = await asyncio.to_thread(get_audio_url, url)
    except Exception as e:
        # одне недоступне відео не повинно зупиняти всю чергу
        print(f"⚠️ Не вдалося отримати трек {url}: {e}")
        await play_next(interaction)
        return

    source = discord.FFmpegPCMAudio(audio_url, **FFMPEG_OPTIONS)

    def after_play(error):
        fut = asyncio.run_coroutine_threadsafe(play_next(interaction), bot.loop)
        try:
            fut.result()
        except Exception as e:
            print(f"⚠️ Помилка після завершення треку: {e}")

    voice.play(source, after=after_play)


@tree.command(name="play", description="♫ Відтворити трек або плейлист")
async def play(interaction: discord.Interaction, url: str):
    if not interaction.user.voice:
        await interaction.response.send_message(
            "✕ Ти повинен бути в голосовому каналі.", ephemeral=True
        )
        return

    guild_id = interaction.guild.id
    owner_id = music_owners.get(guild_id)

    if owner_id is not None and owner_id != interaction.user.id:
        await interaction.response.send_message(
            "✕ Зараз музикою керує інший користувач. Зачекай, поки він зупинить бота.",
            ephemeral=True,
        )
        return

    music_owners[guild_id] = interaction.user.id

    await interaction.response.defer()

    channel = interaction.user.voice.channel

    if not interaction.guild.voice_client:
        await channel.connect(timeout=60, reconnect=True, self_deaf=True)
    elif interaction.guild.voice_client.channel != channel:
        await interaction.guild.voice_client.move_to(channel)

    tracks, errors = await asyncio.to_thread(get_tracks, url)

    if not tracks:
        if any("Sign in to confirm" in e for e in errors):
            await interaction.followup.send(
                "✕ YouTube не пускає бота — напиши адміну."
            )
        else:
            await interaction.followup.send("✕ Не вдалося знайти доступні треки.")
        return

    queues.setdefault(guild_id, [])
    queues[guild_id].extend(tracks)

    await interaction.followup.send(f"♫ Додано в чергу: **{len(tracks)}** трек(ів).")

    voice = interaction.guild.voice_client
    if not voice.is_playing():
        await play_next(interaction)


@tree.command(name="skip", description="» Пропустити поточний трек")
async def skip(interaction: discord.Interaction):
    guild_id = interaction.guild.id

    if music_owners.get(guild_id) != interaction.user.id:
        await interaction.response.send_message(
            "✕ Ти не керуєш поточною музикою.", ephemeral=True
        )
        return

    voice = interaction.guild.voice_client

    if voice and voice.is_playing():
        voice.stop()
        await interaction.response.send_message("» Трек пропущено.")
    else:
        await interaction.response.send_message("○ Зараз нічого не відтворюється.")


@tree.command(name="stop", description="■ Зупинити музику та вийти")
async def stop(interaction: discord.Interaction):
    guild_id = interaction.guild.id

    if music_owners.get(guild_id) != interaction.user.id:
        await interaction.response.send_message(
            "✕ Лише той, хто запустив музику, може її зупинити.", ephemeral=True
        )
        return

    queues[guild_id] = []
    music_owners.pop(guild_id, None)

    voice = interaction.guild.voice_client

    if voice:
        await voice.disconnect()
        await interaction.response.send_message(
            "■ Музику зупинено, бот покинув голосовий канал."
        )
    else:
        await interaction.response.send_message(
            "✕ Я не знаходжусь у голосовому каналі."
        )


@tree.command(name="transfer", description="⇄ Передати керування музикою")
async def transfer(interaction: discord.Interaction, user: discord.Member):
    guild_id = interaction.guild.id

    if music_owners.get(guild_id) != interaction.user.id:
        await interaction.response.send_message(
            "✕ Передати керування може лише той, хто зараз керує музикою.",
            ephemeral=True,
        )
        return

    if user.bot:
        await interaction.response.send_message(
            "✕ Бот не може керувати музикою.", ephemeral=True
        )
        return

    music_owners[guild_id] = user.id
    await interaction.response.send_message(f"⇄ Тепер музикою керує {user.mention}.")


ALONE_TIMEOUT = 600  # секунд, поки бот сам у каналі, до виходу
leave_timers = {}


def is_alone(voice):
    return not any(not m.bot for m in voice.channel.members)


async def leave_if_alone(guild):
    await asyncio.sleep(ALONE_TIMEOUT)
    leave_timers.pop(guild.id, None)
    voice = guild.voice_client

    if voice and is_alone(voice):
        queues[guild.id] = []
        music_owners.pop(guild.id, None)
        await voice.disconnect()


@bot.event
async def on_voice_state_update(member, before, after):
    guild = member.guild
    voice = guild.voice_client
    timer = leave_timers.get(guild.id)

    if voice and is_alone(voice):
        if not timer:
            leave_timers[guild.id] = asyncio.create_task(leave_if_alone(guild))
    elif timer:
        timer.cancel()
        leave_timers.pop(guild.id, None)


@bot.event
async def on_ready():
    await tree.sync()
    print(f"🤖 Бот успішно запущений як {bot.user}")


bot.run(TOKEN)
