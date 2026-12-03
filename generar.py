#!/usr/bin/env python3
"""Genera el libro de la liturgia del día y lo envía al Kindle.

Uso:
    python generar.py                     # hoy (hora de España), y lo envía
    python generar.py --fecha 2026-12-25  # otro día (las Horas solo están disponibles para hoy)
    python generar.py --no-enviar         # solo crea el EPUB en ./salida

Variables de entorno (en GitHub van como «secretos»):
    KINDLE_EMAIL, SMTP_USER, SMTP_PASSWORD  obligatorias para enviar
    SMTP_HOST (smtp.gmail.com), SMTP_PORT (465), EMAIL_FROM (= SMTP_USER)
    ORDEN   partes y orden del libro (por defecto
            laudes,sexta,visperas,completas,lecturas). También admite
            tercia, nona y oficio.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import time
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

from lxml import etree

from liturgia import epub, fuentes
from liturgia.envio import EnvioError, enviar_a_kindle

RAIZ = Path(__file__).resolve().parent
ESTADO = RAIZ / "estado" / "ultimo_envio.txt"
# Desde esta hora (España), si falta alguna parte se envía igualmente lo que haya,
# con aviso, para que el libro esté en el Kindle antes de las 3 de la mañana.
HORA_LIMITE_PARCIAL = (2, 20)


def estado_de_hoy(d: dt.date) -> str:
    """«completo», «parcial» o «» según lo que ya se haya enviado hoy."""
    if not ESTADO.exists():
        return ""
    texto = ESTADO.read_text().strip()
    if texto == d.isoformat():
        return "completo"
    if texto == f"{d.isoformat()} parcial":
        return "parcial"
    return ""
ORDEN_POR_DEFECTO = "laudes,sexta,visperas,completas,lecturas"


HISTORIAL = RAIZ / "estado" / "historial.txt"


def nombre(clave: str) -> str:
    return "las lecturas" if clave == "lecturas" else fuentes.HORAS[clave][0]


def preparar(clave: str, d: dt.date):
    """Descarga una parte. Devuelve (sección o None, celebración, aviso)."""
    try:
        if clave == "lecturas":
            return fuentes.lecturas(d)
        return fuentes.hora(clave, d), "", ""
    except Exception as e:  # una parte que falla no debe impedir recibir las demás
        if clave == "lecturas":
            return None, "", f"Hoy no se pudieron preparar las lecturas: {e}"
        return None, "", f"Hoy no se pudo preparar {nombre(clave)}: {e}"


def faltan(resultados: dict) -> list[str]:
    """Partes que no salieron, o que salieron solo a medias (p. ej. solo el Evangelio)."""
    return [c for c, (sec, _, aviso) in resultados.items() if sec is None or aviso]


def se_enviaria_incompleto(programado: bool, d: dt.date) -> bool:
    """¿Se mandaría ahora un libro incompleto? A mano, sí; programado, solo
    desde las 2:20 y si hoy no ha salido ya otro incompleto."""
    if not programado:
        return True
    ahora = ahora_en_espana()
    return (ahora.hour, ahora.minute) >= HORA_LIMITE_PARCIAL and estado_de_hoy(d) != "parcial"


def esperas_de_reintento() -> list[int]:
    """Segundos de espera entre reintentos (unos 6 minutos en total)."""
    texto = os.environ.get("REINTENTOS_ESPERA", "60,120,180")
    return [int(x) for x in texto.split(",") if x.strip().isdigit()]


def anotar(d: dt.date, resultado: str, avisos: list[str], enviar: bool):
    """Diario de envíos (estado/historial.txt): qué pasó y por qué, para poder
    revisar cualquier día que algo no llegara bien."""
    if not enviar:
        return
    ahora = ahora_en_espana().strftime("%Y-%m-%d %H:%M")
    detalle = " | ".join(a.replace("\n", " ")[:220] for a in avisos)
    linea = f"{ahora} · libro del {d.isoformat()} · {resultado}" + (f" · {detalle}" if detalle else "")
    HISTORIAL.parent.mkdir(exist_ok=True)
    previas = HISTORIAL.read_text().splitlines() if HISTORIAL.exists() else []
    HISTORIAL.write_text("\n".join((previas + [linea])[-300:]) + "\n")


def ahora_en_espana() -> dt.datetime:
    return dt.datetime.now(ZoneInfo("Europe/Madrid"))


def hoy_en_espana() -> dt.date:
    return ahora_en_espana().date()


def resumen(texto: str):
    """Escribe en el resumen de la ejecución de GitHub (si existe)."""
    print(texto)
    ruta = os.environ.get("GITHUB_STEP_SUMMARY")
    if ruta:
        with open(ruta, "a", encoding="utf-8") as f:
            f.write(texto + "\n")


def comprobar_epub(ruta: Path):
    """Todo el XHTML/XML del libro debe estar bien formado (si no, Kindle lo rechaza)."""
    with zipfile.ZipFile(ruta) as z:
        nombres = z.namelist()
        if nombres[0] != "mimetype" or z.read("mimetype") != b"application/epub+zip":
            raise RuntimeError("EPUB mal formado: «mimetype» debe ir el primero")
        for n in nombres:
            if n.endswith((".xhtml", ".opf", ".ncx", ".xml")):
                etree.fromstring(z.read(n))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fecha", default=os.environ.get("FECHA", "").strip(),
                    help="AAAA-MM-DD (Salmodiando solo sirve las Horas del día en curso)")
    ap.add_argument("--no-enviar", action="store_true")
    ap.add_argument("--salida", default=str(RAIZ / "salida"))
    ap.add_argument("--guardar-html", default="", help="carpeta donde guardar las páginas descargadas")
    args = ap.parse_args()

    d = dt.date.fromisoformat(args.fecha) if args.fecha else hoy_en_espana()
    enviar = not args.no_enviar and os.environ.get("ENVIAR", "true").lower() != "false"
    programado = os.environ.get("EVENTO") == "schedule"
    if args.guardar_html:
        fuentes.GUARDAR_EN = args.guardar_html

    if programado and estado_de_hoy(d) == "completo":
        resumen(f"El libro del {d.isoformat()} ya se envió hoy. Nada que hacer.")
        return 0

    orden = [c.strip().lower() for c in (os.environ.get("ORDEN") or ORDEN_POR_DEFECTO).split(",") if c.strip()]
    # «evangelio» se acepta por compatibilidad: ahora trae todas las lecturas.
    orden = ["lecturas" if c == "evangelio" else c for c in orden]
    validas = set(fuentes.HORAS) | {"lecturas"}
    if any(c not in validas for c in orden):
        resumen(f"ORDEN contiene partes desconocidas: {orden}. Válidas: {sorted(validas)}")
        return 1

    resumen(f"## Liturgia del {fuentes.fecha_larga(d)}\n")
    resultados = {clave: preparar(clave, d) for clave in orden}

    # Antes de enviar un libro incompleto, insistir: muchas veces es un fallo
    # pasajero de la web (tarda, da error un momento…) y a los pocos minutos va.
    if faltan(resultados) and enviar and se_enviaria_incompleto(programado, d):
        for espera in esperas_de_reintento():
            resumen(f"\n⏳ Falta {', '.join(nombre(c) for c in faltan(resultados))}; "
                    f"se vuelve a intentar en {espera} s…")
            time.sleep(espera)
            for clave in faltan(resultados):
                nuevo = preparar(clave, d)
                if nuevo[0] is not None and not nuevo[2]:
                    resultados[clave] = nuevo
                    resumen(f"- ✅ {nombre(clave)} (al reintentar)")
            if not faltan(resultados):
                break

    secciones, avisos, notas = [], [], []
    celebracion = ""
    for clave in orden:
        sec, cel, aviso = resultados[clave]
        if sec is not None:
            secciones.append(sec)
            if sec.nota:
                notas.append(sec.nota)
            celebracion = celebracion or cel
            marca = "⚠️" if aviso else "✅"
            resumen(f"- {marca} {sec.titulo} ({len(fuentes.texto_plano(sec.bloques))} caracteres)")
            if sec.nota:
                resumen(f"  ℹ️ {sec.nota}")
        if aviso:
            avisos.append(aviso)
            if sec is None:
                resumen(f"- ❌ {nombre(clave)}: {aviso.split(': ', 1)[-1]}")
            else:
                resumen(f"  ⚠️ {aviso}")

    if not secciones:
        resumen("\nNo se pudo descargar nada; no se envía ningún libro.")
        anotar(d, "nada", avisos, enviar)
        return 1

    # Celebración: la de la Archidiócesis de Madrid (calendario de España);
    # si no estuviera, la de Salmodiando. Y la semana del salterio.
    datos = next((s.datos for s in secciones if s.datos), {})
    celebracion = celebracion or datos.get("celebracion", "")
    salterio = datos.get("salterio", "")

    if avisos and programado and not se_enviaria_incompleto(programado, d):
        if estado_de_hoy(d) == "parcial":
            resumen("\nYa se envió hoy un libro incompleto; se seguirá intentando el completo.")
        else:
            resumen("\nFalta alguna parte: no se envía todavía; se reintentará más tarde.")
        anotar(d, "espera", avisos, enviar)
        return 0

    ruta = Path(args.salida) / epub.nombre_archivo(d)
    epub.construir(d, celebracion, secciones, avisos, ruta, salterio=salterio)
    comprobar_epub(ruta)
    resumen(f"\nLibro creado: `{ruta.name}` ({ruta.stat().st_size // 1024} KB)")

    if enviar:
        try:
            destino = enviar_a_kindle(ruta, f"Liturgia {d.isoformat()}")
        except EnvioError as e:
            resumen(f"\n❌ Envío fallido: {e}")
            anotar(d, "envío fallido", avisos + [str(e)], enviar)
            return 1
        resumen(f"📨 Enviado a {destino[:3]}…@{destino.split('@')[-1]}")
        ESTADO.parent.mkdir(exist_ok=True)
        ESTADO.write_text(d.isoformat() + (" parcial" if avisos else "") + "\n")
        anotar(d, "incompleto" if avisos else "completo", avisos + notas, enviar)

    # Si faltó alguna parte, la ejecución termina en error para que GitHub te avise por correo.
    return 2 if avisos else 0


if __name__ == "__main__":
    sys.exit(main())
