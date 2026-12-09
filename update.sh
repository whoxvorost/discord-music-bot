#!/bin/sh
# Запускається cron'ом щоночі: оновлює yt-dlp і deno, перезапускає бота тільки якщо yt-dlp оновився.
cd "$(dirname "$0")" || exit 1
old=$(.venv/bin/yt-dlp --version)
.venv/bin/pip install -q -U "yt-dlp[default]"
"$HOME/.deno/bin/deno" upgrade -q
new=$(.venv/bin/yt-dlp --version)
if [ "$new" != "$old" ]; then
    echo "$(date -u) yt-dlp $old -> $new"
    sudo systemctl restart discord-music-bot
fi
