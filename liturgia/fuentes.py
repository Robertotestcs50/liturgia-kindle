"""Descarga de los textos del día desde fuentes de España.

* Liturgia de las Horas: Salmodiando (salmodiando.es), que admite cualquier
  fecha con ``?fecha=AAAA-MM-DD`` y usa para la hora intermedia el salterio
  del día (lo correcto cuando se reza una sola hora menor).
* Evangelio: Oración y Liturgia, de la Archidiócesis de Madrid (leccionario de
  España), a través de la API pública de WordPress de la propia web.

Cada función comprueba que lo descargado es de verdad lo que se pidió (la
fecha correcta, las partes que no pueden faltar) y si no, lanza un error
claro en lugar de meter en el libro algo equivocado.
"""

from __future__ import annotations

import datetime as dt
import html as html_mod
import re
import time
from dataclasses import dataclass, field

import requests
from bs4 import BeautifulSoup, Tag

from .limpieza import Bloque, Trozo, html_a_bloques, normal, texto_linea, texto_plano

MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]

AGENTE = "liturgia-kindle/1.0 (lectura personal diaria; un acceso al día)"


class FuenteError(Exception):
    """Algo no se pudo descargar o no superó las comprobaciones."""


@dataclass
class Seccion:
    clave: str            # laudes, sexta, visperas, completas, lecturas
    titulo: str           # «Laudes», «Lecturas del día»...
    bloques: list[Bloque]
    origen: str           # URL de donde salió (para citarla en el libro)
    subtitulo: str = ""   # p. ej. referencia del evangelio
    datos: dict = field(default_factory=dict)  # celebración, semana del salterio…
    apartados: list = field(default_factory=list)  # [(ancla, título)] para el índice
    nota: str = ""        # observación para el diario (p. ej. de qué fuente salió)


def fecha_larga(d: dt.date) -> str:
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]} de {d.year}"


# --------------------------------------------------------------------------
# Red
# --------------------------------------------------------------------------

# Si se indica una carpeta, se guarda copia de cada página descargada
# (útil para revisar qué devolvió la web cuando algo falla).
GUARDAR_EN = None

_sesion = requests.Session()
_sesion.headers.update({"User-Agent": AGENTE, "Accept-Language": "es-ES,es;q=0.9"})


def descargar(url: str, params: dict | None = None, intentos: int = 4) -> requests.Response:
    ultimo: Exception | None = None
    for i in range(intentos):
        try:
            r = _sesion.get(url, params=params, timeout=40)
            if r.status_code == 200:
                if not r.encoding or r.encoding.lower() == "iso-8859-1":
                    r.encoding = r.apparent_encoding or "utf-8"
                if GUARDAR_EN:
                    from pathlib import Path
                    nombre = re.sub(r"[^A-Za-z0-9]+", "_", r.url)[-150:] + ".html"
                    Path(GUARDAR_EN).mkdir(parents=True, exist_ok=True)
                    (Path(GUARDAR_EN) / nombre).write_text(r.text, encoding="utf-8")
                return r
            ultimo = FuenteError(f"{r.status_code} al pedir {r.url}")
            if r.status_code in (400, 401, 403, 404, 410):
                break
        except requests.RequestException as e:  # red caída, DNS, tiempo agotado...
            ultimo = e
        time.sleep(5 * (i + 1))
    raise FuenteError(f"No se pudo descargar {url}: {ultimo}")


# --------------------------------------------------------------------------
# Liturgia de las Horas (Salmodiando)
# --------------------------------------------------------------------------

HORAS = {
    "laudes": ("Laudes", "https://salmodiando.es/laudes-hoy/"),
    "tercia": ("Tercia", "https://salmodiando.es/tercia-hoy/"),
    "sexta": ("Sexta", "https://salmodiando.es/sexta-hoy/"),
    "nona": ("Nona", "https://salmodiando.es/nona-hoy/"),
    "visperas": ("Vísperas", "https://salmodiando.es/visperas-hoy/"),
    "completas": ("Completas", "https://salmodiando.es/completas-hoy/"),
    "oficio": ("Oficio de lectura", "https://salmodiando.es/oficio-de-lectura-hoy/"),
}

