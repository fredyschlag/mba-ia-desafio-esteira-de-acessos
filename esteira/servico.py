"""Execução personalizada do workflow: abrir pedido, responder pendência, consultar.

O estado de cada pedido vem de dois lugares persistidos, sem nada só em
memória:

- a sessão do ADK (SqliteSessionService), onde a pausa fica registrada como
  uma chamada `adk_request_input` sem resposta correspondente;
- o registro da esteira (`esteira.registro`), com o pedido estruturado, a
  situação e a trilha.

Depois de reiniciar a API, `pendencia_aberta` relê os eventos da sessão e
reconstrói a pendência com o mesmo id e o mesmo `invocation_id`.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types

from esteira import registro
from esteira.config import CAMINHO_SESSOES, NOME_APP, USUARIO_RH
from esteira.workflow import app

logger = logging.getLogger(__name__)

# Nome da chamada que o ADK grava para um RequestInput
# (google/adk/utils/_function_call_names.py:22).
CHAMADA_REQUEST_INPUT = "adk_request_input"


class PedidoNaoEncontrado(LookupError):
    pass


class PendenciaInvalida(LookupError):
    """Não há pendência aberta com esse id nesse pedido (inexistente ou já respondida)."""


class RespostaInvalida(ValueError):
    pass


@dataclass
class Pendencia:
    id: str
    invocation_id: str
    mensagem: str | None
    payload: dict[str, Any]

    def como_contrato(self) -> dict[str, Any]:
        tipo = self.payload.get("tipo", "dado_faltante")
        corpo: dict[str, Any] = {"id": self.id, "tipo": tipo, "mensagem": self.mensagem}
        if tipo == "aprovacao":
            corpo["gestor"] = self.payload.get("gestor")
            corpo["sensiveis"] = self.payload.get("sensiveis", [])
        elif tipo == "dado_faltante":
            corpo["campos"] = self.payload.get("campos", [])
        return corpo


class Esteira:
    def __init__(self) -> None:
        CAMINHO_SESSOES.parent.mkdir(parents=True, exist_ok=True)
        registro.inicializar()
        self.sessoes = SqliteSessionService(str(CAMINHO_SESSOES))
        self.runner = Runner(app=app, session_service=self.sessoes)
        self._travas: dict[str, asyncio.Lock] = {}

    def _trava(self, pedido_id: str) -> asyncio.Lock:
        return self._travas.setdefault(pedido_id, asyncio.Lock())

    # --- Leitura -----------------------------------------------------------

    async def pendencia_aberta(self, pedido_id: str) -> Pendencia | None:
        """Reconstrói a pendência aberta a partir dos eventos persistidos da sessão."""
        sessao = await self.sessoes.get_session(app_name=NOME_APP, user_id=USUARIO_RH, session_id=pedido_id)
        if sessao is None:
            return None
        abertas: dict[str, Pendencia] = {}
        for evento in sessao.events:
            for chamada in evento.get_function_calls():
                if chamada.name == CHAMADA_REQUEST_INPUT and chamada.id:
                    args = chamada.args or {}
                    abertas[chamada.id] = Pendencia(
                        id=chamada.id,
                        invocation_id=evento.invocation_id,
                        mensagem=args.get("message"),
                        payload=args.get("payload") or {},
                    )
            for resposta in evento.get_function_responses():
                if resposta.name == CHAMADA_REQUEST_INPUT and resposta.id:
                    abertas.pop(resposta.id, None)
        if not abertas:
            return None
        return list(abertas.values())[-1]

    async def consultar(self, pedido_id: str) -> dict[str, Any]:
        dados = registro.obter_pedido(pedido_id)
        if dados is None:
            raise PedidoNaoEncontrado(pedido_id)
        pendencia = await self.pendencia_aberta(pedido_id)
        situacao = dados["situacao"]
        if pendencia is not None:
            situacao = "aguardando_resposta"
        elif situacao in ("em_andamento", "aguardando_resposta"):
            # Só acontece se a API caiu no meio de uma execução (fora do escopo).
            situacao = "falhou"
        return {
            "pedido_id": pedido_id,
            "situacao": situacao,
            "pendencia": pendencia.como_contrato() if pendencia else None,
            "pedido": dados["pedido"],
            "acessos": registro.acessos(pedido_id),
        }

    # --- Escrita -----------------------------------------------------------

    async def abrir(self, texto: str) -> dict[str, Any]:
        pedido_id = uuid.uuid4().hex
        registro.criar_pedido(pedido_id, texto)
        registro.registrar(pedido_id, "pedido_recebido", {"texto": texto})
        await self.sessoes.create_session(app_name=NOME_APP, user_id=USUARIO_RH, session_id=pedido_id)
        mensagem = types.Content(role="user", parts=[types.Part(text=texto)])
        async with self._trava(pedido_id):
            await self._executar(pedido_id, mensagem)
        return await self.consultar(pedido_id)

    async def responder(self, pedido_id: str, pendencia_id: str, resposta: dict[str, Any]) -> dict[str, Any]:
        if registro.obter_pedido(pedido_id) is None:
            raise PedidoNaoEncontrado(pedido_id)
        async with self._trava(pedido_id):
            pendencia = await self.pendencia_aberta(pedido_id)
            if pendencia is None or pendencia.id != pendencia_id:
                raise PendenciaInvalida(pendencia_id)
            tipo = pendencia.payload.get("tipo")
            if tipo == "aprovacao" and not isinstance(resposta.get("aprovado"), bool):
                raise RespostaInvalida('a resposta de aprovação é {"aprovado": true} ou {"aprovado": false}')
            if tipo == "dado_faltante":
                texto = resposta.get("texto")
                if not isinstance(texto, str) or not texto.strip():
                    raise RespostaInvalida('a resposta de dado faltante é {"texto": "..."}')
                resposta = {"texto": texto.strip()}
            registro.registrar(
                pedido_id,
                "resposta_recebida",
                {"pendencia_id": pendencia_id, "tipo": pendencia.payload.get("tipo"), "resposta": resposta},
            )
            # Resposta a uma pausa pendente: FunctionResponse com o id da
            # interrupção e o nome `adk_request_input`, no mesmo invocation_id.
            mensagem = types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=pendencia.id, name=CHAMADA_REQUEST_INPUT, response=resposta
                        )
                    )
                ],
            )
            await self._executar(pedido_id, mensagem, invocation_id=pendencia.invocation_id)
        return await self.consultar(pedido_id)

    async def _executar(self, pedido_id: str, mensagem: types.Content, invocation_id: str | None = None) -> None:
        """Roda o workflow e decide a situação pelo que ficou persistido.

        Um evento de erro NÃO encerra o pedido: o NodeRunner do ADK emite um
        evento de erro a cada tentativa que falha e depois repete o nó pelo
        RetryConfig (google/adk/workflow/_node_runner.py:212-230), então o erro
        pode ter sido superado. Cada um fica na trilha (`erro_no`); o pedido
        só é `concluido` se o nó final do ramo rodou, e `falhou` se o
        workflow terminou sem concluir e sem pendência.
        """
        erro: str | None = None
        try:
            async for evento in self.runner.run_async(
                user_id=USUARIO_RH,
                session_id=pedido_id,
                new_message=mensagem,
                invocation_id=invocation_id,
            ):
                if evento.error_code or evento.error_message:
                    erro = f"{evento.error_code}: {evento.error_message}"
                    registro.registrar(
                        pedido_id,
                        "erro_no",
                        {"autor": evento.author, "codigo": evento.error_code, "mensagem": (evento.error_message or "")[:500]},
                    )
        except Exception as exc:  # o pedido falha, a API não
            logger.exception("pedido %s falhou", pedido_id)
            erro = f"{type(exc).__name__}: {exc}"
            registro.atualizar_situacao(pedido_id, "falhou", erro)
            registro.registrar(pedido_id, "pedido_falhou", {"erro": erro})
            return

        pendencia = await self.pendencia_aberta(pedido_id)
        if pendencia is not None:
            registro.atualizar_situacao(pedido_id, "aguardando_resposta")
            registro.registrar(pedido_id, "aguardando_resposta", {"pendencia_id": pendencia.id, "invocation_id": pendencia.invocation_id})
            return
        if registro.fluxo_concluido(pedido_id):
            registro.atualizar_situacao(pedido_id, "concluido")
            registro.registrar(pedido_id, "pedido_concluido", {"acessos": registro.acessos(pedido_id)})
            return
        erro = erro or "o workflow terminou sem concluir"
        registro.atualizar_situacao(pedido_id, "falhou", erro)
        registro.registrar(pedido_id, "pedido_falhou", {"erro": erro})
