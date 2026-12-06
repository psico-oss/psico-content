#!/usr/bin/env python3
"""
Catálogo pre-armado para la app: la Action hace aquí lo que antes hacía cada equipo al arrancar
(parsear canales_psico_v4.txt, agrupar episodios, clasificar género y plataforma, ordenar).

Lo corre la GitHub Action después de generar_fichas.py (que agrega al txt los títulos recuperados
con TMDB). Solo usa la librería estándar. Las listas de palabras viven en scripts/clasificacion.json
(copiadas de MoviesParser.kt y SeriesParser.kt de la app; editarlas acá de ahora en más).

También aplica lo que antes la app bajaba y recorría al abrir (fichas.json y portadas.json):
portada final, plataforma de TMDB, nota, backdrop y deduplicación por id de TMDB.

Salida en catalogo/ (texto plano: GitHub lo sirve comprimido):
  pelis.tsv      título, año, portada, stream, género, id_agregado, plataforma, tmdb_id, nota_x10,
                 plataforma_tmdb, póster_tmdb, backdrop_tmdb
  series.tsv     título, año, portada, género, id_agregado, plataforma, cant_episodios, tmdb_id, nota_x10,
                 plataforma_tmdb, póster_tmdb, backdrop_tmdb
  generos.tsv    como sinopsis.tsv (mismo orden, una línea por título): géneros reales. Va aparte porque
                 la app instalada rechaza filas con columnas de más.
"género" de pelis/series.tsv es la sección de la app (palabras clave: "Estrenos 2026", "Terror"...);
generos.tsv tiene los géneros reales, ids de TMDB separados por coma ("27,53"), para mostrar y filtrar. Si TMDB no tiene
géneros se deduce uno de la sección (Terror -> 27). Las series de terror suman 27 aunque TMDB no lo use
para TV. Los pósters pueden ser una ruta de TMDB ("/x.jpg") o una URL completa (Wikipedia).
Títulos adultos (fichas.json "ad" y ADULTOS de clasificacion.json) no entran al catálogo.
Tampoco entran los streams de servidores caídos (servidores_caidos.txt, un host por línea): para
reactivar un servidor basta con borrar su línea. generar_inicio.py usa la misma lista.
  episodios.tsv  n°_serie, temporada, episodio, nombre, portada, stream
  sinopsis.tsv   una línea por título: primero todas las películas y después todas las series, en el
                 mismo orden que pelis.tsv y series.tsv (vacía = sin sinopsis). Se lee después del Inicio.
plataforma_tmdb va aparte: la app la usa solo si ya tiene esa sección (Platforms.byId).

Cada archivo empieza con dos líneas:
  #PSICO<TAB>1<TAB><cantidad de filas>      (formato y conteo para detectar descargas cortadas)
  #P<TAB>prefijo0<TAB>prefijo1...           (las URLs de stream se escriben "n:resto" = prefijo n + resto)
Episodios: nombre vacío = "E" + episodio con dos dígitos; portada vacía = sin portada,
"=" = la de la serie (la final, con la de TMDB si la hay), otra cosa = URL propia.
"""
import json
import os
import re
import unicodedata

TXT = os.environ.get("PSICO_TXT", "canales_psico_v4.txt")
CLASIF = os.environ.get("PSICO_CLASIF", os.path.join(os.path.dirname(os.path.abspath(__file__)), "clasificacion.json"))
SALIDA = os.environ.get("PSICO_SALIDA_CATALOGO", "catalogo")
FICHAS = os.environ.get("PSICO_SALIDA_FICHAS", "fichas.json")
PORTADAS = os.environ.get("PSICO_PORTADAS", "portadas.json")
TRADUCCIONES = os.environ.get("PSICO_TRADUCCIONES", "traducciones.json")
CAIDOS = os.environ.get("PSICO_CAIDOS", "servidores_caidos.txt")
IMG = "https://image.tmdb.org/t/p"
FORMATO = 2