# Texto que marca el final de la oración y el comienzo de lo que ya es la web.
_FIN_ORACION = re.compile(
    r"^(sobre el rezo de este dia|como se reza la liturgia|dia anterior|dia siguiente|"
    r"‹ dia anterior|abrir salmodiando|abrir la app|rezar .{0,30} en la app|"
    r"en la app puedes|descarga la app|aviso legal|politica de privacidad|"
    r"comparte|compartir)",
)
# Texto de la web que puede aparecer antes de la oración.
_RUIDO = re.compile(
    r"^(abrir la app|rezar .{0,30} en la app|funciona sin conexion|salmodiando$|"
    r"oficio de lectura laudes tercia|menu|inicio|volver)",
)


EXAMEN = ("Pausa en silencio para el examen de conciencia. "
          "Puede concluirse con el acto penitencial («Yo confieso…»).")


def _contenedor_oracion(soup: BeautifulSoup) -> tuple[Tag, bool]:
    """Devuelve el elemento con la oración y si es el bloque propio de la web."""
    for t in soup(["script", "style", "noscript", "svg", "nav", "footer", "form", "button"]):
        t.decompose()
    propio = soup.select_one("article.prayer")
    if propio is not None:
        # El examen de conciencia de Completas viene vacío (en la app es interactivo).
        for ex in propio.select(".examen"):
            if not ex.get_text(strip=True):
                ex.string = EXAMEN
                ex["class"] = ["rubric-note"]
        return propio, True
    # Si algún día la web cambia de estructura: el elemento más pequeño que
    # contenga la oración completa.
    candidatos = []
    for el in soup.find_all(["main", "article", "section", "div", "body"]):
        n = normal(el.get_text(" ", strip=True))
        if "himno" in n and "oracion" in n and re.search(r"\bv\.? ", n):
            candidatos.append((len(n), el))
    if not candidatos:
        raise FuenteError("No encuentro la oración en la página (¿ha cambiado la web?)")
    candidatos.sort(key=lambda x: x[0])
    return candidatos[0][1], False


def _recortar_oracion(bloques: list[Bloque], desde_invocacion: bool) -> list[Bloque]:
    inicio = 0
    if desde_invocacion:
        # Empieza en la primera invocación «V. ...» (o en la etiqueta que la precede).
        inicio = None
        for i, b in enumerate(bloques):
            t = b.texto()
            if re.match(r"^(V\.|℣)", t) or re.match(r"^(invocacion inicial|invitatorio)\b", normal(t)):
                inicio = i
                break
        if inicio is None:
            raise FuenteError("No encuentro el comienzo de la hora («V. ...»)")
    salida = []
    for b in bloques[inicio:]:
        n = normal(b.texto())
        if _FIN_ORACION.match(n):
            break
        if _RUIDO.match(n):
            continue
        salida.append(b)
    return salida


def datos_del_dia(html: str) -> dict:
    """Celebración y semana del salterio según la propia página de Salmodiando."""
    soup = BeautifulSoup(html, "lxml")
    datos = {}
    cel = soup.select_one(".day-hero .celebration")
    if cel:
        datos["celebracion"] = cel.get_text(" ", strip=True)
    intro = soup.select_one("aside.hoy-intro p")
    if intro:
        for parte in intro.get_text(" ", strip=True).split("·"):
            if "salterio" in parte.lower():
                datos["salterio"] = parte.strip().rstrip(".")
    return datos


