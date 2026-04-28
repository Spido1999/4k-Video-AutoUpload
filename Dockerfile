FROM python:3.11-slim

RUN apt-get update && \
    apt-get install -y ffmpeg && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .
<<<<<<< HEAD
COPY youtube_auth.py .

RUN mkdir -p downloads outputs

# All secrets are passed as environment variables at runtime:
#   TELEGRAM_BOT_TOKEN, GITHUB_TOKEN, YOUTUBE_TOKEN_JSON
=======

RUN mkdir -p downloads outputs

>>>>>>> e1701e751cd34d1645480e163aff457e5623d694
CMD ["python", "bot.py"]
