import base64
import hashlib
import os
import subprocess
import tempfile
import threading
import requests
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pyDes import des, ECB, PAD_PKCS5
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
# 2. FILTROS (ANTI-REMIX + BANDA 50% / MÚSICA 50%)
# ==========================================
def eh_versao_ruim(titulo: str, termo_busca: str) -> bool:
    t = titulo.lower()
    q = termo_busca.lower()
    bloqueadas = [
        "remix", "dance", "club", "techno", "house",
        "karaoke", "instrumental", "cover", "8d", "slowed", "sped up",
    ]
    for palavra in bloqueadas:
        if palavra in t and palavra not in q:
            return True
    return False


def _limpar_palavras(texto: str):
    ignorar = {"the", "a", "o", "de", "da", "do", "and", "of", "in", "ft", "feat", "with"}
    return [
        p.strip(" -_.,!?()[]").lower()
        for p in texto.split()
        if len(p.strip(" -_.,!?()[]")) >= 2 and p.strip(" -_.,!?()[]").lower() not in ignorar
    ]


def texto_bate_com_busca(termo_busca: str, titulo: str, artista: str = "") -> bool:
    """
    Se a busca tiver ' - ' (ex: 'Simon Webbe - No Worries'):
      Exige pelo menos 50% de acerto na BANDA e pelo menos 50% na MUSICA.
    Se nao tiver ' - ' (ex: 'simon webbe no worries'):
      Exige pelo menos 75% das palavras batendo no conjunto artista+titulo.
    """
    alvo = f"{artista} {titulo}".lower()

    if " - " in termo_busca:
        parte_banda, parte_musica = termo_busca.split(" - ", 1)
        palavras_banda = _limpar_palavras(parte_banda)
        palavras_musica = _limpar_palavras(parte_musica)

        ok_banda = True
        if palavras_banda:
            acertos_banda = sum(1 for p in palavras_banda if p in alvo)
            ok_banda = (acertos_banda / len(palavras_banda)) >= 0.5

        ok_musica = True
        if palavras_musica:
            acertos_musica = sum(1 for p in palavras_musica if p in titulo.lower())
            ok_musica = (acertos_musica / len(palavras_musica)) >= 0.5

        return ok_banda and ok_musica

    # Fallback quando a busca vem sem " - "
    palavras_busca = _limpar_palavras(termo_busca)
    if not palavras_busca:
        return True
    acertos = sum(1 for p in palavras_busca if p in alvo)
    return (acertos / len(palavras_busca)) >= 0.75