def _comprobar_fecha(soup: BeautifulSoup, d: dt.date):
    """La página debe ser la del día pedido (si no, podría ser la de otro día).

    Se apoya en todas las señales que dé la página, y todas deben cuadrar:
    * la fecha interna (atributo ``data-fecha``),
    * los enlaces «Día anterior» / «Día siguiente» (``?fecha=``),
    * el día de la semana de la celebración («Lunes de la XXXIII semana…»),
    * la fecha escrita («16 de noviembre de 2026»), si aparece.
    Si no hay ninguna señal de fecha, tampoco se da por buena.
    """
    pruebas: list[str] = []
    problemas: list[str] = []

    fechas = {el.get("data-fecha", "").strip() for el in soup.select("[data-fecha]")}
    fechas.discard("")
    if fechas:
        pruebas.append("fecha interna")
        if fechas != {d.isoformat()}:
            problemas.append(f"fecha interna {', '.join(sorted(fechas))}")

    navegacion = set(re.findall(r"[?&]fecha=(\d{4}-\d{2}-\d{2})",
                                " ".join(a.get("href", "") for a in soup.select(".hoy-dias a"))))
    if navegacion:
        pruebas.append("enlaces de días")
        esperadas = {(d - dt.timedelta(days=1)).isoformat(), (d + dt.timedelta(days=1)).isoformat()}
        if navegacion != esperadas:
            problemas.append(f"enlaces a {', '.join(sorted(navegacion))}")

    cel = soup.select_one(".day-hero .celebration")
    if cel:
        m = re.match(r"^(lunes|martes|miercoles|jueves|viernes|sabado|domingo)\b", normal(cel.get_text()))
        if m:
            pruebas.append("día de la semana")
            if m.group(1) != normal(DIAS[d.weekday()]):
                problemas.append(f"celebración del {m.group(1)}")

    escrito = soup.select_one(".hoy-h1-fecha")
    texto = escrito.get_text(" ", strip=True) if escrito else soup.get_text(" ", strip=True)
    if re.search(r"\b\d{1,2} de (" + "|".join(MESES) + r") de \d{4}\b", normal(texto)):
        pruebas.append("fecha escrita")
        buscado = normal(f"{d.day} de {MESES[d.month - 1]} de {d.year}")
        # (?<!\d) evita que «15 de noviembre» pase por «5 de noviembre».
        if not re.search(r"(?<!\d)" + re.escape(buscado) + r"\b", normal(texto)):
            problemas.append("fecha escrita distinta")

    if not pruebas:
        raise FuenteError("La página no indica de qué día es (¿ha cambiado la web?).")
    if problemas:
        raise FuenteError(
            f"La página no corresponde al {fecha_larga(d)}: {'; '.join(problemas)}."
        )


def _comprobar_hora(clave: str, bloques: list[Bloque]):
    n = normal(texto_plano(bloques))
    obligatorio = {
        "laudes": ["himno", "salmodia", "lectura breve", "benedictus|cantico evangelico|bendito sea el senor",
                   "preces|padre nuestro", "oracion"],
        "visperas": ["himno", "salmodia", "lectura breve", "magnificat|cantico evangelico|proclama mi alma",
                     "preces|padre nuestro", "oracion"],
        "completas": ["himno", "salmodia", "lectura breve", "nunc dimittis|cantico evangelico|ahora, senor|simeon",
                      "oracion"],
        "sexta": ["himno", "salmodia", "lectura breve", "oracion"],
        "tercia": ["himno", "salmodia", "lectura breve", "oracion"],
        "nona": ["himno", "salmodia", "lectura breve", "oracion"],
        "oficio": ["himno", "salmodia", "oracion"],
    }[clave]
    faltan = [o for o in obligatorio if not re.search(o, n)]
    if faltan:
        raise FuenteError(f"A {clave} le faltan partes: {', '.join(faltan)}")
    if len(n) < 1200:
        raise FuenteError(f"El texto de {clave} es demasiado corto ({len(n)} caracteres)")


def hora(clave: str, d: dt.date) -> Seccion:
    titulo, base = HORAS[clave]
    r = descargar(base, params={"fecha": d.isoformat()})
    sec = Seccion(clave, titulo, procesar_hora(r.text, clave, d), r.url)
    sec.datos = datos_del_dia(r.text)
    return sec


def procesar_hora(html: str, clave: str, d: dt.date) -> list[Bloque]:
    soup = BeautifulSoup(html, "lxml")
    _comprobar_fecha(soup, d)
    cont, propio = _contenedor_oracion(soup)
    bloques = _recortar_oracion(html_a_bloques(cont), desde_invocacion=not propio)
    _comprobar_hora(clave, bloques)
    return bloques


# --------------------------------------------------------------------------
# Evangelio (Archidiócesis de Madrid)
# --------------------------------------------------------------------------

API_MADRID = "https://oracionyliturgia.archimadrid.org/wp-json/wp/v2/posts"
CATEGORIA_LECTURAS = 10  # «Lecturas de Misa»

