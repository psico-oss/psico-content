#!/usr/bin/env python3
"""
Fichas de TMDB para todo el catálogo de Psico: calificación (estrellas), plataforma y póster.
También recupera títulos que el proveedor publica sin año (sin_anio.txt) buscando el año en TMDB.

- Lo corre la GitHub Action antes que generar_inicio.py.
- El token de TMDB llega por TMDB_TOKEN (secret del repo). Solo usa la librería estándar.

Pasos:
1. sin_anio.txt (mismo formato que el catálogo, nombres sin "(año)") -> busca el año de cada título
   (caché en anios.json) y reescribe el bloque final de canales_psico_v4.txt que empieza en
   la línea MARCA. Solo entran títulos con año >= ANIO_MIN y que no estén ya en el catálogo.
2. fichas.json: {"version": 1, "m": {clave: [tmdb_id, nota_x10, "plataforma", "/poster.jpg", "sinopsis",
   "/backdrop.jpg", "géneros", "fuente"]}, "s": {...}, "nf": ["m|clave", ...], "nf2": [...], "ad": [...]}.
   Clave = TrendingRepository.key(título, año).
   plataforma: netflix | hbo | prime | disney | paramount | apple | crunchyroll | "" (ninguna).
   géneros: ids de TMDB separados por coma ("27,53"). fuente: "" = TMDB, "wiki" = Wikipedia.
   nf: TMDB no lo encontró con el título tal cual; nf2: tampoco con el título limpio ni en Wikipedia;
   ad: contenido adulto según TMDB (generar_catalogo.py lo saca del catálogo).
3. Completar fichas (géneros, sinopsis y póster que falten): detalle de TMDB con traducciones
   (es-MX -> es-ES -> otro español) y, si sigue sin sinopsis o póster, Wikipedia en español
   (artículo enlazado desde Wikidata). Los que TMDB no encuentra se buscan con el título limpio
   ("en 60FPS", "(CAM)", "- CAS", "24 - ..." fuera) y, si no, directamente en Wikipedia.
"""
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

TXT = os.environ.get("PSICO_TXT", "canales_psico_v4.txt")
SIN_ANIO = os.environ.get("PSICO_SIN_ANIO", "sin_anio.txt")
ANIOS = os.environ.get("PSICO_ANIOS", "anios.json")
SALIDA = os.environ.get("PSICO_SALIDA_FICHAS", "fichas.json")
MAX_CONSULTAS = int(os.environ.get("TMDB_MAX_FICHAS", "15000"))  # títulos por corrida; el resto sigue en la próxima
MAX_DETALLES = int(os.environ.get("TMDB_MAX_DETALLES", "30000"))  # fichas a completar por corrida (géneros, sinopsis)
MAX_REINTENTOS = int(os.environ.get("TMDB_MAX_REINTENTOS", "3000"))  # títulos no encontrados a reintentar por corrida
WIKI_HILOS = 4  # Wikipedia pide no martillar la API
HILOS = int(os.environ.get("TMDB_HILOS", "8"))
ANIO_MIN = 2000
MAX_OV = 220            # sinopsis recortada para que el JSON no pese de más
MIN_VOTOS = 5            # menos votos que esto: sin estrellas
REGIONES = ("MX", "AR", "US")
IDIOMA = "es-MX"
MARCA = "#RECUPERADOS CON TMDB (lo escribe la Action: no editar debajo)"

SERIES_PATTERN = re.compile(r"^(.+?)\s*\((\d{4})\)\s*S\d{2}\s*.+\s*-\s*(S(\d{2})E(\d{2,3}))\s*-?\s*(.*)$")
EP_SIN_ANIO = re.compile(r"^(.+?)\s+S(\d{2})\s+.+?\s-\s(S\d{2}E\d{2,3})(.*)$")

