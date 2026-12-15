"""OpenAI-compatible /v1/embeddings server (384-dim) backed by local ./models.

Loads paraphrase-multilingual-MiniLM-L12-v2 directly with HuggingFace
AutoTokenizer + AutoModel + attention-mask mean pooling + L2 normalization
(identical to Sentence-Transformers 1_Pooling mean pooling, without version
coupling to modules.json).
"""

from __future__ import annotations

import os
from typing import Union

import torch
import torch.nn.functional as F
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from transformers import AutoModel, PreTrainedTokenizerFast

MODEL_PATH = os.environ.get("MODEL_PATH", "/models/paraphrase-multilingual-MiniLM-L12-v2")
SERVED_MODEL_NAME = os.environ.get("SERVED_MODEL_NAME", "embed")
MAX_LENGTH = int(os.environ.get("MAX_MODEL_LEN", "512"))

app = FastAPI(title="day28-embedding-server")
_tokenizer = None
_model = None


def get_model():
    global _tokenizer, _model
    if _model is None:
        tok_file = os.path.join(MODEL_PATH, "tokenizer.json")
        _tokenizer = PreTrainedTokenizerFast(
            tokenizer_file=tok_file,
            bos_token="<s>",
            eos_token="</s>",
            unk_token="<unk>",
            sep_token="</s>",
            pad_token="<pad>",
            cls_token="<s>",
            mask_token="<mask>",
        )
        _model = AutoModel.from_pretrained(MODEL_PATH, local_files_only=True)
        _model.eval()
    return _tokenizer, _model


@app.on_event("startup")
def _load_on_startup() -> None:
    get_model()


class EmbeddingRequest(BaseModel):
    model: str = SERVED_MODEL_NAME
    input: Union[str, list[str]]
    encoding_format: str | None = "float"


def encode_texts(texts: list[str]) -> tuple[list[list[float]], int]:
    tokenizer, model = get_model()
    encoded = tokenizer(
        texts,
        padding=True,
        truncation=True,
        max_length=MAX_LENGTH,
        return_tensors="pt",
    )
    total_tokens = int(encoded["attention_mask"].sum().item())
    with torch.no_grad():
        outputs = model(**encoded)
        token_embeddings = outputs.last_hidden_state
        mask = encoded["attention_mask"].unsqueeze(-1).expand(token_embeddings.size()).float()
        summed = torch.sum(token_embeddings * mask, dim=1)
        counts = torch.clamp(mask.sum(dim=1), min=1e-9)
        pooled = summed / counts
        normalized = F.normalize(pooled, p=2, dim=1)
    return normalized.cpu().tolist(), total_tokens


@app.get("/health")
def health() -> dict[str, str]:
    get_model()
    return {"status": "ok", "model": SERVED_MODEL_NAME}


@app.get("/v1/models")
def list_models() -> dict:
    return {
        "object": "list",
        "data": [{"id": SERVED_MODEL_NAME, "object": "model", "owned_by": "local"}],
    }


@app.post("/v1/embeddings")
def create_embeddings(req: EmbeddingRequest) -> dict:
    texts = [req.input] if isinstance(req.input, str) else list(req.input)
    if not texts:
        raise HTTPException(status_code=400, detail="input must be non-empty")

    vectors, total_tokens = encode_texts(texts)
    data = [
        {
            "object": "embedding",
            "index": idx,
            "embedding": vec,
        }
        for idx, vec in enumerate(vectors)
    ]
    return {
        "object": "list",
        "data": data,
        "model": req.model or SERVED_MODEL_NAME,
        "usage": {
            "prompt_tokens": total_tokens,
            "total_tokens": total_tokens,
        },
    }
