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
# 2. FILTROS (ANTI-REMIX + 3 NÍVEIS DE PRECISÃO)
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
        for p in texto.replace("_", " ").split()
        if len(p.strip(" -_.,!?()[]")) >= 2 and p.strip(" -_.,!?()[]").lower() not in ignorar
    ]


def texto_bate_nivel(termo_busca: str, titulo: str, artista: str, nivel: int) -> bool:
    """
    Nivel 1: 100% da banda + 100% da musica (exato)
    Nivel 2: 100% da banda + >= 50% da musica
    Nivel 3: >= 50% da banda + >= 50% da musica
    """
    alvo = f"{artista} {titulo}".replace("_", " ").lower()
    titulo_limpo = titulo.replace("_", " ").lower()

    if " - " in termo_busca:
        parte_banda, parte_musica = termo_busca.split(" - ", 1)
        p_banda = _limpar_palavras(parte_banda)
        p_musica = _limpar_palavras(parte_musica)

        taxa_banda = (sum(1 for p in p_banda if p in alvo) / len(p_banda)) if p_banda else 1.0
        taxa_musica = (sum(1 for p in p_musica if p in titulo_limpo) / len(p_musica)) if p_musica else 1.0

        if nivel == 1:
            return taxa_banda == 1.0 and taxa_musica == 1.0
        elif nivel == 2:
            return taxa_banda == 1.0 and taxa_musica >= 0.5
        else:
            return taxa_banda >= 0.5 and taxa_musica >= 0.5

    # Fallback quando a busca vem sem " - " (ex: ?q=simon+webbe+no+worries)
    p_busca = _limpar_palavras(termo_busca)
    if not p_busca:
        return True
    taxa_total = sum(1 for p in p_busca if p in alvo) / len(p_busca)

    if nivel == 1:
        return taxa_total == 1.0
    elif nivel == 2:
        return taxa_total >= 0.75
    else:
        return taxa_total >= 0.5