# ==========================================
# 3. FONTES DE ÁUDIO (SC -> JIOSAAVN -> YT -> AUDIUS)
# ==========================================
def buscar_soundcloud_completo(termo: str):
    """1) SoundCloud via yt-dlp (filtrando > 2 min, sem remix e conferindo ARTISTA + TITULO)."""
    cmd = [
        "yt-dlp",
        "--ignore-errors",
        "--no-warnings",
        "--force-ipv4",
        "--match-filter", "duration > 120 & duration < 900",
        "-f", "bestaudio/best",
        "--print", "%(uploader)s\n%(title)s\n%(url)s",
        f"scsearch8:{termo}",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        linhas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
        for i in range(0, len(linhas) - 2, 3):
            artista = linhas[i]
            titulo = linhas[i + 1]
            url = linhas[i + 2]
            if (
                url.startswith("http")
                and not eh_versao_ruim(titulo, termo)
                and texto_bate_com_busca(termo, titulo, artista)
            ):
                titulo_completo = f"{artista} - {titulo}" if artista else titulo
                return titulo_completo, url
    except Exception as e:
        print(f"[SOUNDCLOUD] Erro: {e}")
    return None


def descriptografar_url_jiosaavn(enc_url: str) -> str:
    """Descriptografa a URL de audio da CDN do JioSaavn (DES-ECB)."""
    cipher = des(b"38346591", ECB, b"\x00" * 8, pad=None, padmode=PAD_PKCS5)
    enc_bytes = base64.b64decode(enc_url.strip())
    dec_url = cipher.decrypt(enc_bytes).decode("utf-8")
    return dec_url.replace("_96.mp4", "_160.mp4").replace("_320.mp4", "_160.mp4")


def buscar_jiosaavn(termo: str):
    """2) JioSaavn (API aberta, rapida e conferindo ARTISTA + MUSICA)."""
    try:
        url = "https://www.jiosaavn.com/api.php"
        params = {
            "__call": "search.getResults",
            "q": termo,
            "p": 1,
            "n": 8,
            "_format": "json",
            "_marker": 0,
            "api_version": 4,
            "ctx": "web6dot0",
        }
        headers = {"User-Agent": "Mozilla/5.0"}
        r = requests.get(url, params=params, headers=headers, timeout=8)
        if not r.ok:
            return None

        results = r.json().get("results") or []
        for item in results:
            titulo = item.get("title") or termo
            more = item.get("more_info") or {}
            artist_map = more.get("artistMap") or {}
            primarios = [a.get("name", "") for a in (artist_map.get("primary_artists") or [])]
            artista = ", ".join(primarios) or item.get("subtitle", "")

            enc_url = more.get("encrypted_media_url")
            duracao = int(more.get("duration") or 0)

            if (
                enc_url
                and duracao >= 120
                and not eh_versao_ruim(titulo, termo)
                and texto_bate_com_busca(termo, titulo, artista)
            ):
                audio_url = descriptografar_url_jiosaavn(enc_url)
                titulo_completo = f"{artista} - {titulo}" if artista else titulo
                return titulo_completo, audio_url
    except Exception as e:
        print(f"[JIOSAAVN] Erro: {e}")
    return None


def buscar_youtube_url(termo: str):
    """3) YouTube via yt-dlp com timeout curto (12s) para nao travar o ESP32-S3."""
    cmd_ytdlp = [
        "yt-dlp",
        "--no-playlist",
        "--force-ipv4",
        "--no-warnings",
        "--extractor-args", "youtube:player_client=android,ios",
        "--match-filter", "duration > 120 & duration < 900",
        "-f", "bestaudio[ext=m4a]/bestaudio/best",
        "--print", "%(uploader)s\n%(title)s\n%(url)s",
        f"ytsearch3:{termo} official audio",
    ]
    try:
        resultado = subprocess.run(cmd_ytdlp, capture_output=True, text=True, timeout=12)
        linhas = [l.strip() for l in resultado.stdout.strip().splitlines() if l.strip()]
        for i in range(0, len(linhas) - 2, 3):
            artista = linhas[i]
            titulo = linhas[i + 1]
            url = linhas[i + 2]
            if (
                url.startswith("http")
                and not eh_versao_ruim(titulo, termo)
                and texto_bate_com_busca(termo, titulo, artista)
            ):
                return titulo, url
    except subprocess.TimeoutExpired:
        print(f"[YOUTUBE] Timeout (12s) para: {termo}")
    except Exception as e:
        print(f"[YOUTUBE] Erro: {e}")
    return None


def buscar_audius(termo: str):
    """4) Audius (ultimo fallback, filtrado > 2 min, sem remix e batendo busca)."""
    try:
        r = requests.get(
            "https://discoveryprovider.audius.co/v1/tracks/search",
            params={"query": termo, "app_name": "ESP32Jarvis", "limit": 6},
            timeout=8,
        )
        if r.ok:
            items = r.json().get("data") or []
            for faixa in items:
                duracao = int(faixa.get("duration") or 0)
                artista = faixa.get("user", {}).get("name", "")
                titulo_faixa = faixa.get("title", termo)
                titulo_completo = f"{artista} - {titulo_faixa}" if artista else titulo_faixa
                track_id = faixa.get("id")
                if (
                    track_id
                    and duracao >= 120
                    and not eh_versao_ruim(titulo_completo, termo)
                    and texto_bate_com_busca(termo, titulo_faixa, artista)
                ):
                    stream_url = f"https://discoveryprovider.audius.co/v1/tracks/{track_id}/stream?app_name=ESP32Jarvis"
                    return titulo_completo, stream_url
    except Exception as e:
        print(f"[AUDIUS] Erro: {e}")
    return None


# ==========================================
# 4. STREAM EM TEMPO REAL (/tocar) PARA O ESP32-S3
# ==========================================
@app.get("/tocar")
def tocar_musica(q: str = Query(..., description="Ex: Metallica - Enter Sandman")):
    fontes = [
        ("soundcloud", buscar_soundcloud_completo),
        ("jiosaavn", buscar_jiosaavn),
        ("youtube", buscar_youtube_url),
        ("audius", buscar_audius),
    ]

    fonte = ""
    titulo_encontrado = q
    audio_url = ""

    for nome_fonte, func_busca in fontes:
        res = func_busca(q)
        if res:
            titulo_encontrado, audio_url = res
            fonte = nome_fonte
            break

    if not audio_url:
        return JSONResponse(
            status_code=404,
            content={"erro": "Musica original correspondente nao encontrada em nenhuma fonte"},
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
# 5. CACHE / DOWNLOAD MP3 COMPLETO (/music/play e /music/stream.mp3)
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

    fontes = [buscar_soundcloud_completo, buscar_jiosaavn, buscar_youtube_url, buscar_audius]
    for func_busca in fontes:
        res = func_busca(termo)
        if res:
            titulo, stream_url = res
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
