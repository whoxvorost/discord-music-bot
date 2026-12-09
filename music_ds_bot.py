import os
import json
import time
import asyncio
import threading
import discord
from discord import app_commands
from dotenv import load_dotenv
import yt_dlp

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()
# назви з YouTube потрапляють у чат — @everyone/@here і ролі з них не пінгуємо
bot = discord.Client(
    intents=intents,
    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
)
tree = app_commands.CommandTree(bot)

# cookies.txt (необов'язково) — якщо YouTube блокує сервер "Sign in to confirm you're not a bot"
COOKIES = {"cookiefile": "cookies.txt"} if os.path.exists("cookies.txt") else {}
# yt-dlp при закритті перезаписує cookies.txt цілком; паралельні запити затирали б
# свіжі cookies від Google старими, і YouTube скидав сесію — тому лише по одному
YDL_LOCK = threading.Lock()

queues = {}  # guild_id -> [(url, title), ...]
music_owners = {}
now_playing = {}  # guild_id -> назва треку, що грає

STATS_FILE = "stats.json"
PLAYLISTS_FILE = "playlists.json"


def is_milestone(n):
    """10, 50, 100, 250, 500, 1000, 2500, 5000, 10000, ..."""
    if n in (10, 50):
        return True
    while n >= 1000 and n % 10 == 0:
        n //= 10
    return n in (100, 250, 500)


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)  # атомарно: збій посеред запису не зіпсує файл


stats = load_json(STATS_FILE)
playlist_history = load_json(PLAYLISTS_FILE)  # guild_id -> {url: {title, count, last}}


def get_user_stats(guild_id, user_id):
    saved = stats.get(str(guild_id), {}).get(str(user_id), {})
    return {"tracks": 0, "playlists": 0, "listened": 0, **saved}


def add_stat(guild_id, user_id, kind):
    """Збільшує лічильник ("tracks", "playlists" або "listened") і повертає нове значення."""
    user = stats.setdefault(str(guild_id), {}).setdefault(str(user_id), {})
    user[kind] = user.get(kind, 0) + 1
    save_json(STATS_FILE, stats)
    return user[kind]


PLAYLISTS_LIMIT = 100  # на сервер; ~20-30 KB


def remember_playlist(guild_id, url, title):
    history = playlist_history.setdefault(str(guild_id), {})
    entry = history.setdefault(url, {"count": 0})
    entry["title"] = title
    entry["count"] += 1
    entry["last"] = time.time()

    if len(history) > PLAYLISTS_LIMIT:
        # викидаємо найрідший, серед рівних — найдавніший; щойно запущений не чіпаємо
        old = min((u for u in history if u != url), key=lambda u: (history[u]["count"], history[u]["last"]))
        del history[old]

    save_json(PLAYLISTS_FILE, playlist_history)

YDL_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "extract_flat": "in_playlist",  # з плейлиста беремо лише посилання; аудіо — перед програванням
    "noplaylist": False,
    "ignoreerrors": True,
    "default_search": "ytsearch",  # /play за назвою пісні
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

    with YDL_LOCK, yt_dlp.YoutubeDL({**YDL_OPTIONS, "logger": log}) as ydl:
        info = ydl.extract_info(url, download=False)

        if not info:
            return tracks, log.errors, None

        if "entries" in info:
            for entry in info["entries"]:
                if entry and entry.get("url"):
                    # SoundCloud у плейлисті не дає назв — беремо з посилання: .../my-song -> "my song"
                    slug = entry["url"].rstrip("/").rsplit("/", 1)[-1].replace("-", " ")
                    tracks.append((entry["url"], entry.get("title") or slug))
        else:
            tracks.append((info.get("webpage_url") or url, info.get("title") or url))

        # результат пошуку за назвою — це один трек, а не плейлист
        playlist = None
        if "entries" in info and info.get("extractor_key") != "YoutubeSearch":
            playlist = (info.get("webpage_url") or url, info.get("title") or url)

    return tracks, log.errors, playlist


def get_audio_url(url):
    with YDL_LOCK, yt_dlp.YoutubeDL(
        {
            "format": "bestaudio/best",
            "quiet": True,
            **COOKIES,
        }
    ) as ydl:
        info = ydl.extract_info(url, download=False)
        return info["url"], info.get("title", "Невідомий трек")


play_locks = {}

