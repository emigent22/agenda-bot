"""Bot de Telegram: responde /agenda (hoy) y /manana con la agenda deportiva.
Usa Playwright con state.json de ChatGPT para generar flyers 9:16 de WhatsApp
(con respaldo local en flyer.py).
"""
import base64
import hashlib
import json
import os
import re
import threading
import time
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

import flyer
from canales import separar

PAGINA = "https://www.futbolenvivoargentina.com/deporte"
COMANDOS = {"/agenda": 0, "/manana": 1}  # dias a partir de hoy
ARGENTINA = timezone(timedelta(hours=-3))

CHATGPT_URL = os.environ.get("CHATGPT_URL", "https://chatgpt.com/")
STORAGE_STATE_PATH = os.environ.get("PLAYWRIGHT_STORAGE_STATE", "/app/state.json")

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

_playwright_lock = threading.Lock()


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


def _resolver_storage_state():
    """Carga state.json desde ruta configurada o desde variable base64."""
    if os.path.exists(STORAGE_STATE_PATH):
        return STORAGE_STATE_PATH
    b64 = os.environ.get("CHATGPT_STATE_B64", "").strip()
    if b64:
        destino = "/tmp/chatgpt_state.json"
        with open(destino, "wb") as f:
            f.write(base64.b64decode(b64))
        return destino
    raise RuntimeError(f"No se encontro state.json en {STORAGE_STATE_PATH} ni CHATGPT_STATE_B64")


def _armar_prompt_whatsapp(texto_evento, dia):
    partes = [p.strip() for p in texto_evento.split(" | ") if p.strip()]
    hora = partes[0] if len(partes) > 0 else ""
    competencia = partes[1] if len(partes) > 1 else ""
    local = partes[2] if len(partes) > 2 else texto_evento
    visitante = partes[3] if len(partes) > 3 else ""
    canales = " | ".join(partes[4:]) if len(partes) > 4 else "EN VIVO"
    duelo = f"{local} VS {visitante}" if visitante else local
    return (
        "Genera una imagen vertical 9:16 para estado de WhatsApp, en castellano exacto, "
        "estética deportiva de transmisión con cápsulas inclinadas y bordes neón, "
        "escudos oficiales reconocibles y sin erratas: "
        f"Fecha y hora: {dia:%d/%m} - {hora} hs. "
        f"Competencia: {competencia}. "
        f"Duelo: {duelo}. "
        f"Dónde verlo: {canales}."
    )


def _extraer_bytes_imagen_desde_pagina(page):
    """Intenta obtener una imagen generada en el ultimo mensaje del chat."""
    imgs = page.locator("main img")
    total = imgs.count()
    for i in range(total - 1, -1, -1):
        img = imgs.nth(i)
        src = (img.get_attribute("src") or "").strip()
        if not src:
            continue
        if src.startswith("data:image/"):
            _, b64 = src.split(",", 1)
            return base64.b64decode(b64)
        if src.startswith("http"):
            try:
                req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = r.read()
                if len(data) > 5000:
                    return data
            except Exception:
                continue
    return None


def generar_flyer_chatgpt_playwright(texto_evento, dia, timeout_seg=120):
    """Abre ChatGPT con state.json vía Playwright y solicita el flyer 9:16."""
    state_path = _resolver_storage_state()
    prompt = _armar_prompt_whatsapp(texto_evento, dia)

    with _playwright_lock:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            try:
                context = browser.new_context(
                    storage_state=state_path,
                    viewport={"width": 1280, "height": 900},
                )
                page = context.new_page()
                page.set_default_timeout(30000)
                page.goto(CHATGPT_URL, wait_until="domcontentloaded")

                # Verificar que la sesion no haya caido a login
                if "auth/login" in page.url or page.locator("input[type='password']").count() > 0:
                    raise RuntimeError("La sesion de state.json vencio o requiere login")

                composer = page.locator("#prompt-textarea, textarea[data-id], div[contenteditable='true']").first
                composer.wait_for(state="visible", timeout=25000)
                composer.click()
                composer.fill(prompt)
                composer.press("Enter")

                antes = page.locator("main img").count()
                deadline = time.time() + timeout_seg
                while time.time() < deadline:
                    time.sleep(4)
                    actual = page.locator("main img").count()
                    if actual > antes:
                        raw = _extraer_bytes_imagen_desde_pagina(page)
                        if raw:
                            # Refrescar state.json si es escribible
                            try:
                                context.storage_state(path=state_path)
                            except Exception:
                                pass
                            return raw
                raise RuntimeError("Timeout esperando la imagen generada en ChatGPT")
            finally:
                browser.close()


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

    # 1) Intento con Playwright + state.json de ChatGPT
    try:
        img_cgpt = generar_flyer_chatgpt_playwright(texto, dia)
        enviar_imagen(chat_id, img_cgpt, filename="flyer_chatgpt.png")
        return
    except Exception as error:
        print("Playwright/ChatGPT falló, uso flyer local:", type(error).__name__, error, flush=True)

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
    print("Bot funcionando (Playwright ChatGPT state.json + respaldo flyer.py)", flush=True)
    servidor.serve_forever()