# Mismas expresiones que la app (Java: \s y \d solo ASCII, "." no cruza saltos de línea)
SERIES_PATTERN = re.compile(r"^(.+?)\s*\((\d{4})\)\s*S\d{2}\s*.+\s*-\s*(S(\d{2})E(\d{2,3}))\s*-?\s*(.*)$", re.ASCII)
STREAM_ID = re.compile(r"/(\d+)\.[A-Za-z0-9]+(?:\?.*)?$", re.ASCII)
NO_ALNUM = re.compile(r"[^A-Z0-9ÁÉÍÓÚÑÜ ]")
ESPACIOS = re.compile(r"[ \t\n\x0b\f\r]+")
ANIO = re.compile(r"\((\d{4})\)", re.ASCII)
ANIO_Y_RESTO = re.compile(r"\(\d{4}\)[^\n\r\u0085  ]*", re.ASCII)


def stream_id(url):
    m = STREAM_ID.search(url.strip())
    if not m:
        return 0
    n = int(m.group(1))
    return n if n < 2 ** 63 else 0


def clave(titulo, anio):
    """Igual que TrendingRepository.key de la app y clave() de generar_fichas.py."""
    t = unicodedata.normalize("NFD", titulo.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", t).strip() + "|" + anio.strip()


def leer_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# Sección por palabras clave -> género de TMDB, para títulos sin géneros de TMDB
SECCION_GENERO = [("TERROR", 27), ("COMEDIA", 35), ("ACCIÓN", 28), ("SCI-FI", 878), ("THRILLER", 53),
                  ("ROMANCE", 18), ("ANIMADAS", 16), ("ANIME", 16), ("WESTERN", 37), ("DOCUMENTAL", 99),
                  ("K-DRAMA", 18), ("NOVELA", 10766), ("NARCOS", 80)]


def generos_finales(generos, seccion, serie):
    ids = [g for g in (generos or "").split(",") if g.strip().isdigit()]
    deducido = next((str(g) for k, g in SECCION_GENERO if k in seccion.upper()), "")
    if not ids and deducido:
        ids = [deducido]
    elif serie and deducido == "27" and "27" not in ids:
        ids.insert(0, "27")  # TMDB no tiene "Terror" para series: lo aporta la clasificación
    return ",".join(ids)


def url_poster(p):
    return p if p.startswith("http") else f"{IMG}/w342{p}"


def aplicar_tmdb(items, fichas, portadas, dedup, adultos=frozenset(), serie=False, traducciones=None):
    """Lo que hacían applyTmdbPosters + applyFichas en MainViewModel, en el mismo orden."""
    vistos = set()
    out = []
    for it in items:
        k = clave(it["t"], it["y"])
        if k in adultos:
            continue
        it["l0"] = it["l"]  # portada original: los episodios que la comparten se escriben como "="
        if k in portadas:
            it["l"] = f"{IMG}/w342{portadas[k]}"
        f = fichas.get(k)
        tmdb, nota, pt, poster, sinopsis, backdrop, generos = \
            (list(f) + [0, 0, "", "", "", "", ""])[:7] if f else (0, 0, "", "", "", "", "")
        if not it["l"] and poster:
            it["l"] = url_poster(poster)
        # Pósters de TMDB del txt viejo vienen en 600x900: con 342 de ancho alcanza para una tarjeta
        it["l"] = it["l"].replace("/t/p/w600_and_h900_bestv2/", "/t/p/w342/")
        tmdb = int(tmdb or 0)
        if dedup and tmdb > 0:
            if tmdb in vistos:
                continue
            vistos.add(tmdb)
        sinopsis = sinopsis or (traducciones or {}).get(k, "")
        it.update(tmdb=tmdb, nota=int(nota or 0), pt=pt or "", pp="" if (poster or "").startswith("http") else (poster or ""), bd=backdrop or "", ov=sinopsis or "",
                  gn=generos_finales(generos, it["sc"] if serie else it["g"], serie))
        if f:
            # Con ficha manda TMDB, aunque no tenga plataforma (sin plataforma = Otros). Las palabras
            # clave quedan solo para títulos que TMDB no encontró. La app usa pt si tiene esa sección.
            it["p"] = ""
        out.append(it)
    return out


class Palabras:
    """Lista de palabras clave que se buscan como palabra completa: "Belle" no cae en "Annabelle"."""
    def __init__(self, words):
        ws = sorted({w for w in words if w.strip()}, key=len, reverse=True)
        self.rx = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(w) for w in ws) + r")(?!\w)", re.IGNORECASE) if ws else None

    def __call__(self, title):
        return bool(self.rx and self.rx.search(title))


def has_ci(title, words):
    return words(title)


