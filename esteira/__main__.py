"""Sobe a API: `uv run python -m esteira` (da raiz do projeto)."""

from dotenv import load_dotenv

load_dotenv()

import uvicorn  # noqa: E402

from esteira.config import API_HOST, API_PORTA  # noqa: E402


def main() -> None:
    print(f"Esteira de acessos em http://localhost:{API_PORTA}")
    uvicorn.run("esteira.api:app", host=API_HOST, port=API_PORTA)


if __name__ == "__main__":
    main()
