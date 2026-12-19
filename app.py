import hashlib
import os
import subprocess
import tempfile
import threading
import requests
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, HTMLResponse
from shazamio import Shazam

app = FastAPI(title="ESP32 Radio Shazam & Spotify API")
shazam = Shazam()

player_state = {
    "tocando": False,
    "titulo": "",
    "url_origem": "",
    "stream_url": "",
    "mp3_path": "",
}
state_lock = threading.Lock()

# Cache das playlists carregadas da sua conta do Spotify
spotify_cache = {
    "playlists": [],  # lista de dicts: {"id": str, "nome": str, "qtd": int}
    "faixas_por_id": {},
}

SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
SPOTIFY_REFRESH_TOKEN = os.environ.get("SPOTIFY_REFRESH_TOKEN", "").strip()
SPOTIFY_USER_ID = os.environ.get("SPOTIFY_USER_ID", "").strip()


@app.get("/", response_class=HTMLResponse)
def home():
    return "<h2>Servidor ShazamIO + Spotify Real Online!</h2>"


# ==========================================
# 0. AUTENTICAÇÃO NA API OFICIAL DO SPOTIFY
# ==========================================
def obter_token_spotify():
    """Obtém Access Token do Spotify via Refresh Token (playlists privadas + públicas)
    ou Client Credentials (playlists públicas do SPOTIFY_USER_ID)."""
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        return None

    try:
        if SPOTIFY_REFRESH_TOKEN:
            resp = requests.post(
                "https://accounts.spotify.com/api/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": SPOTIFY_REFRESH_TOKEN,
                },
                auth=(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET),
                timeout=10,
            )
            if resp.ok:
                return resp.json().get("access_token")

        # Fallback: playlists públicas usando apenas Client ID + Secret + User ID
        resp = requests.post(
            "https://accounts.spotify.com/api/token",
            data={"grant_type": "client_credentials"},
            auth=(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET),
            timeout=10,
        )
        if resp.ok:
            return resp.json().get("access_token")
    except Exception as e:
        print(f"[ERRO TOKEN SPOTIFY] {e}")
    return None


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
# 2. PLAYLISTS REAIS DO SPOTIFY, AUTOCOMPLETE E BUSCA
# ==========================================
@app.get("/music/playlists")
def get_playlists():
    """Busca as playlists reais da sua conta no Spotify."""
    token = obter_token_spotify()
    if not token:
        return {
            "ok": False,
            "erro": "Configure SPOTIFY_CLIENT_ID e SPOTIFY_CLIENT_SECRET no Render",
            "total": 0,
            "playlists": [],
        }

    headers = {"Authorization": f"Bearer {token}"}
    try:
        if SPOTIFY_REFRESH_TOKEN:
            url = "https://api.spotify.com/v1/me/playlists?limit=30"
        elif SPOTIFY_USER_ID:
            url = f"https://api.spotify.com/v1/users/{SPOTIFY_USER_ID}/playlists?limit=30"
        else:
            return {
                "ok": False,
                "erro": "Configure SPOTIFY_REFRESH_TOKEN ou SPOTIFY_USER_ID no Render",
                "total": 0,
                "playlists": [],
            }

        r = requests.get(url, headers=headers, timeout=10)
        if not r.ok:
            return {"ok": False, "erro": f"Spotify HTTP {r.status_code}", "total": 0, "playlists": []}

        items = r.json().get("items") or []
        lista_formatada = []
        for idx, pl in enumerate(items):
            if not pl:
                continue
            lista_formatada.append({
                "id": idx,
                "spotify_id": pl.get("id", ""),
                "nome": pl.get("name", "Sem nome"),
                "qtd": pl.get("tracks", {}).get("total", 0),
            })

        spotify_cache["playlists"] = lista_formatada
        return {
            "ok": True,
            "total": len(lista_formatada),
            "playlists": [{"id": p["id"], "nome": p["nome"], "qtd": p["qtd"]} for p in lista_formatada],
        }
    except Exception as e:
        return {"ok": False, "erro": str(e), "total": 0, "playlists": []}