# ─── Lectura del txt (igual que ChannelParser.parseText) ────────────────────
def servidores_caidos(path=None):
    """Hosts de servidores_caidos.txt (uno por línea, "#" = comentario). Sin archivo = ninguno."""
    try:
        with open(path or CAIDOS, encoding="utf-8") as f:
            return {l.split("#", 1)[0].strip().lower() for l in f} - {""}
    except FileNotFoundError:
        return set()


def host(url):
    m = re.match(r"^[a-z]+://([^/:?#]+)", url.strip(), re.I)
    return m.group(1).lower() if m else ""


def leer_canales(path):
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    canales = []
    seccion = ""
    caidos = servidores_caidos()
    fuera = 0
    for line in text.split("\n"):
        t = line.strip()
        if not t:
            continue
        if t.startswith("#S "):
            seccion = t[3:].strip()
            continue
        parts = t.split("|")
        if len(parts) >= 3:
            name, logo, stream = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if name and stream:
                if caidos and host(stream) in caidos:
                    fuera += 1
                    continue
                canales.append((name, logo, stream, seccion))
    if caidos:
        print(f"streams de servidores caídos fuera del catálogo: {fuera} ({', '.join(sorted(caidos))})")
    return canales


# ─── Películas (igual que MoviesParser.parseMovies) ─────────────────────────
class Pelis:
    def __init__(self, c):
        up = lambda k: Palabras(c[k])
        self.trending = up("TRENDING_2026")
        self.netflix, self.hbo, self.amazon, self.disney = up("NETFLIX_MOVIES"), up("HBO_MOVIES"), up("AMAZON_MOVIES"), up("DISNEY_MOVIES")
        self.crunchy = up("CRUNCHYROLL_MOVIES")
        self.animadas, self.terror, self.comedia = up("ANIMADAS_MOVIES"), up("TERROR_MOVIES"), up("COMEDIA_MOVIES")
        self.accion, self.scifi, self.thriller = up("ACCION_MOVIES"), up("SCIFI_MOVIES"), up("THRILLER_MOVIES")
        self.romance, self.western, self.docu, self.clasicos = up("ROMANCE_DRAMA_MOVIES"), up("WESTERN_MOVIES"), up("DOCUMENTAL_MOVIES"), up("CLASICOS_MOVIES")

    def genero(self, title, section, year):
        t, s = title.upper(), section.upper()
        y = int(year) if year.isdigit() else 0
        anyw = lambda ws: ws(title)
        if anyw(self.trending) and y >= 2025: return "🎬 PELICULAS - 🔥 ESTRENOS 2026"
        if y >= 2026: return "🎬 PELICULAS - 🔥 ESTRENOS 2026"
        if y == 2025: return "🎬 PELICULAS - ⭐ ESTRENOS 2025"
        if y == 2024: return "🎬 PELICULAS - ⭐ ESTRENOS 2024"
        if y == 2023: return "🎬 PELICULAS - ⭐ ESTRENOS 2023"
        if anyw(self.animadas): return "🎬 PELICULAS - 🎨 ANIMADAS"
        if anyw(self.terror) or "TERROR" in s: return "🎬 PELICULAS - 👻 TERROR"
        if anyw(self.comedia) or "COMEDIA" in s: return "🎬 PELICULAS - 😂 COMEDIA"
        if anyw(self.accion) or "ACCION" in s: return "🎬 PELICULAS - ⚔️ ACCIÓN"
        if anyw(self.scifi) or "CIENCIA" in s: return "🎬 PELICULAS - 🚀 SCI-FI Y FANTASÍA"
        if anyw(self.thriller) or "SUSPENSO" in s: return "🎬 PELICULAS - 🔍 THRILLER"
        if anyw(self.romance) or "ROMANCE" in s or "DRAMA" in s: return "🎬 PELICULAS - 💕 ROMANCE Y DRAMA"
        if anyw(self.western) or "WESTERN" in s: return "🎬 PELICULAS - 🤠 WESTERN"
        if anyw(self.docu): return "🎬 PELICULAS - 🎥 DOCUMENTALES"
        if anyw(self.clasicos): return "🎬 PELICULAS - 🏆 CLÁSICOS"
        if "SAGA" in s: return "🎬 PELICULAS - 📚 SAGAS"
        if "LATINO" in s or "VOD LATINO" in s: return "🎬 PELICULAS - 🌎 LATINOAMÉRICA"
        return "🎬 PELICULAS - 🎬 OTRAS PELÍCULAS"

    def plataforma(self, title, section):
        t, s = title.upper(), section.upper()
        anyw = lambda ws: ws(title)
        if anyw(self.netflix) or "NETFLIX" in s: return "netflix"
        if anyw(self.hbo) or "HBO" in s: return "hbo"
        if anyw(self.amazon) or "AMAZON" in s: return "prime"
        if anyw(self.disney) or "DISNEY" in s: return "disney"
        if "PARAMOUNT" in s: return "paramount"
        if "APPLE" in s: return "apple"
        if anyw(self.crunchy) or "CRUNCHYROLL" in s: return "crunchyroll"
        return ""

    @staticmethod
    def orden(g):
        for k, v in (("2026", 0), ("2025", 1), ("2024", 2), ("2023", 3), ("NETFLIX", 4), ("HBO", 5), ("AMAZON", 6),
                     ("DISNEY", 7), ("CRUNCHYROLL", 8), ("ANIMADA", 9), ("TERROR", 9), ("COMEDIA", 10)):
            if k in g: return v
        if "ACCIÓN" in g or "ACCION" in g: return 11
        for k, v in (("SCI-FI", 12), ("THRILLER", 13), ("ROMANCE", 14), ("WESTERN", 15), ("DOCUMENTAL", 16)):
            if k in g: return v
        if "CLÁSICO" in g or "CLASICO" in g: return 17
        if "SAGA" in g: return 18
        if "LATINOAMÉRICA" in g or "LATINO" in g: return 19
        return 30

    def armar(self, canales):
        vistos = set()
        out = []
        for name, logo, stream, sec in canales:
            if not sec.startswith("🎬"):
                continue
            key = ESPACIOS.sub(" ", NO_ALNUM.sub("", name.upper().strip())).strip()
            if key in vistos:
                continue
            vistos.add(key)
            m = ANIO.search(name)
            year = m.group(1) if m else ""
            title = ANIO_Y_RESTO.sub("", name).strip()
            out.append(dict(t=title or name, y=year, l=logo, s=stream, g=self.genero(title, sec, year),
                            a=stream_id(stream), p=self.plataforma(title, sec)))
        out.sort(key=lambda m: (self.orden(m["g"]), m["t"].lower().encode("utf-16-be")))
        return out


