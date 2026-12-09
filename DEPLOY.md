# Деплой на Oracle Cloud (Always Free)

## 1. Сервер
Compute → Instances → Create instance:
- Image: **Ubuntu 24.04**
- Shape: **VM.Standard.A1.Flex** (1 OCPU, 6 GB) — якщо пише "Out of capacity", бери **VM.Standard.E2.1.Micro**
- Завантаж/збережи SSH-ключ

Вхідні порти відкривати не треба — бот сам підключається до Discord.

## 2. Встановлення
```bash
ssh ubuntu@<IP_сервера>

sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile && echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab   # для E2.1.Micro (1 GB RAM)
sudo apt update && sudo apt install -y python3-venv ffmpeg git unzip
curl -fsSL https://deno.land/install.sh | sh -s -- -y
sudo ln -sf ~/.deno/bin/deno /usr/local/bin/deno   # yt-dlp потрібен deno для YouTube

git clone https://github.com/whoxvorost/discord-music-bot.git
cd discord-music-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env && nano .env   # встав DISCORD_TOKEN
```

## 3. Перевірка
```bash
.venv/bin/python music_ds_bot.py
```
Має з'явитися `🤖 Бот успішно запущений як ...`. Перевір `/play` у Discord, потім Ctrl+C.

## 4. Автозапуск
```bash
sudo cp discord-music-bot.service /etc/systemd/system/
sudo systemctl enable --now discord-music-bot
journalctl -u discord-music-bot -f   # логи
```

## 5. Автооновлення yt-dlp (щоночі о 03:00 UTC)
```bash
(crontab -l 2>/dev/null; echo "0 3 * * * sh $HOME/discord-music-bot/update.sh >> $HOME/update.log 2>&1") | crontab -
```
Бот перезапускається тільки коли вийшла нова версія yt-dlp. Історія: `cat ~/update.log`.

## Оновлення коду
```bash
cd ~/discord-music-bot && git pull
.venv/bin/pip install -U -r requirements.txt
sudo systemctl restart discord-music-bot
```

## Бот пише "🍪 ... треба оновити cookies.txt"
YouTube блокує IP дата-центрів, тому боту потрібні cookies YouTube-акаунта (бери окремий, не основний Google-акаунт).
1. Chrome → розширення "Get cookies.txt LOCALLY" (дозволь його в анонімному режимі).
2. Анонімне вікно → увійди в YouTube → у тій самій вкладці відкрий `youtube.com/robots.txt` → розширення → Export.
3. Одразу закрий анонімне вікно (не виходячи з акаунта), щоб cookies не перезаписались.
4. З Windows:
```powershell
scp -i $env:USERPROFILE\.ssh\<ключ>.key $env:USERPROFILE\Downloads\www.youtube.com_cookies.txt ubuntu@<IP_сервера>:~/discord-music-bot/cookies.txt
```
5. На сервері: `chmod 600 ~/discord-music-bot/cookies.txt && sudo systemctl restart discord-music-bot`
