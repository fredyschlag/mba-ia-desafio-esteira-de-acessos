"""Workflow ADK da esteira de acessos.

Grafo:

    START -> carregar_catalogo -> preparar_extracao -> extrator_pedido (LlmAgent)
          -> conferir_pedido --rota--> perguntar_rh -> preparar_extracao   (laço)
                             --rota--> aplicar_politica                     (admissão)
                             --rota--> preparar_revogacao                   (desligamento)

    Admissão:
    aplicar_politica -> (provisionar_email, provisionar_github,
                         provisionar_chat, provisionar_nuvem,
                         aprovacao_gestor)                       # fan-out
    aprovacao_gestor -> criar_sensiveis
    (provisionar_email, provisionar_github, provisionar_chat,
     provisionar_nuvem, criar_sensiveis) -> juncao -> concluir   # JoinNode

    Desligamento (sem aprovação, inclusive os sensíveis):
    preparar_revogacao -> (revogar_email, revogar_github,
                           revogar_chat, revogar_nuvem)          # fan-out
    (revogar_email, revogar_github, revogar_chat, revogar_nuvem)
        -> juncao_desligamento -> concluir_desligamento          # JoinNode

O modelo só aparece em `extrator_pedido`. Tudo que decide (conferência no
diretório pelo MCP, rota, política, chamadas aos sistemas) é código.

Perguntas ao RH: laço no grafo. `conferir_pedido` escolhe a rota
"perguntar" enquanto faltar dado ou algum dado não existir no diretório;
`perguntar_rh` pausa com RequestInput (id novo a cada rodada), guarda a
resposta no estado da sessão e volta para `preparar_extracao`, que remonta a
entrada do agente com o texto original e todas as respostas. Nada é criado
antes de a rota sair de "perguntar".

`aprovacao_gestor` pausa só o próprio ramo com `RequestInput`; os quatro ramos
irmãos seguem até o fim e o `JoinNode` só dispara quando os cinco
predecessores concluíram, isto é, depois da resposta do gestor.

Retentativa (garantias 3 e 5): cada nó que escreve num sistema tem
`RETENTATIVA_NO`, e as chamadas dentro dele têm o laço próprio de
`esteira.sistemas`. Uma falha transitória é absorvida dentro do nó; só um nó
que falhou de vez faria o ADK cancelar os ramos irmãos
(google/adk/workflow/_workflow.py:387-400 e 1019-1040), e o RetryConfig roda
dentro do NodeRunner antes de o workflow saber da falha
(google/adk/workflow/_node_runner.py:161-230).
"""

import json
import logging
import unicodedata
from collections.abc import AsyncGenerator, Awaitable
from typing import Any

from google.adk.apps import App, ResumabilityConfig
from google.adk.events import RequestInput
from google.adk.workflow import START, JoinNode, RetryConfig, Workflow, node
from google.genai import types

from esteira import diretorio, registro, sistemas
from esteira.config import ESPERA_NO_SISTEMA_S, MODELO_ATIVO, NOME_APP, TENTATIVAS_NO_SISTEMA
from esteira.extrator import CHAVE_CATALOGO, criar_agente_extrator, montar_entrada
from esteira.politica import (
    calcular_acessos,
    calcular_email,
    listar_sensiveis,
    recursos_para_revogacao,
    separar_sensiveis,
)

logger = logging.getLogger(__name__)

# Estado da sessão (persistido nos eventos do ADK, sobrevive ao reinício).
CHAVE_TEXTO = "texto_pedido"
CHAVE_PERGUNTAS = "perguntas_respostas"
CHAVE_RODADA = "rodada_extracao"

ROTA_PERGUNTAR = "perguntar"
ROTA_ADMISSAO = "admissao"
ROTA_DESLIGAMENTO = "desligamento"

NOMES_CAMPOS = {"tipo": "o tipo do pedido", "pessoa": "o nome completo", "time": "o time", "cargo": "o cargo", "nivel": "o nível"}


def id_pendencia_aprovacao(pedido_id: str) -> str:
    return f"aprovacao-{pedido_id}"


def id_pendencia_dado(pedido_id: str, rodada: int) -> str:
    return f"dado-{pedido_id}-{rodada}"


