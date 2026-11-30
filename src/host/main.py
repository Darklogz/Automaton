import logging
import sys

import httpx
from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication, QMessageBox

from chat import ChatVentana
from escucha import Escucha, buscar_activacion
from mascota import Mascota
from rutas import LOGS

NUCLEO_URL = "http://localhost:8000"
HISTORIAL_MAX = 6            # mensajes previos que se envían como contexto
SEGUNDOS_ESPERA_COMANDO = 8  # tras "hola Seren", cuánto espera el comando

# Códigos de error que muestra la mascota
E_NUCLEO = "E001"        # El Núcleo IA no responde
E_NUCLEO_HTTP = "E002"   # El Núcleo IA responde con un error HTTP
E_LLM = "E003"           # Falló la respuesta del modelo de lenguaje
E_INESPERADO = "E999"    # Excepción no controlada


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
    """Pide la respuesta al Núcleo y la va entregando por fragmentos."""

    fragmento = Signal(int, str)       # tarea, texto
    terminado = Signal(int)            # tarea
    fallo = Signal(int, str, str)      # tarea, código, mensaje

    def __init__(self, tarea, texto, historial):
        super().__init__()
        self.tarea = tarea
        self._texto = texto
        self._historial = historial
        self._cancelado = False

    def cancelar(self):
        self._cancelado = True

    def run(self):
        cuerpo = {"texto": self._texto, "historial": self._historial}
        try:
            with httpx.stream(
                "POST",
                f"{NUCLEO_URL}/answer",
                json=cuerpo,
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


class Aplicacion(QObject):
    def __init__(self):
        super().__init__()
        self.mascota = Mascota()
        self.chat = ChatVentana()
        self.escucha = None

        self._hilos = []            # hilos vivos (evita que se destruyan en marcha)
        self._hilo_llm = None
        self._tarea = 0             # id de la tarea vigente; las demás se ignoran
        self._parcial = ""
        self._ultimo_texto = ""
        self._historial = []
        self._modo_comando = False
        self._sesion = False
        self._nucleo_ok = False
        self._mic_activo = True

        self._timer_comando = QTimer(self)
        self._timer_comando.setSingleShot(True)
        self._timer_comando.timeout.connect(self._fin_espera_comando)

        self.mascota.login_exitoso.connect(self.al_entrar)
        self.mascota.login_fallido.connect(self.al_fallar)
        self.mascota.clic.connect(self.alternar_chat)
        self.mascota.interrumpida.connect(self.interrumpir)
        self.mascota.microfono_alternado.connect(self.alternar_microfono)
        self.chat.mensaje_enviado.connect(self.al_escribir)

    def iniciar(self):
        self.mascota.show()
        self.mascota.pedir_login()

    def cerrar(self):
        self._cancelar_tarea_en_curso()
        if self.escucha is not None:
            self.escucha.detener()
        for hilo in self._hilos:
            hilo.wait(3000)

    # ------------------------------------------------------------ utilidades
    def _lanzar(self, hilo):
        self._hilos = [h for h in self._hilos if not h.isFinished()]
        self._hilos.append(hilo)
        hilo.start()

    def _cancelar_tarea_en_curso(self):
        if self._hilo_llm is not None:
            self._hilo_llm.cancelar()
            self._hilo_llm = None

    @Slot(str, str)
    def mostrar_error(self, codigo, mensaje=""):
        logging.error("Error %s: %s", codigo, mensaje)
        self.mascota.error(codigo, mensaje)

    # ------------------------------------------------------------ login / inicio
    @Slot()
    def al_entrar(self):
        self._sesion = True
        self.mascota.modo_pasivo()
        self.mascota.pensar()
        comprobador = ComprobadorNucleo()
        comprobador.resultado.connect(self.al_comprobar_nucleo)
        self._lanzar(comprobador)

    @Slot(int)
    def al_comprobar_nucleo(self, http):
        if http == 200:
            self._nucleo_ok = True
            self.mascota.decir(
                "¡Listo! Di «hola Seren» o haz clic en mí para escribirme.", 8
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

    # ------------------------------------------------------------ micrófono y voz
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
            self._timer_comando.stop()

    @Slot(str)
    def al_voz(self, texto):
        if not self._sesion:
            return

        if self._modo_comando:
            if len(texto.strip()) < 2:
                self._modo_comando = False
                self._timer_comando.stop()
                self.mascota.no_entendi()
                return
            self.procesar(texto)
            return

        resto = buscar_activacion(texto)
        if resto is None:
            return  # no dijo "hola Seren": se ignora
        if resto:
            self.procesar(resto)  # "hola Seren, ¿qué es una VLAN?"
        else:
            self._modo_comando = True
            self.mascota.escuchar()
            self._timer_comando.start(SEGUNDOS_ESPERA_COMANDO * 1000)

    def _fin_espera_comando(self):
        if self._modo_comando:
            self._modo_comando = False
            self.mascota.reposo()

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
        self.procesar(texto)

    # ------------------------------------------------------------ procesar
    def procesar(self, texto):
        """Envía el texto (escrito o dicho) al modelo y muestra la respuesta.
        TODO: aquí irá el router de intenciones (abrir apps, dictar, buscar...)."""
        self._cancelar_tarea_en_curso()
        self._modo_comando = False
        self._timer_comando.stop()
        self._tarea += 1
        self._parcial = ""
        self._ultimo_texto = texto

        self.chat.agregar_usuario(texto)
        self.mascota.pensar()
        if self.escucha is not None:
            self.escucha.pausar()  # no transcribe mientras piensa

        hilo = RespuestaLLM(self._tarea, texto, list(self._historial[-HISTORIAL_MAX:]))
        hilo.fragmento.connect(self.al_fragmento)
        hilo.terminado.connect(self.al_terminado)
        hilo.fallo.connect(self.al_fallo)
        self._hilo_llm = hilo
        self._lanzar(hilo)

    @Slot(int, str)
    def al_fragmento(self, tarea, trozo):
        if tarea != self._tarea:
            return
        if not self._parcial:
            self.chat.iniciar_respuesta()
        self._parcial += trozo
        self.chat.agregar_fragmento(trozo)

    @Slot(int)
    def al_terminado(self, tarea):
        if tarea != self._tarea:
            return
        respuesta = self._parcial.strip()
        self._hilo_llm = None
        if self._parcial:
            self.chat.cerrar_respuesta()
        self._historial += [
            {"rol": "user", "contenido": self._ultimo_texto},
            {"rol": "assistant", "contenido": respuesta},
        ]
        self._historial = self._historial[-HISTORIAL_MAX:]
        if self.escucha is not None:
            self.escucha.reanudar()
        if respuesta:
            self.mascota.decir(respuesta, segundos=max(8, min(25, len(respuesta) / 10)))
        else:
            self.mascota.no_entendi("No supe qué responder")

    @Slot(int, str, str)
    def al_fallo(self, tarea, codigo, mensaje):
        if tarea != self._tarea:
            return
        self._hilo_llm = None
        if self._parcial:
            self.chat.cerrar_respuesta()
        self.chat.nota(f"Error {codigo}: {mensaje}")
        if self.escucha is not None:
            self.escucha.reanudar()
        self.mostrar_error(codigo, mensaje)

    @Slot()
    def interrumpir(self):
        """La agarraron: se cancela todo lo que estuviera haciendo."""
        habia_tarea = self._hilo_llm is not None
        self._tarea += 1  # los resultados atrasados se ignoran
        self._cancelar_tarea_en_curso()
        self._modo_comando = False
        self._timer_comando.stop()
        if self.escucha is not None:
            self.escucha.reanudar()
        if habia_tarea:
            if self._parcial:
                self.chat.cerrar_respuesta()
            self.chat.nota("interrumpido")
        self._parcial = ""


def instalar_manejo_de_errores(aplicacion):
    """Cualquier excepción no controlada se loguea y se muestra en la mascota."""

    def manejar(tipo, valor, traza):
        if issubclass(tipo, KeyboardInterrupt):
            sys.__excepthook__(tipo, valor, traza)
            return
        logging.error("Excepción no controlada", exc_info=(tipo, valor, traza))
        sys.__excepthook__(tipo, valor, traza)
        try:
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