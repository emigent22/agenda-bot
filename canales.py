"""Separa los nombres de canales y busca sus logos (carpeta logos/ o Wikipedia)."""
import json
import os
import re
import urllib.parse
import urllib.request

# nombre del canal -> titulo del articulo en es.wikipedia.org (si falta un logo, corregir aca)
CANALES = {
    "ESPN Premium": "ESPN Premium (Argentina)", "ESPN 2": "ESPN 2 (Sur)", "ESPN 3": "ESPN 3",
    "ESPN 4": "ESPN 4", "ESPN 5": "ESPN", "ESPN 6": "ESPN", "ESPN 7": "ESPN", "ESPN": "ESPN",
    "TNT Sports Premium": "TNT Sports (Argentina)", "TNT Sports": "TNT Sports (Argentina)",
    "TyC Sports": "TyC Sports", "Fox Sports 2": "Fox Sports 2", "Fox Sports 3": "Fox Sports 3",
    "Fox Sports": "Fox Sports", "Disney+ Premium": "Disney+", "Disney+": "Disney+",
    "DSports 2": "DSports", "DSports+": "DSports", "DSports": "DSports", "DGO": "DGO",
    "Paramount+": "Paramount+", "Amazon Prime Video": "Prime Video", "Netflix": "Netflix",
    "DAZN": "DAZN", "Fanatiz": "Fanatiz", "TV Pública": "Televisión Pública (Argentina)",
    "DeporTV": "DeporTV", "Telefe": "Telefe", "YouTube": "YouTube", "Apple TV": "Apple TV",
    "HBO Max": "HBO Max", "DSports Fight": "DSports", "UFC Fight Pass": "UFC Fight Pass",
    "DAZN F1": "DAZN", "NBA TV": "NBA TV", "MLS Season Pass": "MLS Season Pass",
}
PATRON = re.compile(
    r"(?<!\w)(" + "|".join(re.escape(n) for n in sorted(CANALES, key=len, reverse=True)) + r")(?![\w+])",
    re.IGNORECASE)
guardados = {}


def separar(texto):
    """'Disney+ Premium ESPN 2' -> ['Disney+ Premium', 'ESPN 2']"""
    texto = re.sub(r"\([^)]*\)", " ", texto)  # quita (610/1610), (Ver en vivo), etc.
    partes, fin = [], 0
    for m in PATRON.finditer(texto):
        partes += [texto[fin:m.start()], m.group()]
        fin = m.end()
    partes.append(texto[fin:])
    limpias = []
    for parte in (p.strip(" |,-") for p in partes):
        if parte and parte.lower() not in [x.lower() for x in limpias]:
            limpias.append(parte)
    return limpias


def archivo_propio(nombre):
    """logos/espn_2.png tiene prioridad sobre Wikipedia."""
    base = re.sub(r"\W+", "_", nombre.lower().replace("+", " plus")).strip("_")
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logos", base + ".png")
    return ruta if os.path.exists(ruta) else None


def url_wikipedia(nombre):
    titulo = next((t for n, t in CANALES.items() if n.lower() == nombre.lower()), None)
    if not titulo:
        return None
    if titulo not in guardados:
        consulta = urllib.parse.urlencode({
            "action": "query", "format": "json", "formatversion": 2, "redirects": 1,
            "prop": "pageimages", "piprop": "thumbnail", "pithumbsize": 400,
            "pilicense": "any", "titles": titulo})
        pedido = urllib.request.Request(
            "https://es.wikipedia.org/w/api.php?" + consulta,
            headers={"User-Agent": "agenda-bot/1.0 (bot personal de Telegram)"})
        try:
            with urllib.request.urlopen(pedido, timeout=15) as r:
                pagina = json.load(r)["query"]["pages"][0]
            guardados[titulo] = pagina.get("thumbnail", {}).get("source")
        except Exception as error:
            print("No pude consultar Wikipedia:", titulo, type(error).__name__, flush=True)
            return None
    return guardados[titulo]