def _texto_da_mensagem(node_input: Any) -> str:
    if isinstance(node_input, types.Content):
        return "".join(p.text or "" for p in node_input.parts or [])
    if isinstance(node_input, str):
        return node_input
    raise ValueError(f"entrada inesperada para o pedido: {type(node_input).__name__}")


def _normalizar(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto.strip().casefold())
    return "".join(c for c in decomposto if not unicodedata.combining(c)).replace(" ", "-")


# Camada 2 da retentativa: se o laço por chamada de `esteira.sistemas` esgotar,
# o nó roda de novo inteiro. Só para `SistemaIndisponivel`: falha permanente
# (4xx inesperado) não é repetida. O corpo de todo nó com este RetryConfig é
# idempotente como um todo (veja a docstring de esteira/sistemas.py).
RETENTATIVA_NO = RetryConfig(
    max_attempts=TENTATIVAS_NO_SISTEMA,
    initial_delay=ESPERA_NO_SISTEMA_S,
    backoff_factor=2.0,
    max_delay=4 * ESPERA_NO_SISTEMA_S,
    jitter=0.2,
    exceptions=["SistemaIndisponivel"],
)


# --- Entrada, extração e conferência ----------------------------------------


@node(name="carregar_catalogo")
async def carregar_catalogo(ctx, node_input: Any) -> dict[str, Any]:
    """Guarda o texto do RH e as listas do diretório (pelo MCP) para a instrução do agente."""
    pedido_id = ctx.session.id
    texto = _texto_da_mensagem(node_input)
    times = await diretorio.listar_times()
    cargos = await diretorio.listar_cargos()
    catalogo = {
        "times": [{"id": t["id"], "nome": t["nome"]} for t in times],
        "cargos": cargos["cargos"],
        "niveis": cargos["niveis"],
    }
    ctx.state[CHAVE_TEXTO] = texto
    ctx.state[CHAVE_PERGUNTAS] = []
    ctx.state[CHAVE_RODADA] = 0
    ctx.state[CHAVE_CATALOGO] = catalogo
    registro.registrar(pedido_id, "catalogo_diretorio", {"fonte": "mcp:listar_times,listar_cargos", **catalogo})
    return {"pedido_id": pedido_id}


@node(name="preparar_extracao")
async def preparar_extracao(ctx, node_input: Any) -> str:
    """Monta a entrada do agente: texto original + perguntas e respostas do RH."""
    rodada = int(ctx.state.get(CHAVE_RODADA, 0)) + 1
    ctx.state[CHAVE_RODADA] = rodada
    return montar_entrada(ctx.state[CHAVE_TEXTO], list(ctx.state.get(CHAVE_PERGUNTAS, [])))


extrator_pedido = criar_agente_extrator()


async def _conferir_cargo_nivel(cargo: str | None, nivel: str | None) -> tuple[str | None, str | None, list[dict[str, str]]]:
    dados = await diretorio.listar_cargos()
    problemas: list[dict[str, str]] = []
    cargo_id = None
    if not cargo:
        problemas.append({"campo": "cargo", "motivo": "faltando"})
    else:
        procurado = _normalizar(cargo)
        cargo_id = next(
            (c["id"] for c in dados["cargos"] if procurado in (_normalizar(c["id"]), _normalizar(c["nome"]))),
            None,
        )
        if cargo_id is None:
            problemas.append({"campo": "cargo", "motivo": "inexistente", "valor": cargo})
    nivel_id = None
    if not nivel:
        problemas.append({"campo": "nivel", "motivo": "faltando"})
    else:
        nivel_id = next((n for n in dados["niveis"] if _normalizar(n) == _normalizar(nivel)), None)
        if nivel_id is None:
            problemas.append({"campo": "nivel", "motivo": "inexistente", "valor": nivel})
    return cargo_id, nivel_id, problemas


