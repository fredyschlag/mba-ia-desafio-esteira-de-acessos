"""Cliente do diretório da Nimbus pelo MCP (Streamable HTTP), somente leitura.

A conferência de time, cargo, nível e colaborador é feita por código, não
pelo modelo: por isso o cliente usado é o do pacote `mcp` (ClientSession +
streamable_http_client), chamado diretamente pelos nós do workflow. O
`McpToolset` do ADK serve para entregar as ferramentas a um LlmAgent decidir
quando chamá-las, o que aqui não queremos.

Cada chamada abre uma sessão curta: o servidor registra cada consulta em
`var/diretorio-consultas.log`, e o workflow não guarda conexão entre a pausa
para o RH e a retomada (que pode acontecer depois de reiniciar a API).
"""

import json
import logging
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from esteira.config import DIRETORIO_URL

logger = logging.getLogger(__name__)


class DiretorioIndisponivel(RuntimeError):
    pass


async def _chamar(ferramenta: str, argumentos: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        async with streamable_http_client(DIRETORIO_URL) as (leitura, escrita, _):
            async with ClientSession(leitura, escrita) as sessao:
                await sessao.initialize()
                resultado = await sessao.call_tool(ferramenta, argumentos or {})
    except Exception as exc:  # transporte, conexão recusada, protocolo
        raise DiretorioIndisponivel(f"diretório MCP falhou em {ferramenta}: {exc}") from exc
    if resultado.isError:
        texto = " ".join(getattr(c, "text", "") for c in resultado.content)
        raise DiretorioIndisponivel(f"{ferramenta} devolveu erro: {texto}")
    if resultado.structuredContent is not None:
        dados = resultado.structuredContent
        # FastMCP embrulha retornos não-objeto em {"result": ...}
        return dados.get("result", dados) if set(dados) == {"result"} else dados
    texto = "".join(getattr(c, "text", "") for c in resultado.content)
    return json.loads(texto)


async def listar_times() -> list[dict[str, Any]]:
    return (await _chamar("listar_times"))["times"]


async def consultar_time(nome_ou_id: str) -> dict[str, Any] | None:
    dados = await _chamar("consultar_time", {"nome_ou_id": nome_ou_id})
    return dados if dados.get("encontrado") else None


async def listar_cargos() -> dict[str, Any]:
    """Devolve {"cargos": [{"id", "nome"}], "niveis": [...]}."""
    return await _chamar("listar_cargos")


async def consultar_colaborador(nome_ou_email: str) -> dict[str, Any] | None:
    dados = await _chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
    return dados if dados.get("encontrado") else None