# ─── Series (igual que SeriesParser.groupIntoSeries) ────────────────────────
class Series:
    def __init__(self, c):
        lo = lambda k: Palabras(c[k])
        self.trending = lo("TRENDING_2025_2026")
        self.netflix, self.hbo, self.amazon, self.disney = lo("NETFLIX_TITLES"), lo("HBO_TITLES"), lo("AMAZON_TITLES"), lo("DISNEY_TITLES")
        self.crunchy, self.kdrama, self.anime = lo("CRUNCHYROLL_TITLES"), lo("KDRAMA_TITLES"), lo("ANIME_TITLES")
        self.terror, self.comedia, self.scifi = lo("TERROR_TITLES"), lo("COMEDIA_TITLES"), lo("SCIFI_FANTASY_TITLES")
        self.thriller, self.accion, self.docu = lo("THRILLER_CRIMEN_TITLES"), lo("ACCION_AVENTURA_TITLES"), lo("DOCUMENTAL_TITLES")
        self.romance, self.latam = lo("ROMANTICA_DRAMA_TITLES"), lo("LATAM_TITLES")

    def genero(self, title, sub, year):
        if "NARCOS" in sub or "COLOMBIAN" in sub: return sub
        if "NOVELA" in sub or "TELENOVELA" in sub: return sub
        if "TURCA" in sub: return sub
        if "RETRO" in sub: return sub
        if "REALITY" in sub or "GRAN HERMANO" in sub: return sub
        y = int(year) if year.isdigit() else 0
        if has_ci(title, self.trending) and y >= 2023: return "📺 SERIES - 🔥 TENDENCIA 2025-2026"
        if has_ci(title, self.kdrama) or "DORAMA" in sub: return "📺 SERIES - 🇰🇷 K-DRAMAS"
        if has_ci(title, self.anime): return "📺 SERIES - 🎌 ANIME"
        if has_ci(title, self.terror): return "📺 SERIES - 👻 TERROR"
        if has_ci(title, self.comedia): return "📺 SERIES - 😂 COMEDIA"
        if has_ci(title, self.scifi): return "📺 SERIES - 🚀 SCI-FI Y FANTASÍA"
        if has_ci(title, self.thriller): return "📺 SERIES - 🔍 THRILLER Y CRIMEN"
        if has_ci(title, self.accion): return "📺 SERIES - ⚔️ ACCIÓN Y AVENTURA"
        if has_ci(title, self.docu): return "📺 SERIES - 🎥 DOCUMENTALES"
        if has_ci(title, self.romance): return "📺 SERIES - 💕 ROMANCE Y DRAMA"
        if has_ci(title, self.latam): return "📺 SERIES - 🌎 LATINOAMÉRICA"
        return "📺 SERIES - 🎬 OTRAS SERIES"

    def plataforma(self, title, sub):
        if has_ci(title, self.netflix): return "netflix"
        if has_ci(title, self.hbo): return "hbo"
        if has_ci(title, self.amazon): return "prime"
        if has_ci(title, self.disney): return "disney"
        if "APPLE" in sub: return "apple"
        if "PARAMOUNT" in sub: return "paramount"
        if has_ci(title, self.crunchy) or "CRUNCHYROLL" in sub: return "crunchyroll"
        return ""

    @staticmethod
    def orden(g):
        for k, v in (("TENDENCIA", 0), ("NETFLIX", 1), ("HBO", 2), ("AMAZON", 3), ("DISNEY", 4), ("APPLE", 5),
                     ("PARAMOUNT", 6), ("K-DRAMA", 7), ("CRUNCHYROLL", 8), ("ANIME", 9), ("TERROR", 9),
                     ("COMEDIA", 10), ("SCI-FI", 11), ("THRILLER", 12)):
            if k in g: return v
        if "ACCIÓN" in g or "ACCION" in g: return 13
        if "ROMANCE" in g: return 14
        if "DOCUMENTAL" in g: return 15
        if "LATINOAMÉRICA" in g or "LATAM" in g: return 16
        for k, v in (("NARCOS", 17), ("COLOMBIAN", 18)):
            if k in g: return v
        if "NOVELA" in g or "TELENOVELA" in g: return 19
        if "TURCA" in g: return 20
        if "RETRO" in g: return 21
        if "REALITY" in g or "GRAN HERMANO" in g: return 22
        return 30

    def armar(self, canales):
        grupos, primera_sub = {}, {}
        for ch in canales:
            name, _logo, _stream, sec = ch
            if not sec.startswith("📺"):
                continue
            m = SERIES_PATTERN.fullmatch(name)
            if not m:
                continue
            key = (m.group(1).strip(), m.group(2) or "")
            primera_sub.setdefault(key, sec)
            grupos.setdefault(key, []).append((m, ch))
        out = []
        for (title, year), eps in grupos.items():
            sub = primera_sub.get((title, year), "📺 SERIES - OTROS")
            temporadas, vistos = {}, set()
            for m, (_n, logo, stream, _s) in eps:
                sn = int(m.group(4)) if m.group(4) else 1
                en = int(m.group(5)) if m.group(5) else 0
                if (sn, en) in vistos:
                    continue
                vistos.add((sn, en))
                ep_name = (m.group(6) or "").strip()
                nombre = f"E{m.group(5)} - {ep_name}" if ep_name else f"E{m.group(5)}"
                temporadas.setdefault(sn, []).append(dict(n=nombre, l=logo, s=stream, sn=sn, en=en))
            seasons = [dict(n=n, e=sorted(e, key=lambda x: x["en"])) for n, e in sorted(temporadas.items(), key=lambda kv: kv[0])]
            logo = next((ch[1] for _m, ch in eps if ch[1]), "")
            added = max((stream_id(ch[2]) for _m, ch in eps), default=0)
            out.append(dict(t=title, y=year, l=logo, sc=self.genero(title, sub, year), s=seasons, a=added,
                            p=self.plataforma(title, sub)))
        out.sort(key=lambda s: (self.orden(s["sc"]), s["t"].lower().encode("utf-16-be")))
        return out


