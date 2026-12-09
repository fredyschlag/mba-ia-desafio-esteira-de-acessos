"""Chamadas aos quatro sistemas da Nimbus, com retentativa idempotente (garantias 3 e 5).

Política de retentativa (duas camadas, veja também `RETENTATIVA_NO` em
workflow.py):

1. Laço próprio, por chamada, aqui (`_com_retentativa`). Cada acesso (uma
   conta, um time, um canal, um papel, uma atribuição) é repetido sozinho,
   sem refazer os outros do mesmo nó, com espera exponencial curta
   (`ESPERA_INICIAL_SISTEMA_S` dobrando até `ESPERA_MAX_SISTEMA_S`, com ruído
   de 20%) por até `TENTATIVAS_SISTEMA` tentativas. Como o laço fica dentro
   do nó, uma falha transitória nunca chega ao workflow e não cancela os
   ramos irmãos.
2. Se o laço esgotar (sistema fora do ar por mais tempo), levanta
   `SistemaIndisponivel`, e o `RetryConfig` do nó repete o nó INTEIRO depois
   de uma pausa maior. Por isso o corpo de cada nó é idempotente como um
   todo: toda operação abaixo pode ser repetida do zero sem efeito duplicado.

Falha transitória: 503 (`indisponivel`, sem efeito), 504 e timeout
(`desconhecido`: o efeito PODE ter sido gravado), queda de conexão no meio da
chamada (`desconhecido`) e conexão recusada (`erro_conexao`, a requisição não
saiu). Qualquer outro status inesperado é falha permanente (`FalhaSistema`),
sem retentativa: repetir um 4xx não conserta nada.

Idempotência por sistema (cada repetição tem de ser inofensiva):

- E-mail: POST /email/contas responde 201 (criado) ou 409 (já existia).
  DELETE responde 204 (removido) ou 404 (já removido).
- GitHub: PUT e DELETE são idempotentes por natureza; `ja_era_membro` diz se
  a pessoa já estava no time.
- Chat: POST com `Idempotency-Key` estável (pedido + canal + e-mail), igual
  em toda tentativa e em todo processo; a repetição devolve 200 com o registro
  anterior, que é sucesso. DELETE remove todos os registros do e-mail no canal.
- Nuvem: sem chave de idempotência. Antes de CADA tentativa de criar
  (inclusive a primeira e a repetição do nó inteiro), consulta
  GET /nuvem/papeis?email= e só cria o papel se ele não estiver lá. No
  desligamento, lista as atribuições da pessoa, remove cada id (404 numa
  repetição é "já removido") e confirma por GET que não sobrou nada.

Quando uma tentativa anterior do mesmo acesso terminou em `desconhecido` e a
repetição encontra o efeito pronto (409, 200 do chat, `ja_era_membro`, papel
já listado, 404 na remoção), o resultado é contado como efeito desta esteira
(`criado`/`revogado`, com `reconciliado: true`), não como algo pré-existente.

Trilha: cada tentativa vira um item `chamada_sistema` (sistema, operação,
recurso, tentativa, status, resultado, início e fim), inclusive as consultas
de reconciliação e as tentativas que falharam. Cada acesso concluído vira um
item `resultado_acesso`, de onde saem `acessos.criados` e `acessos.revogados`.
"""

import asyncio
import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from esteira import registro
from esteira.config import (
    ESPERA_INICIAL_SISTEMA_S,
    ESPERA_MAX_SISTEMA_S,
    RODADAS_REVOGACAO,
    SISTEMAS_URL,
    TENTATIVAS_SISTEMA,
    TIMEOUT_HTTP_S,
)

# Namespace fixo para derivar chaves de idempotência estáveis entre execuções.
_NAMESPACE_IDEMPOTENCIA = uuid.UUID("6f1c2a8e-4b8d-4f7e-9a51-3c2d7e0b9a10")

# Resultado de uma tentativa.
CRIADO = "criado"
JA_EXISTIA = "ja_existia"
REVOGADO = "revogado"
JA_REMOVIDO = "ja_removido"
CONSULTA = "consulta"
INDISPONIVEL = "indisponivel"  # 503: o sistema recusou sem efeito
DESCONHECIDO = "desconhecido"  # 504, timeout, conexão caída: o efeito pode ter sido gravado
ERRO_CONEXAO = "erro_conexao"  # conexão recusada: a requisição não saiu
FALHA = "falha"
TRANSITORIOS = frozenset({INDISPONIVEL, DESCONHECIDO, ERRO_CONEXAO})