PREFETCH = 2  # скільки наступних треків готуємо заздалегідь, поки грає поточний
PREFETCH_MAX_AGE = 3600  # посилання YouTube живуть ~6 год; старіші за годину беремо заново
prefetched = {}  # guild_id -> {url: (task, коли почали)}
prefetch_slot = asyncio.Semaphore(1)  # готуємо по одному, щоб не гальмувати музику на слабкому сервері


async def resolve_in_background(url):
    async with prefetch_slot:
        return await asyncio.to_thread(get_audio_url, url)


def prefetch_next(guild_id):
    cache = prefetched.setdefault(guild_id, {})
    for url, _ in queues.get(guild_id, [])[:PREFETCH]:
        # лише YouTube: його посилання живуть ~6 год, а SoundCloud — ~3 хв і протухли б до старту
        if url not in cache and ("youtube.com" in url or "youtu.be" in url):
            task = asyncio.create_task(resolve_in_background(url))
            # забираємо помилку, щоб asyncio не сварився; сама помилка всплине в take_audio
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            cache[url] = (task, time.time())


async def take_audio(guild_id, url):
    """Аудіо-посилання для треку: готове з фону, якщо є, інакше отримуємо зараз."""
    task, started = prefetched.get(guild_id, {}).pop(url, (None, 0))
    if task and time.time() - started < PREFETCH_MAX_AGE:
        return await task
    if task:
        task.cancel()
    return await asyncio.to_thread(get_audio_url, url)


def clear_queue(guild_id):
    queues.pop(guild_id, None)
    for task, _ in prefetched.pop(guild_id, {}).values():
        task.cancel()


def claim_control(interaction):
    """Чи може юзер керувати музикою. Якщо власник пішов з каналу бота — керування переходить до юзера."""
    guild_id = interaction.guild.id
    owner_id = music_owners.get(guild_id)

    if owner_id is None or owner_id == interaction.user.id:
        return True

    voice = interaction.guild.voice_client
    present = {m.id for m in voice.channel.members} if voice else set()

    if owner_id not in present and interaction.user.id in present:
        music_owners[guild_id] = interaction.user.id
        return True

    return False


async def play_next(interaction):
    guild_id = interaction.guild.id

    # без блокування два /play поспіль запускали б програвання двічі й губили трек
    async with play_locks.setdefault(guild_id, asyncio.Lock()):
        while queues.get(guild_id):
            voice = interaction.guild.voice_client

            if not voice:
                clear_queue(guild_id)
                music_owners.pop(guild_id, None)
                return

            if voice.is_playing() or voice.is_paused():
                prefetch_next(guild_id)  # напр. /play додав треки, поки щось грає
                return

            url, _ = queues[guild_id].pop(0)
            try:
                audio_url, title = await take_audio(guild_id, url)
            except asyncio.CancelledError:
                return  # чергу очистили (/stop), поки трек готувався
            except Exception as e:
                print(f"⚠️ Не вдалося отримати трек {url}: {e}")
                if "Sign in to confirm" in str(e):
                    # cookies протухли — впаде вся черга, тож кажемо одразу, а не мовчки перебираємо
                    clear_queue(guild_id)
                    music_owners.pop(guild_id, None)
                    await send_to_channel(interaction, "✕ YouTube не пускає бота — напиши адміну.")
                    return
                # одне недоступне відео не повинно зупиняти всю чергу
                continue

            # поки трек вантажився, бота могли зупинити (/stop, автовихід)
            voice = interaction.guild.voice_client
            if not voice or not voice.is_connected():
                return

            source = discord.FFmpegPCMAudio(audio_url, **FFMPEG_OPTIONS)

            def after_play(error):
                fut = asyncio.run_coroutine_threadsafe(play_next(interaction), bot.loop)
                try:
                    fut.result()
                except Exception as e:
                    print(f"⚠️ Помилка після завершення треку: {e}")

            voice.play(source, after=after_play)
            now_playing[guild_id] = title
            await send_to_channel(
                interaction, f"♪ Зараз грає: **{discord.utils.escape_markdown(title)}**"
            )
            prefetch_next(guild_id)
            await count_listeners(interaction, voice)
            return

        music_owners.pop(guild_id, None)


def release_if_idle(guild):
    """Знімає власника, якщо нічого не грає і черга порожня — щоб інші могли увімкнути музику."""
    voice = guild.voice_client
    busy = voice and (voice.is_playing() or voice.is_paused())
    if not queues.get(guild.id) and not busy:
        music_owners.pop(guild.id, None)


async def send_to_channel(interaction, text):
    # channel.send, бо followup інтеракції живе лише 15 хв, а черга може грати довше
    try:
        await interaction.channel.send(text)
    except discord.HTTPException as e:
        print(f"⚠️ Не вдалося надіслати повідомлення: {e}")