def _mensagem_pergunta(pessoa: str | None, problemas: list[dict[str, str]]) -> str:
    """Uma pergunta ao RH citando o dado e a pessoa, ex.: "Qual é o time do Rodrigo Salles?"."""
    quem = pessoa or "a pessoa do pedido"
    frases = []
    faltando = []
    for p in problemas:
        campo = p["campo"]
        if campo == "pessoa":
            frases.append("Qual é o nome completo da pessoa do pedido?" if p["motivo"] == "faltando"
                          else f"Não encontrei {p['valor']} no diretório da Nimbus. Qual é o nome completo ou o e-mail da pessoa?")
        elif campo == "tipo":
            frases.append(f"O pedido de {quem} é de admissão ou de desligamento?")
        elif p["motivo"] == "inexistente":
            nome = {"time": "O time", "cargo": "O cargo", "nivel": "O nível"}[campo]
            frases.append(f"{nome} {p['valor']} não existe no diretório da Nimbus. Qual é {NOMES_CAMPOS[campo]} de {quem}?")
        else:
            faltando.append(NOMES_CAMPOS[campo])
    if faltando:
        lista = faltando[0] if len(faltando) == 1 else ", ".join(faltando[:-1]) + " e " + faltando[-1]
        frases.append(f"Qual é {lista} de {quem}?")
    return " ".join(frases)


@node(name="conferir_pedido")
async def conferir_pedido(ctx, node_input: Any) -> dict[str, Any]:
    """Confere por código, no diretório pelo MCP, o que o agente extraiu e escolhe a rota."""
    pedido_id = ctx.session.id
    extraido = dict(node_input or {})
    rodada = int(ctx.state.get(CHAVE_RODADA, 1))
    registro.registrar(pedido_id, "pedido_extraido", {"rodada": rodada, "modelo": MODELO_ATIVO, "extraido": extraido})

    tipo, pessoa = extraido.get("tipo"), extraido.get("pessoa")
    problemas: list[dict[str, str]] = []
    if tipo not in (ROTA_ADMISSAO, ROTA_DESLIGAMENTO):
        problemas.append({"campo": "tipo", "motivo": "faltando"})
    if not pessoa:
        problemas.append({"campo": "pessoa", "motivo": "faltando"})

    conferido: dict[str, Any] | None = None
    extras: dict[str, Any] = {}
    if tipo == ROTA_ADMISSAO:
        time = None
        if not extraido.get("time"):
            problemas.append({"campo": "time", "motivo": "faltando"})
        else:
            time = await diretorio.consultar_time(extraido["time"])
            if time is None:
                problemas.append({"campo": "time", "motivo": "inexistente", "valor": extraido["time"]})
        cargo_id, nivel_id, prob_cargo = await _conferir_cargo_nivel(extraido.get("cargo"), extraido.get("nivel"))
        problemas += prob_cargo
        if pessoa and not problemas:
            try:
                extras["email"] = calcular_email(pessoa)
            except ValueError:
                problemas.append({"campo": "pessoa", "motivo": "faltando"})
        if not problemas:
            conferido = {"tipo": tipo, "pessoa": pessoa, "time": time["id"], "cargo": cargo_id, "nivel": nivel_id}
            extras["gestor"] = time["gestor"]
    elif tipo == ROTA_DESLIGAMENTO and pessoa:
        colaborador = await diretorio.consultar_colaborador(pessoa)
        if colaborador is None or colaborador.get("situacao") != "ativo":
            problemas.append({"campo": "pessoa", "motivo": "inexistente", "valor": pessoa})
        else:
            conferido = {"tipo": tipo, "pessoa": colaborador["nome"], "time": colaborador["time"],
                         "cargo": colaborador["cargo"], "nivel": colaborador["nivel"]}
            extras["email"] = colaborador["email"]

    if problemas:
        perguntas = list(ctx.state.get(CHAVE_PERGUNTAS, []))
        interrupt_id = id_pendencia_dado(pedido_id, len(perguntas) + 1)
        mensagem = _mensagem_pergunta(pessoa, problemas)
        registro.registrar(pedido_id, "conferencia_incompleta", {"rodada": rodada, "problemas": problemas})
        ctx.route = ROTA_PERGUNTAR
        return {"pedido_id": pedido_id, "interrupt_id": interrupt_id, "mensagem": mensagem,
                "problemas": problemas, "pessoa": pessoa}

    registro.salvar_pedido_estruturado(pedido_id, conferido)
    registro.registrar(pedido_id, "pedido_conferido", {"pedido": conferido, **extras, "fonte": "mcp"})
    ctx.route = tipo
    return {"pedido_id": pedido_id, "pedido": conferido, **extras}


