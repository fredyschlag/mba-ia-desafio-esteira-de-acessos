"""API da esteira de acessos em http://localhost:8000, conforme o contrato do enunciado."""

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from esteira import registro
from esteira.servico import Esteira, PedidoNaoEncontrado, PendenciaInvalida, RespostaInvalida

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class NovoPedido(BaseModel):
    texto: str = Field(min_length=1)


class RespostaPendencia(BaseModel):
    pendencia_id: str = Field(min_length=1)
    resposta: dict[str, Any]


@asynccontextmanager
async def ciclo_de_vida(app: FastAPI):
    app.state.esteira = Esteira()
    yield


app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=ciclo_de_vida)


def _esteira() -> Esteira:
    return app.state.esteira


def _nao_encontrado(pedido_id: str) -> JSONResponse:
    return JSONResponse(status_code=404, content={"erro": f"pedido não encontrado: {pedido_id}"})


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido) -> dict[str, Any]:
    return await _esteira().abrir(corpo.texto)


@app.post("/pedidos/{pedido_id}/respostas", response_model=None)
async def responder_pendencia(pedido_id: str, corpo: RespostaPendencia) -> Any:
    try:
        return await _esteira().responder(pedido_id, corpo.pendencia_id, corpo.resposta)
    except PedidoNaoEncontrado:
        return _nao_encontrado(pedido_id)
    except PendenciaInvalida:
        return JSONResponse(
            status_code=409,
            content={"erro": f"não existe pendência {corpo.pendencia_id} aberta neste pedido"},
        )
    except RespostaInvalida as exc:
        return JSONResponse(status_code=422, content={"erro": str(exc)})


@app.get("/pedidos/{pedido_id}", response_model=None)
async def consultar_pedido(pedido_id: str) -> Any:
    try:
        return await _esteira().consultar(pedido_id)
    except PedidoNaoEncontrado:
        return _nao_encontrado(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha", response_model=None)
async def consultar_trilha(pedido_id: str) -> Any:
    if registro.obter_pedido(pedido_id) is None:
        return _nao_encontrado(pedido_id)
    return registro.trilha(pedido_id)
