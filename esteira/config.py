"""Configuração da esteira: caminhos, endereços, modelos e nomes fixos.

Tudo que pode variar entre ambientes vem de variáveis de ambiente (veja
`.env.example`), carregadas do `.env` da raiz. Os padrões batem com os
serviços da Nimbus na configuração padrão do enunciado.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")


def _env(nome: str, padrao: str) -> str:
    """Lê a variável; vazia conta como ausente (o .env.example traz campos vazios)."""
    return os.environ.get(nome) or padrao


PASTA_VAR = RAIZ / "var"
CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"

# Sessões do ADK (eventos do workflow, inclusive as pausas do RequestInput).
CAMINHO_SESSOES = Path(_env("ESTEIRA_DB_SESSOES", str(PASTA_VAR / "esteira-sessoes.db")))
# Registro da esteira: pedidos e trilha de auditoria.
CAMINHO_REGISTRO = Path(_env("ESTEIRA_DB_REGISTRO", str(PASTA_VAR / "esteira-registro.db")))

SISTEMAS_URL = _env("NIMBUS_SISTEMAS_URL", "http://localhost:8100")
DIRETORIO_URL = _env("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp")
TIMEOUT_HTTP_S = float(_env("ESTEIRA_TIMEOUT_HTTP_S", "15"))

API_HOST = _env("ESTEIRA_HOST", "127.0.0.1")
API_PORTA = int(_env("ESTEIRA_PORTA", "8000"))

# Modelos Gemini (não são segredo). A cota diária do plano gratuito é por
# modelo, então um modelo serve ao desenvolvimento e outro à validação.
MODELO_EXTRATOR = _env("ESTEIRA_MODELO_EXTRATOR", "gemini-3.5-flash-lite")  # desenvolvimento
MODELO_VALIDACAO = _env("ESTEIRA_MODELO_VALIDACAO", "gemini-3.1-flash-lite")  # validação
# "desenvolvimento" usa ESTEIRA_MODELO_EXTRATOR; "validacao" usa ESTEIRA_MODELO_VALIDACAO.
PERFIL_MODELO = _env("ESTEIRA_PERFIL_MODELO", "desenvolvimento")
MODELO_ATIVO = MODELO_VALIDACAO if PERFIL_MODELO == "validacao" else MODELO_EXTRATOR

# Tentativas do agente extrator quando a resposta vem vazia, fora do esquema ou
# o modelo devolve erro transitório (429/5xx).
TENTATIVAS_EXTRATOR = int(_env("ESTEIRA_TENTATIVAS_EXTRATOR", "3"))
ATRASO_INICIAL_EXTRATOR_S = float(_env("ESTEIRA_ATRASO_EXTRATOR_S", "2"))

NOME_APP = "esteira_acessos"
USUARIO_RH = "rh"
DOMINIO_EMAIL = "nimbus.dev"