def _post_del_dia(d: dt.date) -> dict:
    marca = d.strftime("%d/%m/%Y")
    campos = "id,date,link,title,content"
    intentos = [
        {"categories": CATEGORIA_LECTURAS, "search": marca, "per_page": 10, "_fields": campos},
        {"categories": CATEGORIA_LECTURAS,
         "after": (d - dt.timedelta(days=3)).isoformat() + "T00:00:00",
         "before": (d + dt.timedelta(days=1)).isoformat() + "T23:59:59",
         "per_page": 20, "_fields": campos},
    ]
    for params in intentos:
        try:
            posts = descargar(API_MADRID, params=params).json()
        except (FuenteError, ValueError):
            continue
        for p in posts if isinstance(posts, list) else []:
            titulo = html_mod.unescape(re.sub(r"<[^>]+>", "", p.get("title", {}).get("rendered", "")))
            if titulo.strip().startswith(marca):
                p["_titulo"] = titulo.strip()
                return p
    raise FuenteError(f"No encuentro las lecturas del {marca} en la web de la Archidiócesis de Madrid")


def celebracion_del_dia(post: dict, d: dt.date) -> str:
    """«Miércoles de la 31ª semana de Tiempo Ordinario. San Carlos Borromeo...»."""
    t = post.get("_titulo", "")
    t = re.sub(r"^\s*\d{2}/\d{2}/\d{4}\s*[–—\-:]\s*", "", t).strip()
    abreviaturas = {
        r",?\s*M\.\s*O\.?$": " (memoria obligatoria)",
        r",?\s*M\.\s*L\.?$": " (memoria libre)",
    }
    for patron, texto in abreviaturas.items():
        t = re.sub(patron, texto, t)
    return t.strip()


def lecturas(d: dt.date) -> tuple[Seccion, str, str]:
    """Lecturas de la misa del día. Devuelve (sección, celebración, aviso).

    Plan A: la Archidiócesis de Madrid (Leccionario de España, completo).
    Plan B: Salmodiando, si la web de Madrid no responde o no se entiende
            (lecturas completas, presentadas de forma más sencilla).
    Plan C: solo el Evangelio de la web de Madrid, con aviso.
    """
    post, error_madrid = None, None
    try:
        post = _post_del_dia(d)
        bloques, apartados = procesar_lecturas(post["content"]["rendered"])
        sec = Seccion("lecturas", "Lecturas del día", bloques, post.get("link", API_MADRID))
        sec.apartados = apartados
        return sec, celebracion_del_dia(post, d), ""
    except FuenteError as e:
        error_madrid = e

    # Plan B
    try:
        sec = lecturas_salmodiando(d)
        sec.nota = f"Lecturas de Salmodiando: la web de la Archidiócesis de Madrid falló ({error_madrid})."
        sec.bloques.insert(0, Bloque(lineas=[[Trozo(
            "Hoy las lecturas vienen de Salmodiando, porque la web de la Archidiócesis "
            "de Madrid no estaba disponible. En los días de santos pueden ser las lecturas "
            "propias de la memoria en lugar de las del día.")]], clase="nota"))
        celebracion = celebracion_del_dia(post, d) if post else sec.datos.get("celebracion", "")
        return sec, celebracion, ""
    except FuenteError as e:
        error_salmodiando = e

    # Plan C
    if post is None:
        raise FuenteError(f"Madrid: {error_madrid}; Salmodiando: {error_salmodiando}")
    bloques, _ = procesar_evangelio(post["content"]["rendered"])
    bloques.insert(0, Bloque(lineas=[[Trozo(
        "Hoy no se pudieron preparar las demás lecturas; aquí tienes el Evangelio.")]], clase="nota"))
    sec = Seccion("lecturas", "Lecturas del día", bloques, post.get("link", API_MADRID))
    aviso = (f"Hoy solo se pudo preparar el Evangelio, no el resto de lecturas "
             f"(Madrid: {error_madrid}; Salmodiando: {error_salmodiando}).")
    return sec, celebracion_del_dia(post, d), aviso


URL_LECTURAS_SALMODIANDO = "https://salmodiando.es/lecturas-hoy/"


def lecturas_salmodiando(d: dt.date) -> Seccion:
    r = descargar(URL_LECTURAS_SALMODIANDO, params={"fecha": d.isoformat()})
    sec = Seccion("lecturas", "Lecturas del día", [], r.url)
    sec.bloques, sec.apartados = procesar_lecturas_salmodiando(r.text, d)
    sec.datos = datos_del_dia(r.text)
    return sec


