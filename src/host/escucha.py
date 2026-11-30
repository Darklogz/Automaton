import collections
import difflib
import logging
import queue
import re
import time
import unicodedata

import httpx
import sounddevice as sd
import webrtcvad
from PySide6.QtCore import QThread, Signal

TASA = 16000
FRAME_MS = 30
FRAME = TASA * FRAME_MS // 1000   # 480 muestras = 960 bytes
PRE_FRAMES = 8                    # ~0.24 s previos al inicio de la voz
SILENCIO_FRAMES = 27              # ~0.8 s de silencio cierra la frase
MAX_FRAMES = 400                  # ~12 s máximo por frase
MIN_FRAMES_VOZ = 8                # ~0.24 s de voz como mínimo
SEGUNDOS_ENTRE_AVISOS = 60

E_MICROFONO = "E010"
E_STT = "E011"

PALABRAS_ACTIVACION = ("hola", "seren")
UMBRAL_PARECIDO = 0.75


def _normalizar(texto):
    sin_tildes = unicodedata.normalize("NFD", texto.lower())
    return "".join(c for c in sin_tildes if unicodedata.category(c) != "Mn")


def _parecido(a, b):
    return difflib.SequenceMatcher(None, a, b).ratio() >= UMBRAL_PARECIDO


def buscar_activacion(texto):
    """Si el texto contiene "hola Seren" devuelve lo que sigue (puede ser ""),
    y si no lo contiene devuelve None. Tolera variantes como "ola", "sereno"."""
    palabras = list(re.finditer(r"\w+", texto))
    for i in range(len(palabras) - 1):
        saludo = _normalizar(palabras[i].group())
        nombre = _normalizar(palabras[i + 1].group())
        if _parecido(saludo, PALABRAS_ACTIVACION[0]) and _parecido(
            nombre, PALABRAS_ACTIVACION[1]
        ):
            return texto[palabras[i + 1].end():].strip(" ,.;:¿?¡!")
    return None


class Escucha(QThread):
    """Escucha el micrófono, corta frases con VAD y las transcribe en el Núcleo."""

    texto_reconocido = Signal(str)
    fallo = Signal(str, str)  # código, mensaje

    def __init__(self, nucleo_url):
        super().__init__()
        self._url = nucleo_url
        self._activa = True
        self._pausada = False
        self._vad = webrtcvad.Vad(2)
        self._ultimo_aviso = -SEGUNDOS_ENTRE_AVISOS

    def pausar(self):
        self._pausada = True

    def reanudar(self):
        self._pausada = False

    def detener(self):
        self._activa = False

    def run(self):
        try:
            self._bucle()
        except Exception as error:
            logging.exception("Fallo en la escucha")
            self.fallo.emit(E_MICROFONO, f"No pude usar el micrófono: {error}")

    def _bucle(self):
        cola = queue.Queue(maxsize=1000)

        def alimentar(datos, _frames, _tiempo, _estado):
            try:
                cola.put_nowait(bytes(datos))
            except queue.Full:
                pass

        previo = collections.deque(maxlen=PRE_FRAMES)
        frase, hablando, silencio, con_voz = [], False, 0, 0

        with sd.RawInputStream(
            samplerate=TASA,
            channels=1,
            dtype="int16",
            blocksize=FRAME,
            callback=alimentar,
        ):
            while self._activa:
                try:
                    frame = cola.get(timeout=0.5)
                except queue.Empty:
                    continue
                if len(frame) != FRAME * 2:
                    continue
                if self._pausada:
                    previo.clear()
                    frase, hablando, silencio, con_voz = [], False, 0, 0
                    continue

                es_voz = self._vad.is_speech(frame, TASA)
                if not hablando:
                    previo.append(frame)
                    if es_voz:
                        hablando = True
                        frase = list(previo)
                        silencio, con_voz = 0, 1
                    continue

                frase.append(frame)
                if es_voz:
                    silencio = 0
                    con_voz += 1
                else:
                    silencio += 1

                if silencio >= SILENCIO_FRAMES or len(frase) >= MAX_FRAMES:
                    if con_voz >= MIN_FRAMES_VOZ:
                        self._transcribir(b"".join(frase))
                    previo.clear()
                    frase, hablando, silencio, con_voz = [], False, 0, 0

    def _transcribir(self, pcm):
        try:
            r = httpx.post(
                f"{self._url}/stt",
                content=pcm,
                headers={"Content-Type": "application/octet-stream"},
                timeout=20,
            )
            r.raise_for_status()
            texto = r.json().get("texto", "").strip()
        except (httpx.HTTPError, ValueError) as error:
            logging.warning("Fallo al transcribir: %s", error)
            ahora = time.monotonic()
            if ahora - self._ultimo_aviso > SEGUNDOS_ENTRE_AVISOS:
                self._ultimo_aviso = ahora
                self.fallo.emit(
                    E_STT, "No pude transcribir tu voz. ¿El Núcleo IA sigue encendido?"
                )
            return
        self.texto_reconocido.emit(texto)