class FalhaSistema(RuntimeError):
    """Resposta que não confirma o efeito e que repetir não resolve (ex.: 4xx inesperado)."""

    def __init__(self, sistema: str, recurso: str, status: int | None, motivo: str):
        super().__init__(f"{sistema} falhou em {recurso}: {motivo} (status {status})")
        self.sistema = sistema
        self.recurso = recurso
        self.status = status


class SistemaIndisponivel(RuntimeError):
    """O laço por chamada esgotou as tentativas; o RetryConfig do nó repete o nó inteiro."""


class _FalhaTransitoria(Exception):
    def __init__(self, resultado: str, status: int | None):
        super().__init__(f"{resultado} (status {status})")
        self.resultado = resultado
        self.status = status


@dataclass(frozen=True)
class _Tentativa:
    pedido_id: str
    sistema: str
    operacao: str
    recurso: str  # o que aparece em acessos (time, canal, papel, e-mail)
    alvo: str  # o que identifica a escrita (igual ao recurso, ou o id da atribuição)
    numero: int

    @property
    def chave(self) -> str:
        return f"{self.sistema}|{self.operacao}|{self.alvo}"


def chave_idempotencia_chat(pedido_id: str, canal: str, email: str) -> str:
    """Mesma chave para o mesmo pedido+canal+e-mail, em qualquer tentativa ou processo."""
    return str(uuid.uuid5(_NAMESPACE_IDEMPOTENCIA, f"{pedido_id}|chat|{canal}|{email}"))


def _cliente() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=SISTEMAS_URL, timeout=TIMEOUT_HTTP_S)


def _espera(tentativa: int) -> float:
    base = min(ESPERA_MAX_SISTEMA_S, ESPERA_INICIAL_SISTEMA_S * 2 ** (tentativa - 1))
    return round(base * random.uniform(0.8, 1.2), 2)


async def _requisitar(
    t: _Tentativa,
    metodo: str,
    caminho: str,
    *,
    interpretar: dict[int, str] | Callable[[int, Any], str],
    operacao: str | None = None,
    corpo: dict[str, Any] | None = None,
    cabecalhos: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    resumir: Callable[[Any], dict[str, Any]] | None = None,
) -> Any:
    """Uma chamada HTTP: registra na trilha e devolve o conteúdo, ou levanta.

    Levanta `_FalhaTransitoria` (503, 504, timeout, conexão) ou `FalhaSistema`
    (status inesperado). `t.resultado` fica no detalhe da trilha.
    """
    inicio = registro.agora()
    status: int | None = None
    conteudo: Any = None
    erro: str | None = None
    resultado: str
    try:
        async with _cliente() as cliente:
            resposta = await cliente.request(metodo, caminho, json=corpo, headers=cabecalhos, params=params)
        status = resposta.status_code
        try:
            conteudo = resposta.json() if resposta.content else None
        except ValueError:
            conteudo = resposta.text
        if status == 503:
            resultado = INDISPONIVEL
        elif status == 504:
            resultado = DESCONHECIDO
        elif callable(interpretar):
            resultado = interpretar(status, conteudo)
        else:
            resultado = interpretar.get(status, FALHA)
    except httpx.ConnectError as exc:  # inclui conexão recusada: nada foi enviado
        erro, resultado = f"{type(exc).__name__}: {exc}", ERRO_CONEXAO
    except (httpx.TimeoutException, httpx.TransportError) as exc:  # timeout de leitura, conexão caída
        erro, resultado = f"{type(exc).__name__}: {exc}", DESCONHECIDO
    fim = registro.agora()

    detalhe: dict[str, Any] = {
        "sistema": t.sistema,
        "operacao": operacao or t.operacao,
        "recurso": t.recurso,
        "tentativa": t.numero,
        "metodo": metodo,
        "caminho": caminho,
        "status": status,
        "resultado": resultado,
        "inicio": inicio,
        "fim": fim,
        "chave": t.chave,
    }
    if t.alvo != t.recurso:
        detalhe["alvo"] = t.alvo
    if cabecalhos and "Idempotency-Key" in cabecalhos:
        detalhe["idempotency_key"] = cabecalhos["Idempotency-Key"]
    if erro:
        detalhe["erro"] = erro
    if resumir and resultado == CONSULTA:
        detalhe.update(resumir(conteudo))
    registro.registrar(t.pedido_id, "chamada_sistema", detalhe, horario=fim)

    if resultado in TRANSITORIOS:
        raise _FalhaTransitoria(resultado, status)
    if resultado == FALHA:
        raise FalhaSistema(t.sistema, t.recurso, status, erro or str(conteudo))
    return conteudo if resultado == CONSULTA else resultado


