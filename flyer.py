"""Arma el flyer: fondo del torneo + escudos + canales."""
import io
import os
import re
import urllib.parse
import urllib.request

from PIL import Image, ImageDraw, ImageFont

CARPETA = os.path.dirname(os.path.abspath(__file__))
FONDOS = [  # (palabra que identifica al torneo, archivo). El orden importa.
    ("primera nacional", "primera_nacional"), ("primera b", "primera_b"),
    ("libertadores", "libertadores"), ("sudamericana", "sudamericana"),
    ("copa argentina", "copa_argentina"), ("la liga ea", "laliga"),
    ("premier league", "premier"), ("ligue 1", "ligue1"),
    ("champions league", "champions"), ("mundial de clubes", "mundial_clubes"),
    ("nba", "nba"), ("ufc", "ufc"), ("mls", "mls"), ("boxeo", "boxeo"),
]


def fuente(tam):
    return ImageFont.truetype(os.path.join(CARPETA, "fuente.ttf"), tam)


def escribir(d, x, y, texto, tam, ancho):
    while tam > 22 and fuente(tam).getlength(texto) > ancho:
        tam -= 2
    d.text((x, y), texto, font=fuente(tam), fill="white", anchor="mm")


def bajar(url, base):
    try:
        url = urllib.parse.urljoin(base, url)
        if not url.startswith("https://"):
            return None
        pedido = urllib.request.Request(url, headers={"User-Agent": "agenda-bot/1.0"})
        with urllib.request.urlopen(pedido, timeout=15) as r:
            return Image.open(io.BytesIO(r.read())).convert("RGBA")
    except Exception as error:
        print("No pude bajar una imagen:", url, type(error).__name__, flush=True)
        return None


def pegar(flyer, imagen, x, y, ancho, alto):
    escala = min(ancho / imagen.width, alto / imagen.height)
    imagen = imagen.resize((max(1, round(imagen.width * escala)), max(1, round(imagen.height * escala))))
    flyer.alpha_composite(imagen, (x - imagen.width // 2, y - imagen.height // 2))


def crear(fila_normalizada, celdas, logos, fecha, base):
    """celdas: lista de (texto, [imagenes]) en orden: hora, torneo, local, visitante, canales."""
    archivo = next(a for palabra, a in FONDOS
                   if re.search(rf"\b{palabra}\b", fila_normalizada))
    flyer = Image.open(os.path.join(CARPETA, "fondos", archivo + ".png")).convert("RGBA")
    d = ImageDraw.Draw(flyer)
    escribir(d, 540, 470, f"{fecha}  -  {celdas[0][0]} hs", 56, 960)

    if len(celdas) >= 5:
        for (nombre, imagenes), x in ((celdas[2], 270), (celdas[3], 810)):
            escudo = bajar(imagenes[-1], base) if imagenes else None
            if escudo:
                pegar(flyer, escudo, x, 850, 340, 340)
            escribir(d, x, 1100, nombre, 46, 440)
        escribir(d, 540, 850, "VS", 80, 160)
        canales = celdas[4:]
    else:  # eventos sin dos equipos (por ejemplo, una velada)
        for i, (texto, _) in enumerate(celdas[2:]):
            escribir(d, 540, 850 + i * 90, texto, 60, 960)
        canales = []

    if canales:
        texto = " ".join(t for t, _ in canales)
        imagenes = [u for _, urls in canales for u in urls]
        imagenes += [u for nombre, u in logos.items() if nombre in texto.lower() and u not in imagenes]
        escribir(d, 540, 1400, "DÓNDE VERLO", 40, 960)
        bajadas = [im for im in (bajar(u, base) for u in imagenes[:4]) if im]
        for i, logo in enumerate(bajadas):
            x = 540 + round((i - (len(bajadas) - 1) / 2) * 250)
            d.rounded_rectangle((x - 115, 1460, x + 115, 1600), 20, fill="white")
            pegar(flyer, logo, x, 1530, 200, 110)
        escribir(d, 540, 1680, texto, 42, 960)

    salida = io.BytesIO()
    flyer.convert("RGB").save(salida, "PNG")
    return salida.getvalue()