def procesar_lecturas_salmodiando(html: str, d: dt.date) -> tuple[list[Bloque], list[tuple[str, str]]]:
    """Lecturas tal como las da Salmodiando: «Primera lectura», «Salmo
    responsorial», «Segunda lectura», «Evangelio», cada una con su cita."""
    soup = BeautifulSoup(html, "lxml")
    _comprobar_fecha(soup, d)
    cont = soup.select_one("article.prayer")
    if cont is None:
        raise FuenteError("Salmodiando: no encuentro las lecturas en la página")
    bloques: list[Bloque] = []
    apartados: list[tuple[str, str]] = []
    seccion_actual = ""
    for b in html_a_bloques(cont):
        t = normal(b.texto())
        if len(b.lineas) == 1 and re.match(
                rf"^((({_ORDINALES}) )?lectura|salmo responsorial|salmo|evangelio|aleluya|secuencia|"
                r"versiculo antes del evangelio|aclamacion antes del evangelio)\.?$", t):
            b.clase = "seccion"
            b.ancla = f"l{len(apartados) + 1}"
            apartados.append((b.ancla, _frase(b.texto())))
            b.lineas = [[Trozo(_frase(b.texto()))]]
            seccion_actual = t
        elif b.clase == "salmo":
            b.clase = "ref"  # la cita de cada lectura
            # «1 Co 9, 16-19: ¡Ay de mí si no anuncio…!»: tras los dos puntos va la
            # frase-resumen; en el salmo, en cambio, es la respuesta y se conserva.
            cita, _, frase = b.texto().partition(":")
            if frase and not MOSTRAR_FRASE_RESUMEN and not seccion_actual.startswith("salmo"):
                b.lineas = [[Trozo(cita.strip())]]
        bloques.append(b)
    nombres = [normal(x) for _, x in apartados]
    if "evangelio" not in nombres or not any("lectura" in x for x in nombres):
        raise FuenteError("Salmodiando: faltan la primera lectura o el Evangelio")
    if len(texto_plano(bloques)) < 600:
        raise FuenteError("Salmodiando: las lecturas son demasiado cortas")
    return bloques, apartados


# --------------------------------------------------------------------------
# Todas las lecturas de la misa
# --------------------------------------------------------------------------

def _lineas_con_clase(p: Tag) -> list[tuple[str, str]]:
    """Parte un párrafo por sus <br> y dice qué clase de título tiene cada línea
    («Tit_Negro_Cur» = etiqueta, «Tit_Lectura» = título, «Tit_Negro_Normal» =
    cita o respuesta). Las líneas sin clase devuelven ""."""
    lineas: list[list] = [["", ""]]
    for nodo in p.descendants:
        if isinstance(nodo, Tag):
            if nodo.name == "br":
                lineas.append(["", ""])
            continue
        texto = str(nodo)
        if not texto.strip():
            lineas[-1][1] += " "
            continue
        clase = ""
        for padre in nodo.parents:
            if padre is p:
                break
            for c in padre.get("class") or []:
                if c.startswith("Tit_"):
                    clase = c
                    break
            if clase:
                break
        if clase and not lineas[-1][0]:
            lineas[-1][0] = clase
        lineas[-1][1] += texto
    salida = []
    for clase, texto in lineas:
        texto = re.sub(r"\s+", " ", texto.replace("\xa0", " ")).strip()
        if texto:
            salida.append((clase, texto))
    return salida


def _es_palabra_del_senor(b: Bloque) -> bool:
    """La aclamación final, sola en su línea (no «...recordó la palabra del Señor»)."""
    return bool(re.match(r"^palabra del senor\.?$", normal(texto_linea(b.lineas[-1]))))


def _frase(t: str) -> str:
    """«PRIMERA LECTURA» -> «Primera lectura»."""
    t = t.strip().rstrip(".:")
    return t[:1].upper() + t[1:].lower() if t else t


def _bloque(texto: str, clase: str = "", titulo: bool = False) -> Bloque:
    return Bloque(lineas=[[Trozo(texto)]], clase=clase, titulo=titulo)