# Nombre del proveedor en TMDB -> id de Platforms en la app (orden = prioridad si hay varios)
PLATAFORMAS = [
    ("netflix", ("netflix",)),
    ("disney", ("disney plus", "disney+")),
    ("hbo", ("hbo max", "max")),
    ("prime", ("amazon prime video", "prime video")),
    ("paramount", ("paramount plus", "paramount+")),
    ("apple", ("apple tv plus", "apple tv+")),
    ("crunchyroll", ("crunchyroll",)),
    ("star", ("star plus", "star+")),          # Star+ (hoy dentro de Disney+ en LatAm)
    ("dazn", ("dazn",)),
    ("vix", ("vix", "vix premium")),
    ("universal", ("universal plus", "universal+")),
    ("peacock", ("peacock", "peacock premium")),
    ("hulu", ("hulu",)),
    ("mgm", ("mgm plus", "mgm+")),  # "MGM+ Amazon Channel" cae en Prime Video
    ("lionsgate", ("lionsgate plus", "lionsgate+", "starz", "starzplay")),
    ("pluto", ("pluto tv",)),
    ("claro", ("claro video",)),
    ("movistar", ("movistar plus", "movistar+", "movistar tv")),
    ("amc", ("amc plus", "amc+")),
    ("mubi", ("mubi",)),
    ("flow", ("flow",)),
    ("tubi", ("tubi tv", "tubi")),
]
# Cualquier otro servicio de suscripción se guarda igual, con un id armado de su nombre
# (p.ej. "filmin"), para poder sumarle una sección después sin volver a consultar TMDB.


