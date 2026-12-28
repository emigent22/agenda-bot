import base64
import os
from pathlib import Path
import requests

DEFAULT_MODEL = "@cf/black-forest-labs/flux-1-schnell"


def generar_imagen_cloudflare(prompt: str, out_path: str = "/tmp/flyer_bg.jpg", steps: int = 4) -> Path:
    account_id = os.environ["CF_ACCOUNT_ID"].strip()
    api_token = os.environ["CF_API_TOKEN"].strip()
    model = os.environ.get("CF_IMAGE_MODEL", DEFAULT_MODEL).strip()

    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "prompt": prompt,
        "steps": max(1, min(int(steps), 8)),
    }

    resp = requests.post(url, headers=headers, json=payload, timeout=120)
    resp.raise_for_status()

    out = Path(out_path)
    content_type = resp.headers.get("Content-Type", "").lower()

    if "application/json" in content_type:
        data = resp.json()
        if not data.get("success", True):
            raise RuntimeError(f"Cloudflare AI error: {data.get('errors')}")
        result = data.get("result") or {}
        b64_img = result.get("image")
        if not b64_img:
            raise RuntimeError("La respuesta JSON de Cloudflare no trajo 'result.image'")
        img_bytes = base64.b64decode(b64_img)
    else:
        img_bytes = resp.content

    out.write_bytes(img_bytes)
    return out