# Etiquetas que ocupan una línea entera: «PRIMERA LECTURA», «EVANGELIO»,
# «Salmo responsorial de la segunda lectura», «SECUENCIA»…
_ORDINALES = "primera|segunda|tercera|cuarta|quinta|sexta|septima|octava|novena"
_ETIQUETA_LECTURA = re.compile(rf"^(?:({_ORDINALES}) )?lectura\.?$|^epistola\.?$")
_ETIQUETA_SALMO = re.compile(r"^salmo responsorial\b.*$|^salmo\.?$")
_ETIQUETA_ACLAMACION = re.compile(
    r"^(aleluya|versiculo antes del evangelio|aclamacion antes del evangelio|versiculo)\b[\s.:]*(.*)$"
)
# Línea con la cita de una lectura: «Lectura del libro de Isaías 26, 1-6».
_REF_LECTURA = re.compile(
    r"^(lectura|comienzo|conclusion|principio|lectura continuada) (del|de la|de los|de las)\b|"
    r"^pasion de nuestro senor.*\bsegun\b"
)


# La frase-resumen en negrita que el Leccionario pone antes de cada lectura
# («Que entre un pueblo justo, que observa la lealtad»). Se omite para pasar
# directamente a la Palabra; pon True para volver a mostrarla.
MOSTRAR_FRASE_RESUMEN = False


def _es_respuesta(t: str) -> bool:
    return bool(re.match(r"^(r\.|℟)", t))