async def count_listeners(interaction, voice):
    """Зараховує прослуханий трек кожній людині в голосовому каналі."""
    for member in voice.channel.members:
        if member.bot:
            continue

        count = add_stat(interaction.guild.id, member.id, "listened")
        if is_milestone(count):
            await send_to_channel(
                interaction, f"★ Ачівка! {member.mention} прослухав уже **{count}** треків."
            )


@tree.command(name="play", description="♫ Відтворити трек, плейлист або знайти за назвою")
@app_commands.rename(url="запит")
@app_commands.describe(url="Посилання на YouTube або назва пісні")
async def play(interaction: discord.Interaction, url: str):
    if not interaction.user.voice:
        await interaction.response.send_message(
            "✕ Ти повинен бути в голосовому каналі.", ephemeral=True
        )
        return

    guild_id = interaction.guild.id

    if not claim_control(interaction):
        await interaction.response.send_message(
            "✕ Зараз музикою керує інший користувач. Зачекай, поки він зупинить бота.",
            ephemeral=True,
        )
        return

    music_owners[guild_id] = interaction.user.id

    await interaction.response.defer()

    channel = interaction.user.voice.channel

    try:
        if not interaction.guild.voice_client:
            await channel.connect(timeout=60, reconnect=True, self_deaf=True)
        elif interaction.guild.voice_client.channel != channel:
            await interaction.guild.voice_client.move_to(channel)
    except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError) as e:
        print(f"⚠️ Не вдалося підключитися до голосового: {e}")
        release_if_idle(interaction.guild)
        await interaction.followup.send("✕ Не вдалося підключитися до голосового каналу.")
        return

    tracks, errors, playlist = await asyncio.to_thread(get_tracks, url)
    is_playlist = playlist is not None

    if not tracks:
        release_if_idle(interaction.guild)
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

    if is_playlist:
        remember_playlist(guild_id, *playlist)

    kind = "playlists" if is_playlist else "tracks"
    count = add_stat(guild_id, interaction.user.id, kind)
    if is_milestone(count):
        label = "плейлистів" if is_playlist else "треків"
        await interaction.followup.send(
            f"★ Ачівка! {interaction.user.mention} запустив уже **{count}** {label}."
        )

    await play_next(interaction)  # сам нічого не зробить, якщо вже грає


@tree.command(name="skip", description="» Пропустити поточний трек")
async def skip(interaction: discord.Interaction):
    if not claim_control(interaction):
        await interaction.response.send_message(
            "✕ Ти не керуєш поточною музикою.", ephemeral=True
        )
        return

    voice = interaction.guild.voice_client

    if voice and (voice.is_playing() or voice.is_paused()):
        voice.stop()
        await interaction.response.send_message("» Трек пропущено.")
    else:
        await interaction.response.send_message("○ Зараз нічого не відтворюється.")


@tree.command(name="stop", description="■ Зупинити музику та вийти")
async def stop(interaction: discord.Interaction):
    guild_id = interaction.guild.id

    if not claim_control(interaction):
        await interaction.response.send_message(
            "✕ Лише той, хто запустив музику, може її зупинити.", ephemeral=True
        )
        return

    clear_queue(guild_id)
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


@tree.command(name="pause", description="‖ Поставити на паузу")
async def pause(interaction: discord.Interaction):
    if not claim_control(interaction):
        await interaction.response.send_message(
            "✕ Ти не керуєш поточною музикою.", ephemeral=True
        )
        return

    voice = interaction.guild.voice_client

    if voice and voice.is_playing():
        voice.pause()
        await interaction.response.send_message("‖ Пауза.")
    else:
        await interaction.response.send_message("○ Зараз нічого не відтворюється.")


@tree.command(name="resume", description="▸ Продовжити відтворення")
async def resume(interaction: discord.Interaction):
    if not claim_control(interaction):
        await interaction.response.send_message(
            "✕ Ти не керуєш поточною музикою.", ephemeral=True
        )
        return

    voice = interaction.guild.voice_client

    if voice and voice.is_paused():
        voice.resume()
        await interaction.response.send_message("▸ Продовжуємо.")
    else:
        await interaction.response.send_message("○ Зараз нічого не на паузі.")


QUEUE_SHOWN = 10


def short(title, limit=80):
    title = discord.utils.escape_markdown(title)
    return title if len(title) <= limit else title[: limit - 1] + "…"


