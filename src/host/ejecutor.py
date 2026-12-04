"""Ejecutor de acciones e insertor de texto (Windows).

Solo hace cosas de una lista segura: abrir accesos directos que ya existen en el menú
Inicio o el escritorio, cerrar ventanas de forma educada (WM_CLOSE: la aplicación pregunta
si quieres guardar), controlar la ventana activa y pegar texto. El LLM nunca ejecuta
comandos arbitrarios."""
import difflib
import logging
import os
import time
import unicodedata
import webbrowser
from pathlib import Path

import psutil
import pyautogui
import pyperclip
import win32con
import win32gui
import win32process

pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.02

# Aplicaciones del sistema: nombre normalizado -> (qué lanzar, procesos para cerrarla)
SISTEMA = {
    "bloc de notas": ("notepad.exe", ("notepad.exe",)),
    "notepad": ("notepad.exe", ("notepad.exe",)),
    "calculadora": ("calc.exe", ("calculatorapp.exe", "calculator.exe", "calc.exe")),
    "paint": ("mspaint.exe", ("mspaint.exe",)),
    "explorador": ("explorer.exe", ("explorer.exe",)),
    "explorador de archivos": ("explorer.exe", ("explorer.exe",)),
    "administrador de tareas": ("taskmgr.exe", ("taskmgr.exe",)),
    "configuracion": ("ms-settings:", ()),
    "ajustes": ("ms-settings:", ()),
    "simbolo del sistema": ("cmd.exe", ("cmd.exe",)),
    "cmd": ("cmd.exe", ("cmd.exe",)),
    "powershell": ("powershell.exe", ("powershell.exe",)),
    "panel de control": ("control.exe", ()),
}
ALIAS_NAVEGADOR = {"navegador", "navegador web", "internet"}
NAVEGADORES = ("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "zen.exe")

# Nunca se cierran (el shell de Windows y la propia asistente)
PROTEGIDOS = {
    "dwm.exe", "csrss.exe", "winlogon.exe", "svchost.exe", "services.exe", "lsass.exe",
    "system", "searchhost.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe",
    "textinputhost.exe", "python.exe", "pythonw.exe",
}
CLASES_PROTEGIDAS = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW"}

_indice = None  # nombre normalizado -> ruta del acceso directo


def _norm(texto):
    sin = unicodedata.normalize("NFD", texto.lower())
    sin = "".join(c for c in sin if unicodedata.category(c) != "Mn")
    return " ".join("".join(c if c.isalnum() else " " for c in sin).split())


# ------------------------------------------------------------ accesos directos
def _carpetas_de_accesos():
    carpetas = []
    try:
        from win32com.shell import shell, shellcon

        for csidl in (
            shellcon.CSIDL_PROGRAMS,
            shellcon.CSIDL_COMMON_PROGRAMS,
            shellcon.CSIDL_DESKTOPDIRECTORY,
            shellcon.CSIDL_COMMON_DESKTOPDIRECTORY,
        ):
            try:
                carpetas.append(Path(shell.SHGetFolderPath(0, csidl, None, 0)))
            except Exception:
                pass
    except Exception:
        logging.exception("No pude ubicar las carpetas de accesos directos")
    return carpetas


def _construir_indice():
    indice = {}
    for carpeta in _carpetas_de_accesos():
        if not carpeta.is_dir():
            continue
        for ruta in carpeta.rglob("*"):
            if ruta.suffix.lower() not in (".lnk", ".url"):
                continue
            nombre = _norm(ruta.stem)
            if not nombre or "uninstall" in nombre or "desinstal" in nombre:
                continue
            indice.setdefault(nombre, ruta)
    return indice


def _buscar_acceso(consulta):
    """Devuelve (ruta, candidatos). Si hay ambigüedad, ruta es None y se listan candidatos."""
    global _indice
    for intento in range(2):
        if _indice is None or intento == 1:  # el segundo intento reconstruye el índice
            _indice = _construir_indice()
        if consulta in _indice:
            return _indice[consulta], []
        palabras = set(consulta.split())
        candidatos = [n for n in _indice if palabras <= set(n.split())]
        if len(candidatos) == 1:
            return _indice[candidatos[0]], []
        if len(candidatos) > 1:
            minimo = min(len(n.split()) for n in candidatos)
            cortos = [n for n in candidatos if len(n.split()) == minimo]
            if len(cortos) == 1:
                return _indice[cortos[0]], []
            return None, sorted(candidatos)[:4]
        cercanos = difflib.get_close_matches(consulta, list(_indice), n=1, cutoff=0.85)
        if cercanos:
            return _indice[cercanos[0]], []
    return None, []


def _exe_de_acceso(ruta):
    """Nombre del .exe al que apunta un acceso directo (sirve para saber qué cerrar)."""
    if ruta.suffix.lower() != ".lnk":
        return ""
    try:
        import win32com.client

        destino = win32com.client.Dispatch("WScript.Shell").CreateShortCut(str(ruta)).Targetpath
        return Path(destino).name.lower() if destino else ""
    except Exception:
        return ""


# ------------------------------------------------------------ abrir y cerrar
def abrir_app(nombre):
    consulta = _norm(nombre)
    if not consulta:
        return False, "¿Qué aplicación quieres abrir?"
    try:
        if consulta in ALIAS_NAVEGADOR:
            webbrowser.open("about:blank")
            return True, "Abriendo el navegador."
        if consulta in SISTEMA:
            os.startfile(SISTEMA[consulta][0])
            return True, f"Abriendo {nombre}."
        ruta, candidatos = _buscar_acceso(consulta)
        if ruta is None and candidatos:
            return False, "Encontré varias: " + ", ".join(candidatos) + ". ¿Cuál abro?"
        if ruta is None:
            return False, f"No encontré «{nombre}»."
        os.startfile(str(ruta))
        return True, f"Abriendo {ruta.stem}."
    except OSError as error:
        logging.warning("No pude abrir %s: %s", nombre, error)
        return False, f"No pude abrir {nombre}."


def _ventanas_visibles():
    resultado = []

    def revisar(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd):
            resultado.append(hwnd)
        return True

    win32gui.EnumWindows(revisar, None)
    return resultado


def _proceso_de(hwnd):
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    try:
        return psutil.Process(pid).name().lower()
    except (psutil.Error, OSError):
        return ""


def _procesos_objetivo(consulta):
    objetivos = set()
    if consulta in ALIAS_NAVEGADOR:
        objetivos.update(NAVEGADORES)
    if consulta in SISTEMA:
        objetivos.update(SISTEMA[consulta][1])
    ruta, _ = _buscar_acceso(consulta)
    if ruta is not None:
        exe = _exe_de_acceso(ruta)
        if exe:
            objetivos.add(exe)
    return objetivos


def _coincide_nombre(consulta, proceso):
    base = _norm(Path(proceso).stem)
    if len(consulta) < 4:
        return consulta == base
    return consulta in base or (len(base) >= 4 and base in consulta)


def cerrar_app(nombre):
    """Cierra las ventanas de una aplicación de forma educada (ella pregunta si guardar)."""
    consulta = _norm(nombre)
    if not consulta:
        return False, "¿Qué aplicación quieres cerrar?"
    objetivos = _procesos_objetivo(consulta)
    cerradas = 0
    for hwnd in _ventanas_visibles():
        proceso = _proceso_de(hwnd)
        clase = win32gui.GetClassName(hwnd)
        if not proceso or clase in CLASES_PROTEGIDAS or proceso in PROTEGIDOS:
            continue
        if proceso == "explorer.exe" and clase != "CabinetWClass":
            continue  # solo ventanas del Explorador de archivos, nunca el escritorio
        coincide = proceso in objetivos or _coincide_nombre(consulta, proceso)
        if not coincide and proceso == "applicationframehost.exe":  # apps de la Tienda
            coincide = consulta in _norm(win32gui.GetWindowText(hwnd))
        if coincide:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            cerradas += 1
    if cerradas:
        return True, f"Cerrando {nombre}."
    return False, f"No encontré ventanas abiertas de {nombre}."


# ------------------------------------------------------------ ventana y volumen
def ventana(accion):
    if accion == "escritorio":
        pyautogui.hotkey("win", "d")
        return True, "Mostrando el escritorio."
    if accion == "cambiar":
        pyautogui.hotkey("alt", "tab")
        return True, "Cambiando de ventana."

    hwnd = win32gui.GetForegroundWindow()
    clase = win32gui.GetClassName(hwnd) if hwnd else ""
    if not hwnd or clase in CLASES_PROTEGIDAS:
        return False, "No hay una ventana activa."
    if accion == "minimizar":
        win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
        return True, "Ventana minimizada."
    if accion == "maximizar":
        maximizada = win32gui.GetWindowPlacement(hwnd)[1] == win32con.SW_SHOWMAXIMIZED
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE if maximizada else win32con.SW_MAXIMIZE)
        return True, "Listo."
    if accion == "cerrar":
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        return True, "Cerrando la ventana."
    return False, "No sé hacer eso con la ventana."


def volumen(accion):
    if accion == "subir":
        pyautogui.press("volumeup", presses=5)
        return True, "Subiendo el volumen."
    if accion == "bajar":
        pyautogui.press("volumedown", presses=5)
        return True, "Bajando el volumen."
    if accion == "silenciar":
        pyautogui.press("volumemute")
        return True, "Listo."
    return False, "No sé hacer eso con el volumen."


# ------------------------------------------------------------ insertar texto
def insertar_texto(texto):
    """Pega el texto en el campo activo (portapapeles + Ctrl+V) y devuelve el portapapeles
    anterior si era texto. La mascota no roba el foco, así que se escribe donde estabas."""
    try:
        anterior = pyperclip.paste()
    except Exception:
        anterior = ""
    pyperclip.copy(texto)
    time.sleep(0.05)
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.3)
    if anterior:
        try:
            pyperclip.copy(anterior)
        except Exception:
            pass
    return True, "Listo, lo escribí."