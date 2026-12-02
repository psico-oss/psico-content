#!/usr/bin/env python3
"""
Genera inicio.json para el Inicio de Psico: tendencias de TMDB (semana)
cruzadas con el catálogo de canales_psico_v4.txt.

- Lo corre la GitHub Action .github/workflows/inicio.yml.
- El token de TMDB llega por la variable de entorno TMDB_TOKEN (secret del repo).
  Sirve tanto el "API Read Access Token" (v4, empieza con eyJ) como la "API Key" (v3).
- Solo usa la librería estándar de Python.

Salida (claves "t" y "y" iguales a las que arma la app al parsear el txt):
inicio.json:
{"version": 2, "generado": "...", "peliculas": [{"t": "...", "y": "2026", "tmdb": 123}], "series": [...],
 "arte": [{"t": "...", "y": "...", "tmdb": 123, "bd": "/backdrop.jpg", "lg": "/logo.png", "ov": "sinopsis", "ps": "/poster.jpg"}]}
portadas.json (pósters de TMDB para títulos cuya portada no es de TMDB; se completa de a poco):
{"version": 1, "m": {"clave": "/poster.jpg"}, "s": {...}, "nf": ["m|clave", ...]}
episodios.json (solo series en tendencia y agregadas recientemente):
{"version": 1, "series": [{"t": "...", "y": "...", "tmdb": 1, "temps": {"1": [{"n": 1, "t": "...", "st": "/still.jpg", "min": 42, "ov": "..."}]}}]}

El arte de títulos ya resueltos se reutiliza de la corrida anterior para no repetir llamadas a TMDB.
"""
import json
import os
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
import urllib.parse
import urllib.request
import urllib.error
import time
from datetime import datetime, timezone

TXT = os.environ.get("PSICO_TXT", "canales_psico_v4.txt")
SALIDA = os.environ.get("PSICO_SALIDA", "inicio.json")
SALIDA_EPISODIOS = os.environ.get("PSICO_SALIDA_EPISODIOS", "episodios.json")
MAX_RECIENTES = 20  # igual que HOME_ROW_SIZE en la app
SALIDA_PORTADAS = os.environ.get("PSICO_SALIDA_PORTADAS", "portadas.json")
MAX_BUSQUEDAS = int(os.environ.get("TMDB_MAX_BUSQUEDAS", "20000"))  # por corrida; el resto en las siguientes
HILOS = int(os.environ.get("TMDB_HILOS", "8"))  # TMDB tolera ~40 consultas/s
MAX_OV = 300        # recorte de sinopsis para que el JSON quede chico
STREAM_ID = re.compile(r"/(\d+)\.[A-Za-z0-9]+(?:\?.*)?$")  # igual que StreamIds en la app
PAGINAS = int(os.environ.get("TMDB_PAGINAS", "5"))  # 20 resultados por página
MAX_FILA = 40
IDIOMA = "es-MX"

# Mismo patrón que SeriesParser.SERIES_PATTERN en la app
SERIES_PATTERN = re.compile(r"^(.+?)\s*\((\d{4})\)\s*S\d{2}\s*.+\s*-\s*(S(\d{2})E(\d{2,3}))\s*-?\s*(.*)$")


