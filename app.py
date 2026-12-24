import hashlib
import os
import subprocess
import tempfile
import threading
import requests
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from shazamio import Shazam

app = FastAPI(title="ESP32 Radio Shazam & Playlist API")
shazam = Shazam()

player_state = {
    "tocando": False,
    "titulo": "",
    "mp3_path": "",
}
state_lock = threading.Lock()


@app.get("/", response_class=HTMLResponse)
def home():
    return "<h2>Servidor ShazamIO + Playlist ESP32 Online!</h2>"


@app.get("/ping")
def ping():
    """Rota leve para o ESP32-S3 manter o Render acordado (a cada 13 min)."""
    return {"status": "ok"}


# ==========================================
# 1. SHAZAM (RÁDIOS)
# ==========================================
@app.get("/identificar")
async def identificar(url: str = Query(...)):
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        caminho_audio = tmp.name

    try:
        comando = [
            "ffmpeg", "-y", "-user_agent", "Mozilla/5.0",
            "-i", url, "-t", "5", "-vn",
            "-acodec", "libmp3lame", "-ar", "44100", "-ac", "1",
            caminho_audio,
        ]
        subprocess.run(comando, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)

        if not os.path.exists(caminho_audio) or os.path.getsize(caminho_audio) < 1000:
            return {"ok": False, "artista": "", "musica": "", "erro": "Falha ao capturar audio"}

        resultado = await shazam.recognize(caminho_audio)
        track = resultado.get("track", {})
        if track:
            return {
                "ok": True,
                "artista": track.get("subtitle", "Desconhecido"),
                "musica": track.get("title", "Desconhecida"),
            }
        return {"ok": False, "artista": "", "musica": "", "erro": "Musica nao identificada"}
    except Exception as e:
        return {"ok": False, "artista": "", "musica": "", "erro": str(e)}
    finally:
        if os.path.exists(caminho_audio):
            os.remove(caminho_audio)


# ==========================================
# 2. BUSCA DE ÁUDIO (YOUTUBE + SOUNDCLOUD FILTRADO)
# ==========================================
def eh_versao_ruim(titulo: str, termo_busca: str) -> bool:
    t = titulo.lower()
    q = termo_busca.lower()
    bloqueadas = ["remix", "dance", "club", "techno", "house", "karaoke", "instrumental", "cover", "8d", "slowed", "sped up"]
    for palavra in bloqueadas:
        if palavra in t and palavra not in q:
            return True
    return False