def procesar_lecturas(html: str) -> tuple[list[Bloque], list[tuple[str, str]]]:
    """Todas las lecturas de la misa: primera lectura, salmo, segunda lectura
    (domingos y fiestas), secuencia (Pascua, Pentecostés), aleluya o versículo
    y Evangelio.

    Reconoce cada parte por su TEXTO, no por cómo la marca la web (negritas,
    cursivas o clases internas), porque eso cambia: el 1-12-2026 la web de Madrid
    sustituyó sus clases «Tit_…» por <strong>/<em> sin avisar. El texto litúrgico
    («PRIMERA LECTURA», «Lectura del libro de…», «R. …», «Palabra del Señor»)
    es lo que no cambia.

    Devuelve los bloques y la lista de apartados (ancla, título) para el índice.
    """
    soup = BeautifulSoup(html, "lxml")
    bloques: list[Bloque] = []
    apartados: list[tuple[str, str]] = []
    ref_evangelio = ""
    refs_vistas: set[str] = set()
    termina = False
    # Qué cabecera se está leyendo: tras «PRIMERA LECTURA» viene el título y la
    # cita; tras el salmo, su cita y la respuesta «R.». Así da igual que la web
    # ponga la cabecera en un párrafo o en varios.
    actual = ""            # "lectura", "evangelio", "salmo", "aclamacion", "secuencia"
    falta_ref = False      # aún no ha salido la cita de la lectura actual
    falta_resp = False     # aún no ha salido la «R.» del salmo o del aleluya

    def seccion(texto: str, tipo: str):
        nonlocal actual, falta_ref, falta_resp
        ancla = f"l{len(apartados) + 1}"
        b = _bloque(texto, clase="seccion", titulo=True)
        b.ancla = ancla
        bloques.append(b)
        apartados.append((ancla, texto))
        actual = tipo
        falta_ref = tipo in ("lectura", "evangelio", "salmo", "aclamacion")
        falta_resp = tipo in ("salmo", "aclamacion")

    def cabecera_lectura(linea: str):
        """Título o cita de una lectura (antes de empezar el texto)."""
        nonlocal falta_ref, ref_evangelio
        if _REF_LECTURA.match(normal(linea)):
            if normal(linea) in refs_vistas:
                return  # cita repetida (p. ej. tras «EVANGELIO (forma larga)»)
            refs_vistas.add(normal(linea))
            bloques.append(_bloque(linea, "ref"))
            falta_ref = False
            if actual == "evangelio" and not ref_evangelio:
                ref_evangelio = linea
        elif MOSTRAR_FRASE_RESUMEN:
            bloques.append(_bloque(linea, "titulo"))

    for p in soup.find_all("p"):
        if p.find_parent("p") is not None:
            continue
        lineas = [t for _, t in _lineas_con_clase(p)]
        if not lineas:
            continue
        n = [normal(t) for t in lineas]
        primera = n[0]

        # Final del Evangelio: «Palabra del Señor.» sola en su línea.
        if actual == "evangelio" and re.match(r"^palabra del senor\.?$", n[-1]) and not falta_ref:
            bloques.extend(html_a_bloques(str(p)))
            termina = True
            break

        # Etiquetas y formas del Evangelio
        if re.match(r"^evangelio\b", primera) and len(primera) < 40:
            if "forma breve" in primera and ref_evangelio:
                break  # la forma breve ya está dentro de la larga (Ramos)
            if "forma larga" in primera and ref_evangelio:
                continue
            if actual != "evangelio" or not ref_evangelio:
                seccion("Evangelio", "evangelio")
            for linea in lineas[1:]:
                if ref_evangelio and normal(linea) == normal(ref_evangelio):
                    continue  # cita repetida tras «EVANGELIO (forma larga)»
                cabecera_lectura(linea)
            continue
        if _SOBRANTE.match(primera):
            continue  # «Forma larga y forma breve»
        if primera in refs_vistas and len(lineas) == 1:
            continue  # cita repetida en su propio párrafo

        m_lect = _ETIQUETA_LECTURA.match(primera)
        if m_lect:
            seccion(_frase(lineas[0]), "lectura")
            for linea in lineas[1:]:
                cabecera_lectura(linea)
            continue

        if _ETIQUETA_SALMO.match(primera) and len(primera) < 70:
            seccion(_frase(lineas[0]), "salmo")
            for linea, t in zip(lineas[1:], n[1:]):
                if _es_respuesta(t):
                    bloques.append(_bloque(linea))
                    falta_resp = False
                else:
                    bloques.append(_bloque(linea, "ref"))
            continue

        if primera == "secuencia":
            seccion("Secuencia", "secuencia")
            if len(lineas) > 1:
                bloques.append(Bloque(lineas=[[Trozo(l)] for l in lineas[1:]]))
            continue

        # Cabecera del salmo o del aleluya sin etiqueta: una cita corta y, debajo,
        # la respuesta «R. …» («Sal 117, 1 y 8-9…» / «R. Bendito el que viene…»).
        if (len(lineas) <= 3 and len(lineas) >= 2 and not _es_respuesta(primera)
                and len(lineas[0]) < 110 and any(_es_respuesta(t) for t in n[1:])
                and (re.search(r"\d", primera) or _ETIQUETA_ACLAMACION.match(primera))):
            respuesta = next(t for t in n[1:] if _es_respuesta(t))
            m_acl = _ETIQUETA_ACLAMACION.match(primera)
            if m_acl:
                palabra = m_acl.group(1)
                seccion("Aleluya" if palabra == "aleluya" else "Versículo antes del Evangelio", "aclamacion")
                cita = lineas[0][len(lineas[0]) - len(m_acl.group(2)):].strip() if m_acl.group(2) else ""
                if cita:
                    bloques.append(_bloque(cita, "ref"))
            elif re.match(r"^(r\.|℟)\s*aleluya", respuesta):
                seccion("Aleluya", "aclamacion")
                bloques.append(_bloque(lineas[0], "ref"))
            else:
                seccion("Salmo responsorial", "salmo")
                bloques.append(_bloque(lineas[0], "ref"))
            for linea, t in zip(lineas[1:], n[1:]):
                bloques.append(_bloque(linea, "" if _es_respuesta(t) else "ref"))
            falta_ref = falta_resp = False
            continue

        if len(lineas) == 1 and primera.startswith("no se dice"):
            bloques.append(_bloque(lineas[0], "nota"))
            continue

        # Cabecera repartida en varios párrafos: título y cita antes del texto.
        if actual in ("lectura", "evangelio") and falta_ref and len(lineas) <= 2 and len(lineas[0]) < 220:
            for linea in lineas:
                cabecera_lectura(linea)
            continue
        if actual in ("salmo", "aclamacion") and falta_resp and len(lineas) <= 2:
            for linea, t in zip(lineas, n):
                if _es_respuesta(t):
                    bloques.append(_bloque(linea))
                    falta_resp = False
                else:
                    bloques.append(_bloque(linea, "ref"))
            falta_ref = False
            continue

        bloques.extend(html_a_bloques(str(p)))

    nombres = [normal(t) for _, t in apartados]
    if "evangelio" not in nombres or not termina:
        raise FuenteError("no encuentro el Evangelio completo entre las lecturas")
    if not any("lectura" in x for x in nombres):
        raise FuenteError("no encuentro la primera lectura")
    if not ref_evangelio:
        raise FuenteError("falta la cita del Evangelio")
    if len(texto_plano(bloques)) < 800:
        raise FuenteError("las lecturas son demasiado cortas")
    return bloques, apartados