@node(name="perguntar_rh", rerun_on_resume=True)
async def perguntar_rh(ctx, node_input: dict[str, Any]) -> AsyncGenerator[Any, None]:
    """Pausa com RequestInput (dado_faltante); na retomada guarda a resposta e volta ao laço."""
    pedido_id, interrupt_id, mensagem = node_input["pedido_id"], node_input["interrupt_id"], node_input["mensagem"]
    resposta = ctx.resume_inputs.get(interrupt_id)
    if resposta is None:
        campos = [p["campo"] for p in node_input["problemas"]]
        registro.registrar(pedido_id, "pergunta_rh", {"id": interrupt_id, "mensagem": mensagem, "campos": campos})
        yield RequestInput(
            interrupt_id=interrupt_id,
            message=mensagem,
            payload={"tipo": "dado_faltante", "campos": campos, "pessoa": node_input.get("pessoa")},
            response_schema={"type": "object", "properties": {"texto": {"type": "string"}}, "required": ["texto"]},
        )
        return
    if isinstance(resposta, dict) and set(resposta) == {"result"}:
        resposta = resposta["result"]
    texto = resposta.get("texto") if isinstance(resposta, dict) else str(resposta)
    ctx.state[CHAVE_PERGUNTAS] = list(ctx.state.get(CHAVE_PERGUNTAS, [])) + [{"pergunta": mensagem, "resposta": texto}]
    registro.registrar(pedido_id, "resposta_rh", {"id": interrupt_id, "pergunta": mensagem, "resposta": texto})
    yield {"pedido_id": pedido_id, "respondida": interrupt_id}


# --- Desligamento: revogação nos quatro sistemas em paralelo -----------------


