"""Garantia 1: quem decide o acesso é a política, aplicada em código.

Nada aqui depende do modelo: a lista sai de `dados/politica.json` a partir do
time e do nível já conferidos. O pacote `nimbus/` não é importado; o arquivo é
lido diretamente.
"""

import json
import unicodedata
from functools import lru_cache
from typing import Any

from esteira.config import CAMINHO_POLITICA, DOMINIO_EMAIL

CATEGORIAS = ("times_github", "canais", "papeis_nuvem")
SISTEMA_DA_CATEGORIA = {"times_github": "github", "canais": "chat", "papeis_nuvem": "nuvem"}


@lru_cache(maxsize=1)
def carregar_politica() -> dict[str, Any]:
    with open(CAMINHO_POLITICA, encoding="utf-8") as arquivo:
        return json.load(arquivo)


def _somar(destino: list[str], itens: list[str]) -> None:
    for item in itens:
        if item not in destino:
            destino.append(item)


def calcular_acessos(time: str, nivel: str) -> dict[str, Any]:
    """Soma `todos` + `por_time[time]` + `por_nivel[nivel]`, sem repetir item."""
    politica = carregar_politica()
    if time not in politica["por_time"]:
        raise ValueError(f"time fora da política: {time}")
    if nivel not in politica["por_nivel"]:
        raise ValueError(f"nível fora da política: {nivel}")
    blocos = [politica.get("todos", {}), politica["por_time"][time], politica["por_nivel"][nivel]]
    acessos: dict[str, Any] = {"email": False, **{c: [] for c in CATEGORIAS}}
    for bloco in blocos:
        acessos["email"] = acessos["email"] or bool(bloco.get("email", False))
        for categoria in CATEGORIAS:
            _somar(acessos[categoria], bloco.get(categoria, []))
    return acessos


def separar_sensiveis(acessos: dict[str, Any]) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Divide os acessos em (não sensíveis, sensíveis) segundo o bloco `sensiveis`."""
    marcados = carregar_politica().get("sensiveis", {})
    comuns: dict[str, Any] = {"email": acessos["email"]}
    sensiveis: dict[str, list[str]] = {}
    for categoria in CATEGORIAS:
        lista_sensivel = set(marcados.get(categoria, []))
        comuns[categoria] = [a for a in acessos[categoria] if a not in lista_sensivel]
        sensiveis[categoria] = [a for a in acessos[categoria] if a in lista_sensivel]
    return comuns, sensiveis


def listar_sensiveis(sensiveis: dict[str, list[str]]) -> list[dict[str, str]]:
    return [
        {"sistema": SISTEMA_DA_CATEGORIA[categoria], "recurso": recurso}
        for categoria in CATEGORIAS
        for recurso in sensiveis.get(categoria, [])
    ]


def _sem_acento(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def calcular_email(nome_completo: str) -> str:
    """Regra 3: primeiro nome + último sobrenome, minúsculas, sem acento."""
    partes = [p for p in _sem_acento(nome_completo).lower().split() if p]
    partes = ["".join(c for c in p if c.isalnum()) for p in partes]
    partes = [p for p in partes if p]
    if len(partes) < 2:
        raise ValueError(f"nome sem sobrenome: {nome_completo!r}")
    return f"{partes[0]}.{partes[-1]}@{DOMINIO_EMAIL}"