_ETIQUETA_EVANGELIO = re.compile(r"^evangelio\b")
_REFERENCIA_EVANGELIO = re.compile(
    r"^(lectura|comienzo|conclusion) del santo evangelio|^lectura de la pasion|"
    r"^pasion de nuestro senor jesucristo segun"
)
_SOBRANTE = re.compile(r"^(forma larga y forma breve|forma larga|forma breve)\.?$")


def procesar_evangelio(html: str) -> tuple[list[Bloque], list[str]]:
    """Extrae el evangelio de las lecturas del día.

    En la web de Madrid el evangelio empieza con un párrafo cuya primera línea
    es «EVANGELIO» (seguida del título y de la referencia) y termina con
    «Palabra del Señor.». Si hay forma larga y breve (Ramos), se queda con la
    larga, que contiene a la breve.
    """
    bloques = html_a_bloques(html)
    primera = [normal(texto_linea(b.lineas[0])) for b in bloques]

    inicios = [i for i, t in enumerate(primera) if _ETIQUETA_EVANGELIO.match(t)]
    if not inicios:  # por si algún día falta la etiqueta: buscar la referencia
        inicios = [i for i, t in enumerate(primera) if _REFERENCIA_EVANGELIO.match(t)]

    segmentos: list[tuple[str, list[Bloque]]] = []
    fin_anterior = -1
    for ini in inicios:
        if ini <= fin_anterior:
            continue  # etiqueta interior («EVANGELIO (forma larga)»)
        fin = next((j for j in range(ini, len(bloques))
                    if _es_palabra_del_senor(bloques[j])), None)
        if fin is None:
            raise FuenteError("El evangelio no termina con «Palabra del Señor»")
        segmentos.append((primera[ini], bloques[ini:fin + 1]))
        fin_anterior = fin

    if len(segmentos) > 1:
        largos = [s for s in segmentos if "forma breve" not in s[0]]
        segmentos = largos or segmentos[:1]
    if not segmentos:
        raise FuenteError("No encuentro el evangelio en las lecturas del día")

    todos: list[Bloque] = []
    referencias: list[str] = []
    for k, (_, seg) in enumerate(segmentos):
        if k:  # varios evangelios (p. ej. misas distintas): separador visible
            todos.append(Bloque(lineas=[[Trozo("* * *")]], clase="nota"))
        referencia = ""
        for b in seg:
            cuerpo: list = []

            def soltar():
                if cuerpo:
                    todos.append(Bloque(lineas=list(cuerpo)))
                    cuerpo.clear()

            for linea in b.lineas:
                t = normal(texto_linea(linea))
                if _ETIQUETA_EVANGELIO.match(t) or _SOBRANTE.match(t):
                    continue  # «EVANGELIO», «Forma larga y forma breve»…
                if _REFERENCIA_EVANGELIO.match(t):
                    soltar()
                    if referencia and t == normal(referencia):
                        continue  # referencia repetida
                    referencia = referencia or texto_linea(linea)
                    todos.append(Bloque(lineas=[linea], clase="ref"))
                elif not referencia:
                    soltar()  # lo que va antes de la referencia es la frase-resumen
                    if MOSTRAR_FRASE_RESUMEN:
                        todos.append(Bloque(lineas=[linea], clase="titulo"))
                else:
                    cuerpo.append(linea)
            soltar()
        if not referencia:
            raise FuenteError("No encuentro la referencia del evangelio («Lectura del santo Evangelio…»)")
        referencias.append(referencia)

    if len(texto_plano(todos)) < 250:
        raise FuenteError("El texto del evangelio es demasiado corto")
    return todos, referencias