@node(name="preparar_revogacao")
async def preparar_revogacao(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    """Lista, da política, todos os times e canais que podem ter a pessoa (garantia 5)."""
    recursos = recursos_para_revogacao()
    registro.registrar(
        node_input["pedido_id"],
        "revogacao_planejada",
        {"email": node_input["email"], **recursos, "papeis_nuvem": "todas as atribuições do e-mail (GET /nuvem/papeis)"},
    )
    return {**node_input, **recursos}


@node(name="revogar_email", retry_config=RETENTATIVA_NO)
async def revogar_email(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    resultados = await sistemas.revogar_email(node_input["pedido_id"], node_input["email"])
    return {"sistema": "email", "resultados": resultados}


@node(name="revogar_github", retry_config=RETENTATIVA_NO)
async def revogar_github(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    resultados = await sistemas.revogar_github(node_input["pedido_id"], node_input["times_github"], node_input["email"])
    return {"sistema": "github", "resultados": resultados}


@node(name="revogar_chat", retry_config=RETENTATIVA_NO)
async def revogar_chat(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    resultados = await sistemas.revogar_chat(node_input["pedido_id"], node_input["canais"], node_input["email"])
    return {"sistema": "chat", "resultados": resultados}


@node(name="revogar_nuvem", retry_config=RETENTATIVA_NO)
async def revogar_nuvem(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    resultados = await sistemas.revogar_nuvem(node_input["pedido_id"], node_input["email"])
    return {"sistema": "nuvem", "resultados": resultados}


@node(name="concluir_desligamento")
async def concluir_desligamento(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    resumo = _resumir_ramos(node_input)
    registro.registrar(ctx.session.id, "desligamento_concluido", {"ramos": resumo})
    return {"concluido": True, "ramos": resumo}


# --- Admissão: política e provisionamento -------------------------------------


@node(name="aplicar_politica")
async def aplicar_politica(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    pedido = node_input["pedido"]
    acessos = calcular_acessos(pedido["time"], pedido["nivel"])
    comuns, sensiveis = separar_sensiveis(acessos)
    registro.registrar(
        node_input["pedido_id"],
        "acessos_calculados",
        {"acessos": acessos, "nao_sensiveis": comuns, "sensiveis": sensiveis},
    )
    return {**node_input, "comuns": comuns, "sensiveis": sensiveis}


@node(name="provisionar_email", retry_config=RETENTATIVA_NO)
async def provisionar_email(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    if not node_input["comuns"]["email"]:
        return {"sistema": "email", "resultados": []}
    resultado = await sistemas.criar_conta_email(node_input["pedido_id"], node_input["email"])
    return {"sistema": "email", "resultados": [resultado]}


@node(name="provisionar_github", retry_config=RETENTATIVA_NO)
async def provisionar_github(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    pid, email = node_input["pedido_id"], node_input["email"]
    resultados = await sistemas.executar_todas(
        [sistemas.adicionar_time_github(pid, t, email) for t in node_input["comuns"]["times_github"]]
    )
    return {"sistema": "github", "resultados": resultados}


@node(name="provisionar_chat", retry_config=RETENTATIVA_NO)
async def provisionar_chat(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    pid, email = node_input["pedido_id"], node_input["email"]
    resultados = await sistemas.executar_todas(
        [sistemas.adicionar_canal_chat(pid, c, email) for c in node_input["comuns"]["canais"]]
    )
    return {"sistema": "chat", "resultados": resultados}


@node(name="provisionar_nuvem", retry_config=RETENTATIVA_NO)
async def provisionar_nuvem(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    pid, email = node_input["pedido_id"], node_input["email"]
    resultados = await sistemas.executar_todas(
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


@node(name="criar_sensiveis", retry_config=RETENTATIVA_NO)
async def criar_sensiveis(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    if not node_input["necessaria"] or not node_input["aprovado"]:
        return {"sistema": "sensiveis", "resultados": [], "aprovado": node_input["aprovado"]}
    pid, email, sens = node_input["pedido_id"], node_input["email"], node_input["sensiveis"]
    chamadas = [sistemas.adicionar_time_github(pid, t, email) for t in sens.get("times_github", [])]
    chamadas += [sistemas.adicionar_canal_chat(pid, c, email) for c in sens.get("canais", [])]
    chamadas += [sistemas.atribuir_papel_nuvem(pid, p, email) for p in sens.get("papeis_nuvem", [])]
    resultados = await sistemas.executar_todas(chamadas)
    return {"sistema": "sensiveis", "resultados": resultados, "aprovado": True}


def _resumir_ramos(saidas: dict[str, Any]) -> dict[str, list[str]]:
    return {
        ramo: [f"{r['sistema']}:{r['recurso']}={r['resultado']}" for r in saida.get("resultados", [])]
        for ramo, saida in saidas.items()
    }


@node(name="concluir")
async def concluir(ctx, node_input: dict[str, Any]) -> dict[str, Any]:
    resumo = _resumir_ramos(node_input)
    registro.registrar(ctx.session.id, "provisionamento_concluido", {"ramos": resumo})
    return {"concluido": True, "ramos": resumo}


juncao = JoinNode(name="juncao")
juncao_desligamento = JoinNode(name="juncao_desligamento")

esteira_acessos = Workflow(
    name="esteira_acessos",
    edges=[
        (START, carregar_catalogo, preparar_extracao, extrator_pedido, conferir_pedido),
        (
            conferir_pedido,
            {
                ROTA_PERGUNTAR: perguntar_rh,
                ROTA_ADMISSAO: aplicar_politica,
                ROTA_DESLIGAMENTO: preparar_revogacao,
            },
        ),
        (perguntar_rh, preparar_extracao),
        (
            aplicar_politica,
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem, aprovacao_gestor),
        ),
        (aprovacao_gestor, criar_sensiveis),
        (
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem, criar_sensiveis),
            juncao,
            concluir,
        ),
        (preparar_revogacao, (revogar_email, revogar_github, revogar_chat, revogar_nuvem)),
        (
            (revogar_email, revogar_github, revogar_chat, revogar_nuvem),
            juncao_desligamento,
            concluir_desligamento,
        ),
    ],
)

app = App(
    name=NOME_APP,
    root_agent=esteira_acessos,
    resumability_config=ResumabilityConfig(is_resumable=True),
)