# ==========================================
# 3. COLETA DE CANDIDATOS (SEM DUPLICAR CHAMADAS)
# ==========================================
def coletar_soundcloud(termo: str):
    """Retorna lista de (fonte, artista, titulo, url) do SoundCloud."""
    candidatos = []
    cmd = [
        "yt-dlp",
        "--ignore-errors",
        "--no-warnings",
        "--force-ipv4",
        "--match-filter", "duration > 120 & duration < 900",
        "-f", "bestaudio/best",
        "--print", "%(uploader)s\n%(title)s\n%(url)s",
        f"scsearch10:{termo}",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        linhas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
        for i in range(0, len(linhas) - 2, 3):
            artista, titulo, url = linhas[i], linhas[i + 1], linhas[i + 2]
            if url.startswith("http") and not eh_versao_ruim(titulo, termo):
                candidatos.append(("soundcloud", artista, titulo, url))
    except Exception as e:
        print(f"[SOUNDCLOUD] Erro: {e}")
    return candidatos


def descriptografar_url_jiosaavn(enc_url: str) -> str:
    cipher = des(b"38346591", ECB, b"\x00" * 8, pad=None, padmode=PAD_PKCS5)
    enc_bytes = base64.b64decode(enc_url.strip())
    dec_url = cipher.decrypt(enc_bytes).decode("utf-8")
    return dec_url.replace("_96.mp4", "_160.mp4").replace("_320.mp4", "_160.mp4")


def coletar_jiosaavn(termo: str):
    """Retorna lista de (fonte, artista, titulo, url) do JioSaavn."""
    candidatos = []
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
        r = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
        if not r.ok:
            return candidatos

        for item in (r.json().get("results") or []):
            titulo = item.get("title") or termo
            more = item.get("more_info") or {}
            artist_map = more.get("artistMap") or {}
            primarios = [a.get("name", "") for a in (artist_map.get("primary_artists") or [])]
            artista = ", ".join(primarios) or item.get("subtitle", "")
            enc_url = more.get("encrypted_media_url")
            duracao = int(more.get("duration") or 0)
            if enc_url and duracao >= 120 and not eh_versao_ruim(titulo, termo):
                audio_url = descriptografar_url_jiosaavn(enc_url)
                candidatos.append(("jiosaavn", artista, titulo, audio_url))
    except Exception as e:
        print(f"[JIOSAAVN] Erro: {e}")
    return candidatos


def coletar_youtube(termo: str):
    """Retorna lista de (fonte, artista, titulo, url) do YouTube (timeout curto 12s)."""
    candidatos = []
    cmd_ytdlp = [
        "yt-dlp",
        "--no-playlist",
        "--force-ipv4",
        "--no-warnings",
        "--extractor-args", "youtube:player_client=android,ios",
        "--match-filter", "duration > 120 & duration < 900",
        "-f", "bestaudio[ext=m4a]/bestaudio/best",
        "--print", "%(uploader)s\n%(title)s\n%(url)s",
        f"ytsearch4:{termo} official audio",
    ]
    try:
        resultado = subprocess.run(cmd_ytdlp, capture_output=True, text=True, timeout=12)
        linhas = [l.strip() for l in resultado.stdout.strip().splitlines() if l.strip()]
        for i in range(0, len(linhas) - 2, 3):
            artista, titulo, url = linhas[i], linhas[i + 1], linhas[i + 2]
            if url.startswith("http") and not eh_versao_ruim(titulo, termo):
                candidatos.append(("youtube", artista, titulo, url))
    except subprocess.TimeoutExpired:
        print(f"[YOUTUBE] Timeout (12s) para: {termo}")
    except Exception as e:
        print(f"[YOUTUBE] Erro: {e}")
    return candidatos


def coletar_audius(termo: str):
    """Retorna lista de (fonte, artista, titulo, url) do Audius."""
    candidatos = []
    try:
        r = requests.get(
            "https://discoveryprovider.audius.co/v1/tracks/search",
            params={"query": termo, "app_name": "ESP32Jarvis", "limit": 6},
            timeout=8,
        )
        if r.ok:
            for faixa in (r.json().get("data") or []):
                duracao = int(faixa.get("duration") or 0)
                artista = faixa.get("user", {}).get("name", "")
                titulo_faixa = faixa.get("title", termo)
                track_id = faixa.get("id")
                if track_id and duracao >= 120 and not eh_versao_ruim(f"{artista} {titulo_faixa}", termo):
                    stream_url = f"https://discoveryprovider.audius.co/v1/tracks/{track_id}/stream?app_name=ESP32Jarvis"
                    candidatos.append(("audius", artista, titulo_faixa, stream_url))
    except Exception as e:
        print(f"[AUDIUS] Erro: {e}")
    return candidatos


def buscar_melhor_faixa(termo: str):
    """
    1) Coleta candidatos em todos os sites (ordem: SoundCloud -> JioSaavn -> YouTube -> Audius),
       retornando imediatamente se achar Nivel 1 (100% exato).
    2) Se nenhum site tiver Nivel 1, tenta Nivel 2 (100% banda + 50% musica).
    3) Por fim, tenta Nivel 3 (50% banda + 50% musica).
    """
    coletores = [coletar_soundcloud, coletar_jiosaavn, coletar_youtube, coletar_audius]
    todos_candidatos = []

    for coletor in coletores:
        lista = coletor(termo)
        for cand in lista:
            fonte, artista, titulo, url = cand
            if texto_bate_nivel(termo, titulo, artista, nivel=1):
                titulo_completo = f"{artista} - {titulo}" if artista else titulo
                return fonte, titulo_completo, url, 1
        todos_candidatos.extend(lista)

    for nivel in (2, 3):
        for fonte, artista, titulo, url in todos_candidatos:
            if texto_bate_nivel(termo, titulo, artista, nivel=nivel):
                titulo_completo = f"{artista} - {titulo}" if artista else titulo
                return fonte, titulo_completo, url, nivel

    return None


# ==========================================
# 4. STREAM EM TEMPO REAL (/tocar) PARA O ESP32-S3
# ==========================================
@app.get("/tocar")
def tocar_musica(q: str = Query(..., description="Ex: Metallica - Enter Sandman")):
    resultado = buscar_melhor_faixa(q)
    if not resultado:
        return JSONResponse(
            status_code=404,
            content={"erro": "Musica original correspondente nao encontrada em nenhuma fonte"},
        )

    fonte, titulo_encontrado, audio_url, nivel = resultado
    print(f"[TOCAR] Fonte={fonte} | Nivel={nivel} | Titulo={titulo_encontrado}")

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
        "X-Nivel": str(nivel),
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

    resultado = buscar_melhor_faixa(termo)
    if resultado:
        _, titulo, stream_url, _ = resultado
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
