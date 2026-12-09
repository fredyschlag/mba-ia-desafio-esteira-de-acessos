"""Confere as citações de código do README.md.

Para cada citação `arquivo:inicio-fim` (ou `arquivo:linha`) do README:

1. o arquivo existe: `esteira/...`, `dados/...` etc. na raiz do repositório;
   `google/...` no site-packages do ambiente (ADK e google-genai instalados);
2. o intervalo de linhas existe no arquivo;
3. se a citação nomeia um símbolo (", função `x`", ", método `x`", ", classe
   `x`", ", constante `x`", ", grafo `x`" ou "(`x`)" logo depois), o símbolo
   está definido no arquivo e a sua definição cobre o intervalo inteiro;
4. se a citação é seguida de um bloco de código, cada linha não vazia do
   bloco aparece no intervalo, na mesma ordem (comparação sem espaços nas
   pontas).

Também confere que a versão instalada do ADK é a fixada no pyproject.toml.
Uso: `uv run python scripts/conferir_readme.py` (sai com 0 se tudo bate).
"""

import ast
import importlib.metadata
import re
import sys
import sysconfig
import tomllib
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
SITE = Path(sysconfig.get_paths()["purelib"])

CITACAO = re.compile(r"`((?:esteira|google|dados|scripts)/[\w./-]+\.(?:py|json)):(\d+)(?:-(\d+))?`")
SIMBOLO_DEPOIS = re.compile(r"^,?\s*(?:função|método|classe|constante|grafo)\s+`([\w.]+)`|^\s*\(`([\w.]+)`\)")
# ", constantes `a` e `b`": cada símbolo tem de estar inteiro dentro do intervalo.
SIMBOLOS_PLURAL = re.compile(r"^,?\s*(?:funções|constantes)\s+((?:`[\w.]+`(?:,\s*|\s+e\s+)?)+)")
ARQUIVO_SOLTO = re.compile(r"`((?:esteira|dados|scripts|testes|nimbus)/[\w./-]+\.(?:py|json|log))`")


def caminho(arquivo: str) -> Path:
    return (SITE if arquivo.startswith("google/") else RAIZ) / arquivo


def intervalos_dos_simbolos(fonte: str) -> dict[str, list[tuple[int, int]]]:
    """Nome -> [(primeira, última linha)] de funções, métodos, classes e atribuições."""
    mapa: dict[str, list[tuple[int, int]]] = {}
    for no in ast.walk(ast.parse(fonte)):
        nomes: list[str] = []
        if isinstance(no, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nomes = [no.name]
            inicio = min([no.lineno] + [d.lineno for d in no.decorator_list])
        elif isinstance(no, (ast.Assign, ast.AnnAssign)):
            alvos = no.targets if isinstance(no, ast.Assign) else [no.target]
            nomes = [a.id for a in alvos if isinstance(a, ast.Name)]
            inicio = no.lineno
        else:
            continue
        for nome in nomes:
            mapa.setdefault(nome, []).append((inicio, no.end_lineno))
    return mapa


def bloco_seguinte(linhas: list[str], i: int) -> list[str] | None:
    """Se a linha i do README é seguida (na próxima linha) por um bloco ```, devolve o bloco."""
    if i + 1 >= len(linhas) or not linhas[i + 1].startswith("```"):
        return None
    bloco = []
    for linha in linhas[i + 2 :]:
        if linha.startswith("```"):
            return bloco
        bloco.append(linha)
    return None


def main() -> int:
    readme = (RAIZ / "README.md").read_text(encoding="utf-8").splitlines()
    falhas: list[str] = []
    total = 0

    fixada = re.search(r'"google-adk==([\d.]+)"', (RAIZ / "pyproject.toml").read_text())
    instalada = importlib.metadata.version("google-adk")
    print(f"ADK fixado no pyproject: {fixada.group(1) if fixada else '?'}; instalado: {instalada}")
    if not fixada or fixada.group(1) != instalada:
        falhas.append("versão do ADK instalada difere da fixada no pyproject.toml")

    em_bloco = False
    for n, linha in enumerate(readme):
        if linha.startswith("```"):
            em_bloco = not em_bloco
            continue
        if em_bloco:
            continue
        for m in ARQUIVO_SOLTO.finditer(linha):
            arquivo = m.group(1)
            if arquivo.startswith("var/") or arquivo.endswith(".log"):
                continue
            if not caminho(arquivo).exists():
                falhas.append(f"README:{n + 1}: arquivo citado não existe: {arquivo}")
        for m in CITACAO.finditer(linha):
            total += 1
            arquivo, ini = m.group(1), int(m.group(2))
            fim = int(m.group(3) or ini)
            rotulo = f"{arquivo}:{ini}" + (f"-{fim}" if fim != ini else "")
            local = f"README:{n + 1}: {rotulo}"
            alvo = caminho(arquivo)
            if not alvo.exists():
                falhas.append(f"{local}: arquivo não existe")
                continue
            fonte = alvo.read_text(encoding="utf-8")
            linhas_fonte = fonte.splitlines()
            if not (1 <= ini <= fim <= len(linhas_fonte)):
                falhas.append(f"{local}: intervalo fora do arquivo ({len(linhas_fonte)} linhas)")
                continue
            detalhes = []

            s = SIMBOLO_DEPOIS.match(linha[m.end() :])
            if s and arquivo.endswith(".py"):
                nome = s.group(1) or s.group(2)
                cobertos = intervalos_dos_simbolos(fonte).get(nome.split(".")[-1], [])
                if not cobertos:
                    falhas.append(f"{local}: símbolo `{nome}` não definido no arquivo")
                elif not any(a <= ini and fim <= b for a, b in cobertos):
                    falhas.append(f"{local}: `{nome}` ({cobertos}) não cobre o intervalo")
                else:
                    detalhes.append(f"símbolo {nome}")
            p = SIMBOLOS_PLURAL.match(linha[m.end() :])
            if p and arquivo.endswith(".py"):
                mapa = intervalos_dos_simbolos(fonte)
                for nome in re.findall(r"`([\w.]+)`", p.group(1)):
                    if not any(ini <= a and b <= fim for a, b in mapa.get(nome, [])):
                        falhas.append(f"{local}: `{nome}` não está definido dentro do intervalo")
                    else:
                        detalhes.append(f"símbolo {nome}")

            bloco = bloco_seguinte(readme, n)
            if bloco is not None:
                trecho = [l.strip() for l in linhas_fonte[ini - 1 : fim]]
                pos = 0
                for citada in (l.strip() for l in bloco if l.strip()):
                    try:
                        pos = trecho.index(citada, pos) + 1
                    except ValueError:
                        falhas.append(f"{local}: linha citada não encontrada (na ordem) no intervalo: {citada!r}")
                        break
                else:
                    detalhes.append(f"trecho de {sum(1 for l in bloco if l.strip())} linha(s)")
            print(f"ok? {'sim' if not any(f.startswith(local) for f in falhas) else 'NÃO'}  {rotulo}  {', '.join(detalhes)}")

    print(f"\n{total} citações conferidas, {len(falhas)} falha(s).")
    for falha in falhas:
        print("FALHA", falha)
    return 1 if falhas or total == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
