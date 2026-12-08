"""Sobe a API: `uv run python -m esteira` (da raiz do projeto).

O `.env` da raiz é carregado em `esteira.config`.
"""

import uvicorn

from esteira.config import API_HOST, API_PORTA, MODELO_ATIVO, PERFIL_MODELO


def main() -> None:
    print(f"Esteira de acessos em http://localhost:{API_PORTA} (extrator: {MODELO_ATIVO}, perfil {PERFIL_MODELO})")
    uvicorn.run("esteira.api:app", host=API_HOST, port=API_PORTA)


if __name__ == "__main__":
    main()
