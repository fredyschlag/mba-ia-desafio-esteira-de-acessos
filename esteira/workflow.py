"""Workflow ADK da admissão (onda 1: só nós de código, sem chamada ao modelo).

Grafo:

    START -> extrair_pedido -> aplicar_politica
    aplicar_politica -> (provisionar_email, provisionar_github,
                         provisionar_chat, provisionar_nuvem,
                         aprovacao_gestor)                       # fan-out
    aprovacao_gestor -> criar_sensiveis
    (provisionar_email, provisionar_github, provisionar_chat,
     provisionar_nuvem, criar_sensiveis) -> juncao -> concluir   # JoinNode

`aprovacao_gestor` pausa só o próprio ramo com `RequestInput`; os quatro ramos
irmãos seguem até o fim e o `JoinNode` só dispara quando os cinco
predecessores concluíram, isto é, depois da resposta do gestor.
"""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable
from typing import Any

from google.adk.apps import App, ResumabilityConfig
from google.adk.events import RequestInput
from google.adk.workflow import START, JoinNode, Workflow, node
from google.genai import types

from esteira import registro, sistemas
from esteira.config import NOME_APP
from esteira.politica import calcular_acessos, calcular_email, listar_sensiveis, separar_sensiveis

logger = logging.getLogger(__name__)

CAMPOS_PEDIDO = ("tipo", "pessoa", "time", "cargo", "nivel")

# TODO(onda 2): o gestor vem do diretório pelo MCP (`consultar_time`). Este mapa
# é provisório e existe só para a onda 1 não depender do servidor MCP.
GESTORES_PROVISORIOS = {
    "pagamentos": {"nome": "Helena Braga", "email": "helena.braga@nimbus.dev"},
    "risco": {"nome": "Otávio Lins", "email": "otavio.lins@nimbus.dev"},
    "plataforma": {"nome": "Sofia Arantes", "email": "sofia.arantes@nimbus.dev"},
    "dados": {"nome": "Caio Ferraz", "email": "caio.ferraz@nimbus.dev"},
}


def id_pendencia_aprovacao(pedido_id: str) -> str:
    return f"aprovacao-{pedido_id}"


def _texto_da_mensagem(node_input: Any) -> str:
    if isinstance(node_input, types.Content):
        return "".join(p.text or "" for p in node_input.parts or [])
    if isinstance(node_input, str):
        return node_input
    raise ValueError(f"entrada inesperada para a extração: {type(node_input).__name__}")


