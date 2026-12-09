"""Registro persistido da esteira: pedidos e trilha de auditoria (base da onda 4).

Fica num SQLite em `var/`, separado do banco de sessões do ADK. Cada etapa da
esteira acrescenta um item à trilha, em ordem, com horário, etapa e detalhe.
Nada aqui fica só em memória: a API reconstrói tudo daqui e dos eventos da
sessão depois de reiniciar.
"""

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from esteira.config import CAMINHO_REGISTRO

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS pedidos (
    pedido_id     TEXT PRIMARY KEY,
    texto         TEXT NOT NULL,
    situacao      TEXT NOT NULL,
    pedido        TEXT,
    erro          TEXT,
    criado_em     TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trilha (
    seq       INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL,
    horario   TEXT NOT NULL,
    etapa     TEXT NOT NULL,
    detalhe   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trilha_por_pedido ON trilha (pedido_id, seq);
"""

_trava = threading.Lock()


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@contextmanager
def _conexao() -> Iterator[sqlite3.Connection]:
    CAMINHO_REGISTRO.parent.mkdir(parents=True, exist_ok=True)
    with _trava:
        conexao = sqlite3.connect(CAMINHO_REGISTRO, timeout=10)
        conexao.row_factory = sqlite3.Row
        try:
            conexao.execute("PRAGMA journal_mode=WAL")
            yield conexao
            conexao.commit()
        finally:
            conexao.close()


def inicializar() -> None:
    with _conexao() as conexao:
        conexao.executescript(_ESQUEMA)


def criar_pedido(pedido_id: str, texto: str) -> None:
    momento = agora()
    with _conexao() as conexao:
        conexao.execute(
            "INSERT INTO pedidos (pedido_id, texto, situacao, criado_em, atualizado_em)"
            " VALUES (?, ?, 'em_andamento', ?, ?)",
            (pedido_id, texto, momento, momento),
        )


def obter_pedido(pedido_id: str) -> dict[str, Any] | None:
    with _conexao() as conexao:
        linha = conexao.execute("SELECT * FROM pedidos WHERE pedido_id = ?", (pedido_id,)).fetchone()
    if linha is None:
        return None
    dados = dict(linha)
    dados["pedido"] = json.loads(dados["pedido"]) if dados["pedido"] else None
    return dados


def salvar_pedido_estruturado(pedido_id: str, pedido: dict[str, Any]) -> None:
    with _conexao() as conexao:
        conexao.execute(
            "UPDATE pedidos SET pedido = ?, atualizado_em = ? WHERE pedido_id = ?",
            (json.dumps(pedido, ensure_ascii=False), agora(), pedido_id),
        )


def atualizar_situacao(pedido_id: str, situacao: str, erro: str | None = None) -> None:
    with _conexao() as conexao:
        conexao.execute(
            "UPDATE pedidos SET situacao = ?, erro = ?, atualizado_em = ? WHERE pedido_id = ?",
            (situacao, erro, agora(), pedido_id),
        )


def registrar(pedido_id: str, etapa: str, detalhe: dict[str, Any], horario: str | None = None) -> None:
    with _conexao() as conexao:
        conexao.execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, horario or agora(), etapa, json.dumps(detalhe, ensure_ascii=False)),
        )


def trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _conexao() as conexao:
        linhas = conexao.execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq",
            (pedido_id,),
        ).fetchall()
    return [{"horario": l["horario"], "etapa": l["etapa"], "detalhe": json.loads(l["detalhe"])} for l in linhas]


def ultima_tentativa(pedido_id: str, chave: str) -> int:
    """Maior número de tentativa já registrado para um acesso (0 se nenhum).

    Mantém a numeração contínua quando o RetryConfig repete o nó inteiro.
    """
    with _conexao() as conexao:
        linha = conexao.execute(
            "SELECT MAX(json_extract(detalhe, '$.tentativa')) FROM trilha"
            " WHERE pedido_id = ? AND etapa = 'chamada_sistema' AND json_extract(detalhe, '$.chave') = ?",
            (pedido_id, chave),
        ).fetchone()
    return int(linha[0] or 0)


def houve_resultado_desconhecido(pedido_id: str, chave: str) -> bool:
    """Alguma tentativa deste acesso terminou em 504/timeout (o efeito pode ter sido gravado)?"""
    with _conexao() as conexao:
        linha = conexao.execute(
            "SELECT 1 FROM trilha WHERE pedido_id = ? AND etapa = 'chamada_sistema'"
            " AND json_extract(detalhe, '$.chave') = ? AND json_extract(detalhe, '$.resultado') = 'desconhecido'"
            " LIMIT 1",
            (pedido_id, chave),
        ).fetchone()
    return linha is not None


ETAPAS_FINAIS = ("provisionamento_concluido", "desligamento_concluido")


def fluxo_concluido(pedido_id: str) -> bool:
    """O nó final do ramo (admissão ou desligamento) rodou?"""
    with _conexao() as conexao:
        linha = conexao.execute(
            f"SELECT 1 FROM trilha WHERE pedido_id = ? AND etapa IN ({','.join('?' * len(ETAPAS_FINAIS))}) LIMIT 1",
            (pedido_id, *ETAPAS_FINAIS),
        ).fetchone()
    return linha is not None


def acessos(pedido_id: str) -> dict[str, list[str]]:
    """Acessos efetivados (`sistema:recurso`), a partir dos `resultado_acesso` da trilha.

    Cada acesso entra uma vez, por mais tentativas que tenha levado.
    """
    criados: list[str] = []
    revogados: list[str] = []
    for item in trilha(pedido_id):
        if item["etapa"] != "resultado_acesso":
            continue
        detalhe = item["detalhe"]
        rotulo = f"{detalhe['sistema']}:{detalhe['recurso']}"
        if detalhe.get("resultado") in ("criado", "ja_existia") and rotulo not in criados:
            criados.append(rotulo)
        elif detalhe.get("resultado") == "revogado" and rotulo not in revogados:
            revogados.append(rotulo)
    return {"criados": criados, "revogados": revogados}