# ─── Escritura ──────────────────────────────────────────────────────────────
def limpio(v):
    return str(v).replace("\t", " ").replace("\r", " ").replace("\n", " ")


class Prefijos:
    def __init__(self):
        self.lista, self.idx = [], {}

    def cod(self, url):
        i = url.rfind("/")
        p, resto = url[:i + 1], url[i + 1:]
        if p not in self.idx:
            self.idx[p] = len(self.lista)
            self.lista.append(p)
        return f"{self.idx[p]}:{resto}"


def escribir(path, filas, pref):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"#PSICO\t{FORMATO}\t{len(filas)}\n")
        f.write("#P\t" + "\t".join(pref.lista) + "\n")
        for fila in filas:
            f.write("\t".join(limpio(v) for v in fila) + "\n")
    os.replace(tmp, path)


def main():
    with open(CLASIF, encoding="utf-8") as f:
        clasif = json.load(f)
    canales = leer_canales(TXT)
    pelis = Pelis(clasif["pelis"]).armar(canales)
    series = Series(clasif["series"]).armar(canales)
    if os.environ.get("PSICO_DUMP_JSON"):  # antes de TMDB, para comparar contra los parsers de la app
        with open(os.environ["PSICO_DUMP_JSON"] + "_m.json", "w", encoding="utf-8") as f:
            json.dump(pelis, f, ensure_ascii=False)
        with open(os.environ["PSICO_DUMP_JSON"] + "_s.json", "w", encoding="utf-8") as f:
            json.dump(series, f, ensure_ascii=False)
    fichas, portadas = leer_json(FICHAS), leer_json(PORTADAS)
    ad = set(fichas.get("ad") or [])
    lista = {clave(t, "") for t in clasif.get("ADULTOS") or []}  # títulos sin año: valen para cualquier año
    adultos_m = {x[2:] for x in ad if x.startswith("m|")}
    adultos_s = {x[2:] for x in ad if x.startswith("s|")}
    antes = len(pelis) + len(series)
    pelis = [x for x in pelis if clave(x["t"], "") not in lista]
    series = [x for x in series if clave(x["t"], "") not in lista]
    fuera = antes - len(pelis) - len(series) + \
        sum(1 for x in pelis if clave(x["t"], x["y"]) in adultos_m) + \
        sum(1 for x in series if clave(x["t"], x["y"]) in adultos_s)
    trad = leer_json(TRADUCCIONES)  # sinopsis traducidas del inglés (ver completar_ingles.py)
    pelis = aplicar_tmdb(pelis, fichas.get("m", {}), portadas.get("m", {}), dedup=True, adultos=adultos_m,
                         traducciones=trad.get("m"))
    series = aplicar_tmdb(series, fichas.get("s", {}), portadas.get("s", {}), dedup=False, adultos=adultos_s,
                          serie=True, traducciones=trad.get("s"))
    print(f"adultos fuera del catálogo: {fuera}")
    os.makedirs(SALIDA, exist_ok=True)

    pp = Prefijos()
    filas = [(m["t"], m["y"], m["l"], pp.cod(m["s"]), m["g"], m["a"], m["p"],
              m["tmdb"], m["nota"], m["pt"], m["pp"], m["bd"]) for m in pelis]
    escribir(os.path.join(SALIDA, "pelis.tsv"), filas, pp)

    ps = Prefijos()
    filas_s, filas_e = [], []
    for i, s in enumerate(series):
        n = 0
        for season in s["s"]:
            for e in season["e"]:
                nombre = "" if e["n"] == f"E{e['en']:02d}" else e["n"]
                logo = "" if not e["l"] else ("=" if e["l"] in (s["l"], s["l0"]) else e["l"])
                filas_e.append((i, e["sn"], e["en"], nombre, logo, ps.cod(e["s"])))
                n += 1
        filas_s.append((s["t"], s["y"], s["l"], s["sc"], s["a"], s["p"], n,
                        s["tmdb"], s["nota"], s["pt"], s["pp"], s["bd"]))
    escribir(os.path.join(SALIDA, "series.tsv"), filas_s, Prefijos())
    escribir(os.path.join(SALIDA, "episodios.tsv"), filas_e, ps)
    escribir(os.path.join(SALIDA, "sinopsis.tsv"), [(x["ov"],) for x in pelis + series], Prefijos())
    escribir(os.path.join(SALIDA, "generos.tsv"), [(x["gn"],) for x in pelis + series], Prefijos())
    con_ficha = sum(1 for x in pelis + series if x["tmdb"])
    print(f"fichas aplicadas: {con_ficha}")
    print(f"catálogo: {len(pelis)} películas, {len(series)} series, {len(filas_e)} episodios")


if __name__ == "__main__":
    main()
