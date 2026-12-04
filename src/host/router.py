"""Router rápido: convierte frases en acciones usando reglas, sin pasar por el LLM."""
import re
import unicodedata
from dataclasses import dataclass

ABRIR_APP = "abrir_app"
CERRAR_APP = "cerrar_app"
VENTANA = "ventana"                  # parámetro: minimizar | maximizar | cerrar | escritorio | cambiar
VOLUMEN = "volumen"                  # parámetro: subir | bajar | silenciar
DICTADO_INICIAR = "dictado_iniciar"
DICTADO_FIN = "dictado_fin"
DICTAR_TEXTO = "dictar_texto"
INSERTAR_RESPUESTA = "insertar_respuesta"
BUSCAR_WEB = "buscar_web"
LEER_PANTALLA = "leer_pantalla"
CONVERSAR = "conversar"

# Acciones que escriben o actúan sobre la ventana activa: no tienen sentido desde el chat
SOLO_VOZ = {DICTADO_INICIAR, DICTADO_FIN, DICTAR_TEXTO, INSERTAR_RESPUESTA}


@dataclass
class Accion:
    tipo: str
    parametro: str = ""
    insertar: bool = False  # pegar la respuesta en el campo activo al terminar


# Palabras que se ignoran al inicio de la frase ("oye Seren, por favor, ...")
_RELLENO = frozenset({
    "hola", "seren", "oye", "ey", "hey", "porfa", "porfavor", "favor", "por", "puedes",
    "puedas", "podrias", "podria", "quiero", "quisiera", "necesito", "que", "me", "ahora",
    "ya", "pues", "a", "ver", "si", "eh", "mira", "entonces", "bueno",
})

# Verbos que suenan a orden: si las reglas no entienden la frase, se le pregunta al LLM
_COMANDOS = frozenset({
    "abre", "abres", "abrir", "abreme", "cierra", "cierras", "cerrar", "busca", "buscar",
    "investiga", "averigua", "dicta", "dictar", "teclea", "lee", "leer", "minimiza",
    "maximiza", "sube", "baja", "ejecuta", "lanza", "muestra", "cambia", "silencia",
})

_ART = r"(?:(?:el|la|los|las|un|una|mi|mis)\s+)?"
_APP = r"(?:(?:aplicacion|app|programa)\s+)?(?:(?:de|del)\s+)?(?:ventana\s+(?:de|del)\s+)?"

_RE_PANTALLA = re.compile(
    r"\b(?:lee\w*|resum\w+|describ\w+|analiz\w+|mir\w+|revis\w+|explic\w+)\s+"
    r"(?:lo\s+que\s+(?:hay|dice|aparece)\s+en\s+)?(?:(?:la|mi|esta|toda\s+la)\s+)?pantalla\b"
    r"|\bque\s+(?:dice|hay|ves|aparece)\s+en\s+(?:(?:la|mi|esta)\s+)?pantalla\b"
)
_RE_DICTADO_FIN = re.compile(
    r"^(?:(?:termina\w*|finaliza\w*|deten\w*|desactiva\w*|cancela\w*|cierra|cerrar|sal|salir)"
    r"\s+(?:del?\s+)?(?:el\s+)?(?:modo\s+)?(?:dictado|dictar)"
    r"|(?:deja|dejar|para|parar)\s+de\s+dictar"
    r"|fin\s+(?:del?\s+)?(?:el\s+)?dictado|listo\s+dictado)$"
)
_RE_DICTADO_INICIAR = re.compile(
    r"^(?:(?:empieza|empezar|inicia|iniciar|comienza|comenzar|activa|activar|entra|entrar|ponte|pon)"
    r"\s+(?:a\s+|en\s+)?)?(?:el\s+)?(?:modo\s+)?(?:dictado|dictar|dicta)$"
)
_RE_INSERTAR = re.compile(
    r"^(?:pegalo|pega|insertalo|inserta|escribelo|ponlo|copialo"
    r"|(?:pega|inserta|escribe|pon)\s+(?:la|esa|esta)\s+respuesta)"
    r"(?:\s+(?:aqui|ahi|ahora|en\s+el\s+documento|en\s+el\s+texto))*$"
)
_RE_SUFIJO = re.compile(r"\s+y\s+(?:pegalo|insertalo|escribelo|ponlo)(?:\s+(?:aqui|ahi|ahora))*$")
_RE_DICTAR = re.compile(
    r"^(?:dicta|dictar|teclea|teclear|escribe\s+textualmente|escribe\s+literalmente"
    r"|escribe\s+lo\s+siguiente)\s+(.+)$"
)

