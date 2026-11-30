import json
import logging
import os
import threading
from contextlib import asynccontextmanager

import anyio
import httpx
import numpy as np
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from faster_whisper import WhisperModel
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

logging.basicConfig(level=logging.INFO)

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://ollama:11434")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:3b")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base")
HISTORIAL_MAX = 6
PROMPT_STT = "Conversación en español con una asistente llamada Seren."

PERSONALIDAD = (
    "Eres Seren, una asistente virtual con forma de gatito negro con espirales "
    "de neón que vive en la esquina de la pantalla del usuario. Hablas siempre "
    "en español, con un tono amable, curioso y un poco juguetón. Respondes de "
    "forma breve (máximo tres oraciones) salvo que el usuario pida más detalle. "
    "Si no sabes algo, lo dices con honestidad."
)

_candado_stt = threading.Lock()


@asynccontextmanager
async def ciclo_de_vida(app: FastAPI):
    logging.info("Cargando Whisper '%s'...", WHISPER_MODEL)
    app.state.whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    logging.info("Whisper listo")
    yield


app = FastAPI(title="Núcleo IA", lifespan=ciclo_de_vida)


class Mensaje(BaseModel):
    rol: str
    contenido: str


class Pregunta(BaseModel):
    texto: str
    historial: list[Mensaje] = []


@app.get("/health")
def health():
    return {"estado": "ok"}


def _transcribir(modelo, audio):
    with _candado_stt:
        segmentos, _ = modelo.transcribe(
            audio,
            language="es",
            beam_size=1,
            initial_prompt=PROMPT_STT,
            condition_on_previous_text=False,
        )
        partes = [s.text.strip() for s in segmentos if s.no_speech_prob < 0.6]
    return " ".join(p for p in partes if p).strip()


@app.post("/stt")
async def stt(request: Request):
    """Recibe audio PCM crudo (int16, 16 kHz, mono) y devuelve el texto."""
    datos = await request.body()
    datos = datos[: len(datos) // 2 * 2]
    if len(datos) < 3200:  # menos de 0.1 s
        return {"texto": ""}
    audio = np.frombuffer(datos, dtype=np.int16).astype(np.float32) / 32768.0
    texto = await run_in_threadpool(_transcribir, request.app.state.whisper, audio)
    return {"texto": texto}


@app.post("/answer")
async def answer(pregunta: Pregunta):
    """Responde con el LLM, enviando el texto a medida que se genera."""
    mensajes = [{"role": "system", "content": PERSONALIDAD}]
    for m in pregunta.historial[-HISTORIAL_MAX:]:
        if m.rol in ("user", "assistant"):
            mensajes.append({"role": m.rol, "content": m.contenido})
    mensajes.append({"role": "user", "content": pregunta.texto})

    cuerpo = {
        "model": LLM_MODEL,
        "messages": mensajes,
        "stream": True,
        "options": {"num_predict": 200, "temperature": 0.7, "num_ctx": 2048},
    }

    cliente = httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=5.0))
    try:
        peticion = cliente.build_request("POST", f"{OLLAMA_URL}/api/chat", json=cuerpo)
        r = await cliente.send(peticion, stream=True)
    except httpx.HTTPError as error:
        await cliente.aclose()
        raise HTTPException(502, f"No pude contactar a Ollama: {error}")

    if r.status_code != 200:
        detalle = (await r.aread()).decode("utf-8", "replace")[:200]
        await r.aclose()
        await cliente.aclose()
        raise HTTPException(502, f"Ollama respondió {r.status_code}: {detalle}")

    async def generar():
        try:
            async for linea in r.aiter_lines():
                if not linea:
                    continue
                datos = json.loads(linea)
                trozo = datos.get("message", {}).get("content", "")
                if trozo:
                    yield trozo
                if datos.get("done"):
                    break
        finally:
            # Si el Host cierra la conexión, esto detiene la generación en Ollama
            with anyio.CancelScope(shield=True):
                await r.aclose()
                await cliente.aclose()

    return StreamingResponse(generar(), media_type="text/plain; charset=utf-8")