import logging
import re
import sys

import httpx
from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication, QMessageBox

import ejecutor
import router
import vision
from atajo import Atajo
from chat import ChatVentana
from escucha import Escucha, buscar_activacion
from mascota import Mascota
from rutas import LOGS
from voz import Voz

NUCLEO_URL = "http://localhost:8000"
ATAJO = "<ctrl>+<alt>+<space>"   # activa la escucha sin decir "hola Seren"
HISTORIAL_MAX = 6                # mensajes previos que se envían como contexto
SEGUNDOS_ESPERA_COMANDO = 8      # tras "hola Seren", cuánto espera el comando
MAX_CONTEXTO_OCR = 1800          # caracteres de la pantalla que se envían al modelo

# Códigos de error que muestra la mascota
E_NUCLEO = "E001"        # El Núcleo IA no responde
E_NUCLEO_HTTP = "E002"   # El Núcleo IA responde con un error HTTP
E_LLM = "E003"           # Falló la respuesta del modelo de lenguaje
E_OCR = "E004"           # No se pudo leer la pantalla
E_INESPERADO = "E999"    # Excepción no controlada
# E010 / E011 (micrófono, transcripción) se definen en escucha.py y E020 (voz) en voz.py

_FIN_ORACION = re.compile(r"(?<=[.!?…])\s+|\n+")
_MARKDOWN = re.compile(r"[*_`#>]+")


class ComprobadorNucleo(QThread):
    resultado = Signal(int)  # código HTTP; 0 = sin conexión

    def run(self):
        try:
            r = httpx.get(f"{NUCLEO_URL}/health", timeout=3)
            self.resultado.emit(r.status_code)
        except httpx.HTTPError as error:
            logging.warning("Núcleo sin conexión: %s", error)
            self.resultado.emit(0)
        except Exception:
            logging.exception("Fallo inesperado al comprobar el Núcleo")
            self.resultado.emit(0)


class RespuestaLLM(QThread):
    """Pide una respuesta al Núcleo (/answer o /search) y la va entregando por fragmentos."""

    fragmento = Signal(int, str)       # tarea, texto
    fuentes = Signal(int, str)         # tarea, dominios consultados (solo en búsquedas)
    terminado = Signal(int)            # tarea
    fallo = Signal(int, str, str)      # tarea, código, mensaje

    def __init__(self, tarea, endpoint, cuerpo):
        super().__init__()
        self.tarea = tarea
        self._endpoint = endpoint
        self._cuerpo = cuerpo
        self._cancelado = False

    def cancelar(self):
        self._cancelado = True

    def run(self):
        try:
            with httpx.stream(
                "POST",
                f"{NUCLEO_URL}{self._endpoint}",
                json=self._cuerpo,
                timeout=httpx.Timeout(180.0, connect=5.0),
            ) as r:
                if r.status_code != 200:
                    r.read()
                    try:
                        detalle = r.json().get("detail", "")
                    except ValueError:
                        detalle = ""
                    self.fallo.emit(
                        self.tarea, E_LLM, detalle or f"El Núcleo devolvió HTTP {r.status_code}."
                    )
                    return
                dominios = r.headers.get("x-fuentes", "")
                if dominios:
                    self.fuentes.emit(self.tarea, dominios)
                for trozo in r.iter_text():
                    if self._cancelado:
                        return  # al salir se cierra la conexión y Ollama se detiene
                    if trozo:
                        self.fragmento.emit(self.tarea, trozo)
            if not self._cancelado:
                self.terminado.emit(self.tarea)
        except httpx.HTTPError as error:
            logging.warning("Fallo al pedir la respuesta: %s", error)
            if not self._cancelado:
                self.fallo.emit(
                    self.tarea, E_NUCLEO, "El Núcleo IA no responde. ¿Docker está encendido?"
                )
        except Exception:
            logging.exception("Fallo inesperado en la respuesta")
            if not self._cancelado:
                self.fallo.emit(self.tarea, E_INESPERADO, "Error inesperado al responder.")


class Interprete(QThread):
    """Pregunta al LLM qué quiere hacer el usuario cuando las reglas no entienden la frase."""

    resultado = Signal(int, str, str)  # tarea, intención, parámetro

    def __init__(self, tarea, texto):
        super().__init__()
        self.tarea = tarea
        self._texto = texto

    def run(self):
        try:
            r = httpx.post(f"{NUCLEO_URL}/interpret", json={"texto": self._texto}, timeout=90)
            r.raise_for_status()
            datos = r.json()
            self.resultado.emit(
                self.tarea, datos.get("intencion", "conversar"), datos.get("parametro", "")
            )
        except Exception as error:
            logging.warning("No pude interpretar la frase: %s", error)
            self.resultado.emit(self.tarea, "conversar", "")