def norm(t: str) -> str:
    t = unicodedata.normalize("NFD", t.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def clave(titulo: str, anio: str) -> str:
    return f"{norm(titulo)}|{anio.strip()}"


WIKI_UA = "PsicoCatalogo/1.0 (catalogo privado; GitHub Actions; python-urllib)"


def http_json(url, headers):
    for intento in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or intento == 3:
                raise
            time.sleep(2 * (intento + 1))


def tmdb_get(ruta: str, token: str, **params):
    params.setdefault("language", IDIOMA)
    params = {k: v for k, v in params.items() if v is not None}
    headers = {"Accept": "application/json", "User-Agent": "psico-fichas/1.0"}
    if token.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {token}"
    else:
        params["api_key"] = token
    url = f"https://api.themoviedb.org/3{ruta}?{urllib.parse.urlencode(params)}"
    for intento in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or intento == 3:
                raise
            time.sleep(2 * (intento + 1))


def leer_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def escribir_json(path, obj):
    obj["generado"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


# ─── catálogo ────────────────────────────────────────────────────────────────

def servidores_caidos():
    """Hosts de servidores_caidos.txt (misma lista que generar_catalogo.py)."""
    try:
        with open(os.environ.get("PSICO_CAIDOS", "servidores_caidos.txt"), encoding="utf-8") as f:
            return {l.split("#", 1)[0].strip().lower() for l in f} - {""}
    except FileNotFoundError:
        return set()


def host(url):
    m = re.match(r"^[a-z]+://([^/:?#]+)", url.strip(), re.I)
    return m.group(1).lower() if m else ""


def leer_catalogo(lineas):
    """Títulos como los arma la app: {clave: (titulo, anio)} para películas y series."""
    peliculas, series, seccion = {}, {}, ""
    caidos = servidores_caidos()  # lo de un servidor caído no cuenta: sin_anio.txt puede reponerlo
    for linea in lineas:
        linea = linea.strip()
        if linea.startswith("#S "):
            seccion = linea[3:].strip()
            continue
        partes = linea.split("|")
        if linea.startswith("#") or len(partes) < 3:
            continue
        if caidos and host(partes[2]) in caidos:
            continue
        nombre = partes[0].strip()
        if seccion.startswith("🎬"):
            m = re.search(r"\((\d{4})\)", nombre)
            if m:
                titulo = re.sub(r"\(\d{4}\).*", "", nombre).strip() or nombre
                peliculas.setdefault(clave(titulo, m.group(1)), (titulo, m.group(1)))
        elif seccion.startswith("📺"):
            m = SERIES_PATTERN.match(nombre)
            if m:
                series.setdefault(clave(m.group(1).strip(), m.group(2)), (m.group(1).strip(), m.group(2)))
    return peliculas, series


def elegir(resultados, titulo, anio, campo_t, campo_o, campo_f, estricto):
    """Mejor resultado de una búsqueda: título igual (normalizado) y año a ±1; si no, el primero."""
    objetivo = norm(titulo)
    iguales = [r for r in resultados if objetivo in (norm(r.get(campo_t) or ""), norm(r.get(campo_o) or ""))]
    if anio:
        cerca = [r for r in iguales if (r.get(campo_f) or "")[:4].isdigit()
                 and abs(int(r[campo_f][:4]) - int(anio)) <= 1]
        if cerca:
            return cerca[0]
    if iguales:
        return max(iguales, key=lambda r: r.get("popularity") or 0)
    return None if estricto else (resultados[0] if resultados else None)


def buscar(tipo, titulo, anio, token, estricto=False):
    campos = ("title", "original_title", "release_date") if tipo == "movie" else \
             ("name", "original_name", "first_air_date")
    campo_anio = "year" if tipo == "movie" else "first_air_date_year"
    for a in ((anio, "") if anio else ("",)):
        params = {"query": titulo}
        if a:
            params[campo_anio] = a
        res = tmdb_get(f"/search/{tipo}", token, **params).get("results", [])
        r = elegir(res, titulo, anio, *campos, estricto=estricto or not a)
        if r:
            return r
    return None


# ─── títulos sucios ──────────────────────────────────────────────────────────

# Agregados del proveedor que no son parte del título y hacen fallar la búsqueda en TMDB
_RUIDO = [
    r"^\s*\d{1,3}\s*(?:\.-|\.|-|–)\s+",                      # "24 - Scooby-Doo", "9.- El Aro"
    r"\b(?:en|el|a)?\s*60\s*fps\b",                          # "Kung Fu Panda en 60FPS"
    r"\((?:cam|ts|hdcam|hd|4k|3d|d|c|lat|latino|cast|sub|esp|extendida)\)",
    r"\s+-\s*(?:cas|cast|lat|latino|sub|esp|castellano)\s*$",
    r"\b(?:doblada|doblado|subtitulada|subtitulado|version extendida|versi[oó]n extendida|"
    r"sin censura|remasterizada|hd|4k|3d|full hd)\b",
]
_RUIDO_RX = [re.compile(x, re.IGNORECASE) for x in _RUIDO]
_ROMANOS = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6"}


def variantes_titulo(titulo: str):
    """Títulos alternativos para buscar, del más parecido al original al más recortado."""
    vistos, out = set(), []

    def sumar(t):
        t = re.sub(r"\s{2,}", " ", t).strip(" -:·.,")
        if t and norm(t) not in vistos:
            vistos.add(norm(t))
            out.append(t)

    limpio = titulo
    for rx in _RUIDO_RX:
        limpio = rx.sub(" ", limpio)
    sumar(limpio)
    for parte in re.split(r"\s+aka\s+", limpio, flags=re.IGNORECASE)[1:]:  # "Barbie Mermaidia aka ..."
        sumar(parte)
    # "Parte 2" -> "2" y números romanos -> arábigos ("Rocky II" -> "Rocky 2")
    sumar(re.sub(r"\bparte\s+(\d+)\b", r"\1", limpio, flags=re.IGNORECASE))
    sumar(re.sub(r"\b(" + "|".join(_ROMANOS) + r")\b", lambda m: _ROMANOS[m.group(1).lower()], limpio,
                 flags=re.IGNORECASE))
    # Sin subtítulo: "Alienoid Parte 2 - Regreso al futuro" -> "Alienoid Parte 2"
    for sep in (" - ", ": "):
        if sep in limpio:
            sumar(limpio.split(sep)[0])
            sumar(limpio.split(sep, 1)[1])
    return out


def buscar_flexible(tipo, titulo, anio, token):
    """Segunda oportunidad para lo que TMDB no encontró: títulos limpios, también en inglés y con
    contenido adulto incluido (para poder sacarlo del catálogo). Devuelve (resultado, es_adulto)."""
    campos = ("title", "original_title", "release_date") if tipo == "movie" else \
             ("name", "original_name", "first_air_date")
    campo_anio = "year" if tipo == "movie" else "first_air_date_year"
    for t in variantes_titulo(titulo):
        for idioma in (IDIOMA, "en-US"):
            for a in (anio, ""):
                params = {"query": t, "language": idioma, "include_adult": "true"}
                if a:
                    params[campo_anio] = a
                res = tmdb_get(f"/search/{tipo}", token, **params).get("results", [])
                r = elegir(res, t, anio, *campos, estricto=True)
                if r and not a:
                    f = (r.get(campos[2]) or "")[:4]
                    if anio and f.isdigit() and abs(int(f) - int(anio)) > 1:
                        r = None  # sin filtrar por año solo vale si el año coincide a ±1
                if r:
                    return r, bool(r.get("adult"))
    return None, False


# ─── detalle de TMDB y Wikipedia ─────────────────────────────────────────────

def recortar(texto: str) -> str:
    texto = re.sub(r"\s+", " ", texto or "").strip()
    if len(texto) > MAX_OV:
        texto = texto[:MAX_OV].rsplit(" ", 1)[0] + "…"
    return texto


def detalle(tipo, tmdb_id, token):
    """Géneros, sinopsis en el mejor español disponible, póster y id de Wikidata."""
    d = tmdb_get(f"/{tipo}/{tmdb_id}", token, append_to_response="translations,external_ids")
    generos = ",".join(str(g["id"]) for g in d.get("genres") or [])
    ov = (d.get("overview") or "").strip()
    if not ov:
        trad = (d.get("translations") or {}).get("translations") or []
        es = [t for t in trad if t.get("iso_639_1") == "es"]
        es.sort(key=lambda t: {"MX": 0, "ES": 1}.get(t.get("iso_3166_1"), 2))
        ov = next(((t.get("data") or {}).get("overview", "").strip() for t in es
                   if (t.get("data") or {}).get("overview", "").strip()), "")
    qid = (d.get("external_ids") or {}).get("wikidata_id") or ""
    return generos, recortar(ov), d.get("poster_path") or "", d.get("backdrop_path") or "", qid


def wiki_get(host, **params):
    params.update(format="json", formatversion="2")
    return http_json(f"https://{host}/w/api.php?{urllib.parse.urlencode(params)}", {"User-Agent": WIKI_UA})


def wiki_titulos(qids):
    """{qid: título del artículo en es.wikipedia} (de a 50 por consulta)."""
    out = {}
    qids = sorted(set(q for q in qids if q))
    for i in range(0, len(qids), 50):
        try:
            d = wiki_get("www.wikidata.org", action="wbgetentities", ids="|".join(qids[i:i + 50]),
                         props="sitelinks", sitefilter="eswiki")
        except Exception:  # noqa: BLE001
            continue
        for q, e in (d.get("entities") or {}).items():
            t = ((e.get("sitelinks") or {}).get("eswiki") or {}).get("title")
            if t:
                out[q] = t
    return out


_SECCIONES = re.compile(r"^==\s*(sinopsis|argumento|trama|resumen|premisa|historia)\s*==\s*$",
                        re.IGNORECASE | re.MULTILINE)


def wiki_pagina(titulo):
    """(sinopsis, url del póster) de un artículo de es.wikipedia. Prefiere la sección Sinopsis/Argumento;
    si no hay, usa la introducción."""
    d = wiki_get("es.wikipedia.org", action="query", prop="extracts|pageimages", titles=titulo,
                 explaintext="1", exsectionformat="wiki", redirects="1", piprop="thumbnail", pithumbsize="342")
    paginas = (d.get("query") or {}).get("pages") or []
    if not paginas or paginas[0].get("missing"):
        return "", ""
    p = paginas[0]
    texto = p.get("extract") or ""
    m = _SECCIONES.search(texto)
    if m:
        cuerpo = texto[m.end():]
        cuerpo = re.split(r"^==", cuerpo, maxsplit=1, flags=re.MULTILINE)[0]
    else:
        cuerpo = re.split(r"^==", texto, maxsplit=1, flags=re.MULTILINE)[0]
    poster = ((p.get("thumbnail") or {}).get("source") or "")
    return recortar(cuerpo), poster


def wiki_buscar(tipo, titulo, anio):
    """Último recurso para lo que TMDB no tiene: artículo de es.wikipedia cuyo título coincide y que
    menciona el año. Devuelve (sinopsis, póster) o ("", "")."""
    tipo_es = "película" if tipo == "movie" else "serie"
    for t in variantes_titulo(titulo):
        try:
            d = wiki_get("es.wikipedia.org", action="query", list="search", srsearch=f"{t} {anio} {tipo_es}",
                         srlimit="5", srprop="")
        except Exception:  # noqa: BLE001
            return "", ""
        for r in (d.get("query") or {}).get("search") or []:
            base = re.sub(r"\s*\(.*\)\s*$", "", r.get("title") or "")
            if norm(base) != norm(t):
                continue
            ov, poster = wiki_pagina(r["title"])
            if anio and anio not in (ov + (r.get("title") or "")):
                continue  # mismo nombre pero otra obra
            if ov or poster:
                return ov, poster
    return "", ""


# ─── 1. títulos sin año ──────────────────────────────────────────────────────

def recuperar_sin_anio(token):
    """Reescribe el bloque MARCA del txt con los títulos de sin_anio.txt que tienen año en TMDB."""
    if not os.path.exists(SIN_ANIO):
        return
    with open(TXT, encoding="utf-8") as f:
        lineas = f.read().split("\n")
    if MARCA in lineas:
        lineas = lineas[: lineas.index(MARCA)]
    peliculas, series = leer_catalogo(lineas)

    # Agrupar sin_anio.txt por título
    bloques, seccion = [], ""
    pedidos = {}  # ("m"|"s", norm) -> titulo
    with open(SIN_ANIO, encoding="utf-8") as f:
        for linea in f:
            linea = linea.rstrip("\n")
            if linea.startswith("#S "):
                seccion = linea[3:].strip()
                continue
            partes = linea.split("|")
            if len(partes) < 3:
                continue
            nombre = partes[0].strip()
            if seccion.startswith("📺"):
                m = EP_SIN_ANIO.match(nombre)
                if not m:
                    continue
                pedidos[("s", norm(m.group(1)))] = m.group(1).strip()
                bloques.append((seccion, "s", m.group(1).strip(), m, partes))
            elif seccion.startswith("🎬"):
                pedidos[("m", norm(nombre))] = nombre
                bloques.append((seccion, "m", nombre, None, partes))

    cache = leer_json(ANIOS)
    cache.pop("generado", None)
    previo = dict(cache)
    faltan = [k for k in pedidos if f"{k[0]}|{k[1]}" not in cache][:MAX_CONSULTAS]

    def resolver(k):
        try:
            r = buscar("movie" if k[0] == "m" else "tv", pedidos[k], "", token, estricto=True)
        except Exception:  # noqa: BLE001  (se reintenta en la próxima corrida)
            return k, None
        f = (r or {}).get("release_date" if k[0] == "m" else "first_air_date") or ""
        return k, f[:4] if f[:4].isdigit() else ""

    with ThreadPoolExecutor(max_workers=HILOS) as ex:
        for k, anio in ex.map(resolver, faltan):
            if anio is not None:
                cache[f"{k[0]}|{k[1]}"] = anio
    if cache != previo:
        escribir_json(ANIOS, cache)

    salida, actual, agregados = [MARCA], None, set()
    for seccion, tipo, titulo, m, partes in bloques:
        anio = cache.get(f"{tipo}|{norm(titulo)}") or ""
        if not anio or int(anio) < ANIO_MIN:
            continue
        k = clave(titulo, anio)
        if k in (peliculas if tipo == "m" else series) and (tipo, k) not in agregados:
            continue  # ya está en el catálogo con año
        agregados.add((tipo, k))
        if seccion != actual:
            salida.append(f"#S {seccion}")
            actual = seccion
        base = f"{titulo} ({anio})"
        if tipo == "m":
            nombre = base
        else:
            nombre = f"{base} S{m.group(2)} {base} - {m.group(3)}{m.group(4)}"
        salida.append("|".join([nombre] + partes[1:]))
    with open(TXT, "w", encoding="utf-8") as f:
        f.write("\n".join(lineas).rstrip("\n") + "\n" + "\n".join(salida) + "\n")
    print(f"Sin año: {len(pedidos)} títulos, {len(faltan)} consultados, "
          f"{len({a for a in agregados})} recuperados")


# ─── 2. fichas ───────────────────────────────────────────────────────────────

def normalizar_plataforma(pid: str) -> str:
    """Los canales de Amazon (Looke, Sony One, Diamond Films...) son películas y series
    dentro de Prime Video: se agrupan ahí, como pidió Joel."""
    return "prime" if pid.endswith("amazonchannel") else pid


def plataforma(tipo, tmdb_id, token):
    d = tmdb_get(f"/{tipo}/{tmdb_id}/watch/providers", token, language=None).get("results", {})
    otro = ""
    for region in REGIONES:
        flat = (d.get(region) or {}).get("flatrate") or []
        nombres = [norm(p.get("provider_name") or "") for p in sorted(flat, key=lambda p: p.get("display_priority", 99))]
        for nombre in nombres:
            if nombre.endswith("amazon channel"):
                return "prime"  # canales de Amazon (MGM+, Looke, Sony One...): dentro de Prime Video
            for pid, alias in PLATAFORMAS:
                if any(nombre == norm(a) or nombre.startswith(norm(a) + " ") for a in alias):
                    return pid
            if not otro and nombre:
                otro = nombre.replace(" ", "")
    return normalizar_plataforma(otro)


def armar_ficha(tipo, r, token):
    """[tmdb_id, nota_x10, plataforma, póster, sinopsis, backdrop] a partir de un resultado de búsqueda."""
    votos = r.get("vote_count") or 0
    nota = round((r.get("vote_average") or 0) * 10) if votos >= MIN_VOTOS else 0
    return [r["id"], nota, plataforma(tipo, r["id"], token), r.get("poster_path") or "",
            recortar(r.get("overview") or ""), r.get("backdrop_path") or ""]


def reintentar_no_encontrados(peliculas, series, m, s, nf, nf2, ad, token):
    """Lo que TMDB no encontró con el título tal cual: título limpio, inglés, adulto; si no, Wikipedia."""
    lote = [x for x in sorted(nf) if x not in nf2][:MAX_REINTENTOS]

    def resolver(x):
        t, k = x.split("|", 1)
        cat = peliculas if t == "m" else series
        if k not in cat:
            return x, None
        titulo, anio = cat[k]
        tipo = "movie" if t == "m" else "tv"
        try:
            r, adulto = buscar_flexible(tipo, titulo, anio, token)
            if r:
                return x, ("adulto",) if adulto else ("tmdb", armar_ficha(tipo, r, token))
            ov, poster = wiki_buscar(tipo, titulo, anio)
            if ov or poster:
                return x, ("wiki", [0, 0, "", poster, ov, "", "", "wiki"])
            return x, ("nada",)
        except Exception:  # noqa: BLE001  (se reintenta en la próxima corrida)
            return x, None

    cuenta = {"tmdb": 0, "wiki": 0, "adulto": 0, "nada": 0}
    with ThreadPoolExecutor(max_workers=WIKI_HILOS) as ex:
        for x, res in ex.map(resolver, lote):
            if res is None:
                continue
            cuenta[res[0]] += 1
            t, k = x.split("|", 1)
            if res[0] == "nada":
                nf2.add(x)
                continue
            nf.discard(x)
            if res[0] == "adulto":
                ad.add(x)
            else:
                (m if t == "m" else s)[k] = res[1]
    print(f"Reintentos: {len(lote)} títulos sin TMDB -> {cuenta}")


def completar_fichas(m, s, token):
    """Géneros para todas las fichas y sinopsis/póster de respaldo (otro español de TMDB o Wikipedia).
    Una ficha completa tiene 8 campos: [..., backdrop, "géneros", "fuente"]."""
    lote = [(t, k) for t, d in (("m", m), ("s", s)) for k, v in d.items()
            if len(v) < 8 and int(v[0] or 0) > 0][:MAX_DETALLES]

    def resolver(tk):
        t, k = tk
        v = (m if t == "m" else s)[k]
        try:
            return tk, detalle("movie" if t == "m" else "tv", v[0], token)
        except Exception:  # noqa: BLE001
            return tk, None

    sin_texto = {}  # (t, k) -> qid de Wikidata, para lo que sigue sin sinopsis o sin póster
    with ThreadPoolExecutor(max_workers=HILOS) as ex:
        for (t, k), d in ex.map(resolver, lote):
            if d is None:
                continue
            generos, ov, poster, backdrop, qid = d
            v = (m if t == "m" else s)[k]
            v[:] = (list(v) + [0, 0, "", "", "", "", "", ""])[:6] + [generos, ""]
            v[4] = v[4] or ov
            v[3] = v[3] or poster
            v[5] = v[5] or backdrop
            if (not v[4] or not v[3]) and qid:
                sin_texto[(t, k)] = qid

    articulos = wiki_titulos(sin_texto.values())

    def de_wiki(tk):
        try:
            return tk, wiki_pagina(articulos[sin_texto[tk]])
        except Exception:  # noqa: BLE001
            return tk, ("", "")

    pendientes = [tk for tk in sin_texto if sin_texto[tk] in articulos]
    rellenos = 0
    with ThreadPoolExecutor(max_workers=WIKI_HILOS) as ex:
        for (t, k), (ov, poster) in ex.map(de_wiki, pendientes):
            v = (m if t == "m" else s)[k]
            usado = False
            if not v[4] and ov:
                v[4], usado = ov, True
            if not v[3] and poster:
                v[3], usado = poster, True
            if usado:
                v[7] = "wiki"
                rellenos += 1
    print(f"Detalles: {len(lote)} fichas completadas, {len(pendientes)} con artículo en Wikipedia, "
          f"{rellenos} rellenadas desde Wikipedia")


def generar_fichas(token):
    with open(TXT, encoding="utf-8") as f:
        peliculas, series = leer_catalogo(f.read().split("\n"))
    anterior = leer_json(SALIDA)
    m, s = dict(anterior.get("m") or {}), dict(anterior.get("s") or {})
    nf = set(anterior.get("nf") or [])
    nf2, ad = set(anterior.get("nf2") or []), set(anterior.get("ad") or [])
    pendientes = [("m", k) for k in peliculas if k not in m and f"m|{k}" not in nf and f"m|{k}" not in ad] + \
                 [("s", k) for k in series if k not in s and f"s|{k}" not in nf and f"s|{k}" not in ad]
    # Primero lo más nuevo (más visto en la app)
    pendientes.sort(key=lambda tk: (peliculas if tk[0] == "m" else series)[tk[1]][1], reverse=True)
    lote = pendientes[:MAX_CONSULTAS]

    def resolver(tk):
        t, k = tk
        titulo, anio = (peliculas if t == "m" else series)[k]
        tipo = "movie" if t == "m" else "tv"
        try:
            r = buscar(tipo, titulo, anio, token)
            return tk, armar_ficha(tipo, r, token) if r else ""
        except Exception:  # noqa: BLE001  (se reintenta en la próxima corrida)
            return tk, None

    with ThreadPoolExecutor(max_workers=HILOS) as ex:
        for (t, k), ficha in ex.map(resolver, lote):
            if ficha is None:
                continue
            if ficha:
                (m if t == "m" else s)[k] = ficha
            else:
                nf.add(f"{t}|{k}")
    reintentar_no_encontrados(peliculas, series, m, s, nf, nf2, ad, token)
    completar_fichas(m, s, token)
    # Reaplicar el agrupamiento de plataformas a las fichas guardadas
    for d in (m, s):
        for v in d.values():
            if len(v) > 2:
                v[2] = normalizar_plataforma(v[2])
    # Quitar fichas de títulos que ya no están en el catálogo
    m = {k: v for k, v in m.items() if k in peliculas}
    s = {k: v for k, v in s.items() if k in series}
    print(f"Fichas: {len(lote)} consultas, {len(m)} películas y {len(s)} series, "
          f"{len(pendientes) - len(lote)} pendientes, {len(ad)} adultas fuera del catálogo")
    conteo = {}
    for f in list(m.values()) + list(s.values()):
        conteo[f[2] or "(ninguna)"] = conteo.get(f[2] or "(ninguna)", 0) + 1
    print("Plataformas:", dict(sorted(conteo.items(), key=lambda kv: -kv[1])))
    nuevo = {"version": 1, "m": m, "s": s, "nf": sorted(nf), "nf2": sorted(nf2), "ad": sorted(ad)}
    if {k: anterior.get(k) for k in nuevo if k != "version"} != {k: nuevo[k] for k in nuevo if k != "version"}:
        escribir_json(SALIDA, nuevo)


def main():
    token = os.environ.get("TMDB_TOKEN", "").strip()
    if not token:
        sys.exit("Falta TMDB_TOKEN (configurarlo como secret del repo).")
    recuperar_sin_anio(token)
    generar_fichas(token)


if __name__ == "__main__":
    main()
