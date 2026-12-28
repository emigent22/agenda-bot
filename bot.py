"""Bot de Telegram: responde /agenda (hoy) y /manana con la agenda deportiva.
Genera flyers 9:16 para estado de WhatsApp usando Cloudflare Workers AI
para el fondo y los escudos de los equipos, y Pillow para el texto exacto en castellano
(con respaldo local en flyer.py).
"""
import base64
import hashlib
import io
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageDraw, ImageFilter, ImageFont

import flyer
from canales import separar

PAGINA = "https://www.futbolenvivoargentina.com/deporte"
COMANDOS = {"/agenda": 0, "/manana": 1}  # dias a partir de hoy
ARGENTINA = timezone(timedelta(hours=-3))

CF_DEFAULT_MODEL = "@cf/black-forest-labs/flux-1-schnell"
ANCHO_WA = 768
ALTO_WA = 1365  # 9:16 vertical para estados de WhatsApp

# Competencias que se muestran (en minusculas y sin acentos)
COMPETENCIAS = [
    "primera nacional", "primera b", "copa libertadores", "copa sudamericana",
    "copa argentina", "la liga ea sports", "premier league", "ligue 1",
    "champions league", "mundial de clubes", "nba", "ufc", "mls", "boxeo",
]
# Torneos con nombre parecido que no se quieren
EXCLUIR = (
    r"\b(afc|caf|concacaf|ofc) champions|champions league (femenina|elite|asia)|"
    r"premier league (rusa|de |ucrania|escocia|egipto)|ligue 1 (de |argel|tunez)|nba g league"
)


def sin_acentos(texto):
    texto = unicodedata.normalize("NFD", texto.lower())
    return "".join(c for c in texto if unicodedata.category(c) != "Mn")


def interesa(fila):
    fila = sin_acentos(fila)
    if re.search(EXCLUIR, fila):
        return False
    return any(re.search(rf"\b{re.escape(c)}\b", fila) for c in COMPETENCIAS)


ultimas = {}  # por chat: eventos de la ultima lista enviada


class LectorTablas(HTMLParser):
    """Convierte cada fila de las tablas de la pagina en una linea de texto."""

    def __init__(self):
        super().__init__()
        self.filas, self.celdas, self.texto = [], [], []
        self.en_fila = False
        self.ignorar = 0
        self.fecha = None
        self.imagenes = []
        self.detalle = {}
        self.actual = []
        self.logos = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self.ignorar += 1
        elif tag == "tr":
            self._cerrar_fila()
            self.en_fila = True
        elif tag in ("td", "th"):
            self._cerrar_celda()
        elif tag == "img":
            nombre = (a.get("alt") or a.get("title") or "").strip()
            origen = a.get("data-src") or a.get("src") or ""
            if origen.startswith("data:"):
                origen = ""
            if nombre and origen:
                self.logos.setdefault(nombre.lower(), origen)
            if self.en_fila and origen:
                self.imagenes.append(origen)
            if self.en_fila and nombre:
                self.texto.append(" " + nombre + " ")
        elif tag in ("li", "br", "div", "p") and self.en_fila:
            self.texto.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.ignorar = max(0, self.ignorar - 1)
        elif tag in ("td", "th"):
            self._cerrar_celda()
        elif tag in ("tr", "table"):
            self._cerrar_fila()

    def handle_data(self, data):
        if self.ignorar:
            return
        fecha = re.search(r"\b\d{1,2}/\d{1,2}/\d{4}\b", data)
        if fecha:
            self.fecha = datetime.strptime(fecha.group(), "%d/%m/%Y").date()
        if self.en_fila:
            self.texto.append(data)

    def _cerrar_celda(self):
        partes = []
        for palabra in "".join(self.texto).split():
            if not partes or partes[-1] != palabra:
                partes.append(palabra)
        mitad = len(partes) // 2
        if mitad and partes[:mitad] == partes[mitad:]:
            partes = partes[:mitad]
        if partes:
            self.celdas.append(" ".join(partes))
            self.actual.append((" ".join(partes), self.imagenes))
        self.texto, self.imagenes = [], []

    def _cerrar_fila(self):
        self._cerrar_celda()
        if self.celdas:
            fila = (self.fecha, " | ".join(self.celdas))
            self.filas.append(fila)
            self.detalle[fila] = self.actual
        self.celdas, self.actual, self.en_fila = [], [], False


