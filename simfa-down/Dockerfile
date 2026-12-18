FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg curl unzip ca-certificates aria2 \
 && rm -rf /var/lib/apt/lists/*

# yt-dlp برای یوتیوب به یک JavaScript runtime نیاز دارد
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .

# موقع هر بار بالا آمدن، دانلودرها آپدیت می‌شوند (سایت‌ها مدام تغییر می‌کنند)
# deezspot فقط وقتی نصب می‌شود که DEEZER_ARL تنظیم شده باشد (دانلود سریع‌تر اسپاتیفای از دیزر)
CMD ["sh", "-c", "pip install -q -U 'yt-dlp[default]' gallery-dl spotdl; if [ -n \"$DEEZER_ARL\" ]; then pip install -q deezspot || true; fi; python bot.py"]