async def _com_retentativa(
    pedido_id: str,
    *,
    sistema: str,
    operacao: str,
    recurso: str,
    tentar: Callable[[_Tentativa], Awaitable[Any]],
    alvo: str | None = None,
    efetivo: bool = True,
) -> Any:
    """Laço de retentativa de um acesso. `tentar` faz UMA tentativa completa.

    Com `efetivo`, grava `resultado_acesso` ao concluir e converte "já
    existia"/"já removido" em efeito desta esteira quando uma tentativa
    anterior do mesmo acesso teve resultado desconhecido.
    """
    alvo = alvo or recurso
    base = _Tentativa(pedido_id, sistema, operacao, recurso, alvo, 0)
    # Numeração contínua mesmo quando o RetryConfig repete o nó inteiro.
    anteriores = registro.ultima_tentativa(pedido_id, base.chave)
    ultimo: _FalhaTransitoria | None = None
    for i in range(1, TENTATIVAS_SISTEMA + 1):
        t = _Tentativa(pedido_id, sistema, operacao, recurso, alvo, anteriores + i)
        try:
            resultado = await tentar(t)
        except _FalhaTransitoria as exc:
            ultimo = exc
            if i < TENTATIVAS_SISTEMA:
                await asyncio.sleep(_espera(i))
            continue
        if not efetivo:
            return resultado
        reconciliado = False
        if resultado in (JA_EXISTIA, JA_REMOVIDO) and registro.houve_resultado_desconhecido(pedido_id, base.chave):
            resultado = CRIADO if resultado == JA_EXISTIA else REVOGADO
            reconciliado = True
        final = {
            "sistema": sistema,
            "operacao": operacao,
            "recurso": recurso,
            "resultado": resultado,
            "tentativas": t.numero,
            "reconciliado": reconciliado,
        }
        if alvo != recurso:
            final["alvo"] = alvo
        registro.registrar(pedido_id, "resultado_acesso", final)
        return final
    registro.registrar(
        pedido_id,
        "tentativas_esgotadas",
        {"sistema": sistema, "operacao": operacao, "recurso": recurso, "ultimo": str(ultimo)},
    )
    raise SistemaIndisponivel(f"{sistema} sem resposta em {operacao} {recurso} após {TENTATIVAS_SISTEMA} tentativas")


# --- Admissão ------------------------------------------------------------------


async def criar_conta_email(pedido_id: str, email: str) -> dict[str, Any]:
    async def tentar(t: _Tentativa) -> str:
        # 409 = a conta já existe: o efeito desejado está garantido.
        return await _requisitar(
            t, "POST", "/email/contas", corpo={"email": email}, interpretar={201: CRIADO, 409: JA_EXISTIA}
        )

    return await _com_retentativa(pedido_id, sistema="email", operacao="criar_conta", recurso=email, tentar=tentar)


async def adicionar_time_github(pedido_id: str, time: str, email: str) -> dict[str, Any]:
    def interpretar(status: int, conteudo: Any) -> str:
        if status != 200:
            return FALHA
        return JA_EXISTIA if isinstance(conteudo, dict) and conteudo.get("ja_era_membro") else CRIADO

    async def tentar(t: _Tentativa) -> str:
        # PUT é idempotente: repetir só devolve ja_era_membro=true.
        return await _requisitar(t, "PUT", f"/github/times/{time}/membros/{email}", interpretar=interpretar)

    return await _com_retentativa(pedido_id, sistema="github", operacao="adicionar_membro", recurso=time, tentar=tentar)