def clave(titulo: str, anio: str) -> str:
    """Igual que TrendingRepository.key en la app."""
    t = unicodedata.normalize("NFD", titulo.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    return f"{t}|{anio.strip()}"


def stream_id(url: str) -> int:
    m = STREAM_ID.search(url.strip())
    return int(m.group(1)) if m else 0


def leer_catalogo(path: str):
    """Devuelve dos índices clave -> (titulo, anio) con los títulos tal como los ve la app,
    más el ID de stream más alto por título (orden de "agregadas recientemente")
    y las temporadas de cada serie."""
    peliculas, series = {}, {}
    ids, temporadas = {}, {}
    sin_tmdb = set()  # ("m"|"s", clave) cuya portada no viene de TMDB (vacía o del proveedor)
    seccion = ""
    with open(path, encoding="utf-8") as f:
        for linea in f:
            linea = linea.strip()
            if not linea:
                continue
            if linea.startswith("#S "):
                seccion = linea[3:].strip()
                continue
            partes = linea.split("|")
            if len(partes) < 3 or not partes[0].strip() or not partes[2].strip():
                continue
            nombre = partes[0].strip()
            if seccion.startswith("🎬"):  # MoviesParser.parseMovies
                m = re.search(r"\((\d{4})\)", nombre)
                anio = m.group(1) if m else ""
                titulo = re.sub(r"\(\d{4}\).*", "", nombre).strip() or nombre
                if anio:
                    k = clave(titulo, anio)
                    peliculas.setdefault(k, (titulo, anio))
                    ids[("m", k)] = max(ids.get(("m", k), 0), stream_id(partes[2]))
                    if "image.tmdb.org" not in partes[1]:
                        sin_tmdb.add(("m", k))
            elif seccion.startswith("📺"):  # SeriesParser.groupIntoSeries
                m = SERIES_PATTERN.match(nombre)
                if m:
                    titulo, anio = m.group(1).strip(), m.group(2)
                    k = clave(titulo, anio)
                    series.setdefault(k, (titulo, anio))
                    ids[("s", k)] = max(ids.get(("s", k), 0), stream_id(partes[2]))
                    temporadas.setdefault(k, set()).add(int(m.group(4)))
                    if "image.tmdb.org" not in partes[1]:
                        sin_tmdb.add(("s", k))
    return peliculas, series, ids, temporadas, sin_tmdb


def tmdb_get(ruta: str, token: str, **params):
    params["language"] = IDIOMA
    headers = {"Accept": "application/json", "User-Agent": "psico-inicio/1.0"}
    if token.startswith("eyJ"):  # v4 read access token
        headers["Authorization"] = f"Bearer {token}"
    else:  # v3 api key
        params["api_key"] = token
    url = f"https://api.themoviedb.org/3{ruta}?{urllib.parse.urlencode(params)}"
    for intento in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or intento == 3:  # 429 = demasiadas consultas: esperar y reintentar
                raise
            time.sleep(2 * (intento + 1))


def trending(tipo: str, token: str):
    resultados = []
    for pagina in range(1, PAGINAS + 1):
        resultados += tmdb_get(f"/trending/{tipo}/week", token, page=pagina).get("results", [])
    return resultados


def cruzar(resultados, indice, campo_titulo, campo_original, campo_fecha):
    fila, vistos = [], set()
    for r in resultados:
        anio = (r.get(campo_fecha) or "")[:4]
        if not anio.isdigit():
            continue
        titulos = [r.get(campo_titulo) or "", r.get(campo_original) or ""]
        # El año del txt a veces difiere en uno del de TMDB (estreno en otro país)
        candidatos = [clave(t, str(int(anio) + d)) for d in (0, -1, 1) for t in titulos if t]
        encontrado = next((indice[k] for k in candidatos if k in indice), None)
        if encontrado and encontrado not in vistos:
            vistos.add(encontrado)
            fila.append({"t": encontrado[0], "y": encontrado[1], "tmdb": r.get("id")})
        if len(fila) >= MAX_FILA:
            break
    return fila


def recientes(indice, ids, tipo):
    """Las mismas que muestra la app en "agregadas recientemente": ID de stream más alto."""
    con_id = [(ids.get((tipo, k), 0), k) for k in indice if ids.get((tipo, k), 0) > 0]
    return [k for _, k in sorted(con_id, reverse=True)[:MAX_RECIENTES]]


def buscar_id(tipo: str, titulo: str, anio: str, token: str):
    campo_anio = "year" if tipo == "movie" else "first_air_date_year"
    for a in (anio, ""):  # primero con año, después sin
        params = {"query": titulo}
        if a:
            params[campo_anio] = a
        try:
            res = tmdb_get(f"/search/{tipo}", token, **params).get("results", [])
        except Exception as e:  # noqa: BLE001
            print(f"  búsqueda falló para {titulo}: {e}")
            return None
        if res:
            return res[0].get("id")
    return None


def arte_de(tipo: str, tmdb_id: int, token: str):
    """Backdrop sin texto, logo (es > en > cualquiera) y sinopsis en una sola llamada."""
    d = tmdb_get(f"/{tipo}/{tmdb_id}", token, append_to_response="images",
                 include_image_language="es,en,null")
    imgs = d.get("images") or {}
    backdrops = imgs.get("backdrops") or []
    sin_texto = [b for b in backdrops if not b.get("iso_639_1")]
    bd = (sin_texto[0]["file_path"] if sin_texto else d.get("backdrop_path")) or ""
    logos = imgs.get("logos") or []
    orden = {"es": 0, "en": 1}
    logos.sort(key=lambda l: (orden.get(l.get("iso_639_1"), 2), -(l.get("vote_average") or 0)))
    lg = logos[0]["file_path"] if logos else ""
    ov = (d.get("overview") or "").strip()
    if len(ov) > MAX_OV:
        ov = ov[:MAX_OV].rsplit(" ", 1)[0] + "…"
    return {"tmdb": tmdb_id, "bd": bd, "lg": lg, "ov": ov, "ps": d.get("poster_path") or ""}


def generar_arte(pedidos, anterior, token):
    """pedidos: lista de (tipo, titulo, anio, tmdb_id o None). Reutiliza lo de la corrida anterior."""
    previo = {(a.get("t"), a.get("y")): a for a in anterior}
    salida, vistos = [], set()
    for tipo, titulo, anio, tmdb_id in pedidos:
        if (titulo, anio) in vistos:
            continue
        vistos.add((titulo, anio))
        viejo = previo.get((titulo, anio))
        if viejo and "ps" in viejo and (tmdb_id is None or viejo.get("tmdb") == tmdb_id):
            salida.append(viejo)
            continue
        tmdb_id = tmdb_id or buscar_id(tipo, titulo, anio, token)
        if not tmdb_id:
            continue
        try:
            salida.append({"t": titulo, "y": anio, **arte_de(tipo, tmdb_id, token)})
        except Exception as e:  # noqa: BLE001
            print(f"  arte falló para {titulo}: {e}")
    return salida


def generar_episodios(series_pedidas, arte, temporadas, anterior, refrescar, token):
    """series_pedidas: claves de series. Las de `refrescar` (tendencias) se vuelven a pedir
    porque pueden tener episodios nuevos; el resto se reutiliza si ya estaba."""
    por_titulo = {(a["t"], a["y"]): a for a in arte}
    previo = {(s.get("t"), s.get("y")): s for s in anterior}
    salida = []
    for k, (titulo, anio) in series_pedidas:
        a = por_titulo.get((titulo, anio))
        if not a:
            continue
        viejo = previo.get((titulo, anio))
        if viejo and viejo.get("tmdb") == a["tmdb"] and k not in refrescar:
            salida.append(viejo)
            continue
        temps = {}
        for n in sorted(temporadas.get(k, [])):
            try:
                d = tmdb_get(f"/tv/{a['tmdb']}/season/{n}", token)
            except Exception:  # noqa: BLE001  (temporada que TMDB numera distinto)
                continue
            eps = []
            for e in d.get("episodes") or []:
                ov = (e.get("overview") or "").strip()
                if len(ov) > 160:
                    ov = ov[:160].rsplit(" ", 1)[0] + "…"
                eps.append({"n": e.get("episode_number"), "t": e.get("name") or "",
                            "st": e.get("still_path") or "", "min": e.get("runtime") or 0, "ov": ov})
            if eps:
                temps[str(n)] = eps
        if temps:
            salida.append({"t": titulo, "y": anio, "tmdb": a["tmdb"], "temps": temps})
    return salida


def buscar_poster(tipo: str, titulo: str, anio: str, token: str):
    """Ruta del póster de TMDB, "" si no se encontró, None si la consulta falló (reintentar después)."""
    campo_anio = "year" if tipo == "movie" else "first_air_date_year"
    for a in (anio, ""):
        params = {"query": titulo}
        if a:
            params[campo_anio] = a
        try:
            res = tmdb_get(f"/search/{tipo}", token, **params).get("results", [])
        except Exception:  # noqa: BLE001
            return None
        con_poster = [r for r in res if r.get("poster_path")]
        if con_poster:
            return con_poster[0]["poster_path"]
    return ""


def generar_portadas(peliculas, series, sin_tmdb, ids, anterior, token):
    """Completa portadas.json guardando lo ya resuelto y lo no encontrado.
    Primero los títulos agregados más recientemente (los que más se ven en la app)."""
    m = dict(anterior.get("m") or {})
    s = dict(anterior.get("s") or {})
    nf = set(anterior.get("nf") or [])
    pendientes = [(t, k) for t, k in sin_tmdb
                  if k not in (m if t == "m" else s) and f"{t}|{k}" not in nf
                  and k in (peliculas if t == "m" else series)]
    pendientes.sort(key=lambda tk: ids.get(tk, 0), reverse=True)
    lote = pendientes[:MAX_BUSQUEDAS]

    def resolver(tk):
        t, k = tk
        titulo, anio = (peliculas if t == "m" else series)[k]
        return tk, buscar_poster("movie" if t == "m" else "tv", titulo, anio, token)

    with ThreadPoolExecutor(max_workers=HILOS) as ex:
        for (t, k), ruta in ex.map(resolver, lote):
            if ruta is None:      # falló la consulta: se reintenta en la próxima corrida
                continue
            if ruta:
                (m if t == "m" else s)[k] = ruta
            else:
                nf.add(f"{t}|{k}")
    print(f"Portadas: {len(lote)} búsquedas, {len(m)} películas y {len(s)} series con póster de TMDB, "
          f"{len(pendientes) - len(lote)} pendientes")
    return {"version": 1, "m": m, "s": s, "nf": sorted(nf)}


def leer_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def escribir_si_cambio(path, nuevo, claves):
    anterior = leer_json(path)
    if anterior and {k: anterior.get(k) for k in claves} == {k: nuevo.get(k) for k in claves}:
        print(f"{path}: sin cambios.")
        return
    nuevo["generado"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(nuevo, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Escrito {path}")


def main():
    token = os.environ.get("TMDB_TOKEN", "").strip()
    if not token:
        sys.exit("Falta TMDB_TOKEN (configurarlo como secret del repo).")

    peliculas, series, ids, temporadas, sin_tmdb = leer_catalogo(TXT)
    print(f"Catálogo: {len(peliculas)} películas, {len(series)} series")

    fila_peliculas = cruzar(trending("movie", token), peliculas, "title", "original_title", "release_date")
    fila_series = cruzar(trending("tv", token), series, "name", "original_name", "first_air_date")
    print(f"Tendencias en catálogo: {len(fila_peliculas)} películas, {len(fila_series)} series")

    # Arte (backdrop, logo, sinopsis) para tendencias y agregadas recientemente
    anterior = leer_json(SALIDA)
    rec_peliculas = recientes(peliculas, ids, "m")
    rec_series = recientes(series, ids, "s")
    pedidos = (
        [("movie", f["t"], f["y"], f.get("tmdb")) for f in fila_peliculas]
        + [("tv", f["t"], f["y"], f.get("tmdb")) for f in fila_series]
        + [("movie", *peliculas[k], None) for k in rec_peliculas]
        + [("tv", *series[k], None) for k in rec_series]
    )
    arte = generar_arte(pedidos, anterior.get("arte") or [], token)
    print(f"Arte: {len(arte)} títulos")

    nuevo = {"version": 2, "peliculas": fila_peliculas, "series": fila_series, "arte": arte}
    escribir_si_cambio(SALIDA, nuevo, ["version", "peliculas", "series", "arte"])

    # Episodios con miniatura: solo series en tendencia y recientes
    claves_tendencia = [clave(f["t"], f["y"]) for f in fila_series]
    pedidas, vistas = [], set()
    for k in claves_tendencia + rec_series:
        if k in series and k not in vistas:
            vistas.add(k)
            pedidas.append((k, series[k]))
    episodios = generar_episodios(pedidas, arte, temporadas,
                                  leer_json(SALIDA_EPISODIOS).get("series") or [],
                                  set(claves_tendencia), token)
    print(f"Episodios: {len(episodios)} series")
    escribir_si_cambio(SALIDA_EPISODIOS, {"version": 1, "series": episodios}, ["version", "series"])

    # Pósters de TMDB para el resto del catálogo (respaldo de las portadas del proveedor)
    portadas = generar_portadas(peliculas, series, sin_tmdb, ids, leer_json(SALIDA_PORTADAS), token)
    escribir_si_cambio(SALIDA_PORTADAS, portadas, ["version", "m", "s", "nf"])


if __name__ == "__main__":
    main()

    main()

