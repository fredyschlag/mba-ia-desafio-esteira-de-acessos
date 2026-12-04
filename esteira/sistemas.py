"""Chamadas HTTP diretas aos quatro sistemas da Nimbus (httpx assíncrono).

Cada chamada vira um item `chamada_sistema` na trilha, com início, fim, status
HTTP e o resultado interpretado. Nesta onda uma resposta de erro interrompe o
ramo (exceção `FalhaSistema`); a retentativa idempotente é da onda 3.
"""

import uuid
from collections.abc import Callable
from typing import Any

import httpx

from esteira import registro
from esteira.config import SISTEMAS_URL, TIMEOUT_HTTP_S

# Namespace fixo para derivar chaves de idempotência estáveis entre execuções.
_NAMESPACE_IDEMPOTENCIA = uuid.UUID("6f1c2a8e-4b8d-4f7e-9a51-3c2d7e0b9a10")


class FalhaSistema(RuntimeError):
    """O sistema respondeu algo que não confirma o efeito pedido."""

    def __init__(self, sistema: str, recurso: str, status: int | None, motivo: str):
        super().__init__(f"{sistema} falhou em {recurso}: {motivo} (status {status})")
        self.sistema = sistema
        self.recurso = recurso
        self.status = status


def chave_idempotencia_chat(pedido_id: str, canal: str, email: str) -> str:
    """Mesma chave para o mesmo pedido+canal+e-mail, em qualquer tentativa ou processo."""
    return str(uuid.uuid5(_NAMESPACE_IDEMPOTENCIA, f"{pedido_id}|chat|{canal}|{email}"))


def _cliente() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=SISTEMAS_URL, timeout=TIMEOUT_HTTP_S)


async def _chamar(
    pedido_id: str,
    *,
    sistema: str,
    operacao: str,
    recurso: str,
    metodo: str,
    caminho: str,
    interpretar: dict[int, str] | Callable[[int, Any], str],
    corpo: dict[str, Any] | None = None,
    cabecalhos: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Faz a chamada, registra na trilha e devolve o resultado interpretado.

    `interpretar` mapeia o status HTTP (ou status e corpo) para o resultado
    (`criado`, `ja_existia`...). Qualquer outro status é falha.
    """
    inicio = registro.agora()
    status: int | None = None
    conteudo: Any = None
    erro: str | None = None
    try:
        async with _cliente() as cliente:
            resposta = await cliente.request(metodo, caminho, json=corpo, headers=cabecalhos)
        status = resposta.status_code
        try:
            conteudo = resposta.json() if resposta.content else None
        except ValueError:
            conteudo = resposta.text
    except httpx.HTTPError as exc:
        erro = f"{type(exc).__name__}: {exc}"
    fim = registro.agora()

    if status is None:
        resultado = "falha"
    elif callable(interpretar):
        resultado = interpretar(status, conteudo)
    else:
        resultado = interpretar.get(status, "falha")
    detalhe = {
        "sistema": sistema,
        "operacao": operacao,
        "recurso": recurso,
        "metodo": metodo,
        "caminho": caminho,
        "status": status,
        "resultado": resultado,
        "inicio": inicio,
        "fim": fim,
    }
    if cabecalhos and "Idempotency-Key" in cabecalhos:
        detalhe["idempotency_key"] = cabecalhos["Idempotency-Key"]
    if erro:
        detalhe["erro"] = erro
    registro.registrar(pedido_id, "chamada_sistema", detalhe, horario=fim)

    if resultado == "falha":
        raise FalhaSistema(sistema, recurso, status, erro or str(conteudo))
    return {"sistema": sistema, "recurso": recurso, "resultado": resultado, "status": status}


async def criar_conta_email(pedido_id: str, email: str) -> dict[str, Any]:
    # 409 = a conta já existia: o efeito desejado (conta existir) está garantido.
    return await _chamar(
        pedido_id,
        sistema="email",
        operacao="criar_conta",
        recurso=email,
        metodo="POST",
        caminho="/email/contas",
        corpo={"email": email},
        interpretar={201: "criado", 409: "ja_existia"},
    )


async def adicionar_time_github(pedido_id: str, time: str, email: str) -> dict[str, Any]:
    def interpretar(status: int, conteudo: Any) -> str:
        if status != 200:
            return "falha"
        ja_era = isinstance(conteudo, dict) and conteudo.get("ja_era_membro")
        return "ja_existia" if ja_era else "criado"

    return await _chamar(
        pedido_id,
        sistema="github",
        operacao="adicionar_membro",
        recurso=time,
        metodo="PUT",
        caminho=f"/github/times/{time}/membros/{email}",
        interpretar=interpretar,
    )


async def adicionar_canal_chat(pedido_id: str, canal: str, email: str) -> dict[str, Any]:
    chave = chave_idempotencia_chat(pedido_id, canal, email)
    return await _chamar(
        pedido_id,
        sistema="chat",
        operacao="adicionar_membro",
        recurso=canal,
        metodo="POST",
        caminho=f"/chat/canais/{canal}/membros",
        corpo={"email": email},
        cabecalhos={"Idempotency-Key": chave},
        interpretar={201: "criado", 200: "ja_existia"},
    )


async def atribuir_papel_nuvem(pedido_id: str, papel: str, email: str) -> dict[str, Any]:
    # TODO(onda 3): a nuvem não tem idempotência; antes de repetir uma
    # atribuição, consultar GET /nuvem/papeis?email=... para não duplicar.
    return await _chamar(
        pedido_id,
        sistema="nuvem",
        operacao="atribuir_papel",
        recurso=papel,
        metodo="POST",
        caminho="/nuvem/papeis",
        corpo={"email": email, "papel": papel},
        interpretar={201: "criado"},
    )