_RE_MINIMIZAR = re.compile(r"^minimiz\w*(?:\s+(?:la|esta|esa))?(?:\s+ventana)?$")
_RE_MAXIMIZAR = re.compile(r"^maximiz\w*(?:\s+(?:la|esta|esa))?(?:\s+ventana)?$")
_RE_CERRAR_VENTANA = re.compile(
    r"^(?:cierr\w+|cerrar)\s+(?:(?:la|esta|esa)\s+)?(?:ventana|pestana)$|^cierr\w+\s+esto$"
)
_RE_ESCRITORIO = re.compile(
    r"^(?:muestra\w*|mostrar|ver|ve\s+al|ir\s+al|vete\s+al)\s+(?:el\s+)?escritorio$"
)
_RE_CAMBIAR = re.compile(
    r"^(?:cambi\w+\s+de\s+ventana|siguiente\s+ventana|ventana\s+anterior|alt\s+tab)$"
)
_RE_SUBIR = re.compile(r"^(?:sube|subir|aumenta|aumentar)\s+(?:el\s+)?volumen(?:\s+(?:un\s+poco|mucho|mas))?$")
_RE_BAJAR = re.compile(r"^(?:baja|bajar|reduce|reducir|disminuye|disminuir)\s+(?:el\s+)?volumen(?:\s+(?:un\s+poco|mucho|mas))?$")
_RE_SILENCIAR = re.compile(r"^(?:silencia\w*|mutea\w*|quita\s+el\s+sonido|apaga\s+el\s+sonido)$")

_RE_ABRIR = re.compile(
    r"^(?:abr(?:e|es|as|ir|eme)|ejecut(?:a|as|ar)|lanz(?:a|as|ar)|arranc(?:a|as|ar))\s+"
    + _ART + _APP + r"(.+)$"
)
_RE_CERRAR = re.compile(r"^(?:cierr(?:a|as|es)|cerrar)\s+" + _ART + _APP + r"(.+)$")
_RE_BUSCAR = re.compile(
    r"^(?:busca(?:me)?|buscar|investiga(?:me)?|investigar|averigua(?:me)?|averiguar|googlea|googlear)\s+"
    r"(?:en\s+(?:internet|la\s+web|google|la\s+red)\s+)?(?:(?:sobre|acerca\s+de)\s+)?(.+)$"
)
# Temas que cambian con el tiempo: conviene buscarlos en internet
_RE_WEB = re.compile(
    r"\b(?:noticias|clima|pronostico|cotizacion|tipo\s+de\s+cambio|precio\s+del\s+dolar"
    r"|quien\s+gano|ultimas?\s+noticias|ultima\s+version)\b"
)


def _norm(token):
    sin = unicodedata.normalize("NFD", token.lower())
    sin = "".join(c for c in sin if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]", "", sin)


def _tokenizar(texto):
    """Lista de (palabra original, palabra normalizada), sin las palabras vacías."""
    pares = []
    for palabra in texto.split():
        normal = _norm(palabra)
        if normal:
            pares.append((palabra, normal))
    return pares


def _cadena(pares):
    return " ".join(n for _, n in pares)


def _sin_relleno(pares):
    i = 0
    while i < len(pares) and pares[i][1] in _RELLENO:
        i += 1
    return pares[i:]


def _param(pares, cadena, m, grupo=1, limpiar=True):
    """Texto original que corresponde al grupo capturado (conserva tildes y mayúsculas).
    Con limpiar=False se conserva también la puntuación de los extremos (dictado)."""
    k = len(cadena[: m.start(grupo)].split())
    texto = " ".join(t for t, _ in pares[k:])
    return texto.strip(" .,;:¿?¡!\"'«»") if limpiar else texto.strip()


