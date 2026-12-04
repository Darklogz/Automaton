import asyncio
import io
import json
import logging
import os
import threading
import wave
from contextlib import asynccontextmanager
from urllib.parse import urlparse

import anyio
import httpx
import numpy as np
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from faster_whisper import WhisperModel
from piper import PiperVoice, SynthesisConfig
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("nucleo")

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://ollama:11434")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:3b")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base")
PIPER_VOICE = os.getenv("PIPER_VOICE", "/models/es_MX-claude-high.onnx")
LONGITUD_VOZ = float(os.getenv("PIPER_LENGTH_SCALE", "1.0"))  # menor que 1 = habla más rápido
TONO_VOZ = float(os.getenv("TONO_VOZ", "1.06"))               # mayor que 1 = más aguda; 1.0 = sin cambio

# Ollama recarga el modelo si cambia num_ctx entre llamadas: se usa siempre el mismo
NUM_CTX = 2048
HISTORIAL_MAX = 6
MAX_CONTEXTO = 1800   # caracteres de OCR que se aceptan como contexto
MAX_FUENTE = 700      # caracteres que se toman de cada página web
MAX_DESCARGA = 400_000
PROMPT_STT = "Conversación en español con una asistente llamada Seren."

PERSONALIDAD = (
    "Eres Seren, una asistente virtual con forma de gatito negro con espirales "
    "de neón que vive en la esquina de la pantalla del usuario. Hablas siempre "
    "en español, con un tono amable, curioso y un poco juguetón. Respondes de "
    "forma breve (máximo tres oraciones) salvo que el usuario pida más detalle. "
    "Si no sabes algo, lo dices con honestidad."
)
SISTEMA_BUSQUEDA = (
    "Eres Seren, una asistente amable. Responde en español usando SOLO la información "
    "de las fuentes numeradas. Resume en máximo cuatro oraciones. Si las fuentes no "
    "bastan para responder, dilo. No inventes datos."
)
SISTEMA_INTERPRETE = (
    "Clasificas frases de un usuario de computadora. Responde SOLO un JSON con las claves "
    '"intencion" y "parametro". Intenciones: '
    '"abrir_app" (parametro: nombre de la aplicación), '
    '"cerrar_app" (parametro: nombre de la aplicación), '
    '"buscar_web" (parametro: lo que hay que buscar en internet), '
    '"leer_pantalla" (parametro: la pregunta sobre lo que hay en pantalla), '
    '"dictar_texto" (parametro: el texto exacto que hay que escribir), '
    '"conversar" (parametro vacío; para cualquier otra cosa). '
    'Ejemplos: "ábreme la hoja de cálculo" -> {"intencion":"abrir_app","parametro":"excel"}; '
    '"averigua cuántos habitantes tiene Chile" -> {"intencion":"buscar_web","parametro":"habitantes de Chile"}; '
    '"cuéntame un chiste" -> {"intencion":"conversar","parametro":""}.'
)
INTENCIONES = {"abrir_app", "cerrar_app", "buscar_web", "leer_pantalla", "dictar_texto", "conversar"}
HEADERS_WEB = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "es-MX,es;q=0.9,en;q=0.5",
}

_candado_stt = threading.Lock()
_candado_tts = threading.Lock()


@asynccontextmanager
async def ciclo_de_vida(app: FastAPI):
    app.state.whisper = None
    app.state.voz = None
    try:
        log.info("Cargando Whisper '%s'...", WHISPER_MODEL)
        app.state.whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        log.info("Whisper listo")
    except Exception:
        log.exception("No pude cargar Whisper: /stt no estará disponible")
    if os.path.isfile(PIPER_VOICE):
        try:
            app.state.voz = PiperVoice.load(PIPER_VOICE)
            log.info("Voz de Piper lista: %s", PIPER_VOICE)
        except Exception:
            log.exception("No pude cargar la voz de Piper: /tts no estará disponible")
    else:
        log.warning("No encontré la voz de Piper en %s: /tts no estará disponible", PIPER_VOICE)
    yield


app = FastAPI(title="Núcleo IA", lifespan=ciclo_de_vida)


class Mensaje(BaseModel):
    rol: str
    contenido: str