async def _executar_todas(chamadas: list[Awaitable[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Roda as chamadas de um sistema em paralelo e só falha depois que todas voltaram."""
    resultados = await asyncio.gather(*chamadas, return_exceptions=True)
    erros = [r for r in resultados if isinstance(r, BaseException)]
    if erros:
        raise erros[0]
    return list(resultados)


# --- Nós -------------------------------------------------------------------


@node(name="extrair_pedido")
async def extrair_pedido(ctx, node_input: Any) -> dict[str, Any]:
    # TODO(onda 2): trocar este parse por um agente com output_schema que lê o
    # texto livre do RH e confere time/cargo/nível no diretório pelo MCP. Na
    # onda 1 o campo "texto" já traz um JSON com os cinco campos.
    pedido_id = ctx.session.id
    bruto = json.loads(_texto_da_mensagem(node_input))
    faltando = [c for c in CAMPOS_PEDIDO if not bruto.get(c)]
    if faltando:
        raise ValueError(f"pedido sem os campos: {', '.join(faltando)}")
    pedido = {c: bruto[c] for c in CAMPOS_PEDIDO}
    if pedido["tipo"] != "admissao":
        raise ValueError(f"tipo não suportado na onda 1: {pedido['tipo']}")
    email = calcular_email(pedido["pessoa"])
    registro.salvar_pedido_estruturado(pedido_id, pedido)
    registro.registrar(pedido_id, "pedido_estruturado", {"pedido": pedido, "email": email, "origem": "parse_json_provisorio"})
    return {"pedido_id": pedido_id, "pedido": pedido, "email": email}


@node(name="aplicar_politica")
async def aplicar_politica(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    pedido = node_input["pedido"]
    acessos = calcular_acessos(pedido["time"], pedido["nivel"])
    comuns, sensiveis = separar_sensiveis(acessos)
    gestor = GESTORES_PROVISORIOS.get(pedido["time"])
    registro.registrar(
        node_input["pedido_id"],
        "acessos_calculados",
        {"acessos": acessos, "nao_sensiveis": comuns, "sensiveis": sensiveis},
    )
    return {**node_input, "comuns": comuns, "sensiveis": sensiveis, "gestor": gestor}


@node(name="provisionar_email")
async def provisionar_email(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    if not node_input["comuns"]["email"]:
        return {"sistema": "email", "resultados": []}
    resultado = await sistemas.criar_conta_email(node_input["pedido_id"], node_input["email"])
    return {"sistema": "email", "resultados": [resultado]}


@node(name="provisionar_github")
async def provisionar_github(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    pid, email = node_input["pedido_id"], node_input["email"]
    resultados = await _executar_todas(
        [sistemas.adicionar_time_github(pid, t, email) for t in node_input["comuns"]["times_github"]]
    )
    return {"sistema": "github", "resultados": resultados}


@node(name="provisionar_chat")
async def provisionar_chat(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    pid, email = node_input["pedido_id"], node_input["email"]
    resultados = await _executar_todas(
        [sistemas.adicionar_canal_chat(pid, c, email) for c in node_input["comuns"]["canais"]]
    )
    return {"sistema": "chat", "resultados": resultados}


@node(name="provisionar_nuvem")
async def provisionar_nuvem(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    pid, email = node_input["pedido_id"], node_input["email"]
    resultados = await _executar_todas(
        [sistemas.atribuir_papel_nuvem(pid, p, email) for p in node_input["comuns"]["papeis_nuvem"]]
    )
    return {"sistema": "nuvem", "resultados": resultados}


def _ler_aprovado(resposta: Any) -> bool:
    if isinstance(resposta, dict) and set(resposta) == {"result"}:
        resposta = resposta["result"]
    if isinstance(resposta, str):
        resposta = json.loads(resposta)
    if not isinstance(resposta, dict) or not isinstance(resposta.get("aprovado"), bool):
        raise ValueError(f"resposta de aprovação inválida: {resposta!r}")
    return resposta["aprovado"]


@node(name="aprovacao_gestor", rerun_on_resume=True)
async def aprovacao_gestor(ctx, node_input: dict[str, Any]) -> AsyncGenerator[Any, None]:
    """Pausa só este ramo até o gestor responder; reexecuta na retomada."""
    pid = node_input["pedido_id"]
    lista = listar_sensiveis(node_input["sensiveis"])
    base = {"pedido_id": pid, "email": node_input["email"], "sensiveis": node_input["sensiveis"]}
    if not lista:
        yield {**base, "necessaria": False, "aprovado": None}
        return

    gestor = node_input["gestor"]
    interrupt_id = id_pendencia_aprovacao(pid)
    resposta = ctx.resume_inputs.get(interrupt_id)
    if resposta is None:
        payload = {"tipo": "aprovacao", "gestor": gestor, "sensiveis": lista, "pessoa": node_input["pedido"]["pessoa"]}
        registro.registrar(pid, "pendencia_aberta", {"id": interrupt_id, **payload})
        yield RequestInput(
            interrupt_id=interrupt_id,
            message=(
                f"{gestor['nome']}, gestor(a) do time {node_input['pedido']['time']}, precisa aprovar"
                f" os acessos sensíveis de {node_input['pedido']['pessoa']}."
            ),
            payload=payload,
            response_schema={
                "type": "object",
                "properties": {"aprovado": {"type": "boolean"}},
                "required": ["aprovado"],
            },
        )
        return

    aprovado = _ler_aprovado(resposta)
    registro.registrar(pid, "decisao_gestor", {"pendencia_id": interrupt_id, "gestor": gestor, "aprovado": aprovado})
    yield {**base, "necessaria": True, "aprovado": aprovado}


@node(name="criar_sensiveis")
async def criar_sensiveis(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    if not node_input["necessaria"] or not node_input["aprovado"]:
        return {"sistema": "sensiveis", "resultados": [], "aprovado": node_input["aprovado"]}
    pid, email, sens = node_input["pedido_id"], node_input["email"], node_input["sensiveis"]
    chamadas = [sistemas.adicionar_time_github(pid, t, email) for t in sens.get("times_github", [])]
    chamadas += [sistemas.adicionar_canal_chat(pid, c, email) for c in sens.get("canais", [])]
    chamadas += [sistemas.atribuir_papel_nuvem(pid, p, email) for p in sens.get("papeis_nuvem", [])]
    resultados = await _executar_todas(chamadas)
    return {"sistema": "sensiveis", "resultados": resultados, "aprovado": True}


@node(name="concluir")
async def concluir(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    resumo = {
        ramo: [f"{r['sistema']}:{r['recurso']}={r['resultado']}" for r in saida.get("resultados", [])]
        for ramo, saida in node_input.items()
    }
    registro.registrar(ctx.session.id, "provisionamento_concluido", {"ramos": resumo})
    return {"concluido": True, "ramos": resumo}


juncao = JoinNode(name="juncao")

esteira_admissao = Workflow(
    name="esteira_admissao",
    edges=[
        (
            START,
            extrair_pedido,
            aplicar_politica,
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem, aprovacao_gestor),
        ),
        (aprovacao_gestor, criar_sensiveis),
        (
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem, criar_sensiveis),
            juncao,
            concluir,
        ),
    ],
)

app = App(
    name=NOME_APP,
    root_agent=esteira_admissao,
    resumability_config=ResumabilityConfig(is_resumable=True),
)