def es_fin_dictado(texto):
    pares = _sin_relleno(_tokenizar(texto))
    return bool(pares) and bool(_RE_DICTADO_FIN.match(_cadena(pares)))


def parece_comando(texto):
    pares = _sin_relleno(_tokenizar(texto))
    return bool(pares) and pares[0][1] in _COMANDOS


def interpretar(texto):
    """Devuelve la Accion que corresponde a la frase, o None si no se reconoce
    (en ese caso se trata como conversación)."""
    todos = _tokenizar(texto)
    if not todos:
        return None

    if _RE_PANTALLA.search(_cadena(todos)):
        return Accion(LEER_PANTALLA, texto.strip())

    pares = _sin_relleno(todos)
    if not pares:
        return None
    cadena = _cadena(pares)

    # Frases completas
    if _RE_DICTADO_FIN.match(cadena):
        return Accion(DICTADO_FIN)
    if _RE_DICTADO_INICIAR.match(cadena):
        return Accion(DICTADO_INICIAR)
    if _RE_INSERTAR.match(cadena):
        return Accion(INSERTAR_RESPUESTA)
    if _RE_MINIMIZAR.match(cadena):
        return Accion(VENTANA, "minimizar")
    if _RE_MAXIMIZAR.match(cadena):
        return Accion(VENTANA, "maximizar")
    if _RE_CERRAR_VENTANA.match(cadena):
        return Accion(VENTANA, "cerrar")
    if _RE_ESCRITORIO.match(cadena):
        return Accion(VENTANA, "escritorio")
    if _RE_CAMBIAR.match(cadena):
        return Accion(VENTANA, "cambiar")
    if _RE_SUBIR.match(cadena):
        return Accion(VOLUMEN, "subir")
    if _RE_BAJAR.match(cadena):
        return Accion(VOLUMEN, "bajar")
    if _RE_SILENCIAR.match(cadena):
        return Accion(VOLUMEN, "silenciar")

    # Sufijo "... y pégalo": se quita de la frase y se anota
    insertar = False
    sufijo = _RE_SUFIJO.search(cadena)
    if sufijo:
        quitar = len(sufijo.group(0).split())
        pares = pares[:-quitar]
        todos = todos[:-quitar]
        if not pares:
            return None
        cadena = _cadena(pares)
        insertar = True

    m = _RE_DICTAR.match(cadena)
    if m:
        texto_dictado = _param(pares, cadena, m, limpiar=False)
        if texto_dictado:
            return Accion(DICTAR_TEXTO, texto_dictado)
    m = _RE_ABRIR.match(cadena)
    if m:
        app = _param(pares, cadena, m)
        if app:
            return Accion(ABRIR_APP, app)
    m = _RE_CERRAR.match(cadena)
    if m:
        app = _param(pares, cadena, m)
        if app:
            return Accion(CERRAR_APP, app)
    m = _RE_BUSCAR.match(cadena)
    if m:
        consulta = _param(pares, cadena, m)
        if consulta:
            return Accion(BUSCAR_WEB, consulta, insertar)
    completo = " ".join(t for t, _ in todos)
    if _RE_WEB.search(cadena):
        return Accion(BUSCAR_WEB, completo, insertar)
    if insertar:
        return Accion(CONVERSAR, completo, True)
    return None


def desde_interprete(intencion, parametro):
    """Convierte la respuesta del Intérprete (LLM) en una Accion válida, o None."""
    parametro = (parametro or "").strip()
    if intencion == "abrir_app" and parametro:
        return Accion(ABRIR_APP, parametro)
    if intencion == "cerrar_app" and parametro:
        return Accion(CERRAR_APP, parametro)
    if intencion == "buscar_web" and parametro:
        return Accion(BUSCAR_WEB, parametro)
    if intencion == "leer_pantalla":
        return Accion(LEER_PANTALLA, parametro)
    if intencion == "dictar_texto" and parametro:
        return Accion(DICTAR_TEXTO, parametro)
    return None