async def adicionar_canal_chat(pedido_id: str, canal: str, email: str) -> dict[str, Any]:
    chave = chave_idempotencia_chat(pedido_id, canal, email)

    async def tentar(t: _Tentativa) -> str:
        # A mesma Idempotency-Key em toda tentativa: a repetição devolve 200
        # com o registro anterior em vez de criar outro.
        return await _requisitar(
            t,
            "POST",
            f"/chat/canais/{canal}/membros",
            corpo={"email": email},
            cabecalhos={"Idempotency-Key": chave},
            interpretar={201: CRIADO, 200: JA_EXISTIA},
        )

    return await _com_retentativa(pedido_id, sistema="chat", operacao="adicionar_membro", recurso=canal, tentar=tentar)


def _resumo_papeis(email: str) -> Callable[[Any], dict[str, Any]]:
    def resumir(conteudo: Any) -> dict[str, Any]:
        atribuicoes = [a for a in (conteudo or {}).get("atribuicoes", []) if a.get("email") == email]
        return {"encontrados": [f"{a['papel']}#{a['id']}" for a in atribuicoes]}

    return resumir


async def _papeis_da_pessoa(t: _Tentativa, email: str) -> list[dict[str, Any]]:
    conteudo = await _requisitar(
        t,
        "GET",
        "/nuvem/papeis",
        operacao="consultar_papeis",
        params={"email": email},
        interpretar={200: CONSULTA},
        resumir=_resumo_papeis(email),
    )
    return [a for a in (conteudo or {}).get("atribuicoes", []) if a.get("email") == email]


async def atribuir_papel_nuvem(pedido_id: str, papel: str, email: str) -> dict[str, Any]:
    async def tentar(t: _Tentativa) -> str:
        # Reconciliação ANTES de cada tentativa: a nuvem não tem chave de
        # idempotência, e um 504/timeout anterior pode ter gravado o papel.
        if any(a["papel"] == papel for a in await _papeis_da_pessoa(t, email)):
            return JA_EXISTIA
        return await _requisitar(
            t, "POST", "/nuvem/papeis", corpo={"email": email, "papel": papel}, interpretar={201: CRIADO}
        )

    return await _com_retentativa(pedido_id, sistema="nuvem", operacao="atribuir_papel", recurso=papel, tentar=tentar)


# --- Desligamento --------------------------------------------------------------


async def _consultar(pedido_id: str, sistema: str, operacao: str, recurso: str, **kwargs: Any) -> Any:
    """Leitura com a mesma retentativa (leituras não sofrem as falhas simuladas, mas a rede sim)."""

    async def tentar(t: _Tentativa) -> Any:
        return await _requisitar(t, "GET", interpretar={200: CONSULTA}, **kwargs)

    return await _com_retentativa(
        pedido_id, sistema=sistema, operacao=operacao, recurso=recurso, tentar=tentar, efetivo=False
    )


async def _revogar_ate_confirmar(
    listar: Callable[[], Awaitable[list[Any]]],
    revogar: Callable[[Any], Awaitable[dict[str, Any]]],
    sistema: str,
) -> list[dict[str, Any]]:
    """Lista o que a pessoa tem, revoga tudo em paralelo e lista de novo até não sobrar nada.

    A última listagem vazia é a confirmação de que o desligamento não deixou sobra.
    """
    resultados: list[dict[str, Any]] = []
    for _ in range(RODADAS_REVOGACAO):
        presentes = await listar()
        if not presentes:
            return resultados
        resultados += await executar_todas([revogar(item) for item in presentes])
    sobra = await listar()
    if sobra:
        raise SistemaIndisponivel(f"{sistema}: ainda há acessos após {RODADAS_REVOGACAO} rodadas: {sobra}")
    return resultados


async def revogar_email(pedido_id: str, email: str) -> list[dict[str, Any]]:
    async def listar() -> list[str]:
        conteudo = await _consultar(
            pedido_id,
            "email",
            "consultar_contas",
            email,
            caminho="/email/contas",
            resumir=lambda c: {"encontrado": email in (c or {}).get("contas", [])},
        )
        return [email] if email in (conteudo or {}).get("contas", []) else []

    async def revogar(_: str) -> dict[str, Any]:
        async def tentar(t: _Tentativa) -> str:
            # 204 = removida agora; 404 numa repetição = já removida.
            return await _requisitar(
                t, "DELETE", f"/email/contas/{email}", interpretar={204: REVOGADO, 404: JA_REMOVIDO}
            )

        return await _com_retentativa(pedido_id, sistema="email", operacao="remover_conta", recurso=email, tentar=tentar)

    return await _revogar_ate_confirmar(listar, revogar, "email")