class OcrPantalla(QThread):
    """Captura la pantalla y lee su texto sin congelar la interfaz."""

    listo = Signal(int, str, str)  # tarea, texto, error

    def __init__(self, tarea):
        super().__init__()
        self.tarea = tarea

    def run(self):
        try:
            self.listo.emit(self.tarea, vision.leer_pantalla(), "")
        except Exception as error:
            logging.exception("Fallo al leer la pantalla")
            self.listo.emit(self.tarea, "", str(error))


class Aplicacion(QObject):
    def __init__(self):
        super().__init__()
        self.mascota = Mascota()
        self.chat = ChatVentana()
        self.voz = Voz(NUCLEO_URL)
        self.atajo = Atajo(ATAJO)
        self.escucha = None

        self._hilos = []            # hilos vivos (evita que se destruyan en marcha)
        self._hilo_llm = None
        self._tarea = 0             # id de la tarea vigente; las demás se ignoran
        self._origen = "chat"       # "chat" o "voz"
        self._texto_pendiente = ""
        self._parcial = ""
        self._voz_buffer = ""
        self._fuentes = ""
        self._insertar = False
        self._ultima_respuesta = ""
        self._historial = []

        self._sesion = False
        self._nucleo_ok = False
        self._mic_activo = True
        self._pensando = False
        self._hablando = False
        self._modo_comando = False
        self._modo_dictado = False

        self._timer_comando = QTimer(self)
        self._timer_comando.setSingleShot(True)
        self._timer_comando.timeout.connect(self._fin_espera_comando)

        self.mascota.login_exitoso.connect(self.al_entrar)
        self.mascota.login_fallido.connect(self.al_fallar)
        self.mascota.clic.connect(self.alternar_chat)
        self.mascota.interrumpida.connect(self.interrumpir)
        self.mascota.microfono_alternado.connect(self.alternar_microfono)
        self.mascota.voz_alternada.connect(self.alternar_voz)
        self.chat.mensaje_enviado.connect(self.al_escribir)
        self.voz.hablando.connect(self.al_hablando)
        self.voz.fallo.connect(self.mostrar_error)
        self.atajo.activado.connect(self.activar_manual)

    def iniciar(self):
        self.mascota.show()
        self.mascota.pedir_login()

    def cerrar(self):
        self._cancelar_trabajo()
        self.atajo.detener()
        self.voz.detener()
        if self.escucha is not None:
            self.escucha.detener()
        for hilo in self._hilos:
            hilo.wait(3000)

    # ------------------------------------------------------------ utilidades
    def _lanzar(self, hilo):
        self._hilos = [h for h in self._hilos if not h.isFinished()]
        self._hilos.append(hilo)
        hilo.start()

    def _cancelar_trabajo(self):
        if self._hilo_llm is not None:
            self._hilo_llm.cancelar()
            self._hilo_llm = None
        self.voz.callar()

    def _actualizar_mic(self):
        """El micrófono se pausa mientras piensa o habla, para no oírse a sí misma."""
        if self.escucha is None:
            return
        if self._pensando or self._hablando:
            self.escucha.pausar()
        else:
            self.escucha.reanudar()

    def _finalizar_pensando(self):
        self._pensando = False
        self._actualizar_mic()

    @Slot(str, str)
    def mostrar_error(self, codigo, mensaje=""):
        logging.error("Error %s: %s", codigo, mensaje)
        self.mascota.error(codigo, mensaje)

    def recuperar(self):
        """Tras una excepción inesperada: deja todo listo para seguir usando la asistente."""
        self._pensando = False
        self._hilo_llm = None
        self._actualizar_mic()

    # ------------------------------------------------------------ login / inicio
    @Slot()
    def al_entrar(self):
        self._sesion = True
        self.mascota.modo_pasivo()
        self.mascota.pensar()
        self._lanzar(self.voz)
        self.atajo.iniciar()
        comprobador = ComprobadorNucleo()
        comprobador.resultado.connect(self.al_comprobar_nucleo)
        self._lanzar(comprobador)

    @Slot(int)
    def al_comprobar_nucleo(self, http):
        if http == 200:
            self._nucleo_ok = True
            self.mascota.decir(
                "¡Listo! Di «hola Seren», pulsa Ctrl+Alt+Espacio o haz clic en mí.", 9
            )
            if self._mic_activo:
                self._arrancar_escucha()
        elif http == 0:
            self.mostrar_error(
                E_NUCLEO, "El Núcleo IA no responde. ¿Docker está encendido?"
            )
        else:
            self.mostrar_error(E_NUCLEO_HTTP, f"El Núcleo IA devolvió HTTP {http}.")

    @Slot()
    def al_fallar(self):
        self.mascota.decir("Demasiados intentos. Cerrando…", 3)
        QTimer.singleShot(2500, QApplication.quit)

    # ------------------------------------------------------------ micrófono, voz y atajo
    def _arrancar_escucha(self):
        if self.escucha is not None or not self._nucleo_ok:
            return
        self.escucha = Escucha(NUCLEO_URL)
        self.escucha.texto_reconocido.connect(self.al_voz)
        self.escucha.fallo.connect(self.mostrar_error)
        self._lanzar(self.escucha)

    def _detener_escucha(self):
        if self.escucha is None:
            return
        self.escucha.detener()  # el hilo termina solo; _hilos lo mantiene vivo
        self.escucha = None

    @Slot(bool)
    def alternar_microfono(self, activo):
        self._mic_activo = activo
        if activo:
            self._arrancar_escucha()
        else:
            self._detener_escucha()
            self._modo_comando = False
            self._modo_dictado = False
            self._timer_comando.stop()

    @Slot(bool)
    def alternar_voz(self, activa):
        self.voz.activa = activa
        if not activa:
            self.voz.callar()

    @Slot(bool)
    def al_hablando(self, activo):
        self._hablando = activo
        self._actualizar_mic()

    @Slot()
    def activar_manual(self):
        """Atajo de teclado: interrumpe lo que esté haciendo y se pone a escuchar."""
        if not self._sesion:
            return
        if self.escucha is None:
            self.mascota.no_entendi(
                "El micrófono está desactivado (clic derecho para activarlo).", 5
            )
            return
        self.interrumpir()
        self._entrar_modo_comando()

    def _entrar_modo_comando(self):
        self._modo_comando = True
        self.mascota.escuchar()
        self._timer_comando.start(SEGUNDOS_ESPERA_COMANDO * 1000)

    def _fin_espera_comando(self):
        if self._modo_comando:
            self._modo_comando = False
            self.mascota.reposo()

    @Slot(str)
    def al_voz(self, texto):
        if not self._sesion:
            return

        if self._modo_dictado:
            self._dictar(texto)
            return

        if self._modo_comando:
            if len(texto.strip()) < 2:
                self._modo_comando = False
                self._timer_comando.stop()
                self.mascota.no_entendi()
                return
            self.procesar(texto, "voz")
            return

        resto = buscar_activacion(texto)
        if resto is None:
            return  # no dijo "hola Seren": se ignora
        if resto:
            self.procesar(resto, "voz")  # "hola Seren, abre el bloc de notas"
        else:
            self._entrar_modo_comando()

    def _dictar(self, texto):
        texto = texto.strip()
        if not texto:
            return
        if router.es_fin_dictado(texto):
            self._modo_dictado = False
            self.mascota.decir("Dictado terminado.", 3)
            return
        try:
            ejecutor.insertar_texto(texto + " ")
        except Exception:
            logging.exception("No pude escribir el texto dictado")
            self._modo_dictado = False
            self.mostrar_error(E_INESPERADO, "No pude escribir el texto dictado.")

    # ------------------------------------------------------------ chat
    @Slot()
    def alternar_chat(self):
        if not self._sesion:
            return
        if self.chat.isVisible():
            self.chat.hide()
        else:
            self.chat.mostrar_junto_a(self.mascota)

    @Slot(str)
    def al_escribir(self, texto):
        self.procesar(texto, "chat")

    # ------------------------------------------------------------ procesar
    def procesar(self, texto, origen):
        """Orquestador: reglas rápidas -> (si hace falta) Intérprete LLM -> acción."""
        texto = texto.strip()
        if not texto:
            return
        self._cancelar_trabajo()
        self._modo_comando = False
        self._timer_comando.stop()
        self._tarea += 1
        self._origen = origen
        self._texto_pendiente = texto
        self._pensando = True
        self._actualizar_mic()
        self.chat.agregar_usuario(texto)

        accion = router.interpretar(texto)
        if accion is None and router.parece_comando(texto):
            self.mascota.pensar()
            hilo = Interprete(self._tarea, texto)
            hilo.resultado.connect(self.al_interpretacion)
            self._lanzar(hilo)
            return
        self.ejecutar(accion or router.Accion(router.CONVERSAR, texto), texto)

    @Slot(int, str, str)
    def al_interpretacion(self, tarea, intencion, parametro):
        if tarea != self._tarea:
            return
        accion = router.desde_interprete(intencion, parametro)
        texto = self._texto_pendiente
        self.ejecutar(accion or router.Accion(router.CONVERSAR, texto), texto)

    def ejecutar(self, accion, texto):
        tipo, parametro = accion.tipo, accion.parametro

        if self._origen == "chat":
            accion.insertar = False  # el chat tiene el foco: no hay campo donde pegar
            necesita_ventana = tipo in router.SOLO_VOZ or (
                tipo == router.VENTANA and parametro in ("minimizar", "maximizar", "cerrar")
            )
            if necesita_ventana:
                self._terminar_accion(False, "Eso necesita la ventana activa. Pídemelo por voz.")
                return

        if tipo == router.ABRIR_APP:
            self._local(ejecutor.abrir_app, parametro)
        elif tipo == router.CERRAR_APP:
            self._local(ejecutor.cerrar_app, parametro)
        elif tipo == router.VENTANA:
            self._local(ejecutor.ventana, parametro)
        elif tipo == router.VOLUMEN:
            self._local(ejecutor.volumen, parametro)
        elif tipo == router.DICTADO_INICIAR:
            self._modo_dictado = True
            self._finalizar_pensando()
            self.mascota.escuchar("Dictando… di «termina dictado» para salir")
        elif tipo == router.DICTADO_FIN:
            self._modo_dictado = False
            self._terminar_accion(True, "Dictado terminado.")
        elif tipo == router.DICTAR_TEXTO:
            self._local(ejecutor.insertar_texto, parametro)
        elif tipo == router.INSERTAR_RESPUESTA:
            if self._ultima_respuesta:
                self._local(ejecutor.insertar_texto, self._ultima_respuesta)
            else:
                self._terminar_accion(False, "Aún no tengo una respuesta para pegar.")
        elif tipo == router.BUSCAR_WEB:
            self.chat.nota("buscando en internet…")
            self._responder("/search", {"consulta": parametro}, accion.insertar)
        elif tipo == router.LEER_PANTALLA:
            self.chat.nota("leyendo la pantalla…")
            self.mascota.pensar()
            hilo = OcrPantalla(self._tarea)
            hilo.listo.connect(self.al_ocr)
            self._lanzar(hilo)
        else:
            cuerpo = {
                "texto": parametro or texto,
                "historial": list(self._historial[-HISTORIAL_MAX:]),
            }
            self._responder("/answer", cuerpo, accion.insertar)

    def _local(self, funcion, *argumentos):
        """Ejecuta una acción del sistema; cualquier fallo se convierte en un aviso."""
        try:
            ok, mensaje = funcion(*argumentos)
        except Exception as error:
            logging.exception("Fallo al ejecutar una acción")
            ok, mensaje = False, f"No pude hacerlo: {error}"
        self._terminar_accion(ok, mensaje)

    def _terminar_accion(self, ok, mensaje):
        self._finalizar_pensando()
        self.chat.nota(mensaje)
        if ok:
            self.mascota.decir(mensaje, 4)
        else:
            self.mascota.no_entendi(mensaje, 6)
        self.voz.decir(mensaje)

    @Slot(int, str, str)
    def al_ocr(self, tarea, texto, error):
        if tarea != self._tarea:
            return
        if error:
            self._finalizar_pensando()
            self.mostrar_error(E_OCR, error)
            return
        if not texto.strip():
            self._terminar_accion(False, "No pude leer texto en la pantalla.")
            return
        cuerpo = {
            "texto": self._texto_pendiente,
            "contexto": texto[:MAX_CONTEXTO_OCR],
            "historial": [],
        }
        self._responder("/answer", cuerpo, False)

    # ------------------------------------------------------------ respuesta del modelo
    def _responder(self, endpoint, cuerpo, insertar):
        self._parcial = ""
        self._voz_buffer = ""
        self._fuentes = ""
        self._insertar = insertar
        self.mascota.pensar()
        hilo = RespuestaLLM(self._tarea, endpoint, cuerpo)
        hilo.fragmento.connect(self.al_fragmento)
        hilo.fuentes.connect(self.al_fuentes)
        hilo.terminado.connect(self.al_terminado)
        hilo.fallo.connect(self.al_fallo)
        self._hilo_llm = hilo
        self._lanzar(hilo)

    def _soltar_oraciones(self, final=False):
        """Manda a la voz las oraciones completas a medida que llegan."""
        partes = _FIN_ORACION.split(self._voz_buffer)
        if final:
            pendientes, self._voz_buffer = partes, ""
        else:
            pendientes, self._voz_buffer = partes[:-1], partes[-1]
        for parte in pendientes:
            limpio = _MARKDOWN.sub("", parte).strip()
            if len(limpio) > 1:
                self.voz.decir(limpio)

    @Slot(int, str)
    def al_fuentes(self, tarea, dominios):
        if tarea == self._tarea:
            self._fuentes = dominios

    @Slot(int, str)
    def al_fragmento(self, tarea, trozo):
        if tarea != self._tarea:
            return
        if not self._parcial:
            self.chat.iniciar_respuesta()
        self._parcial += trozo
        self._voz_buffer += trozo
        self.chat.agregar_fragmento(trozo)
        self._soltar_oraciones()

    @Slot(int)
    def al_terminado(self, tarea):
        if tarea != self._tarea:
            return
        respuesta = self._parcial.strip()
        self._hilo_llm = None
        self._finalizar_pensando()
        if self._parcial:
            self.chat.cerrar_respuesta()
        if self._fuentes:
            self.chat.nota("Fuentes: " + self._fuentes)
        self._soltar_oraciones(final=True)

        self._historial += [
            {"rol": "user", "contenido": self._texto_pendiente},
            {"rol": "assistant", "contenido": respuesta},
        ]
        self._historial = self._historial[-HISTORIAL_MAX:]

        if not respuesta:
            self.mascota.no_entendi("No supe qué responder")
            return
        self._ultima_respuesta = respuesta
        if self._insertar:
            try:
                ejecutor.insertar_texto(respuesta)
            except Exception:
                logging.exception("No pude pegar la respuesta")
        self.mascota.decir(respuesta, segundos=max(8, min(25, len(respuesta) / 10)))

    @Slot(int, str, str)
    def al_fallo(self, tarea, codigo, mensaje):
        if tarea != self._tarea:
            return
        self._hilo_llm = None
        self._finalizar_pensando()
        if self._parcial:
            self.chat.cerrar_respuesta()
        self.chat.nota(f"Error {codigo}: {mensaje}")
        self.mostrar_error(codigo, mensaje)

    @Slot()
    def interrumpir(self):
        """La agarraron (o pulsaron el atajo): se cancela todo lo que estuviera haciendo."""
        habia_tarea = self._hilo_llm is not None
        self._tarea += 1  # los resultados atrasados se ignoran
        self._cancelar_trabajo()
        self._modo_comando = False
        self._modo_dictado = False
        self._timer_comando.stop()
        self._pensando = False
        self._hablando = False
        self._actualizar_mic()
        if habia_tarea:
            if self._parcial:
                self.chat.cerrar_respuesta()
            self.chat.nota("interrumpido")
        self._parcial = ""
        self._voz_buffer = ""


def instalar_manejo_de_errores(aplicacion):
    """Cualquier excepción no controlada se loguea y se muestra en la mascota."""

    def manejar(tipo, valor, traza):
        if issubclass(tipo, KeyboardInterrupt):
            sys.__excepthook__(tipo, valor, traza)
            return
        logging.error("Excepción no controlada", exc_info=(tipo, valor, traza))
        sys.__excepthook__(tipo, valor, traza)
        try:
            aplicacion.recuperar()
            aplicacion.mostrar_error(E_INESPERADO, f"{tipo.__name__}: {valor}")
        except Exception:
            pass

    sys.excepthook = manejar


def main() -> int:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    LOGS.mkdir(exist_ok=True)
    logging.basicConfig(
        filename=LOGS / "asistente.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )

    try:
        aplicacion = Aplicacion()
    except (FileNotFoundError, ValueError) as error:
        logging.error("No se pudo crear la mascota: %s", error)
        QMessageBox.critical(None, "Asistente IA", str(error))
        return 1

    instalar_manejo_de_errores(aplicacion)
    app.aboutToQuit.connect(aplicacion.cerrar)
    aplicacion.iniciar()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())