@tree.command(name="queue", description="≡ Що грає і що далі в черзі")
async def queue(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    voice = interaction.guild.voice_client
    upcoming = queues.get(guild_id, [])
    lines = []

    if voice and (voice.is_playing() or voice.is_paused()):
        paused = " (пауза)" if voice.is_paused() else ""
        lines.append(f"♪ Зараз грає{paused}: **{short(now_playing.get(guild_id, '—'))}**")

    for n, (_, title) in enumerate(upcoming[:QUEUE_SHOWN], 1):
        lines.append(f"{n}. {short(title)}")

    if len(upcoming) > QUEUE_SHOWN:
        lines.append(f"…і ще **{len(upcoming) - QUEUE_SHOWN}** трек(ів)")

    await interaction.response.send_message("\n".join(lines) or "○ Черга порожня.")


RECENT_SHOWN = 5
TOP_SHOWN = 10


def playlist_line(n, url, entry):
    # дужки в назві зламали б посилання; <url> вимикає превʼю
    title = short(entry["title"], 50).replace("[", "(").replace("]", ")")
    return f"{n}. [{title}](<{url}>) — ×{entry['count']}"


class PlaylistPicker(discord.ui.View):
    """Меню під /playlists: вибрав — плейлист вмикається, як через /play."""

    def __init__(self, items):
        super().__init__(timeout=3600)
        self.urls = [url for url, _ in items]
        self.select = discord.ui.Select(
            placeholder="▸ Обери плейлист, щоб увімкнути",
            options=[
                discord.SelectOption(
                    label=entry["title"][:100] or "—", value=str(n), description=f"×{entry['count']}"
                )
                for n, (_, entry) in enumerate(items)
            ],
        )
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        await play.callback(interaction, self.urls[int(self.select.values[0])])


@tree.command(name="playlists", description="≡ Останні та найпопулярніші плейлисти")
async def playlists(interaction: discord.Interaction):
    history = playlist_history.get(str(interaction.guild.id), {})

    if not history:
        await interaction.response.send_message("○ Ще не запускали жодного плейлиста.")
        return

    recent = sorted(history.items(), key=lambda kv: kv[1]["last"], reverse=True)
    top = sorted(history.items(), key=lambda kv: (kv[1]["count"], kv[1]["last"]), reverse=True)

    recent, top = recent[:RECENT_SHOWN], top[:TOP_SHOWN]

    lines = ["♫ **Останні:**"]
    lines += [playlist_line(n, u, e) for n, (u, e) in enumerate(recent, 1)]
    lines += ["", "★ **Найчастіші:**"]
    lines += [playlist_line(n, u, e) for n, (u, e) in enumerate(top, 1)]

    # у меню — топ і ті останні, яких нема в топі (без дублів)
    picker = top + [item for item in recent if item not in top]
    await interaction.response.send_message("\n".join(lines), view=PlaylistPicker(picker))


@tree.command(name="transfer", description="⇄ Передати керування музикою")
async def transfer(interaction: discord.Interaction, user: discord.Member):
    guild_id = interaction.guild.id

    if not claim_control(interaction):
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


@tree.command(name="stats", description="★ Скільки треків запущено і прослухано")
async def stats_command(interaction: discord.Interaction, user: discord.Member = None):
    user = user or interaction.user
    s = get_user_stats(interaction.guild.id, user.id)
    await interaction.response.send_message(
        f"★ {user.mention}: запущено треків — **{s['tracks']}**, плейлистів — **{s['playlists']}**; "
        f"прослухано треків — **{s['listened']}**.",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@tree.command(name="help", description="? Список команд")
async def help_command(interaction: discord.Interaction):
    # список береться з самих команд, тож нові команди з'являються тут автоматично
    lines = ["*для даунів які не вміють читати опис бота*", ""]
    lines += [f"`/{c.name}` — {c.description}" for c in tree.get_commands() if c.name != "help"]
    lines += ["", "керує той хто запустив, вийшов з каналу — керує будь-хто"]
    await interaction.response.send_message("\n".join(lines))


ALONE_TIMEOUT = 600  # секунд, поки бот сам у каналі, до виходу
leave_timers = {}


def is_alone(voice):
    return not any(not m.bot for m in voice.channel.members)


async def leave_if_alone(guild):
    await asyncio.sleep(ALONE_TIMEOUT)
    leave_timers.pop(guild.id, None)
    voice = guild.voice_client

    if voice and is_alone(voice):
        clear_queue(guild.id)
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