def leer_pagina(html):
    lector = LectorTablas()
    lector.feed(html)
    lector.close()
    lector._cerrar_fila()
    return lector


def leer_filas(html):
    return leer_pagina(html).filas


def armar_mensajes(filas, limite=3800):
    mensajes, actual = [], ""
    for fila in filas:
        fila = fila[:limite]
        if actual and len(actual) + len(fila) + 2 > limite:
            mensajes.append(actual)
            actual = ""
        actual += fila + "\n\n"
    if actual:
        mensajes.append(actual)
    return mensajes


def mostrar(linea):
    partes = linea.split(" | ")
    if len(partes) >= 5 and re.match(r"\d+\. ", linea):
        partes[4:] = separar(" ".join(partes[4:]))
    return " | ".join(partes)


def filtrar(filas, dia):
    del_dia = [texto for fecha, texto in filas if fecha == dia]
    if not del_dia:
        return [f"No encontré la agenda del {dia:%d/%m} en la página."]
    elegidas = [texto for texto in del_dia if interesa(texto)]
    if not elegidas:
        return [f"El {dia:%d/%m} no hay eventos de tus competencias."]
    numeradas = [f"{n}. {texto}" for n, texto in enumerate(elegidas, 1)]
    return [f"AGENDA DEL {dia:%d/%m}"] + numeradas + ["Mandame el número del evento para el flyer."]


def obtener_agenda(chat_id, dias):
    pedido = urllib.request.Request(PAGINA, headers={"User-Agent": "agenda-bot/1.0"})
    for intento in range(1, 4):
        try:
            with urllib.request.urlopen(pedido, timeout=60) as r:
                html = r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")
            break
        except OSError as error:
            print(f"Intento {intento} fallido:", error, flush=True)
            if intento == 3 or getattr(error, "code", None) in (403, 429):
                raise
            time.sleep(5)
    dia = datetime.now(ARGENTINA).date() + timedelta(days=dias)
    lector = leer_pagina(html)
    lineas = filtrar(lector.filas, dia)
    eventos = []
    if len(lineas) > 2:
        for linea in lineas[1:-1]:
            if ". " in linea:
                texto = linea.split(". ", 1)[1]
                eventos.append((linea, texto, lector.detalle.get((dia, texto), []), lector.logos, dia))
    ultimas[chat_id] = eventos
    return armar_mensajes([mostrar(l) for l in lineas])


def generar_imagen_cloudflare(prompt, steps=6, width=ANCHO_WA, height=ALTO_WA):
    """Genera una imagen en Cloudflare Workers AI y devuelve los bytes."""
    account_id = os.environ.get("CF_ACCOUNT_ID", "").strip()
    api_token = os.environ.get("CF_API_TOKEN", "").strip()
    model = os.environ.get("CF_IMAGE_MODEL", CF_DEFAULT_MODEL).strip()

    if not account_id or not api_token:
        raise RuntimeError("Faltan CF_ACCOUNT_ID o CF_API_TOKEN en las variables de entorno")

    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
    payload = json.dumps({
        "prompt": prompt,
        "steps": max(1, min(int(steps), 8)),
        "width": width,
        "height": height,
    }).encode("utf-8")

    pedido = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(pedido, timeout=120) as r:
            content_type = (r.headers.get("Content-Type") or "").lower()
            raw = r.read()
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"Cloudflare HTTP {e.code}: {detalle[:300]}") from e

    if "application/json" in content_type:
        data = json.loads(raw.decode("utf-8", "replace"))
        if not data.get("success", True):
            raise RuntimeError(f"Cloudflare AI error: {data.get('errors')}")
        result = data.get("result") or {}
        b64_img = result.get("image")
        if not b64_img:
            raise RuntimeError("La respuesta JSON de Cloudflare no trajo 'result.image'")
        return base64.b64decode(b64_img)

    return raw


