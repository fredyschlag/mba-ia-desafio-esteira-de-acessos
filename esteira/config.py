"""Configuração da esteira: caminhos, endereços e nomes fixos.

Tudo que pode variar entre ambientes vem de variáveis de ambiente (veja
`.env.example`). Os padrões batem com os serviços da Nimbus na configuração
padrão do enunciado.
"""

import os
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
PASTA_VAR = RAIZ / "var"
CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"

# Sessões do ADK (eventos do workflow, inclusive a pausa do RequestInput).
CAMINHO_SESSOES = Path(os.environ.get("ESTEIRA_DB_SESSOES", PASTA_VAR / "esteira-sessoes.db"))
# Registro da esteira: pedidos e trilha de auditoria.
CAMINHO_REGISTRO = Path(os.environ.get("ESTEIRA_DB_REGISTRO", PASTA_VAR / "esteira-registro.db"))

SISTEMAS_URL = os.environ.get("NIMBUS_SISTEMAS_URL", "http://localhost:8100")
TIMEOUT_HTTP_S = float(os.environ.get("ESTEIRA_TIMEOUT_HTTP_S", "15"))

API_HOST = os.environ.get("ESTEIRA_HOST", "127.0.0.1")
API_PORTA = int(os.environ.get("ESTEIRA_PORTA", "8000"))

NOME_APP = "esteira_acessos"
USUARIO_RH = "rh"
DOMINIO_EMAIL = "nimbus.dev"
