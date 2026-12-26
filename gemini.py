"""Flyer completo generado con Gemini (clave de Google AI Studio)."""
import base64
import io
import json
import os
import urllib.error
import urllib.request

from PIL import Image

from flyer import crear
from ia import preparar


def generar(fila_normalizada, celdas, logos, fecha, base):
    clave = os.environ.get("GEMINI_API_KEY", "").strip()
    if not clave:
        raise RuntimeError("falta la variable GEMINI_API_KEY en Render")
    modelo = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite-image").strip()
    pedido_texto, referencias = preparar(fila_normalizada, celdas, logos, fecha, base)
    referencias[0] = crear(fila_normalizada, celdas, logos, fecha, base)  # borrador en tamaño completo

    partes = [{"text": pedido_texto}]
    partes += [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(r).decode()}}
               for r in referencias]
    cuerpo = {"contents": [{"parts": partes}],
              "generationConfig": {"responseModalities": ["TEXT", "IMAGE"],
                                   "imageConfig": {"aspectRatio": "9:16"}}}
    pedido = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
        json.dumps(cuerpo).encode(),
        {"Content-Type": "application/json", "x-goog-api-key": clave})
    try:
        with urllib.request.urlopen(pedido, timeout=180) as r:
            respuesta = json.load(r)
    except urllib.error.HTTPError as error:
        detalle = error.read().decode("utf-8", "replace")[:400]
        if error.code == 429:
            raise RuntimeError("Gemini dice que no hay cuota disponible (429). " + detalle) from None
        raise RuntimeError(f"Gemini respondió {error.code}: {detalle}") from None

    for candidato in respuesta.get("candidates", []):
        for parte in candidato.get("content", {}).get("parts", []):
            if "inlineData" in parte and not parte.get("thought"):
                imagen = Image.open(io.BytesIO(base64.b64decode(parte["inlineData"]["data"])))
                salida = io.BytesIO()
                imagen.convert("RGB").save(salida, "PNG")
                return salida.getvalue()
    raise RuntimeError("Gemini no devolvió una imagen (puede haberla rechazado)")