def generar_escudo_cloudflare(nombre_equipo, deporte="sports", tam=190):
    """Genera un escudo deportivo con Cloudflare Workers AI y lo recorta en circulo."""
    prompt = (
        f"Vector sports team crest logo emblem for {nombre_equipo} {deporte}, "
        "bold clean flat design, centered on solid dark navy background, "
        "vibrant colors, sharp edges, no watermark"
    )
    raw = generar_imagen_cloudflare(prompt, steps=4, width=512, height=512)
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    img = img.resize((tam, tam), Image.Resampling.LANCZOS)

    # Mascara circular con borde suave para integrarlo limpio sobre el fondo
    mask = Image.new("L", (tam, tam), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.ellipse((4, 4, tam - 4, tam - 4), fill=255)

    salida = Image.new("RGBA", (tam, tam), (0, 0, 0, 0))
    salida.paste(img, (0, 0), mask)
    sdraw = ImageDraw.Draw(salida)
    sdraw.ellipse((4, 4, tam - 4, tam - 4), outline=(255, 255, 255, 220), width=4)
    return salida


def _tema_deporte(texto):
    t = sin_acentos(texto)
    if "nba" in t or "basquet" in t:
        return {
            "badge": "NBA",
            "deporte": "basketball",
            "escena": "basketball arena at night, glowing hardwood court, blue and red spotlights",
            "acento_a": (23, 115, 255, 255),
            "acento_b": (255, 56, 76, 255),
            "oro": (255, 214, 56, 255),
        }
    if "ufc" in t or "boxeo" in t:
        return {
            "badge": "COMBATE",
            "deporte": "boxing mma",
            "escena": "boxing and mma arena at night, dramatic spotlights, atmospheric haze",
            "acento_a": (220, 38, 38, 255),
            "acento_b": (245, 158, 11, 255),
            "oro": (255, 214, 56, 255),
        }
    return {
        "badge": "EN VIVO",
        "deporte": "football soccer",
        "escena": "football stadium at night, bright floodlights, glowing green pitch",
        "acento_a": (16, 185, 129, 255),
        "acento_b": (59, 130, 246, 255),
        "oro": (255, 214, 56, 255),
    }


def _cargar_fuente(tamano, negrita=False):
    rutas = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ]
        if negrita
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "C:/Windows/Fonts/arial.ttf",
        ]
    )
    for ruta in rutas:
        if os.path.exists(ruta):
            return ImageFont.truetype(ruta, tamano)
    return ImageFont.load_default()


def _ajustar_fuente(draw, texto, tam_max, tam_min, ancho_max, negrita=True):
    for tam in range(tam_max, tam_min - 1, -2):
        fuente = _cargar_fuente(tam, negrita=negrita)
        bbox = draw.textbbox((0, 0), texto, font=fuente)
        if (bbox[2] - bbox[0]) <= ancho_max:
            return fuente
    return _cargar_fuente(tam_min, negrita=negrita)


def _capsula_inclinada(canvas, bbox, fill_rgba, border_a, border_b, skew=26, width=5):
    x0, y0, x1, y1 = bbox
    w, h = canvas.size
    capa = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(capa)

    pts = [
        (x0 + skew, y0),
        (x1 + skew, y0),
        (x1 - skew, y1),
        (x0 - skew, y1),
    ]
    draw.polygon(pts, fill=fill_rgba)
    draw.line([pts[0], pts[1]], fill=border_a, width=width)
    draw.line([pts[1], pts[2]], fill=border_b, width=width)
    draw.line([pts[2], pts[3]], fill=border_b, width=width)
    draw.line([pts[3], pts[0]], fill=border_a, width=width)

    glow = capa.filter(ImageFilter.GaussianBlur(radius=6))
    canvas.alpha_composite(glow)
    canvas.alpha_composite(capa)