async def revogar_github(pedido_id: str, times: list[str], email: str) -> list[dict[str, Any]]:
    async def eh_membro(time: str) -> bool:
        conteudo = await _consultar(
            pedido_id,
            "github",
            "consultar_membros",
            time,
            caminho=f"/github/times/{time}/membros",
            resumir=lambda c: {"encontrado": email in (c or {}).get("membros", [])},
        )
        return email in (conteudo or {}).get("membros", [])

    async def listar() -> list[str]:
        presencas = await asyncio.gather(*(eh_membro(t) for t in times))
        return [t for t, presente in zip(times, presencas) if presente]

    async def revogar(time: str) -> dict[str, Any]:
        async def tentar(t: _Tentativa) -> str:
            # DELETE é idempotente: sempre 204, e só mexe no par time+e-mail.
            return await _requisitar(t, "DELETE", f"/github/times/{time}/membros/{email}", interpretar={204: REVOGADO})

        return await _com_retentativa(pedido_id, sistema="github", operacao="remover_membro", recurso=time, tentar=tentar)

    return await _revogar_ate_confirmar(listar, revogar, "github")


async def revogar_chat(pedido_id: str, canais: list[str], email: str) -> list[dict[str, Any]]:
    def contar(conteudo: Any) -> int:
        return sum(1 for r in (conteudo or {}).get("registros", []) if r.get("email") == email)

    async def registros(canal: str) -> int:
        conteudo = await _consultar(
            pedido_id,
            "chat",
            "consultar_membros",
            canal,
            caminho=f"/chat/canais/{canal}/membros",
            resumir=lambda c: {"registros_da_pessoa": contar(c)},
        )
        return contar(conteudo)

    async def listar() -> list[str]:
        contagens = await asyncio.gather(*(registros(c) for c in canais))
        return [c for c, n in zip(canais, contagens) if n]

    async def revogar(canal: str) -> dict[str, Any]:
        async def tentar(t: _Tentativa) -> str:
            # DELETE remove todos os registros do e-mail no canal; repetir é inofensivo.
            return await _requisitar(t, "DELETE", f"/chat/canais/{canal}/membros/{email}", interpretar={204: REVOGADO})

        return await _com_retentativa(pedido_id, sistema="chat", operacao="remover_membro", recurso=canal, tentar=tentar)

    return await _revogar_ate_confirmar(listar, revogar, "chat")


async def revogar_nuvem(pedido_id: str, email: str) -> list[dict[str, Any]]:
    async def listar() -> list[dict[str, Any]]:
        async def tentar(t: _Tentativa) -> list[dict[str, Any]]:
            return await _papeis_da_pessoa(t, email)

        return await _com_retentativa(
            pedido_id, sistema="nuvem", operacao="consultar_papeis", recurso=email, tentar=tentar, efetivo=False
        )

    async def revogar(atribuicao: dict[str, Any]) -> dict[str, Any]:
        id_atr = atribuicao["id"]

        async def tentar(t: _Tentativa) -> str:
            # Só ids que a listagem filtrada por e-mail devolveu: nada de outra pessoa.
            # 404 numa repetição = a tentativa anterior já removeu.
            return await _requisitar(
                t, "DELETE", f"/nuvem/papeis/{id_atr}", interpretar={204: REVOGADO, 404: JA_REMOVIDO}
            )

        return await _com_retentativa(
            pedido_id,
            sistema="nuvem",
            operacao="remover_atribuicao",
            recurso=atribuicao["papel"],
            alvo=id_atr,
            tentar=tentar,
        )

    return await _revogar_ate_confirmar(listar, revogar, "nuvem")


# --- Utilitário ----------------------------------------------------------------


async def executar_todas(chamadas: list[Awaitable[Any]]) -> list[Any]:
    """Roda as chamadas em paralelo e só levanta depois que todas voltaram."""
    resultados = await asyncio.gather(*chamadas, return_exceptions=True)
    erros = [r for r in resultados if isinstance(r, BaseException)]
    if erros:
        raise erros[0]
    return list(resultados)
