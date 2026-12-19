import os
import subprocess
import tempfile
import threading
import requests
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, StreamingResponse
from shazamio import Shazam

app = FastAPI(title="ESP32 Radio Shazam & Music API")
shazam = Shazam()

player_state = {
    "tocando": False,
    "titulo": "",
    "url_origem": "",
    "stream_url": "",
}
state_lock = threading.Lock()


@app.get("/", response_class=HTMLResponse)
def home():
    return """
    <html>
        <head><title>Radio Shazam & Music API</title></head>
        <body style="font-family: sans-serif; max-width: 650px; margin: 40px auto;">
            <h2>Servidor ShazamIO + Music Player Online!</h2>
            <p><b>1. Shazam (Rádios):</b> <code>/identificar?url=URL_DA_RADIO</code></p>
            <p><b>2. Tocar Música (Busca):</b> <code>/music/play?q=Metallica+Enter+Sandman</code></p>
            <p><b>3. Tocando Agora:</b> <a href="/music/nowplaying"><code>/music/nowplaying</code></a></p>
            <p><b>4. Stream MP3 (ESP32-S3):</b> <a href="/music/stream.mp3"><code>/music/stream.mp3</code></a></p>
            <p><b>5. Parar:</b> <a href="/music/stop"><code>/music/stop</code></a></p>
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
# 2. BUSCA DE ÁUDIO SEM DRM (SOUNDCLOUD + AUDIUS)
# ==========================================
def buscar_soundcloud_sem_drm(termo: str):
    cmd = [
        "yt-dlp",
        "--ignore-errors",
        "--no-warnings",
        "--max-downloads", "1",
        "-f", "bestaudio/best",
        "--print", "%(title)s\n%(webpage_url)s\n%(url)s",
        f"scsearch5:{termo}",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    linhas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
    if len(linhas) >= 3 and linhas[2].startswith("http"):
        return linhas[0], linhas[1], linhas[2]
    return None


def buscar_audius(termo: str):
    try:
        r = requests.get(
            "https://discoveryprovider.audius.co/v1/tracks/search",
            params={"query": termo, "app_name": "ESP32Jarvis"},
            timeout=8,
        )
        if r.ok:
            items = r.json().get("data") or []
            if items:
                faixa = items[0]
                track_id = faixa.get("id")
                titulo = f"{faixa.get('user', {}).get('name', '')} - {faixa.get('title', termo)}"
                stream_url = f"https://discoveryprovider.audius.co/v1/tracks/{track_id}/stream?app_name=ESP32Jarvis"
                permalink = f"https://audius.co{faixa.get('permalink', '')}"
                return titulo, permalink, stream_url
    except Exception:
        pass
    return None


@app.get("/music/play")
def music_play(
    q: str = Query(..., description="Nome da musica/artista ou link direto")
):
    try:
        resultado = None

        if q.startswith("http"):
            cmd = [
                "yt-dlp",
                "--no-playlist",
                "--no-warnings",
                "-f", "bestaudio/best",
                "--print", "%(title)s\n%(webpage_url)s\n%(url)s",
                q,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            linhas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
            if len(linhas) >= 3:
                resultado = (linhas[0], linhas[1], linhas[2])
        else:
            # 1º: Tenta SoundCloud saltando automaticamente faixas com DRM
            resultado = buscar_soundcloud_sem_drm(q)
            # 2º: Se não achar, tenta a API aberta da Audius
            if not resultado:
                resultado = buscar_audius(q)

        if not resultado:
            return {
                "ok": False,
                "erro": "Nao foi possivel encontrar stream sem DRM para esta musica",
            }

        titulo, webpage_url, stream_url = resultado
        with state_lock:
            player_state["tocando"] = True
            player_state["titulo"] = titulo
            player_state["url_origem"] = webpage_url
            player_state["stream_url"] = stream_url

        return {
            "ok": True,
            "tocando": True,
            "titulo": titulo,
            "url_origem": webpage_url,
            "stream_mp3": "/music/stream.mp3",
        }

    except Exception as e:
        return {"ok": False, "erro": str(e)}


@app.get("/music/nowplaying")
def music_nowplaying():
    with state_lock:
        return {
            "ok": player_state["tocando"],
            "tocando": player_state["tocando"],
            "titulo": player_state["titulo"],
            "url_origem": player_state["url_origem"],
        }


@app.get("/music/stop")
def music_stop():
    with state_lock:
        player_state["tocando"] = False
        player_state["titulo"] = ""
        player_state["url_origem"] = ""
        player_state["stream_url"] = ""
    return {"ok": True, "tocando": False}


# ==========================================
# 3. STREAM MP3 EM TEMPO REAL PARA O ESP32-S3
# ==========================================
def gerar_stream_mp3(audio_url: str):
    ffmpeg_cmd = [
        "ffmpeg",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", audio_url,
        "-vn",
        "-acodec", "libmp3lame",
        "-ar", "44100",
        "-ac", "2",
        "-b:a", "128k",
        "-f", "mp3",
        "pipe:1",
    ]
    proc = subprocess.Popen(
        ffmpeg_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            yield chunk
    finally:
        proc.kill()


@app.get("/music/stream.mp3")
def music_stream(
    q: str = Query(None, description="Opcional: busca e toca diretamente")
):
    if q:
        res = music_play(q=q)
        if not res.get("ok"):
            return res

    with state_lock:
        stream_url = player_state["stream_url"]

    if not stream_url:
        return {"ok": False, "erro": "Nenhuma musica selecionada. Use /music/play?q=..."}

    return StreamingResponse(
        gerar_stream_mp3(stream_url),
        media_type="audio/mpeg",
    )