def buscar_soundcloud_completo(termo: str):
    """Fallback via SoundCloud filtrando musicas completas e sem remix."""
    cmd = [
        "yt-dlp",
        "--ignore-errors",
        "--no-warnings",
        "--force-ipv4",
        "--match-filter", "duration > 120 & duration < 900",
        "-f", "bestaudio/best",
        "--print", "%(title)s\n%(url)s",
        f"scsearch6:{termo}",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        linhas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
        # Le em pares: titulo, url
        for i in range(0, len(linhas) - 1, 2):
            titulo = linhas[i]
            url = linhas[i + 1]
            if url.startswith("http") and not eh_versao_ruim(titulo, termo):
                return titulo, url
    except Exception as e:
        print(f"[SOUNDCLOUD] Erro: {e}")
    return None


# ==========================================
# 3. STREAM EM TEMPO REAL (/tocar) PARA O ESP32-S3
# ==========================================
@app.get("/tocar")
def tocar_musica(q: str = Query(..., description="Ex: Metallica - Enter Sandman")):
    audio_url = ""
    fonte = ""
    titulo_encontrado = q

    # 1. Tenta YouTube primeiro (versao completa > 2 min, IPv4 forcado)
    cmd_ytdlp = [
        "yt-dlp",
        "--no-playlist",
        "--force-ipv4",
        "--no-warnings",
        "--extractor-args", "youtube:player_client=android,ios",
        "--match-filter", "duration > 120 & duration < 900",
        "-f", "bestaudio[ext=m4a]/bestaudio/best",
        "--print", "%(title)s\n%(url)s",
        f"ytsearch3:{q} official audio",
    ]
    try:
        resultado = subprocess.run(cmd_ytdlp, capture_output=True, text=True, timeout=35)
        linhas = [l.strip() for l in resultado.stdout.strip().splitlines() if l.strip()]
        for i in range(0, len(linhas) - 1, 2):
            if linhas[i + 1].startswith("http") and not eh_versao_ruim(linhas[i], q):
                titulo_encontrado = linhas[i]
                audio_url = linhas[i + 1]
                fonte = "youtube"
                break
    except subprocess.TimeoutExpired:
        print(f"[TOCAR] YouTube deu timeout para: {q}")
    except Exception as e:
        print(f"[TOCAR] Erro YouTube: {e}")

    # 2. Fallback direto para SoundCloud (pulando o Audius que so tem remix!)
    if not audio_url:
        sc = buscar_soundcloud_completo(q)
        if sc:
            titulo_encontrado, audio_url = sc
            fonte = "soundcloud"

    if not audio_url:
        return JSONResponse(
            status_code=404,
            content={"erro": "Musica original completa nao encontrada"},
        )

    print(f"[TOCAR] Fonte={fonte} | Titulo={titulo_encontrado}")

    cmd_ffmpeg = [
        "ffmpeg",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", audio_url,
        "-vn",
        "-acodec", "libmp3lame",
        "-ab", "128k",
        "-ar", "44100",
        "-ac", "2",
        "-f", "mp3",
        "pipe:1",
    ]

    proc = subprocess.Popen(cmd_ffmpeg, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def gerar_stream():
        try:
            while True:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                yield chunk
        finally:
            proc.terminate()

    headers = {
        "X-Fonte": fonte,
        "X-Titulo": titulo_encontrado[:80],
    }
    return StreamingResponse(gerar_stream(), media_type="audio/mpeg", headers=headers)

# ==========================================
# 4. CACHE / DOWNLOAD MP3 COMPLETO (/music/play e /music/stream.mp3)
# ==========================================
def limpar_cache_tmp(manter_arquivo: str = ""):
    try:
        for nome in os.listdir("/tmp"):
            if nome.startswith("esp32_track_"):
                caminho = os.path.join("/tmp", nome)
                if manter_arquivo and caminho == manter_arquivo:
                    continue
                try:
                    os.remove(caminho)
                except Exception:
                    pass
    except Exception:
        pass


def baixar_youtube_completo(termo: str, destino_mp3: str):
    template_saida = destino_mp3.replace(".mp3", ".%(ext)s")
    cmd = [
        "yt-dlp",
        "--ignore-errors",
        "--no-warnings",
        "--no-playlist",
        "--force-ipv4",
        "--extractor-args", "youtube:player_client=android,ios",
        "--match-filter", "duration > 60 & duration < 900",
        "-f", "bestaudio/best",
        "-x",
        "--audio-format", "mp3",
        "--audio-quality", "128K",
        "--print", "after_move:%(title)s",
        "-o", template_saida,
        f"ytsearch3:{termo} audio",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    if os.path.exists(destino_mp3) and os.path.getsize(destino_mp3) > 50000:
        linhas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
        titulo = linhas[0] if linhas else termo
        return titulo
    return None


def converter_url_para_mp3(audio_url: str, destino_mp3: str) -> bool:
    ffmpeg_cmd = [
        "ffmpeg",
        "-y",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", audio_url,
        "-vn",
        "-acodec", "libmp3lame",
        "-ar", "44100",
        "-ac", "2",
        "-b:a", "128k",
        destino_mp3,
    ]
    subprocess.run(ffmpeg_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
    return os.path.exists(destino_mp3) and os.path.getsize(destino_mp3) > 50000


def preparar_faixa_mp3(termo: str):
    track_hash = hashlib.md5(termo.lower().strip().encode("utf-8")).hexdigest()
    destino_mp3 = f"/tmp/esp32_track_{track_hash}.mp3"

    if os.path.exists(destino_mp3) and os.path.getsize(destino_mp3) > 50000:
        return termo, destino_mp3

    limpar_cache_tmp(manter_arquivo=destino_mp3)

    titulo_yt = baixar_youtube_completo(termo, destino_mp3)
    if titulo_yt:
        return titulo_yt, destino_mp3

    fallback = buscar_audius(termo) or buscar_soundcloud_completo(termo)
    if fallback:
        titulo, stream_url = fallback
        if converter_url_para_mp3(stream_url, destino_mp3):
            return titulo, destino_mp3

    return None


@app.get("/music/play")
def music_play(q: str = Query(...)):
    try:
        resultado = preparar_faixa_mp3(q)
        if not resultado:
            return {"ok": False, "erro": "Nao foi possivel baixar a faixa completa"}

        titulo, mp3_path = resultado
        with state_lock:
            player_state["tocando"] = True
            player_state["titulo"] = titulo
            player_state["mp3_path"] = mp3_path

        return {"ok": True, "tocando": True, "titulo": titulo, "stream_mp3": "/music/stream.mp3"}
    except Exception as e:
        return {"ok": False, "erro": str(e)}


@app.get("/music/stream.mp3")
def music_stream(q: str = Query(None)):
    if q:
        res = music_play(q=q)
        if not res.get("ok"):
            return res

    with state_lock:
        mp3_path = player_state["mp3_path"]

    if not mp3_path or not os.path.exists(mp3_path):
        return {"ok": False, "erro": "Nenhuma musica preparada"}

    return FileResponse(mp3_path, media_type="audio/mpeg")
