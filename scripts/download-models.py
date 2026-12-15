#!/usr/bin/env python3
"""Ensure the 384-dim multilingual embedding model is present in ./models.

Idempotent: if ./models/paraphrase-multilingual-MiniLM-L12-v2/model.safetensors
already exists (e.g., copied from a local cache or previously downloaded),
this script exits immediately without re-downloading.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL_REPO = os.environ.get(
    "EMBED_MODEL_REPO",
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
)
MODEL_NAME = MODEL_REPO.split("/")[-1]
TARGET_DIR = ROOT / "models" / MODEL_NAME


def main() -> None:
    weights_safetensors = TARGET_DIR / "model.safetensors"
    weights_bin = TARGET_DIR / "pytorch_model.bin"
    config_json = TARGET_DIR / "config.json"

    if config_json.exists() and (weights_safetensors.exists() or weights_bin.exists()):
        print(f"[models] Already present at {TARGET_DIR} (skipping download).")
        return

    print(f"[models] Downloading {MODEL_REPO} into {TARGET_DIR} ...")
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        print(
            "[models] huggingface_hub not installed. Install with: pip install huggingface_hub",
            file=sys.stderr,
        )
        raise SystemExit(1)

    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    snapshot_download(
        repo_id=MODEL_REPO,
        local_dir=str(TARGET_DIR),
        local_dir_use_symlinks=False,
    )
    print(f"[models] Downloaded {MODEL_REPO} to {TARGET_DIR}.")


if __name__ == "__main__":
    main()
