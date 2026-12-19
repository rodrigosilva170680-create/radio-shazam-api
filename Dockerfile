FROM python:3.10-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl tar ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# Baixa o binário oficial do go-librespot para Linux x86_64
RUN curl -L https://github.com/devgianlu/go-librespot/releases/latest/download/go-librespot_linux_x86_64.tar.gz -o /tmp/gl.tar.gz && \
    tar -xzf /tmp/gl.tar.gz -C /usr/local/bin go-librespot && \
    chmod +x /usr/local/bin/go-librespot && \
    rm -rf /tmp/gl.tar.gz

WORKDIR /app
RUN mkdir -p /app/config

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.yml /app/config/config.yml
COPY app.py .

EXPOSE 10000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "10000"]
