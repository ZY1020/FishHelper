"""Optional loopback embedding endpoint for the BGE-M3 baseline."""

import os
from contextlib import asynccontextmanager
from functools import partial
from threading import Lock
from typing import Annotated

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, StringConstraints


class EmbeddingRequest(BaseModel):
    model: str
    input: list[Annotated[str, StringConstraints(min_length=1, max_length=4000)]] = Field(min_length=1, max_length=32)


def create_app():
    name = os.getenv("FISHHELPER_EMBEDDING_MODEL", "BAAI/bge-m3")
    weights = os.getenv("FISHHELPER_BGE_WEIGHTS", "BAAI/bge-m3")
    revision = os.getenv("FISHHELPER_BGE_REVISION")
    lock = Lock()

    @asynccontextmanager
    async def lifespan(app):
        if os.getenv("FISHHELPER_BGE_MMAP") == "1":
            from .bge_mapped import MappedBGE

            if name != "BAAI/bge-m3":
                raise ValueError("按需读取权重仅支持 BAAI/bge-m3")
            app.state.encode = MappedBGE(weights).encode
        else:
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(weights, revision=revision, trust_remote_code=False)
            app.state.encode = partial(model.encode, normalize_embeddings=True, show_progress_bar=False)
        yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        return {"status": "ok", "service": "fishhelper-embeddings", "model": name}

    @app.post("/v1/embeddings")
    def embed(request: EmbeddingRequest):
        if request.model != name:
            raise HTTPException(400, "请求模型与服务配置不一致")
        with lock:
            vectors = app.state.encode(request.input)
        return {"object": "list", "model": name, "data": [
            {"object": "embedding", "index": index, "embedding": vector.tolist()}
            for index, vector in enumerate(vectors)
        ]}

    return app


if __name__ == "__main__":
    uvicorn.run(create_app(), host="127.0.0.1", port=8766)
