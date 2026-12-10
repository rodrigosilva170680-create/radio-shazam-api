import os
import subprocess
import tempfile
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse
from shazamio import Shazam

app = FastAPI(title="ESP32 Radio Shazam API")
shazam = Shazam()


@app.get("/", response_class=HTMLResponse)
def home():
  return """
    <html>
        <head><title>Radio Shazam API</title></head>
        <body style="font-family: sans-serif; max-width: 600px; margin: 40px auto;">
            <h2>Servidor ShazamIO Online!</h2>
            <p>Use o endpoint <code>/identificar?url=URL_DA_RADIO</code></p>
            <p><a href="/identificar?url=https://streamtheworld.com">Testar Kiss FM agora</a></p>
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
        "ffmpeg",
        "-y",
        "-user_agent",
        "Mozilla/5.0",
        "-i",
        url,
        "-t",
        "5",
        "-vn",
        "-acodec",
        "libmp3lame",
        "-ar",
        "44100",
        "-ac",
        "1",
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
