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

# Playlists prontas (você pode editar ou adicionar quantas quiser aqui!)
PLAYLISTS = [
    {
        "nome": "Rock & Metal",
        "faixas": [
            "Metallica - Enter Sandman",
            "Black Sabbath - Paranoid",
            "Iron Maiden - The Trooper",
            "AC/DC - Back In Black",
            "Led Zeppelin - Stairway to Heaven",
            "Motorhead - Ace of Spades",
            "Soundgarden - Black Hole Sun",
            "Rage Against The Machine - Killing In The Name",
        ],
    },
    {
        "nome": "MPB & Brasil",
        "faixas": [
            "Alceu Valenca - Anunciacao",
            "Alceu Valenca - Tu Vens",
            "Jorge Ben Jor - Chove Chuva",
            "Zeca Pagodinho - Camarao Que Dorme a Onda Leva",
            "Vanessa da Mata - Ai Ai Ai",
            "Gabriel O Pensador - Ate Quando",
            "Maskavo - Asas",
        ],
    },
    {
        "nome": "Synth & 80s",
        "faixas": [
            "Depeche Mode - Enjoy the Silence",
            "Information Society - What's On Your Mind",
            "Phil Collins - In The Air Tonight",
            "Genesis - Land of Confusion",
            "Moby - Porcelain",
            "Tame Impala - The Less I Know The Better",
        ],
    },
    {
        "nome": "Reggae & Vibe",
        "faixas": [
            "Bob Marley - Three Little Birds",
            "Bob Marley - Is This Love",
            "Mano Chao - Me Gustas Tu",
            "Ventania - Cogumelos Azuis",
            "Chet Faker - Gold",
        ],
    },
]


@app.get("/", response_class=HTMLResponse)
def home():
    return "<h2>Servidor ShazamIO + Spotify/Music Player Online!</h2>"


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
# 2. AUTOCOMPLETE, PLAYLISTS E MIX DE BANDA
# ==========================================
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


@app.get("/music/playlists")
def get_playlists():
    return {
        "ok": True,
        "total": len(PLAYLISTS),
        "playlists": [{"id": i, "nome": p["nome"], "qtd": len(p["faixas"])} for i, p in enumerate(PLAYLISTS)],
    }


@app.get("/music/playlist/{pl_id}")
def get_playlist_tracks(pl_id: int):
    if 0 <= pl_id < len(PLAYLISTS):
        return {"ok": True, "nome": PLAYLISTS[pl_id]["nome"], "faixas": PLAYLISTS[pl_id]["faixas"]}
    return {"ok": False, "faixas": []}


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
            f"scsearch{limit}:{q}",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        faixas = [l.strip() for l in proc.stdout.strip().splitlines() if l.strip()]
        if not faixas:
            faixas = [q]
        return {"ok": True, "faixas": faixas[:limit]}
    except Exception as e:
        return {"ok": True, "faixas": [q], "aviso": str(e)}


# ==========================================
# 3. EXTRAÇÃO E STREAM MP3 PARA O ESP32-S3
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
def music_play(q: str = Query(...)):
    try:
        resultado = buscar_soundcloud_sem_drm(q)
        if not resultado:
            resultado = buscar_audius(q)
        if not resultado:
            return {"ok": False, "erro": "Nao foi possivel encontrar stream sem DRM"}

        titulo, webpage_url, stream_url = resultado
        with state_lock:
            player_state["tocando"] = True
            player_state["titulo"] = titulo
            player_state["url_origem"] = webpage_url
            player_state["stream_url"] = stream_url

        return {"ok": True, "tocando": True, "titulo": titulo, "stream_mp3": "/music/stream.mp3"}
    except Exception as e:
        return {"ok": False, "erro": str(e)}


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
    proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            yield chunk
    finally:
        proc.kill()


@app.get("/music/stream.mp3")
def music_stream(q: str = Query(None)):
    if q:
        res = music_play(q=q)
        if not res.get("ok"):
            return res

    with state_lock:
        stream_url = player_state["stream_url"]

    if not stream_url:
        return {"ok": False, "erro": "Nenhuma musica selecionada"}

    return StreamingResponse(gerar_stream_mp3(stream_url), media_type="audio/mpeg")
