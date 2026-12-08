"""Agente que lê o pedido do RH em texto livre e devolve o pedido estruturado.

O modelo só extrai: não decide acesso e não confere nada. As listas de times,
cargos e níveis entram na instrução (vindas do diretório pelo MCP, por um nó
de código) para o modelo normalizar para ids; a conferência de verdade é feita
depois, por código, também pelo MCP (`conferir_pedido` em workflow.py).

Repetição controlada: `_validar_resposta` (after_model_callback) recusa
resposta vazia ou fora do esquema levantando `ExtracaoInvalida`, e o
`retry_config` do próprio nó repete a chamada até `TENTATIVAS_EXTRATOR` vezes.
Cada chamada e cada recusa ficam na trilha.
"""

import logging
from typing import Any, Literal

from google.adk.agents import LlmAgent
from google.adk.workflow import RetryConfig
from google.genai import types
from pydantic import BaseModel, Field, ValidationError

from esteira import registro
from esteira.config import ATRASO_INICIAL_EXTRATOR_S, MODELO_ATIVO, TENTATIVAS_EXTRATOR

logger = logging.getLogger(__name__)

CHAVE_CATALOGO = "catalogo_diretorio"


class ExtracaoInvalida(RuntimeError):
    """O modelo respondeu vazio ou fora do esquema."""


class PedidoExtraido(BaseModel):
    """Pedido estruturado. Campo não citado no texto fica null, nunca inventado."""

    tipo: Literal["admissao", "desligamento"] | None = Field(
        default=None, description="admissao ou desligamento; null se o texto não deixar claro"
    )
    pessoa: str | None = Field(default=None, description="nome completo da pessoa, como escrito no texto")
    time: str | None = Field(
        default=None,
        description=(
            "equipe (time) da Nimbus em que a pessoa trabalha, NÃO é data nem horário: id do time da lista,"
            " ou o nome citado se não estiver na lista"
        ),
    )
    cargo: str | None = Field(default=None, description="id do cargo da lista, ou o cargo citado se não estiver na lista")
    nivel: str | None = Field(default=None, description="junior, pleno ou senior, ou o nível citado se for outro")


INSTRUCAO_BASE = """\
Você lê pedidos do RH da Nimbus escritos em português e devolve só o JSON do pedido estruturado.

Regras:
- tipo: "admissao" para entrada de alguém, "desligamento" para saída. Se não der para saber, null.
- pessoa: o nome completo da pessoa, exatamente como escrito, com acentos e maiúsculas.
- time: a EQUIPE da Nimbus (em português, "time"), nunca data ou horário. Aparece como
  "no time de Risco", "time Plataforma", "do time de Dados". Devolva o id do time da lista
  abaixo quando o texto citar esse time pelo id ou pelo nome.
  Se o texto citar um time que NÃO está na lista, devolva o nome citado, sem trocar por outro.
  Se o texto não citar time, devolva null.
- cargo: o id do cargo da lista abaixo, aceitando feminino e masculino
  ("engenheira de software" é "engenheiro-de-software"). Cargo citado que não está na lista:
  devolva o cargo citado. Cargo não citado: null.
- nivel: "junior", "pleno" ou "senior", aceitando feminino, acento e abreviação
  ("plena" é "pleno", "júnior" é "junior", "sênior" é "senior"). Nível citado que não é um desses:
  devolva o nível citado. Nível não citado: null.
- No desligamento, time, cargo e nível ficam null, a menos que o texto os cite.
- Datas, saudações e outros detalhes não entram no JSON.
- Nunca invente nem deduza um valor que o texto não diz. Na dúvida, null.
- Se vierem respostas do RH a perguntas anteriores, use-as para completar ou corrigir o pedido.
  Quando houver mais de uma resposta sobre o mesmo dado, vale a mais recente.

Times do diretório (id: nome):
{times}

Cargos do diretório (id: nome):
{cargos}

Níveis válidos: {niveis}
"""


