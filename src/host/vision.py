"""Captura de pantalla + OCR (todo local)."""
import numpy as np

_motor = None


def _obtener_motor():
    global _motor
    if _motor is None:
        from rapidocr_onnxruntime import RapidOCR

        _motor = RapidOCR()
    return _motor


def capturar_pantalla():
    """Captura la pantalla principal y la devuelve como imagen BGR (numpy)."""
    import mss

    with mss.mss() as sct:
        captura = sct.grab(sct.monitors[1])
    return np.ascontiguousarray(np.array(captura)[:, :, :3])  # BGRA -> BGR


def _a_texto(resultado):
    """Une los fragmentos del OCR en líneas, de arriba hacia abajo y de izquierda a derecha."""
    if not resultado:
        return ""
    cajas = []
    for caja, texto, _confianza in resultado:
        ys = [p[1] for p in caja]
        xs = [p[0] for p in caja]
        cajas.append(((min(ys) + max(ys)) / 2, max(ys) - min(ys), min(xs), texto))
    cajas.sort(key=lambda c: c[0])

    lineas, actual = [], []
    for caja in cajas:
        if actual:
            media = sum(c[0] for c in actual) / len(actual)
            if abs(caja[0] - media) > 0.6 * max(caja[1], 1):
                lineas.append(actual)
                actual = []
        actual.append(caja)
    if actual:
        lineas.append(actual)
    return "\n".join(
        " ".join(c[3] for c in sorted(linea, key=lambda c: c[2])) for linea in lineas
    )


def leer_pantalla():
    """Devuelve el texto que hay en pantalla ("" si no se detecta nada)."""
    resultado, _ = _obtener_motor()(capturar_pantalla())
    return _a_texto(resultado)