from PIL import Image
from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QLineEdit,
    QMenu,
    QVBoxLayout,
    QWidget,
)

from login import MAX_INTENTOS, credenciales_validas
from rutas import ASSETS

# ------------------------------------------------------------ configuración
ALTO_MASCOTA = 300      # alto en pantalla del personaje (px)
MARGEN = 12             # separación respecto a la esquina inferior izquierda

# Interacción con el mouse
ZONA_OREJAS = 0.30      # fracción superior del personaje que se puede agarrar
UMBRAL_ALFA = 40        # opacidad mínima para contar como "tocar al personaje"
UMBRAL_ARRASTRE = 6     # px de movimiento para que sea arrastre y no clic
TOLERANCIA_SUELO = 4    # px de margen para considerar que ya está en el suelo

# Globo de diálogo (lo dibuja el código; los PNG no lo incluyen)
COLOR_TEXTO = "#BF5FFF"         # morado
COLOR_FONDO = (0, 0, 0, 200)    # negro semitransparente: (R, G, B, alfa 0-255)
COLOR_BORDE = "#8A2BE2"         # morado oscuro
COLOR_BORDE_ERROR = "#FF3B6B"   # rojo rosado para el estado de error
FUENTE = "Segoe UI"
TAMANO_FUENTE = 11              # máximo; baja solo si el texto no cabe
MAX_CARACTERES = 140            # el globo muestra un resumen corto
RELLENO = 12                    # espacio entre el borde del globo y el texto
RADIO = 14                      # esquinas redondeadas
COLA = 14                       # largo de la colita hacia el personaje
BURBUJA_ANCHO_MAX = 260
BURBUJA_Y = 0.10                # altura del globo: 0 = arriba, 1 = abajo
LOGIN_ANCHO = 230
LOGIN_ALTO = 108

# Imágenes obligatorias (carpeta assets/)
ARCHIVOS = {
    "reposo": "reposo.png",
    "login": "login.png",
    "pensando": "pensando.png",
    "respondiendo": "respondiendo.png",
    "no_entendi": "no_entendi.png",
    "error": "error.png",
}
# Imágenes opcionales: si falta alguna se usa reposo.png en su lugar
ARCHIVOS_OPCIONALES = {
    "escuchando": "escuchando.png",
    "agarrado": "agarrado.png",
    "caida": "caida.png",
}
# -------------------------------------------------------------------------


def _leer_lienzo(ruta):
    """Devuelve (tamaño del lienzo, caja del contenido no transparente)."""
    with Image.open(ruta) as im:
        rgba = im.convert("RGBA")
        alfa = rgba.getchannel("A").point(lambda a: 255 if a > 8 else 0)
        return rgba.size, alfa.getbbox()


