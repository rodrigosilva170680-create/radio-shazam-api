import json
import os
import queue
import subprocess
import tempfile
import threading
import time
import requests
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, StreamingResponse
from shazamio import Shazam

app = FastAPI(title="ESP32 Radio Shazam & Spotify API")
shazam = Shazam()

PIPE_PATH = "/tmp/spotify_audio.pcm"
LIBRESPOT_API = "http://127.0.0.1:3678"

# Lista de filas para distribuir o stream MP3 em tempo real sem bloquear o pipe
clientes_mp3 = set()
clientes_lock = threading.Lock()


def iniciar_broadcaster_mp3():
    """Lê continuamente do PIPE_PATH via FFmpeg e distribui para quem estiver ouvindo (ou descarta se ninguém estiver conectado), evitando que o go-librespot trave no pipe."""
    while True:
        try:
            ffmpeg_cmd = [
                "ffmpeg",
                "-f", "s16le",
                "-ar", "44100",
                "-ac", "2",
                "-i", PIPE_PATH,
                "-acodec", "libmp3lame",
                "-b:a", "128k",
                "-bufsize", "64k",
                "-f", "mp3",
                "pipe:1",
            ]
            proc = subprocess.Popen(
                ffmpeg_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            while True:
                chunk = proc.stdout.read(2048)
                if not chunk:
                    break
                with clientes_lock:
                    for q in list(clientes_mp3):
                        if q.qsize() < 50:
                            q.put(chunk)
        except Exception as e:
            print("Reiniciando broadcaster MP3:", e)
        time.sleep(1)


@app.on_event("startup")
def startup_event():
    # 1. Garante que o pipe de áudio exista
    if not os.path.exists(PIPE_PATH):
        os.mkfifo(PIPE_PATH)

    # 2. Inicia o leitor/broadcaster contínuo do pipe antes do go-librespot
    threading.Thread(target=iniciar_broadcaster_mp3, daemon=True).start()

    # 3. Gera o /app/config/config.yml e /app/config/state.json
    os.makedirs("/app/config", exist_ok=True)
    creds_env = os.environ.get("SPOTIFY_CREDENTIALS_JSON", "").strip()

    config_lines = [
        'device_name: "ESP32-S3 Jarvis"',
        'device_type: "speaker"',
        'audio_backend: "pipe"',
        f'audio_output_pipe: "{PIPE_PATH}"',
        'bitrate: 160',
        'zeroconf_enabled: false',
        'credentials:',
        '  type: "zeroconf"',
        '  zeroconf:',
        '    persist_credentials: true',
        'server:',
        '  enabled: true',
        '  address: "127.0.0.1"',
        '  port: 3678',
    ]

    with open("/app/config/config.yml", "w") as f:
        f.write("\n".join(config_lines) + "\n")

    if creds_env:
        try:
            data = json.loads(creds_env)
            state_data = {
                "credentials": {
                    "username": data.get("username", ""),
                    "data": data.get("credentials", ""),
                }
            }
            with open("/app/config/state.json", "w") as f:
                json.dump(state_data, f)
        except Exception as e:
            print("Erro ao ler SPOTIFY_CREDENTIALS_JSON:", e)

    # 4. Inicia o motor go-librespot apontando para /app/config
    def run_librespot():
        subprocess.Popen(["go-librespot", "--config_dir", "/app/config"])

    threading.Thread(target=run_librespot, daemon=True).start()
    time.sleep(2)


@app.get("/", response_class=HTMLResponse)
def home():
    return """
    <html>
        <head><title>Radio Shazam & Spotify API</title></head>
        <body style="font-family: sans-serif; max-width: 600px; margin: 40px auto;">
            <h2>Servidor ShazamIO + Spotify Online!</h2>
            <p><b>Shazam:</b> <code>/identificar?url=URL_DA_RADIO</code></p>
            <p><b>Stream Spotify (ESP32):</b> <a href="/spotify/stream.mp3"><code>/spotify/stream.mp3</code></a></p>
            <p><b>Status / Tocando agora:</b> <a href="/spotify/nowplaying"><code>/spotify/nowplaying</code></a></p>
            <p><b>Controles:</b> <code>/spotify/play?uri=...</code> | <code>/spotify/playpause</code> | <code>/spotify/next</code> | <code>/spotify/prev</code></p>
        </body>
    </html>
    """


# ==========================================
# 1. IDENTIFICADOR DE RÁDIOS (SHAZAM)
# ==========================================
@app.get("/identificar")
async def identificar(
    url: str = Query(..., description="URL direta do stream da rádio")
):
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        caminho_audio = tmp.name

    try:
        comando = [
            "ffmpeg", "-y", "-user_agent", "Mozilla/5.0",
            "-i", url, "-t", "5", "-vn",
            "-acodec", "libmp3lame", "-ar", "44100", "-ac", "1",
            caminho_audio,
        ]
        subprocess.run(
            comando, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15
        )

        if not os.path.exists(caminho_audio) or os.path.getsize(caminho_audio) < 1000:
            return {
                "ok": False,
                "artista": "",
                "musica": "",
                "erro": "Falha ao capturar audio do stream",
            }

        resultado = await shazam.recognize(caminho_audio)
        track = resultado.get("track", {})

        if track:
            return {
                "ok": True,
                "artista": track.get("subtitle", "Desconhecido"),
                "musica": track.get("title", "Desconhecida"),
            }

        return {
            "ok": False,
            "artista": "",
            "musica": "",
            "erro": "Musica nao identificada",
        }

    except Exception as e:
        return {"ok": False, "artista": "", "musica": "", "erro": str(e)}

    finally:
        if os.path.exists(caminho_audio):
            os.remove(caminho_audio)


# ==========================================
# 2. CONTROLES E STATUS DO SPOTIFY
# ==========================================
@app.get("/spotify/nowplaying")
def spotify_nowplaying():
    try:
        r = requests.get(f"{LIBRESPOT_API}/status", timeout=2)
        if not r.text.strip():
            return {"ok": False, "tocando": False, "mensagem": "Nenhuma musica em reproducao no momento"}
        data = r.json()
        track = data.get("track") or {}
        artistas = ", ".join(track.get("artist_names") or [])
        return {
            "ok": bool(track.get("name")),
            "tocando": not data.get("paused", True),
            "artista": artistas,
            "musica": track.get("name", ""),
            "album": track.get("album_name", ""),
            "raw_status": data,
        }
    except Exception as e:
        return {"ok": False, "erro": str(e)}


@app.get("/spotify/play")
def spotify_play(uri: str = Query(..., description="URI do Spotify (ex: spotify:playlist:xxx)")):
    try:
        r = requests.post(f"{LIBRESPOT_API}/player/play", json={"uri": uri}, timeout=5)
        return {"ok": r.ok, "status_code": r.status_code, "detalhe": r.text}
    except Exception as e:
        return {"ok": False, "erro": str(e)}


@app.get("/spotify/playpause")
def spotify_playpause():
    try:
        r = requests.post(f"{LIBRESPOT_API}/player/playpause", timeout=2)
        return {"ok": r.ok}
    except Exception as e:
        return {"ok": False, "erro": str(e)}


@app.get("/spotify/next")
def spotify_next():
    try:
        r = requests.post(f"{LIBRESPOT_API}/player/next", timeout=2)
        return {"ok": r.ok}
    except Exception as e:
        return {"ok": False, "erro": str(e)}


@app.get("/spotify/prev")
def spotify_prev():
    try:
        r = requests.post(f"{LIBRESPOT_API}/player/prev", timeout=2)
        return {"ok": r.ok}
    except Exception as e:
        return {"ok": False, "erro": str(e)}


# ==========================================
# 3. STREAM MP3 DO SPOTIFY PARA O ESP32-S3
# ==========================================
def gerar_stream_cliente():
    q = queue.Queue()
    with clientes_lock:
        clientes_mp3.add(q)
    try:
        while True:
            chunk = q.get()
            yield chunk
    finally:
        with clientes_lock:
            clientes_mp3.discard(q)


@app.get("/spotify/stream.mp3")
def spotify_stream():
    return StreamingResponse(
        gerar_stream_cliente(),
        media_type="audio/mpeg"
    )
