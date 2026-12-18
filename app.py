import os
import subprocess
import tempfile
import random
import spotipy
from spotipy.oauth2 import SpotifyOAuth
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, StreamingResponse
from shazamio import Shazam

app = FastAPI(title="ESP32 Radio & Spotify API")
shazam = Shazam()

# Estado da faixa atual tocando no stream do Spotify
estado_spotify = {
    "playlist_id": "",
    "artista": "",
    "musica": "",
    "indice": 0,
    "total": 0
}

def get_spotify_client():
    client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("SPOTIFY_REFRESH_TOKEN", "").strip()
    if not (client_id and client_secret and refresh_token):
        return None

    oauth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri="http://127.0.0.1:8888/callback",
        scope="playlist-read-private playlist-read-collaborative user-library-read user-read-playback-state user-read-currently-playing"
    )
    token_info = oauth.refresh_access_token(refresh_token)
    return spotipy.Spotify(auth=token_info["access_token"])


@app.get("/", response_class=HTMLResponse)
def home():
    return """
    <html>
        <head><title>Radio Shazam & Spotify API</title></head>
        <body style="font-family: sans-serif; max-width: 600px; margin: 40px auto;">
            <h2>Servidor ShazamIO + Spotify Online!</h2>
            <p>Shazam: <code>/identificar?url=URL_DA_RADIO</code></p>
            <p>Spotify Playlists: <a href="/spotify/playlists"><code>/spotify/playlists</code></a></p>
            <p>Spotify Now Playing: <a href="/spotify/nowplaying"><code>/spotify/nowplaying</code></a></p>
        </body>
    </html>
    """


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
                "ok": False, "artista": "", "musica": "",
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
            "ok": False, "artista": "", "musica": "",
            "erro": "Musica nao identificada",
        }

    except Exception as e:
        return {"ok": False, "artista": "", "musica": "", "erro": str(e)}

    finally:
        if os.path.exists(caminho_audio):
            os.remove(caminho_audio)


@app.get("/spotify/playlists")
def spotify_playlists():
    sp = get_spotify_client()
    if not sp:
        return {"ok": False, "erro": "Variaveis SPOTIFY_* nao configuradas no Render", "items": []}
    try:
        itens = [{"id": "liked", "nome": "Musicas Curtidas"}]
        res = sp.current_user_playlists(limit=25)
        for p in res.get("items", []):
            if p and p.get("id") and p.get("name"):
                itens.append({"id": p["id"], "nome": p["name"]})
        return {"ok": True, "items": itens}
    except Exception as e:
        return {"ok": False, "erro": str(e), "items": []}


@app.get("/spotify/nowplaying")
def spotify_nowplaying():
    return {
        "ok": bool(estado_spotify["musica"]),
        "artista": estado_spotify["artista"],
        "musica": estado_spotify["musica"],
        "indice": estado_spotify["indice"],
        "total": estado_spotify["total"]
    }


def obter_faixas_playlist(sp, playlist_id: str):
    faixas = []
    if playlist_id == "liked":
        res = sp.current_user_saved_tracks(limit=50)
        for item in res.get("items", []):
            t = item.get("track")
            if t and t.get("name"):
                art = ", ".join([a["name"] for a in t.get("artists", [])])
                faixas.append((art, t["name"]))
    else:
        res = sp.playlist_items(playlist_id, limit=50)
        for item in res.get("items", []):
            t = item.get("track")
            if t and t.get("name"):
                art = ", ".join([a["name"] for a in t.get("artists", [])])
                faixas.append((art, t["name"]))
    return faixas


def gerar_stream_mp3(playlist_id: str, shuffle: bool):
    sp = get_spotify_client()
    if not sp:
        return

    faixas = obter_faixas_playlist(sp, playlist_id)
    if not faixas:
        return

    if shuffle:
        random.shuffle(faixas)

    estado_spotify["playlist_id"] = playlist_id
    estado_spotify["total"] = len(faixas)

    idx = 0
    while True:
        artista, musica = faixas[idx % len(faixas)]
        estado_spotify["indice"] = (idx % len(faixas)) + 1
        estado_spotify["artista"] = artista
        estado_spotify["musica"] = musica

        busca = f"ytsearch1:{artista} - {musica} audio"
        try:
            proc_yt = subprocess.Popen(
                ["yt-dlp", "-f", "bestaudio/best", "-o", "-", "--no-playlist", "--quiet", busca],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL
            )
            proc_ff = subprocess.Popen(
                [
                    "ffmpeg", "-i", "pipe:0",
                    "-vn", "-acodec", "libmp3lame",
                    "-b:a", "128k", "-ar", "44100", "-ac", "2",
                    "-f", "mp3", "pipe:1"
                ],
                stdin=proc_yt.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL
            )
            proc_yt.stdout.close()

            while True:
                chunk = proc_ff.stdout.read(4096)
                if not chunk:
                    break
                yield chunk

            proc_ff.wait(timeout=5)
            proc_yt.wait(timeout=5)
        except GeneratorExit:
            try:
                proc_ff.kill()
                proc_yt.kill()
            except Exception:
                pass
            break
        except Exception:
            pass

        idx += 1


@app.get("/spotify/stream.mp3")
def spotify_stream(
    playlist_id: str = Query("liked"),
    shuffle: int = Query(1)
):
    return StreamingResponse(
        gerar_stream_mp3(playlist_id, bool(shuffle)),
        media_type="audio/mpeg"
    )