class Pregunta(BaseModel):
    texto: str
    historial: list[Mensaje] = []
    contexto: str = ""  # por ejemplo, el texto leído de la pantalla con OCR


class Busqueda(BaseModel):
    consulta: str


class Frase(BaseModel):
    texto: str


class Texto(BaseModel):
    texto: str


@app.get("/health")
def health(request: Request):
    return {
        "estado": "ok",
        "stt": request.app.state.whisper is not None,
        "tts": request.app.state.voz is not None,
    }


# ------------------------------------------------------------ voz a texto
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
    modelo = request.app.state.whisper
    if modelo is None:
        raise HTTPException(503, "Whisper no está cargado.")
    datos = await request.body()
    datos = datos[: len(datos) // 2 * 2]
    if len(datos) < 3200:  # menos de 0.1 s
        return {"texto": ""}
    audio = np.frombuffer(datos, dtype=np.int16).astype(np.float32) / 32768.0
    texto = await run_in_threadpool(_transcribir, modelo, audio)
    return {"texto": texto}


# ------------------------------------------------------------ texto a voz
def _a_wav(audio, tasa):
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(tasa)
        w.writeframes(pcm.tobytes())
    return buffer.getvalue()


def _sintetizar(voz, texto):
    # Se sintetiza más lento y luego se comprime el audio: sube el tono sin cambiar la duración
    config = SynthesisConfig(length_scale=LONGITUD_VOZ * TONO_VOZ)
    partes, tasa = [], None
    with _candado_tts:
        for trozo in voz.synthesize(texto, syn_config=config):
            tasa = trozo.sample_rate
            partes.append(np.asarray(trozo.audio_float_array, dtype=np.float32).reshape(-1))
            partes.append(np.zeros(int(tasa * 0.12), dtype=np.float32))
    if not partes:
        return b""
    audio = np.concatenate(partes)
    if abs(TONO_VOZ - 1.0) > 0.01:
        n = max(1, int(len(audio) / TONO_VOZ))
        audio = np.interp(
            np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio
        ).astype(np.float32)
    return _a_wav(audio, tasa)


@app.post("/tts")
async def tts(entrada: Texto, request: Request):
    voz = request.app.state.voz
    if voz is None:
        raise HTTPException(503, "La voz de Piper no está cargada.")
    texto = entrada.texto.strip()[:600]
    if not texto:
        raise HTTPException(400, "Texto vacío.")
    wav = await run_in_threadpool(_sintetizar, voz, texto)
    if not wav:
        raise HTTPException(500, "No se pudo sintetizar el texto.")
    return Response(wav, media_type="audio/wav")


# ------------------------------------------------------------ LLM
async def _responder(mensajes, cabeceras=None, num_predict=200):
    """Respuesta del LLM enviada por trozos a medida que se genera."""
    cuerpo = {
        "model": LLM_MODEL,
        "messages": mensajes,
        "stream": True,
        "options": {"num_predict": num_predict, "temperature": 0.7, "num_ctx": NUM_CTX},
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

    return StreamingResponse(
        generar(), media_type="text/plain; charset=utf-8", headers=cabeceras or {}
    )


@app.post("/answer")
async def answer(pregunta: Pregunta):
    mensajes = [{"role": "system", "content": PERSONALIDAD}]
    for m in pregunta.historial[-HISTORIAL_MAX:]:
        if m.rol in ("user", "assistant"):
            mensajes.append({"role": m.rol, "content": m.contenido})
    texto = pregunta.texto
    if pregunta.contexto.strip():
        texto += (
            "\n\nTexto detectado en la pantalla (OCR, puede tener errores):\n\"\"\"\n"
            + pregunta.contexto.strip()[:MAX_CONTEXTO]
            + "\n\"\"\""
        )
    mensajes.append({"role": "user", "content": texto})
    return await _responder(mensajes)


@app.post("/interpret")
async def interpret(frase: Frase):
    """Convierte una frase en {intencion, parametro} cuando las reglas del Host no la entienden."""
    cuerpo = {
        "model": LLM_MODEL,
        "stream": False,
        "format": "json",
        "messages": [
            {"role": "system", "content": SISTEMA_INTERPRETE},
            {"role": "user", "content": frase.texto},
        ],
        "options": {"temperature": 0, "num_predict": 80, "num_ctx": NUM_CTX},
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=5.0)) as cliente:
            r = await cliente.post(f"{OLLAMA_URL}/api/chat", json=cuerpo)
    except httpx.HTTPError as error:
        raise HTTPException(502, f"No pude contactar a Ollama: {error}")
    if r.status_code != 200:
        raise HTTPException(502, f"Ollama respondió {r.status_code}: {r.text[:200]}")
    try:
        datos = json.loads(r.json()["message"]["content"])
    except (KeyError, ValueError):
        return {"intencion": "conversar", "parametro": ""}
    if not isinstance(datos, dict):
        return {"intencion": "conversar", "parametro": ""}
    intencion = datos.get("intencion")
    if intencion not in INTENCIONES:
        intencion = "conversar"
    return {"intencion": intencion, "parametro": str(datos.get("parametro", "")).strip()[:200]}


# ------------------------------------------------------------ búsqueda web
def _buscar(consulta):
    from ddgs import DDGS

    return DDGS().text(consulta, region="mx-es", safesearch="moderate", max_results=6)


def _extraer_texto(html):
    sopa = BeautifulSoup(html, "html.parser")
    for etiqueta in sopa(["script", "style", "nav", "footer", "header", "aside", "form", "noscript", "svg"]):
        etiqueta.decompose()
    parrafos = [p.get_text(" ", strip=True) for p in sopa.find_all("p")]
    return " ".join(p for p in parrafos if len(p) > 60)[:MAX_FUENTE]


async def _descargar(cliente, url):
    try:
        async with cliente.stream("GET", url) as r:
            if r.status_code != 200 or "text/html" not in r.headers.get("content-type", ""):
                return ""
            datos = bytearray()
            async for trozo in r.aiter_bytes():
                datos += trozo
                if len(datos) > MAX_DESCARGA:
                    break
            return datos.decode(r.encoding or "utf-8", errors="replace")
    except Exception:
        return ""


async def _reunir_fuentes(resultados):
    async with httpx.AsyncClient(follow_redirects=True, timeout=6.0, headers=HEADERS_WEB) as cliente:
        paginas = await asyncio.gather(*(_descargar(cliente, r["href"]) for r in resultados))
    fuentes = []
    for resultado, html in zip(resultados, paginas):
        texto = await run_in_threadpool(_extraer_texto, html) if html else ""
        if len(texto) < 200:  # página bloqueada o vacía: se usa el resumen del buscador
            texto = (resultado.get("body") or "")[:MAX_FUENTE]
        if texto:
            fuentes.append(
                {"titulo": resultado.get("title", ""), "url": resultado["href"], "texto": texto}
            )
    return fuentes


@app.post("/search")
async def search(busqueda: Busqueda):
    """Busca en DuckDuckGo, lee las primeras páginas y resume con el LLM."""
    consulta = busqueda.consulta.strip()
    if not consulta:
        raise HTTPException(400, "Consulta vacía.")
    try:
        resultados = await run_in_threadpool(_buscar, consulta)
    except Exception as error:
        log.warning("Falló la búsqueda: %r", error)
        raise HTTPException(502, f"No pude buscar en internet: {error}")
    resultados = [r for r in (resultados or []) if r.get("href")][:3]
    if not resultados:
        raise HTTPException(404, "No encontré resultados en internet.")

    fuentes = await _reunir_fuentes(resultados)
    if not fuentes:
        raise HTTPException(404, "No pude leer ninguna de las páginas encontradas.")

    bloques = "\n\n".join(f"[{i}] {f['titulo']}\n{f['texto']}" for i, f in enumerate(fuentes, 1))
    mensajes = [
        {"role": "system", "content": SISTEMA_BUSQUEDA},
        {"role": "user", "content": f"Consulta: {consulta}\n\nFuentes:\n{bloques}"},
    ]
    dominios = ", ".join(
        dict.fromkeys(urlparse(f["url"]).netloc.removeprefix("www.") for f in fuentes)
    )
    cabeceras = {"X-Fuentes": dominios.encode("ascii", "ignore").decode()}
    return await _responder(mensajes, cabeceras, num_predict=220)