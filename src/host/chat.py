from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from mascota import COLOR_TEXTO

COLOR_USUARIO = "#E6D5FF"
COLOR_ETIQUETA = "#9D8ABF"
COLOR_NOTA = "#7A4AA8"

ESTILO = """
QWidget { background: #12001F; color: #E6D5FF; font-family: 'Segoe UI'; font-size: 12px; }
QTextEdit { background: #0A0012; border: 1px solid #8A2BE2; border-radius: 8px; padding: 6px; }
QLineEdit { background: #1B0030; border: 1px solid #8A2BE2; border-radius: 8px;
            padding: 6px 8px; color: #E6D5FF; }
QPushButton { background: #8A2BE2; color: white; border: none; border-radius: 8px;
              padding: 6px 14px; font-weight: bold; }
QPushButton:hover { background: #A24BF0; }
"""


class ChatVentana(QWidget):
    mensaje_enviado = Signal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Chat con Seren")
        self.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.resize(340, 420)
        self.setStyleSheet(ESTILO)

        self._historial = QTextEdit()
        self._historial.setReadOnly(True)
        self._entrada = QLineEdit()
        self._entrada.setPlaceholderText("Escríbele a Seren…")
        boton = QPushButton("Enviar")

        fila = QHBoxLayout()
        fila.addWidget(self._entrada, 1)
        fila.addWidget(boton)

        layout = QVBoxLayout(self)
        layout.addWidget(self._historial, 1)
        layout.addLayout(fila)

        self._entrada.returnPressed.connect(self._enviar)
        boton.clicked.connect(self._enviar)

    # ------------------------------------------------------------ API
    def mostrar_junto_a(self, mascota):
        zona = mascota.screen().availableGeometry()
        x = mascota.x() + mascota.width() + 8
        if x + self.width() > zona.right():
            x = max(zona.left(), mascota.x() - self.width() - 8)
        y = mascota.y() + mascota.height() - self.height()
        y = min(max(zona.top(), y), zona.bottom() - self.height())
        self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()
        self._entrada.setFocus()

    def agregar_usuario(self, texto):
        self._escribir("Tú: ", COLOR_ETIQUETA, negrita=True)
        self._escribir(texto + "\n", COLOR_USUARIO)

    def iniciar_respuesta(self):
        self._escribir("Seren: ", COLOR_TEXTO, negrita=True)

    def agregar_fragmento(self, texto):
        self._escribir(texto, COLOR_TEXTO)

    def cerrar_respuesta(self):
        self._escribir("\n\n", COLOR_TEXTO)

    def nota(self, texto):
        self._escribir(f"({texto})\n\n", COLOR_NOTA)

    # ------------------------------------------------------------ internos
    def _enviar(self):
        texto = self._entrada.text().strip()
        if texto:
            self._entrada.clear()
            self.mensaje_enviado.emit(texto)

    def _escribir(self, texto, color, negrita=False):
        cursor = self._historial.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        formato = QTextCharFormat()
        formato.setForeground(QColor(color))
        peso = QFont.Weight.Bold if negrita else QFont.Weight.Normal
        formato.setFontWeight(peso.value)
        cursor.insertText(texto, formato)
        self._historial.setTextCursor(cursor)
        self._historial.ensureCursorVisible()