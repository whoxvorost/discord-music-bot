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

## Оновлення
```bash
cd ~/discord-music-bot && git pull
.venv/bin/pip install -U -r requirements.txt   # yt-dlp треба оновлювати регулярно
sudo systemctl restart discord-music-bot
```

## Якщо YouTube пише "Sign in to confirm you're not a bot"
YouTube часто блокує IP дата-центрів. Експортуй cookies з браузера (розширення "Get cookies.txt LOCALLY",
краще з окремого, не основного Google-акаунта), закинь файл як `cookies.txt` у папку бота і перезапусти:
```bash
scp cookies.txt ubuntu@<IP_сервера>:~/discord-music-bot/
sudo systemctl restart discord-music-bot
```
