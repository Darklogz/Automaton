import logging

from PySide6.QtCore import QObject, Signal
from pynput import keyboard


class Atajo(QObject):
    """Atajo de teclado global para activar la escucha sin decir "hola Seren"."""

    activado = Signal()

    def __init__(self, combinacion):
        super().__init__()
        self._combinacion = combinacion
        self._escucha = None

    def iniciar(self):
        if self._escucha is not None:
            return
        try:
            self._escucha = keyboard.GlobalHotKeys({self._combinacion: self.activado.emit})
            self._escucha.start()
        except Exception:
            logging.exception("No pude registrar el atajo %s", self._combinacion)
            self._escucha = None

    def detener(self):
        if self._escucha is not None:
            self._escucha.stop()
            self._escucha = None