@app.get("/music/playlist/{pl_id}")
def get_playlist_tracks(pl_id: int):
    """Retorna as musicas ('Artista - Musica') da playlist real escolhida no Spotify."""
    if not spotify_cache["playlists"]:
        get_playlists()

    playlists = spotify_cache["playlists"]
    if not (0 <= pl_id < len(playlists)):
        return {"ok": False, "faixas": []}

    pl_info = playlists[pl_id]
    sp_id = pl_info["spotify_id"]

    token = obter_token_spotify()
    if not token:
        return {"ok": False, "faixas": []}

    try:
        headers = {"Authorization": f"Bearer {token}"}
        url = f"https://api.spotify.com/v1/playlists/{sp_id}/tracks?limit=50"
        r = requests.get(url, headers=headers, timeout=10)
        if not r.ok:
            return {"ok": False, "faixas": []}

        faixas = []
        for item in r.json().get("items") or []:
            track = item.get("track")
            if not track:
                continue
            nome_musica = track.get("name", "").strip()
            artistas = [a.get("name", "").strip() for a in (track.get("artists") or []) if a.get("name")]
            artista_str = ", ".join(artistas)
            if nome_musica:
                faixas.append(f"{artista_str} - {nome_musica}" if artista_str else nome_musica)

        return {"ok": True, "nome": pl_info["nome"], "faixas": faixas}
    except Exception as e:
        return {"ok": False, "erro": str(e), "faixas": []}


@app.get("/music/suggest")
def music_suggest(q: str = Query(...)):
    """Retorna sugestao de autocompletar rapida para o teclado do ESP32"""
    termo = q.strip()
    if len(termo) < 2:
        return {"ok": False, "sugestao": ""}
    try:
        r = requests.get(
            "https://discoveryprovider.audius.co/v1/tracks/search",
            params={"query": termo, "app_name": "ESP32Jarvis", "limit": 1},
            timeout=5,
        )
        if r.ok:
            items = r.json().get("data") or []
            if items:
                artista = items[0].get("user", {}).get("name", "")
                titulo = items[0].get("title", "")
                sug = f"{artista} - {titulo}" if artista else titulo
                return {"ok": True, "sugestao": sug[:40]}
    except Exception:
        pass
    return {"ok": False, "sugestao": ""}


@app.get("/music/search_list")
def music_search_list(q: str = Query(...), limit: int = 10):
    """Busca ate 10 faixas de uma banda/termo para tocar em sequencia no ESP32"""
    try:
        cmd = [
            "yt-dlp",
            "--ignore-errors",
            "--no-warnings",
            "--flat-playlist",
            "--print", "%(title)s",
            f"ytsearch{limit}:{q} official audio",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        faixas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
        if not faixas:
            faixas = [q]
        return {"ok": True, "faixas": faixas[:limit]}
    except Exception as e:
        return {"ok": True, "faixas": [q], "aviso": str(e)}


# ==========================================
# 3. EXTRAÇÃO COMPLETA E STREAM MP3 (SEM CORTES)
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
        "--match-filter", "duration > 60 & duration < 900",
        "-f", "bestaudio/best",
        "-x",
        "--audio-format", "mp3",
        "--audio-quality", "128K",
        "--print", "after_move:%(title)s\n%(webpage_url)s",
        "-o", template_saida,
        f"ytsearch3:{termo} audio",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    if os.path.exists(destino_mp3) and os.path.getsize(destino_mp3) > 50000:
        linhas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
        titulo = linhas[0] if len(linhas) >= 1 else termo
        webpage_url = linhas[1] if len(linhas) >= 2 else ""
        return titulo, webpage_url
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


def buscar_soundcloud_completo(termo: str):
    cmd = [
        "yt-dlp",
        "--ignore-errors",
        "--no-warnings",
        "--match-filter", "duration > 110",
        "--max-downloads", "1",
        "-f", "bestaudio/best",
        "--print", "%(title)s\n%(webpage_url)s\n%(url)s",
        f"scsearch8:{termo}",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    linhas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
    if len(linhas) >= 3 and linhas[2].startswith("http"):
        return linhas[0], linhas[1], linhas[2]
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
        return termo, "", destino_mp3

    limpar_cache_tmp(manter_arquivo=destino_mp3)

    yt_res = baixar_youtube_completo(termo, destino_mp3)
    if yt_res:
        titulo, webpage_url = yt_res
        return titulo, webpage_url, destino_mp3

    fallback = buscar_audius(termo) or buscar_soundcloud_completo(termo)
    if fallback:
        titulo, webpage_url, stream_url = fallback
        if converter_url_para_mp3(stream_url, destino_mp3):
            return titulo, webpage_url, destino_mp3

    return None


@app.get("/music/play")
def music_play(q: str = Query(...)):
    try:
        resultado = preparar_faixa_mp3(q)
        if not resultado:
            return {"ok": False, "erro": "Nao foi possivel baixar a faixa completa"}

        titulo, webpage_url, mp3_path = resultado
        with state_lock:
            player_state["tocando"] = True
            player_state["titulo"] = titulo
            player_state["url_origem"] = webpage_url
            player_state["stream_url"] = ""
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