def montar_instrucao(catalogo: dict[str, Any]) -> str:
    times = "\n".join(f"- {t['id']}: {t['nome']}" for t in catalogo["times"])
    cargos = "\n".join(f"- {c['id']}: {c['nome']}" for c in catalogo["cargos"])
    return INSTRUCAO_BASE.format(times=times, cargos=cargos, niveis=", ".join(catalogo["niveis"]))


def montar_entrada(texto: str, perguntas_respostas: list[dict[str, str]]) -> str:
    """Texto do pedido mais as perguntas já feitas ao RH e as respostas, em ordem."""
    partes = [f"Pedido do RH:\n{texto}"]
    if perguntas_respostas:
        linhas = [f"- Pergunta: {pr['pergunta']}\n  Resposta: {pr['resposta']}" for pr in perguntas_respostas]
        partes.append("Respostas do RH a perguntas anteriores (em ordem):\n" + "\n".join(linhas))
    return "\n\n".join(partes)


def _instrucao(contexto) -> str:
    # Instrução dinâmica: lê do estado da sessão o catálogo gravado pelo nó
    # `carregar_catalogo`, que consultou o diretório pelo MCP.
    return montar_instrucao(contexto.state[CHAVE_CATALOGO])


def _texto_da_resposta(resposta) -> str:
    conteudo = getattr(resposta, "content", None)
    if not conteudo or not conteudo.parts:
        return ""
    return "".join(p.text for p in conteudo.parts if p.text and not p.thought)


def _validar_resposta(callback_context, llm_response):
    """after_model_callback: registra a chamada e recusa resposta vazia ou fora do esquema."""
    if getattr(llm_response, "partial", False):
        return None
    pedido_id = callback_context.session.id
    texto = _texto_da_resposta(llm_response)
    uso = getattr(llm_response, "usage_metadata", None)
    detalhe: dict[str, Any] = {
        "modelo": MODELO_ATIVO,
        "tokens_entrada": getattr(uso, "prompt_token_count", None),
        "tokens_saida": getattr(uso, "candidates_token_count", None),
    }
    motivo = None
    if not texto.strip():
        motivo = "resposta vazia"
    else:
        try:
            PedidoExtraido.model_validate_json(texto.strip().removeprefix("```json").removesuffix("```"))
        except ValidationError as exc:
            motivo = f"fora do esquema: {exc.errors()[0]['msg']}"
    if motivo:
        registro.registrar(pedido_id, "extracao_invalida", {**detalhe, "motivo": motivo, "resposta": texto[:500]})
        raise ExtracaoInvalida(motivo)
    registro.registrar(pedido_id, "chamada_modelo", {**detalhe, "resultado": "ok"})
    return None


def _registrar_erro_modelo(callback_context, llm_request, error):
    """on_model_error_callback: deixa o erro (429, 5xx...) na trilha e o propaga para a retentativa."""
    registro.registrar(
        callback_context.session.id,
        "erro_modelo",
        {"modelo": MODELO_ATIVO, "erro": f"{type(error).__name__}: {str(error)[:300]}"},
    )
    return None


def criar_agente_extrator(modelo: str = MODELO_ATIVO) -> LlmAgent:
    return LlmAgent(
        name="extrator_pedido",
        model=modelo,
        description="Extrai o pedido estruturado do texto livre do RH.",
        instruction=_instrucao,
        output_schema=PedidoExtraido,
        include_contents="none",
        generate_content_config=types.GenerateContentConfig(temperature=0),
        after_model_callback=_validar_resposta,
        on_model_error_callback=_registrar_erro_modelo,
        retry_config=RetryConfig(
            max_attempts=TENTATIVAS_EXTRATOR,
            initial_delay=ATRASO_INICIAL_EXTRATOR_S,
            backoff_factor=4.0,
            jitter=0.0,
            exceptions=["ExtracaoInvalida", "ClientError", "ServerError"],
        ),
    )
