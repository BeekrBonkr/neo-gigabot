"""Download the models the content filter uses (utils/content_filter.py) into
storage/models/. Run once per install, from the repo root, with the bot's venv:

    .venv/bin/python scripts/fetch_safety_models.py

Each download is pinned to a revision and checked against a SHA-256, so a
changed upstream file is refused instead of used. The age model is published
only at full size, so it is quantized here (needs the `onnx` package).

Models (all allow this use):
- nsfw.onnx: Falconsai/nsfw_image_detection (Apache-2.0), the quantized ONNX
  from onnx-community/nsfw_image_detection-ONNX. ViT at 224x224, labels
  normal / nsfw, about 0.2 s a picture on frog-03. (AdamCodd/vit-base-nsfw-detector
  was tried: it says it was trained on drawings too, but needs 384x384 and
  takes about 0.6 s, too slow for 8 frames of a GIF.)
- age.onnx: onnx-community/age-gender-prediction-ONNX (Apache-2.0), from
  abhilash88/age-gender-prediction. ViT at 224x224; first output is the age in
  years (UTKFace, mean error about 4.5 years). Quantized to int8 here.
Faces are found with the detector already in assets/models (OpenCV's res10 SSD).
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "storage" / "models"

DOWNLOADS = {
    "nsfw.onnx": ("https://huggingface.co/onnx-community/nsfw_image_detection-ONNX/resolve/1ceb3c7fe1e9f3f2507e6df577437f23a9149fd5/onnx/model_quantized.onnx", None),
    "age-full.onnx": ("https://huggingface.co/onnx-community/age-gender-prediction-ONNX/resolve/6c138f6454d37dd55e5d4648e23e1ec23844e705/onnx/model.onnx", None),
}
# Checked 2026-12-04 against the pinned revisions above.
SHA256 = {
    "nsfw.onnx": "d9afb1e057104e6cc8616d174f0f6a8b8b0389c839eea7d5efa4bdf1a77efd27",
    "age-full.onnx": "0c35c868ea8ffba6d5fe727c1a6b82d9da600e690342d58ca268270560e28304",
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(name: str, url: str) -> Path:
    target = MODELS / name
    if target.is_file() and (not SHA256[name] or sha256(target) == SHA256[name]):
        print(f"{name}: already here")
        return target
    print(f"{name}: downloading")
    request = urllib.request.Request(url, headers={"User-Agent": "neo-gigabot-model-fetch/1.0"})
    with urllib.request.urlopen(request, timeout=120) as response, tempfile.NamedTemporaryFile(dir=MODELS, delete=False) as temp:
        while chunk := response.read(1 << 20):
            temp.write(chunk)
    temp_path = Path(temp.name)
    found = sha256(temp_path)
    if SHA256[name] and found != SHA256[name]:
        temp_path.unlink()
        raise SystemExit(f"{name}: checksum mismatch (got {found}); not used")
    temp_path.replace(target)
    print(f"{name}: sha256 {found}")
    return target


def quantize_age(full: Path) -> None:
    target = MODELS / "age.onnx"
    if target.is_file():
        print("age.onnx: already here")
        return
    from onnxruntime.quantization import QuantType, quantize_dynamic

    print("age.onnx: quantizing to int8")
    quantize_dynamic(str(full), str(target), weight_type=QuantType.QInt8)
    print(f"age.onnx: sha256 {sha256(target)}")


def main() -> None:
    MODELS.mkdir(parents=True, exist_ok=True)
    for name, (url, _) in DOWNLOADS.items():
        if name == "age-full.onnx" and (MODELS / "age.onnx").is_file():
            print("age.onnx: already here")
            continue
        path = fetch(name, url)
        if name == "age-full.onnx":
            quantize_age(path)
            path.unlink(missing_ok=True)  # only the quantized one is used
    print(f"Done: {MODELS}")


if __name__ == "__main__":
    sys.exit(main())
