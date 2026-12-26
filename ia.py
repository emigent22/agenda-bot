"""Flyer completo generado con FLUX.2 klein 4B en Cloudflare Workers AI."""
import base64
import io
import json
import os
import re
import urllib.error
import urllib.request

from PIL import Image

from canales import separar
from flyer import bajar, buscar_logo, crear

MODELO = "@cf/black-forest-labs/flux-2-klein-4b"


def a_png(imagen, lado=500):
    """Referencias: menos de 512x512 y al menos 64x64 (se agrandan los escudos chicos)."""
    fondo = Image.new("RGB", imagen.size, "white")
    fondo.paste(imagen, mask=imagen.getchannel("A"))
    escala = lado / max(fondo.size)
    fondo = fondo.resize((max(1, round(fondo.width * escala)), max(1, round(fondo.height * escala))),
                         Image.LANCZOS)
    lienzo = Image.new("RGB", (max(128, fondo.width), max(128, fondo.height)), "white")
    lienzo.paste(fondo, ((lienzo.width - fondo.width) // 2, (lienzo.height - fondo.height) // 2))
    salida = io.BytesIO()
    lienzo.save(salida, "PNG")
    return salida.getvalue()


def tira_de_logos(imagenes):
    tira = Image.new("RGBA", (500, 130 * len(imagenes)), "white")
    for i, logo in enumerate(imagenes):
        logo = logo.copy()
        logo.thumbnail((440, 110))
        tira.alpha_composite(logo, (250 - logo.width // 2, 130 * i + 65 - logo.height // 2))
    return tira


def preparar(fila_normalizada, celdas, logos, fecha, base):
    referencias, notas = [], []

    def agregar(png, descripcion):
        notas.append(f"image {len(referencias)} is {descripcion}")
        referencias.append(png)

    borrador = Image.open(io.BytesIO(crear(fila_normalizada, celdas, logos, fecha, base))).convert("RGBA")
    agregar(a_png(borrador), "the layout draft of the flyer")
    textos = [f'"{fecha} - {celdas[0][0]} hs"']
    if len(celdas) >= 5:
        for (nombre, imagenes) in (celdas[2], celdas[3]):
            textos.append(f'"{nombre}"')
            escudo = bajar(imagenes[-1], base) if imagenes else None
            if escudo:
                agregar(a_png(escudo), f"the crest of {nombre}")
        nombres = separar(" ".join(t for t, _ in celdas[4:]))[:4]
        canales = [im for im in (buscar_logo(n, logos, base) for n in nombres) if im]
        if canales:
            agregar(a_png(tira_de_logos(canales)), "the TV channel logos")
        textos.append('"' + " | ".join(nombres) + '"')
    else:
        textos += [f'"{t}"' for t, _ in celdas[2:]]

    torneo = re.sub(r"^\S+ ", "", celdas[1][0])  # quita el nombre del deporte
    pedido = (
        f"Design a professional vertical sports match flyer for {torneo}, dramatic stadium "
        f"lighting, modern typography. {'; '.join(notas)}. Keep the layout of image 0. "
        "Copy the crests and channel logos faithfully, without redrawing them differently. "
        f'Write exactly these texts, in Spanish, with no other text: "{torneo}", {", ".join(textos)}.'
    )
    return pedido, referencias


def generar(fila_normalizada, celdas, logos, fecha, base):
    cuenta, token = os.environ["CF_ACCOUNT_ID"].strip(), os.environ["CF_API_TOKEN"].strip()
    pedido_texto, referencias = preparar(fila_normalizada, celdas, logos, fecha, base)

    corte = "----agendabot7f3a9c"
    cuerpo = b""
    for nombre, valor in (("prompt", pedido_texto), ("width", "1088"), ("height", "1920")):
        cuerpo += (f'--{corte}\r\nContent-Disposition: form-data; name="{nombre}"'
                   f"\r\n\r\n{valor}\r\n").encode()
    for i, png in enumerate(referencias[:4]):
        cuerpo += (f'--{corte}\r\nContent-Disposition: form-data; name="input_image_{i}"; '
                   f'filename="{i}.png"\r\nContent-Type: image/png\r\n\r\n').encode() + png + b"\r\n"
    cuerpo += f"--{corte}--\r\n".encode()

    pedido = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{cuenta}/ai/run/{MODELO}", cuerpo,
        {"Authorization": f"Bearer {token}",
         "Content-Type": f"multipart/form-data; boundary={corte}"})
    try:
        with urllib.request.urlopen(pedido, timeout=180) as r:
            respuesta = json.load(r)
    except urllib.error.HTTPError as error:
        detalle = error.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Cloudflare respondió {error.code}: {detalle}") from None
    return base64.b64decode(respuesta["result"]["image"])