class Mascota(QWidget):
    login_exitoso = Signal()
    login_fallido = Signal()
    clic = Signal()                    # clic sobre el personaje (abrir chat)
    interrumpida = Signal()            # la agarraron: cancelar lo que esté haciendo
    microfono_alternado = Signal(bool)
    voz_alternada = Signal(bool)

    _FLAGS = Qt.AlignmentFlag.AlignCenter.value | Qt.TextFlag.TextWordWrap.value

    def __init__(self):
        super().__init__()
        self._pixmaps = {}
        self._imagenes = {}
        self._estado = "reposo"
        self._texto = ""
        self._texto_ajuste = ""
        self._puntos = 0
        self._intentos = 0
        self._x_burbuja = 0
        self._y_burbuja = 0

        self._interactiva = False
        self._mic_activo = True
        self._voz_activa = True
        self._arrastrando = False
        self._anclada = False
        self._press_global = None
        self._press_ventana = QPoint()
        self._press_en_orejas = False
        self._press_en_cuerpo = False
        self._menu_pendiente = False

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)

        self._cargar_imagenes()
        self._crear_login()

        self._timer_puntos = QTimer(self)
        self._timer_puntos.timeout.connect(self._animar_puntos)
        self._timer_reposo = QTimer(self)
        self._timer_reposo.setSingleShot(True)
        self._timer_reposo.timeout.connect(self.reposo)

        # Caída con rebote
        self._anim = QPropertyAnimation(self, b"pos", self)
        self._anim.setEasingCurve(QEasingCurve(QEasingCurve.Type.OutBounce))
        self._anim.finished.connect(self._al_aterrizar)

        self._colocar_en_esquina()

    # ------------------------------------------------------------ carga
    def _cargar_imagenes(self):
        rutas = {estado: ASSETS / nombre for estado, nombre in ARCHIVOS.items()}
        faltan = [str(r) for r in rutas.values() if not r.is_file()]
        if faltan:
            raise FileNotFoundError(
                "Faltan imágenes de la mascota:\n  " + "\n  ".join(faltan)
            )
        for estado, nombre in ARCHIVOS_OPCIONALES.items():
            ruta = ASSETS / nombre
            if ruta.is_file():
                rutas[estado] = ruta

        datos = {estado: _leer_lienzo(r) for estado, r in rutas.items()}
        tamanos = {estado: d[0] for estado, d in datos.items()}
        if len(set(tamanos.values())) > 1:
            detalle = "\n  ".join(f"{e}: {t[0]}x{t[1]}" for e, t in tamanos.items())
            raise ValueError(
                "Todas las imágenes deben tener el mismo tamaño de lienzo:\n  "
                + detalle
            )

        cajas = [d[1] for d in datos.values() if d[1] is not None]
        if not cajas:
            raise ValueError("Las imágenes de la mascota están totalmente vacías.")

        # Mismo recorte para todos los estados, así el personaje no "salta".
        izq = min(c[0] for c in cajas)
        arriba = min(c[1] for c in cajas)
        der = max(c[2] for c in cajas)
        abajo = max(c[3] for c in cajas)
        recorte = QRect(izq, arriba, der - izq, abajo - arriba)

        for estado, ruta in rutas.items():
            pm = QPixmap(str(ruta)).copy(recorte)
            self._pixmaps[estado] = pm.scaledToHeight(
                ALTO_MASCOTA, Qt.TransformationMode.SmoothTransformation
            )
        for estado in ARCHIVOS_OPCIONALES:
            self._pixmaps.setdefault(estado, self._pixmaps["reposo"])
        self._imagenes = {e: pm.toImage() for e, pm in self._pixmaps.items()}

        ancho = self._pixmaps["reposo"].width()
        self._x_burbuja = ancho + COLA
        self._y_burbuja = int(ALTO_MASCOTA * BURBUJA_Y)
        self.setFixedSize(self._x_burbuja + BURBUJA_ANCHO_MAX, ALTO_MASCOTA)

    def _crear_login(self):
        self._caja_login = QWidget(self)

        estilo_campo = (
            "QLineEdit { background: rgba(25, 0, 40, 230); color: %s;"
            " border: 1px solid %s; border-radius: 6px; padding: 3px 8px;"
            " font-size: 12px; placeholder-text-color: #7A4AA8; }"
        ) % (COLOR_TEXTO, COLOR_BORDE)

        titulo = QLabel("Inicia sesión")
        titulo.setStyleSheet(
            "color: %s; font-size: 12px; font-weight: bold;"
            " background: transparent;" % COLOR_TEXTO
        )

        self._in_usuario = QLineEdit()
        self._in_usuario.setPlaceholderText("Usuario")
        self._in_password = QLineEdit()
        self._in_password.setPlaceholderText("Contraseña")
        self._in_password.setEchoMode(QLineEdit.EchoMode.Password)
        for campo in (self._in_usuario, self._in_password):
            campo.setStyleSheet(estilo_campo)

        layout = QVBoxLayout(self._caja_login)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(titulo)
        layout.addWidget(self._in_usuario)
        layout.addWidget(self._in_password)

        self._in_usuario.returnPressed.connect(lambda: self._in_password.setFocus())
        self._in_password.returnPressed.connect(self._validar_login)
        self._caja_login.hide()

    # ------------------------------------------------------------ API pública
    def reposo(self):
        self._set_estado("reposo")

    def pedir_login(self):
        self._intentos = 0
        self._in_password.setPlaceholderText("Contraseña")
        self._set_estado("login")
        self.activateWindow()
        self._in_usuario.setFocus()

    def pensar(self):
        self._puntos = 0
        self._set_estado("pensando", "Pensando", ajuste="Pensando...")
        self._timer_puntos.start(400)

    def escuchar(self, texto="Te escucho…"):
        self._set_estado("escuchando", texto)

    def decir(self, texto, segundos=8):
        self._mostrar_temporal("respondiendo", texto, segundos)

    def no_entendi(self, texto="No te entendí", segundos=4):
        self._mostrar_temporal("no_entendi", texto, segundos)

    def error(self, codigo, mensaje="", segundos=15):
        """Muestra error.png y el código de error en el globo."""
        texto = f"Error {codigo}"
        if mensaje:
            texto += f"\n{mensaje}"
        self._mostrar_temporal("error", texto, segundos)

    def modo_pasivo(self):
        """Tras el login: ya no le quita el foco a la ventana activa y se puede
        agarrar, arrastrar y hacer clic en ella."""
        self._interactiva = True
        self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.show()
        self._colocar_en_esquina()

    # ------------------------------------------------------------ estados
    def _mostrar_temporal(self, estado, texto, segundos):
        if len(texto) > MAX_CARACTERES:
            texto = texto[: MAX_CARACTERES - 1].rstrip() + "…"
        self._set_estado(estado, texto)
        self._timer_reposo.start(int(segundos * 1000))

    def _set_estado(self, estado, texto="", ajuste=None):
        self._timer_puntos.stop()
        self._timer_reposo.stop()
        self._estado = estado
        self._texto = texto
        self._texto_ajuste = ajuste or texto
        es_login = estado == "login"
        self._caja_login.setVisible(es_login)
        if es_login:
            area = self._rect_login().adjusted(RELLENO, RELLENO, -RELLENO, -RELLENO)
            self._caja_login.setGeometry(area.toRect())
        self.update()

    def _animar_puntos(self):
        self._puntos = (self._puntos + 1) % 4
        self._texto = "Pensando" + "." * self._puntos
        self.update()

    def _validar_login(self):
        if credenciales_validas(self._in_usuario.text(), self._in_password.text()):
            self._in_usuario.clear()
            self._in_password.clear()
            self.login_exitoso.emit()
            return

        self._intentos += 1
        restantes = MAX_INTENTOS - self._intentos
        if restantes <= 0:
            self.login_fallido.emit()
            return
        self._in_password.clear()
        self._in_password.setPlaceholderText(f"Incorrecto, quedan {restantes}")
        self._in_password.setFocus()

    # ------------------------------------------------------------ posición
    def _zona(self):
        pantalla = self.screen() or QGuiApplication.primaryScreen()
        return pantalla.availableGeometry()

    def _y_suelo(self):
        zona = self._zona()
        return zona.top() + zona.height() - self.height() - MARGEN

    def _colocar_en_esquina(self):
        zona = QGuiApplication.primaryScreen().availableGeometry()
        self.move(
            zona.left() + MARGEN,
            zona.top() + zona.height() - self.height() - MARGEN,
        )

    # ------------------------------------------------------------ arrastre
    def _pixel_alfa(self, punto):
        imagen = self._imagenes[self._estado]
        x = punto.x()
        y = punto.y() - (self.height() - imagen.height())
        if 0 <= x < imagen.width() and 0 <= y < imagen.height():
            return y, imagen.pixelColor(x, y).alpha()
        return -1, 0

    def _en_personaje(self, punto):
        return self._pixel_alfa(punto)[1] > UMBRAL_ALFA

    def _en_orejas(self, punto):
        y, alfa = self._pixel_alfa(punto)
        return alfa > UMBRAL_ALFA and y < ZONA_OREJAS * ALTO_MASCOTA

    def _en_el_aire(self):
        return (
            self._arrastrando
            or self._anim.state() == QAbstractAnimation.State.Running
        )

    def _iniciar_arrastre(self):
        self._anim.stop()
        self._arrastrando = True
        self._anclada = False
        self._set_estado("agarrado")
        self.interrumpida.emit()

    def _soltar(self):
        suelo = self._y_suelo()
        if self._anclada:
            self._mostrar_temporal("respondiendo", "¡Me quedo aquí!", 2)
        elif self.y() >= suelo - TOLERANCIA_SUELO:
            self.move(self.x(), suelo)
            self._set_estado("reposo")
        else:
            self._caer(suelo)

    def _caer(self, suelo):
        distancia = suelo - self.y()
        self._set_estado("caida")
        self._anim.stop()
        self._anim.setDuration(int(min(1500, 350 + distancia * 0.8)))
        self._anim.setStartValue(self.pos())
        self._anim.setEndValue(QPoint(self.x(), suelo))
        self._anim.start()

    def _al_aterrizar(self):
        if self._estado == "caida" and not self._arrastrando and not self._anclada:
            self._set_estado("reposo")

    def _anclar(self):
        """Clic derecho mientras la llevan o cae: se queda donde está."""
        self._anclada = True
        if self._anim.state() == QAbstractAnimation.State.Running:
            self._anim.stop()
            self._mostrar_temporal("respondiendo", "¡Me quedo aquí!", 2)

    def _dejar_caer(self):
        self._anclada = False
        suelo = self._y_suelo()
        if self.y() < suelo - TOLERANCIA_SUELO:
            self._caer(suelo)

    # ------------------------------------------------------------ menú
    def _alternar_mic(self, activo):
        self._mic_activo = activo
        self.microfono_alternado.emit(activo)

    def _alternar_voz(self, activa):
        self._voz_activa = activa
        self.voz_alternada.emit(activa)

    def _mostrar_menu(self, posicion):
        menu = QMenu(self)
        if self._interactiva:
            menu.addAction("Abrir chat", lambda: self.clic.emit())
            if self._anclada:
                menu.addAction("Dejar caer", self._dejar_caer)
            mic = menu.addAction("Micrófono activado")
            mic.setCheckable(True)
            mic.setChecked(self._mic_activo)
            mic.toggled.connect(self._alternar_mic)
            voz = menu.addAction("Voz activada")
            voz.setCheckable(True)
            voz.setChecked(self._voz_activa)
            voz.toggled.connect(self._alternar_voz)
            menu.addSeparator()
        menu.addAction("Salir", QApplication.quit)
        menu.exec(posicion)

    # ------------------------------------------------------------ globo
    def _rect_login(self):
        return QRectF(self._x_burbuja, self._y_burbuja, LOGIN_ANCHO, LOGIN_ALTO)

    def _medir_texto(self, texto):
        ancho_max = BURBUJA_ANCHO_MAX - 2 * RELLENO
        alto_max = int(ALTO_MASCOTA * 0.55) - 2 * RELLENO
        area = QRect(0, 0, ancho_max, 10000)
        fuente = QFont(FUENTE, TAMANO_FUENTE)
        caja = QFontMetrics(fuente).boundingRect(area, self._FLAGS, texto)
        for tam in range(TAMANO_FUENTE, 6, -1):
            fuente = QFont(FUENTE, tam)
            caja = QFontMetrics(fuente).boundingRect(area, self._FLAGS, texto)
            if caja.height() <= alto_max:
                break
        return fuente, caja.size()

    def _geometria_burbuja(self):
        """Devuelve (rect del globo, fuente) o None si no hay globo."""
        if self._estado == "login":
            return self._rect_login(), None
        if not self._texto:
            return None
        fuente, tam = self._medir_texto(self._texto_ajuste)
        ancho = max(tam.width(), 40) + 2 * RELLENO
        alto = tam.height() + 2 * RELLENO
        return QRectF(self._x_burbuja, self._y_burbuja, ancho, alto), fuente

    def _dibujar_burbuja(self, p, rect):
        borde = QColor(COLOR_BORDE_ERROR if self._estado == "error" else COLOR_BORDE)
        p.setPen(QPen(borde, 1.5))
        p.setBrush(QColor(*COLOR_FONDO))

        cuerpo = QPainterPath()
        cuerpo.addRoundedRect(rect, RADIO, RADIO)
        cy = rect.top() + min(rect.height() / 2, 30)

        if self._estado == "pensando":
            # Globo de pensamiento: cuerpo + circulitos hacia el personaje
            p.drawPath(cuerpo)
            p.drawEllipse(QPointF(rect.left() - 7, cy + 4), 5, 5)
            p.drawEllipse(QPointF(rect.left() - 15, cy + 10), 3, 3)
        else:
            cola = QPainterPath()
            cola.moveTo(rect.left() + 1, cy - 7)
            cola.lineTo(rect.left() - COLA, cy + 2)
            cola.lineTo(rect.left() + 1, cy + 9)
            cola.closeSubpath()
            p.drawPath(cuerpo.united(cola))

    # ------------------------------------------------------------ eventos
    def paintEvent(self, _evento):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        pm = self._pixmaps[self._estado]
        p.drawPixmap(0, self.height() - pm.height(), pm)

        datos = self._geometria_burbuja()
        if datos is None:
            return
        rect, fuente = datos
        self._dibujar_burbuja(p, rect)

        if self._estado == "login":
            return  # los campos de login son widgets hijos
        p.setPen(QColor(COLOR_TEXTO))
        p.setFont(fuente)
        area = rect.adjusted(RELLENO, RELLENO, -RELLENO, -RELLENO)
        p.drawText(area, self._FLAGS, self._texto)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            if not self._interactiva:
                return
            punto = e.position().toPoint()
            self._press_global = e.globalPosition().toPoint()
            self._press_ventana = self.pos()
            self._press_en_orejas = self._en_orejas(punto)
            self._press_en_cuerpo = self._en_personaje(punto)
        elif e.button() == Qt.MouseButton.RightButton:
            if self._en_el_aire():
                self._anclar()
            else:
                self._menu_pendiente = True

    def mouseMoveEvent(self, e):
        if self._press_global is None:
            return
        if not (e.buttons() & Qt.MouseButton.LeftButton):
            return
        delta = e.globalPosition().toPoint() - self._press_global
        if not self._arrastrando:
            if not self._press_en_orejas:
                return
            if delta.manhattanLength() < UMBRAL_ARRASTRE:
                return
            self._iniciar_arrastre()
        self.move(self._press_ventana + delta)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            if self._arrastrando:
                self._arrastrando = False
                self._soltar()
            elif self._press_global is not None and self._press_en_cuerpo:
                delta = e.globalPosition().toPoint() - self._press_global
                if delta.manhattanLength() < UMBRAL_ARRASTRE:
                    self.clic.emit()
            self._press_global = None
        elif e.button() == Qt.MouseButton.RightButton and self._menu_pendiente:
            self._menu_pendiente = False
            self._mostrar_menu(e.globalPosition().toPoint())