def _escudo_iniciales(nombre, color_fondo, color_borde, tam=190):
    """Respaldo con iniciales si falla la generacion del escudo en Cloudflare."""
    img = Image.new("RGBA", (tam, tam), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = 8
    pts = [
        (tam // 2, pad),
        (tam - pad, int(tam * 0.22)),
        (int(tam * 0.86), int(tam * 0.72)),
        (tam // 2, tam - pad),
        (int(tam * 0.14), int(tam * 0.72)),
        (pad, int(tam * 0.22)),
    ]
    draw.polygon(pts, fill=color_fondo, outline=color_borde)
    palabras = [p for p in re.sub(r"[^A-Za-zÁÉÍÓÚÑáéíóúñ0-9 ]", "", nombre).split() if p]
    if len(palabras) >= 2:
        sigla = (palabras[0][0] + palabras[-1][0]).upper()
    elif palabras:
        sigla = palabras[0][:3].upper()
    else:
        sigla = "VS"
    fuente = _cargar_fuente(int(tam * 0.34), negrita=True)
    bbox = draw.textbbox((0, 0), sigla, font=fuente)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(((tam - tw) / 2, (tam - th) / 2 - 4), sigla, font=fuente, fill=(255, 255, 255, 255))
    return img


def componer_flyer_whatsapp(fondo_bytes, texto_evento, dia):
    """Compone un flyer vertical 9:16 para estado de WhatsApp con escudos de Cloudflare."""
    tema = _tema_deporte(texto_evento)
    base = Image.open(io.BytesIO(fondo_bytes)).convert("RGBA")
    base = base.resize((ANCHO_WA, ALTO_WA), Image.Resampling.LANCZOS)

    grad = Image.new("RGBA", (ANCHO_WA, ALTO_WA), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grad)
    for y in range(ALTO_WA):
        if y < 260:
            alpha = int(155 * (1 - y / 260))
        elif y > ALTO_WA - 340:
            alpha = int(185 * ((y - (ALTO_WA - 340)) / 340))
        else:
            alpha = 65
        gdraw.line([(0, y), (ANCHO_WA, y)], fill=(6, 10, 20, alpha))
    lienzo = Image.alpha_composite(base, grad)
    draw = ImageDraw.Draw(lienzo)

    partes = [p.strip() for p in texto_evento.split(" | ") if p.strip()]
    hora = partes[0] if len(partes) > 0 else ""
    competencia = partes[1] if len(partes) > 1 else ""
    local = partes[2] if len(partes) > 2 else texto_evento
    visitante = partes[3] if len(partes) > 3 else ""
    canales = " | ".join(partes[4:]) if len(partes) > 4 else "EN VIVO"

    # 1) Encabezado superior: badge + competencia
    f_badge = _ajustar_fuente(draw, tema["badge"], 78, 44, 340, negrita=True)
    b_bbox = draw.textbbox((0, 0), tema["badge"], font=f_badge)
    bx = (ANCHO_WA - (b_bbox[2] - b_bbox[0])) // 2
    draw.text((bx + 3, 68), tema["badge"], font=f_badge, fill=(0, 0, 0, 210))
    draw.text((bx, 64), tema["badge"], font=f_badge, fill=(255, 255, 255, 255))

    if competencia:
        f_comp = _ajustar_fuente(draw, competencia.upper(), 28, 18, ANCHO_WA - 90, negrita=True)
        c_bbox = draw.textbbox((0, 0), competencia.upper(), font=f_comp)
        cx = (ANCHO_WA - (c_bbox[2] - c_bbox[0])) // 2
        draw.text((cx, 158), competencia.upper(), font=f_comp, fill=(225, 236, 255, 240))

    # 2) Cápsula de fecha y hora
    fecha_hora = f"{dia:%d/%m} - {hora} hs".strip(" -") if hora else f"{dia:%d/%m}"
    _capsula_inclinada(
        lienzo,
        (68, 218, ANCHO_WA - 68, 308),
        (12, 18, 34, 225),
        tema["acento_b"],
        tema["acento_a"],
        skew=24,
        width=5,
    )
    draw = ImageDraw.Draw(lienzo)
    f_fh = _ajustar_fuente(draw, fecha_hora, 50, 30, ANCHO_WA - 190, negrita=True)
    fh_bbox = draw.textbbox((0, 0), fecha_hora, font=f_fh)
    fhx = (ANCHO_WA - (fh_bbox[2] - fh_bbox[0])) // 2
    fhy = 218 + (90 - (fh_bbox[3] - fh_bbox[1])) // 2 - 3
    draw.text((fhx, fhy), fecha_hora, font=f_fh, fill=tema["oro"])

    # 3) Duelo central: escudos generados por Cloudflare Workers AI (con fallback a iniciales)
    try:
        esc_local = generar_escudo_cloudflare(local, deporte=tema["deporte"], tam=190)
    except Exception as err:
        print("Escudo local CF falló, uso iniciales:", err, flush=True)
        esc_local = _escudo_iniciales(local, (18, 28, 52, 235), tema["acento_a"], tam=190)
    lienzo.alpha_composite(esc_local, (84, 385))

    if visitante:
        try:
            esc_vis = generar_escudo_cloudflare(visitante, deporte=tema["deporte"], tam=190)
        except Exception as err:
            print("Escudo visitante CF falló, uso iniciales:", err, flush=True)
            esc_vis = _escudo_iniciales(visitante, (48, 18, 28, 235), tema["acento_b"], tam=190)
        lienzo.alpha_composite(esc_vis, (ANCHO_WA - 84 - 190, 385))

    f_vs = _cargar_fuente(76, negrita=True)
    vs_bbox = draw.textbbox((0, 0), "VS", font=f_vs)
    vsx = (ANCHO_WA - (vs_bbox[2] - vs_bbox[0])) // 2
    vsy = 442
    draw.text((vsx + 3, vsy + 4), "VS", font=f_vs, fill=(0, 0, 0, 220))
    draw.text((vsx, vsy), "VS", font=f_vs, fill=tema["oro"])

    # Placa equipo local
    _capsula_inclinada(
        lienzo,
        (36, 610, ANCHO_WA // 2 - 14, 725),
        (10, 16, 32, 235),
        tema["acento_a"],
        tema["acento_a"],
        skew=18,
        width=4,
    )
    draw = ImageDraw.Draw(lienzo)
    f_eq_l = _ajustar_fuente(draw, local, 34, 20, (ANCHO_WA // 2 - 75), negrita=True)
    el_bbox = draw.textbbox((0, 0), local, font=f_eq_l)
    el_x = 36 + ((ANCHO_WA // 2 - 50) - (el_bbox[2] - el_bbox[0])) // 2
    el_y = 610 + (115 - (el_bbox[3] - el_bbox[1])) // 2 - 2
    draw.text((el_x, el_y), local, font=f_eq_l, fill=(255, 255, 255, 255))

    # Placa equipo visitante
    if visitante:
        _capsula_inclinada(
            lienzo,
            (ANCHO_WA // 2 + 14, 610, ANCHO_WA - 36, 725),
            (10, 16, 32, 235),
            tema["acento_b"],
            tema["acento_b"],
            skew=18,
            width=4,
        )
        draw = ImageDraw.Draw(lienzo)
        f_eq_v = _ajustar_fuente(draw, visitante, 34, 20, (ANCHO_WA // 2 - 75), negrita=True)
        ev_bbox = draw.textbbox((0, 0), visitante, font=f_eq_v)
        ev_x = (ANCHO_WA // 2 + 14) + ((ANCHO_WA // 2 - 50) - (ev_bbox[2] - ev_bbox[0])) // 2
        ev_y = 610 + (115 - (ev_bbox[3] - ev_bbox[1])) // 2 - 2
        draw.text((ev_x, ev_y), visitante, font=f_eq_v, fill=(255, 255, 255, 255))

    # 4) Cierre inferior: DÓNDE VERLO + canal
    _capsula_inclinada(
        lienzo,
        (146, 975, ANCHO_WA - 146, 1045),
        (145, 20, 35, 235),
        tema["oro"],
        tema["acento_b"],
        skew=18,
        width=3,
    )
    draw = ImageDraw.Draw(lienzo)
    donde = "DÓNDE VERLO"
    f_donde = _ajustar_fuente(draw, donde, 34, 22, ANCHO_WA - 330, negrita=True)
    d_bbox = draw.textbbox((0, 0), donde, font=f_donde)
    draw.text(
        ((ANCHO_WA - (d_bbox[2] - d_bbox[0])) // 2, 975 + (70 - (d_bbox[3] - d_bbox[1])) // 2 - 2),
        donde,
        font=f_donde,
        fill=(255, 255, 255, 255),
    )

    _capsula_inclinada(
        lienzo,
        (68, 1068, ANCHO_WA - 68, 1172),
        (10, 18, 38, 240),
        tema["acento_a"],
        tema["acento_b"],
        skew=22,
        width=5,
    )
    draw = ImageDraw.Draw(lienzo)
    f_canal = _ajustar_fuente(draw, canales, 44, 24, ANCHO_WA - 190, negrita=True)
    cn_bbox = draw.textbbox((0, 0), canales, font=f_canal)
    draw.text(
        ((ANCHO_WA - (cn_bbox[2] - cn_bbox[0])) // 2, 1068 + (104 - (cn_bbox[3] - cn_bbox[1])) // 2 - 2),
        canales,
        font=f_canal,
        fill=(255, 255, 255, 255),
    )

    salida = io.BytesIO()
    lienzo.convert("RGB").save(salida, format="PNG", optimize=True)
    return salida.getvalue()


def elegir(chat_id, numero):
    eventos = ultimas.get(chat_id)
    if not eventos:
        telegram("sendMessage", chat_id=chat_id, text="Primero pedime la lista con /agenda o /manana.")
        return
    if not 1 <= numero <= len(eventos):
        telegram("sendMessage", chat_id=chat_id, text=f"Elegí un número del 1 al {len(eventos)}.")
        return

    linea, texto, celdas, logos, dia = eventos[numero - 1]
    telegram("sendMessage", chat_id=chat_id, text="Armando el flyer:\n" + mostrar(linea))

    # 1) Fondo 9:16 + escudos en Cloudflare Workers AI + texto exacto en castellano con Pillow
    try:
        tema = _tema_deporte(texto)
        prompt = (
            f"Vertical 9:16 sports broadcast background, {tema['escena']}, "
            "dramatic lighting, high contrast, open center space, "
            "no text, no letters, no numbers, no logos, no watermarks"
        )
        fondo_cf = generar_imagen_cloudflare(prompt, steps=6, width=ANCHO_WA, height=ALTO_WA)
        png_wa = componer_flyer_whatsapp(fondo_cf, texto, dia)
        enviar_imagen(chat_id, png_wa, filename="flyer_whatsapp.png")
        return
    except Exception as error:
        print("Cloudflare/Pillow falló, uso flyer local:", type(error).__name__, error, flush=True)

    # 2) Respaldo local con flyer.py
    try:
        png = flyer.crear(sin_acentos(texto), celdas, logos, f"{dia:%d/%m}", PAGINA)
        enviar_imagen(chat_id, png, filename="flyer.png")
    except Exception as error:
        print("Error al armar el flyer local:", type(error).__name__, error, flush=True)
        telegram("sendMessage", chat_id=chat_id, text="No pude armar el flyer. Revisá los registros de Render.")


def enviar_imagen(chat_id, img_bytes, filename="flyer.png"):
    """Se manda como documento para que Telegram no le baje la calidad."""
    corte = "----flyer" + clave()[:16]
    cuerpo = (
        f"--{corte}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n"
        f"--{corte}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{filename}\"\r\n"
        "Content-Type: image/png\r\n\r\n"
    ).encode() + img_bytes + f"\r\n--{corte}--\r\n".encode()
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/sendDocument"
    pedido = urllib.request.Request(
        url, cuerpo, {"Content-Type": f"multipart/form-data; boundary={corte}"}
    )
    with urllib.request.urlopen(pedido, timeout=60) as r:
        r.read()


def telegram(metodo, **datos):
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/{metodo}"
    pedido = urllib.request.Request(
        url, json.dumps(datos).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(pedido, timeout=30) as r:
        return json.load(r)


def clave():
    return hashlib.sha256(os.environ["TELEGRAM_TOKEN"].encode()).hexdigest()


def responder(chat_id, texto):
    try:
        partes = texto.split()
        if len(partes) == 1 and re.fullmatch(r"[0-9]{1,4}", partes[0]):
            elegir(chat_id, int(partes[0]))
            return
        comando = sin_acentos(partes[0].split("@")[0]) if partes else ""
        if comando not in COMANDOS:
            telegram("sendMessage", chat_id=chat_id, text="Mandame /agenda (hoy) o /manana")
            return
        try:
            mensajes = obtener_agenda(chat_id, COMANDOS[comando])
        except Exception as error:
            print("Error al leer la pagina:", error, flush=True)
            mensajes = [f"No pude leer la página: {error}"]
        for mensaje in mensajes:
            telegram("sendMessage", chat_id=chat_id, text=mensaje)
    except Exception as error:
        print("Error al responder:", type(error).__name__, flush=True)


class Servidor(BaseHTTPRequestHandler):
    def do_GET(self):
        self._ok()

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != clave():
            self.send_response(403)
            self.end_headers()
            return
        cuerpo = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._ok()
        mensaje = json.loads(cuerpo).get("message") or {}
        if mensaje.get("text"):
            threading.Thread(
                target=responder, args=(mensaje["chat"]["id"], mensaje["text"])
            ).start()

    def _ok(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")


if __name__ == "__main__":
    servidor = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Servidor)
    telegram("setWebhook", url=os.environ["RENDER_EXTERNAL_URL"], secret_token=clave())
    print("Bot funcionando (Cloudflare 9:16 + escudos CF + composicion WhatsApp)", flush=True)
    servidor.serve_forever()
