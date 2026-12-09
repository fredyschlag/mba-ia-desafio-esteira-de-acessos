# Esteira de acessos da Nimbus

Um pedido do RH em texto livre vira exatamente os acessos previstos em `dados/politica.json`, criados uma única vez nos quatro sistemas, em paralelo, com aprovação do gestor para o que é sensível. Feita com Google ADK 2.14.1 (workflow em grafo), uma API FastAPI e um único agente LLM que só lê o pedido.

A regra que guia o código: **o modelo lê o pedido, a política decide o acesso e o código garante que ele aconteça uma vez só.**

Convenção das citações: `arquivo:início-fim` aponta linhas do repositório; as citações `google/adk/...` e `google/genai/...` apontam o código instalado do ADK 2.14.1 e do google-genai 2.34.0, relativas a `.venv/lib/python3.12/site-packages/`. Todas são conferidas pelo script descrito em [Conferência das citações](#conferência-das-citações).

## Arquitetura

### Visão geral

```
POST /pedidos ─┐                        esteira/api.py (FastAPI, contrato)
POST .../respostas ─┤──▶ Esteira ──▶ Runner(App) ──▶ Workflow esteira_acessos
GET  /pedidos/{id} ─┘    esteira/servico.py          esteira/workflow.py
                              │                          │
          SqliteSessionService (var/esteira-sessoes.db)  ├─▶ diretório MCP  :8765/mcp  (esteira/diretorio.py)
          registro + trilha    (var/esteira-registro.db) ├─▶ sistemas HTTP  :8100      (esteira/sistemas.py)
                                                         └─▶ Gemini (só o nó extrator_pedido)
```

| Módulo | Papel |
|---|---|
| `esteira/api.py` | As quatro rotas do contrato; traduz exceções em 404, 409 e 422. |
| `esteira/servico.py` | Execução personalizada: abre a sessão, roda o `Runner`, responde a pausa pendente e decide a `situacao` pelo que ficou persistido. |
| `esteira/workflow.py` | O grafo, os nós de código e o `App` com `ResumabilityConfig`. |
| `esteira/extrator.py` | O único agente (`LlmAgent` com `output_schema`), com validação da resposta e tratamento de 429. |
| `esteira/diretorio.py` | Cliente MCP (Streamable HTTP) do diretório, usado pelos nós de código. |
| `esteira/politica.py` | Cálculo da lista de acessos, separação dos sensíveis, recursos de revogação e regra do e-mail. |
| `esteira/sistemas.py` | Chamadas aos quatro sistemas com retentativa idempotente e registro de cada tentativa. |
| `esteira/registro.py` | SQLite com os pedidos e a trilha de auditoria. |
| `esteira/config.py` | Variáveis do `.env`, caminhos e modelos. |

### O grafo do workflow

```
START
  └─ carregar_catalogo ........ código: listar_times + listar_cargos pelo MCP
      └─ preparar_extracao .... código: texto do RH + perguntas e respostas anteriores
          └─ extrator_pedido .. AGENTE (LlmAgent, output_schema=PedidoExtraido)
              └─ conferir_pedido  código: confere no diretório pelo MCP e escolhe a rota
                  │
                  ├─ "perguntar" ──▶ perguntar_rh (RequestInput dado_faltante) ──▶ preparar_extracao  (laço)
                  │
                  ├─ "admissao" ───▶ aplicar_politica (código: dados/politica.json)
                  │                    ├─▶ provisionar_email  ──────────────────┐
                  │                    ├─▶ provisionar_github ──────────────────┤
                  │                    ├─▶ provisionar_chat   ──────────────────┤  fan-out
                  │                    ├─▶ provisionar_nuvem  ──────────────────┤
                  │                    └─▶ aprovacao_gestor (RequestInput)      │
                  │                          └─▶ criar_sensiveis ───────────────┤
                  │                                                             ▼
                  │                                            juncao (JoinNode) ─▶ concluir
                  │
                  └─ "desligamento" ▶ preparar_revogacao (código: todos os times e canais da política)
                                       ├─▶ revogar_email  ──┐
                                       ├─▶ revogar_github ──┤  fan-out
                                       ├─▶ revogar_chat   ──┤
                                       └─▶ revogar_nuvem  ──┴─▶ juncao_desligamento (JoinNode) ─▶ concluir_desligamento
```

| Nó | Tipo | O que faz |
|---|---|---|
| `carregar_catalogo` | código | Guarda o texto no estado da sessão e busca no diretório, pelo MCP, as listas de times, cargos e níveis que vão na instrução do agente. |
| `preparar_extracao` | código | Monta a entrada do agente: o texto original mais todas as perguntas feitas ao RH e as respostas, em ordem. |
| `extrator_pedido` | **agente** | `LlmAgent` com `output_schema=PedidoExtraido` (tipo, pessoa, time, cargo, nível). Não tem ferramentas e não decide nada. |
| `conferir_pedido` | código | Confere time, cargo e nível (admissão) ou a pessoa (desligamento) no diretório pelo MCP, calcula o e-mail, pega o gestor do time e escolhe a rota. |
| `perguntar_rh` | código + RequestInput | Pausa com `dado_faltante`; na retomada guarda a resposta no estado e volta para `preparar_extracao`. |
| `aplicar_politica` | código | Calcula os acessos a partir do time e do nível conferidos e separa os sensíveis. |
| `provisionar_*` | código | Um nó por sistema; cria os acessos não sensíveis com retentativa idempotente. |
| `aprovacao_gestor` | código + RequestInput | Pausa só o próprio ramo esperando o gestor; sem sensíveis, segue direto. |
| `criar_sensiveis` | código | Cria os sensíveis só se houve aprovação. |
| `juncao` / `juncao_desligamento` | `JoinNode` | Só disparam quando todos os predecessores concluíram. |
| `concluir` / `concluir_desligamento` | código | Fecham o pedido na trilha; é por eles que a API sabe que o pedido concluiu. |
| `preparar_revogacao` / `revogar_*` | código | Listam o que a pessoa tem em cada sistema e revogam até a listagem voltar vazia. |

### Por que cada escolha

**Nós de código × agente.** Só a leitura do texto livre precisa de um modelo. Todo o resto (conferir no diretório, decidir a rota, calcular acessos, chamar sistemas, decidir se o pedido concluiu) é determinístico e virou nó de código. Assim, nenhuma garantia passa por uma decisão do modelo: o pior que um modelo errado consegue fazer é extrair um valor que o código não confirma no diretório, e aí o fluxo pergunta ao RH.

**Extração por `output_schema` e conferência por código via cliente MCP.** O agente devolve um JSON validado pelo Pydantic (`PedidoExtraido`); resposta vazia ou fora do esquema é recusada e repetida (`_validar_resposta` + `retry_config` do nó). A conferência não fica com o modelo, nem por `McpToolset`: um `McpToolset` entregaria as ferramentas para o LLM decidir *se* e *quando* chamá-las. Em vez disso, os nós de código chamam o diretório com o cliente do pacote `mcp` (`ClientSession` + `streamable_http_client`), uma sessão curta por consulta, que o servidor registra em `var/diretorio-consultas.log`. As listas de times e cargos que vão na instrução também vêm do MCP, por um nó de código, para o modelo normalizar para ids; ainda assim, o que vale é a conferência posterior.

**Laço de perguntas por rota.** `conferir_pedido` escolhe a rota `perguntar` enquanto faltar dado ou algum dado não existir no diretório. `perguntar_rh` pausa, guarda a resposta e volta para `preparar_extracao`, que reenvia ao agente o texto original com todas as respostas. O laço é uma aresta do grafo, então "nada é criado antes da resposta" é estrutural: os nós de provisionamento só são alcançáveis pela rota `admissao`. Cada rodada usa um id de pendência novo (`dado-<pedido>-<n>`).

**Fan-out + `JoinNode`.** `aplicar_politica` tem cinco sucessores (quatro sistemas e a aprovação); o ADK agenda os cinco ao mesmo tempo. O `JoinNode` espera os cinco ramos, inclusive o que passa pela aprovação, então o pedido só conclui quando todos terminam. O desligamento usa o mesmo desenho com quatro ramos. Dentro de cada nó, as chamadas a recursos do mesmo sistema também saem em paralelo (`executar_todas`).

**`RequestInput` no lugar de tool confirmation.** A confirmação de ferramenta (`require_confirmation` / `tool_context.request_confirmation`) é um portão sobre uma chamada de ferramenta que *o modelo* decidiu fazer, e responde `{"confirmed": ...}`. Aqui a aprovação não pode depender de o modelo chamar alguma coisa, precisa pausar só um ramo do grafo e precisa carregar o gestor e a lista de sensíveis na pendência. Dentro de um workflow, o próprio ADK converte a confirmação em `RequestInput` (veja as limitações abaixo), então o nó `aprovacao_gestor` usa o `RequestInput` direto, com `payload` e `response_schema` próprios.

**SQLite para sessões e trilha.** As sessões do ADK ficam no `SqliteSessionService` (`var/esteira-sessoes.db`): a pausa é um evento `adk_request_input` sem resposta, que sobrevive ao reinício. A API reconstrói a pendência relendo esses eventos e retoma com o mesmo `invocation_id`. Pedidos e trilha ficam num segundo SQLite (`var/esteira-registro.db`), escrito por código em cada etapa. Nada importante fica só em memória.

**Modelos de desenvolvimento e de validação.** No plano gratuito do Google AI Studio a cota diária é por modelo. Por isso há dois modelos configuráveis: `ESTEIRA_MODELO_EXTRATOR` (desenvolvimento, `gemini-3.5-flash-lite`) e `ESTEIRA_MODELO_VALIDACAO` (validação, `gemini-3.1-flash-lite`), escolhidos por `ESTEIRA_PERFIL_MODELO`. O `.env.example` já vem no perfil de validação. A API imprime o modelo ativo ao subir e grava o modelo em cada item `chamada_modelo` da trilha. Com `temperature=0` e uma chamada por rodada de extração, o fluxo completo do avaliador, rodado num clone limpo com o modelo de validação, fez 9 chamadas ao modelo, todas na primeira tentativa. A latência varia muito: quase todas levaram de 2 s a 5 s, mas a primeira do dia levou 163 s. O agente não tem timeout próprio: a resposta da API espera a chamada ao modelo terminar.

### Limitações do framework encontradas e contornos

**1. Tool confirmation × RequestInput.** No ADK 2.14.1 a confirmação de ferramenta continua sendo um mecanismo do laço do LLM: ela é lida do último evento do usuário no ramo e casada com a chamada de ferramenta original.

`google/adk/flows/llm_flows/tools/_confirmation.py:271-296`, método `run_async`
```python
    # Only look at events in the current branch.
    events = invocation_context._get_events(current_branch=True)
    # Step 1: Find the last user-authored event and parse confirmation
    # responses from it.
```

Dentro do workflow, o nó de ferramenta transforma a confirmação em `RequestInput`:

`google/adk/workflow/_tool_node.py:250-271`, método `_take_requested_confirmation`
```python
    """Turns a confirmation requested for this call into a `RequestInput`.
    return create_confirmation_request_input(
```

Contorno: o nó `aprovacao_gestor` emite o `RequestInput` ele mesmo, sem ferramenta e sem modelo no caminho (`esteira/workflow.py:388-421` (`aprovacao_gestor`)), e a API responde à pausa com um `FunctionResponse` de nome `adk_request_input` (`esteira/servico.py:133-166` (`responder`)).

**2. A saída do agente não chega ao plugin; a trilha é gravada por código.** Plugins não têm callback por nó: o `BasePlugin` só oferece callbacks de execução, evento, agente, modelo e ferramenta, e o `after_agent_callback` não recebe a saída do agente.

`google/adk/plugins/base_plugin.py:217-231`, método `after_agent_callback`
```python
  async def after_agent_callback(
      self, *, agent: BaseAgent, callback_context: CallbackContext
  ) -> Optional[types.Content]:
```

A saída estruturada do `LlmAgent` é anexada pelo wrapper do workflow ao evento do modelo, fora do caminho dos plugins:

`google/adk/workflow/_llm_agent_wrapper.py:390-421`, função `process_llm_agent_output`
```python
  if agent.output_schema:
    if text.strip():
      output = validate_schema(agent.output_schema, text)
  event.output = output
```

Contorno: a trilha não depende de plugin. O nó `conferir_pedido` grava o pedido extraído (`pedido_extraido`) e o conferido (`pedido_conferido`), e o `after_model_callback` do agente grava cada chamada ao modelo (`chamada_modelo`, em `esteira/extrator.py:135-159` (`_validar_resposta`)).

**3. O `RetryConfig` repete o nó inteiro e emite um evento de erro a cada tentativa.** O `NodeRunner` cria um contexto novo por tentativa e, quando o nó levanta, emite um `Event` de erro antes de decidir se repete:

`google/adk/workflow/_node_runner.py:161-230`, método `run`
```python
    attempt_count = 1
    while True:
          error_event = Event(
          await self._enqueue_event(error_event, ctx)
          if not await self._attempt_retry(e, attempt_count):
```

Contornos: (a) a retentativa principal fica *dentro* do nó, por acesso, em `esteira/sistemas.py:208-261` (`_com_retentativa`), e o `RetryConfig` do nó (`esteira/workflow.py:108-115` (`RETENTATIVA_NO`)) é só a segunda camada, para `SistemaIndisponivel`; (b) como o nó pode rodar de novo do zero, o corpo de todo nó de sistema é idempotente como um todo; (c) um evento de erro não encerra o pedido: `_executar` registra cada um na trilha (`erro_no`) e decide a situação pelo nó final que rodou (`esteira/servico.py:168-211` (`_executar`)).

**4. Um nó que falha cancela os ramos irmãos.** Quando um filho termina com erro, o workflow drena só o que já acabou e cancela o resto:

`google/adk/workflow/_workflow.py:387-400`, método `_run_loop`
```python
      if ctx._error is not None:
        loop_state.error_shut_down = True
```

`google/adk/workflow/_workflow.py:1019-1040`, método `_cleanup_all_tasks`
```python
    """Cancel remaining tasks to prevent leaks."""
    for task in all_tasks:
      if not task.done():
        task.cancel()
```

Contorno: uma falha transitória nunca sai do nó (laço por acesso), e `esteira/sistemas.py:490-496` (`executar_todas`) espera todas as chamadas paralelas do nó voltarem antes de levantar, para não deixar uma escrita em voo sem registro.

**5. Replay de nós concluídos na retomada.** Ao retomar uma pausa, o ADK reconstrói os nós a partir dos eventos: nó concluído em turno anterior é "fast-forward" com a saída em cache, e nó com a pausa resolvida e sem `rerun_on_resume` termina usando a resposta do usuário como saída, sem rodar o corpo:

`google/adk/workflow/utils/_replay_interceptor.py:144-164`, função `check_interception`
```python
    # Case 4: Cross-turn successfully completed in a prior turn (fast-forward).
    # Bypass execution completely and return the cached output and route.
    if not node.rerun_on_resume:
      child_resume_inputs = recovered.resolved_responses
```

Contorno: `perguntar_rh` e `aprovacao_gestor` têm `rerun_on_resume=True` e leem `ctx.resume_inputs` para registrar a resposta e produzir a saída certa; o restante do estado necessário (texto, perguntas, rodada) fica no estado da sessão. O fast-forward é o que garante que os quatro ramos de provisionamento já concluídos **não** rodem de novo quando o gestor responde, então a aprovação não refaz nenhuma escrita.

**6. Reaproveitamento de id de interrupção.** A documentação do `RequestInput` diz que reusar o mesmo id num laço é suportado (casamento por contagem), mas a reconstrução casa respostas por id, dentro do mesmo `invocation_id`, num conjunto de ids resolvidos:

`google/adk/events/request_input.py:45-48`, classe `RequestInput`
```python
  Reusing the same interrupt_id across loop iterations (e.g. a
  rejection/retry cycle) is supported — the framework matches
```

`google/adk/workflow/utils/_rehydration_utils.py:332-363`, função `_reconstruct_node_states`
```python
    if invocation_id and event.invocation_id != invocation_id:
      continue
            scan_states[owner].resolved_ids.add(fr.id)
```

Como o laço de perguntas roda inteiro num só `invocation_id`, um id repetido seria visto como já respondido, e o contrato exige `409` para uma pendência já respondida. Contorno: id novo a cada pergunta (`dado-<pedido>-<n>`, `esteira/workflow.py:87-88` (`id_pendencia_dado`)) e id fixo e único para a aprovação (`aprovacao-<pedido>`); a API só aceita resposta para a pendência aberta com aquele id exato.

**7. Cota por minuto × cota diária do Gemini.** O 429 do Gemini traz a espera sugerida (`RetryInfo.retryDelay`) e, na `QuotaFailure`, se a cota estourada é por minuto ou por dia. O cliente google-genai não repete sozinho sem `HttpRetryOptions`:

`google/genai/_api_client.py:677-678`, função `retry_args`
```python
  if options is None:
    return {'stop': tenacity.stop_after_attempt(1), 'reraise': True}
```

Contorno: o `on_model_error_callback` do agente lê o 429; na cota por minuto espera o tempo sugerido (até `ESTEIRA_ESPERA_MAX_429_S`) e deixa o `RetryConfig` do agente repetir; na cota diária, ou com espera acima do teto, levanta `CotaEsgotada`, que não é repetida, e o pedido falha na hora em vez de prender a API por minutos.

`esteira/extrator.py:193-215`, função `_tratar_erro_modelo`
```python
        if diaria or (sugerida is not None and sugerida > ESPERA_MAX_429_S):
            registro.registrar(pedido_id, "erro_modelo", {**detalhe, "decisao": "nao_repetir"})
        await asyncio.sleep(espera)
```

## Garantias

Para cada garantia: onde ela está no código e por que não depende do modelo. O agente só produz os cinco campos de `PedidoExtraido`; nenhum deles é acesso, e nenhum valor dele é usado sem passar pela conferência no diretório.

`esteira/extrator.py:56-71`, classe `PedidoExtraido`
```python
class PedidoExtraido(BaseModel):
    tipo: Literal["admissao", "desligamento"] | None = Field(
    pessoa: str | None = Field(default=None, description="nome completo da pessoa, como escrito no texto")
    cargo: str | None = Field(default=None, description="id do cargo da lista, ou o cargo citado se não estiver na lista")
    nivel: str | None = Field(default=None, description="junior, pleno ou senior, ou o nível citado se for outro")
```

### Garantia 1: quem decide acesso é a política

A lista sai de `dados/politica.json`, lido diretamente (sem importar `nimbus/`):

`esteira/config.py:23`, constante `CAMINHO_POLITICA`
```python
CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"
```

`esteira/politica.py:19-22`, função `carregar_politica`
```python
def carregar_politica() -> dict[str, Any]:
    with open(CAMINHO_POLITICA, encoding="utf-8") as arquivo:
        return json.load(arquivo)
```

A soma dos três blocos, sem repetir item:

`esteira/politica.py:31-44`, função `calcular_acessos`
```python
def calcular_acessos(time: str, nivel: str) -> dict[str, Any]:
    blocos = [politica.get("todos", {}), politica["por_time"][time], politica["por_nivel"][nivel]]
    for bloco in blocos:
        acessos["email"] = acessos["email"] or bool(bloco.get("email", False))
        for categoria in CATEGORIAS:
            _somar(acessos[categoria], bloco.get(categoria, []))
```

O time e o nível que entram nesse cálculo são os ids devolvidos pelo diretório, não o texto do modelo:

`esteira/workflow.py:221-232`, função `conferir_pedido`
```python
            time = await diretorio.consultar_time(extraido["time"])
            if time is None:
                problemas.append({"campo": "time", "motivo": "inexistente", "valor": extraido["time"]})
            conferido = {"tipo": tipo, "pessoa": pessoa, "time": time["id"], "cargo": cargo_id, "nivel": nivel_id}
```

`esteira/workflow.py:330-340`, função `aplicar_politica`
```python
    acessos = calcular_acessos(pedido["time"], pedido["nivel"])
    comuns, sensiveis = separar_sensiveis(acessos)
```

**Por que não depende do modelo:** o agente não tem ferramentas e seu esquema de saída não tem campo de acesso; a lista é uma função pura de `(time, nivel)` conferidos no MCP, aplicada num nó de código. O e-mail também é calculado em código pela regra 3 (`esteira/politica.py:94-101` (`calcular_email`)).

### Garantia 2: nada sensível sem o gestor

Os sensíveis são separados pelo bloco `sensiveis` da política:

`esteira/politica.py:47-56`, função `separar_sensiveis`
```python
    marcados = carregar_politica().get("sensiveis", {})
        comuns[categoria] = [a for a in acessos[categoria] if a not in lista_sensivel]
        sensiveis[categoria] = [a for a in acessos[categoria] if a in lista_sensivel]
```

O gestor vem do diretório (`consultar_time`), e a pausa leva o gestor e os sensíveis no `payload`:

`esteira/workflow.py:388-421`, função `aprovacao_gestor`
```python
@node(name="aprovacao_gestor", rerun_on_resume=True)
    interrupt_id = id_pendencia_aprovacao(pid)
    resposta = ctx.resume_inputs.get(interrupt_id)
    if resposta is None:
        payload = {"tipo": "aprovacao", "gestor": gestor, "sensiveis": lista, "pessoa": node_input["pedido"]["pessoa"]}
        yield RequestInput(
    aprovado = _ler_aprovado(resposta)
    registro.registrar(pid, "decisao_gestor", {"pendencia_id": interrupt_id, "gestor": gestor, "aprovado": aprovado})
```

O único caminho até a criação dos sensíveis passa por esse nó, e a criação exige `aprovado`:

`esteira/workflow.py:466-475`, grafo `esteira_acessos`
```python
            aplicar_politica,
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem, aprovacao_gestor),
        (aprovacao_gestor, criar_sensiveis),
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem, criar_sensiveis),
            juncao,
```

`esteira/workflow.py:424-433`, função `criar_sensiveis`
```python
    if not node_input["necessaria"] or not node_input["aprovado"]:
        return {"sistema": "sensiveis", "resultados": [], "aprovado": node_input["aprovado"]}
```

Os não sensíveis não esperam: os quatro `provisionar_*` são irmãos de `aprovacao_gestor`, e o `RequestInput` pausa só aquele ramo. A pendência sobrevive ao reinício porque é um evento persistido da sessão, relido a cada consulta:

`esteira/servico.py:79-100`, método `pendencia_aberta`
```python
        sessao = await self.sessoes.get_session(app_name=NOME_APP, user_id=USUARIO_RH, session_id=pedido_id)
                if chamada.name == CHAMADA_REQUEST_INPUT and chamada.id:
                if resposta.name == CHAMADA_REQUEST_INPUT and resposta.id:
                    abertas.pop(resposta.id, None)
```

`esteira/workflow.py:485-489`, constante `app`
```python
app = App(
    resumability_config=ResumabilityConfig(is_resumable=True),
```

Responder de novo a mesma pendência recebe `409` sem rodar nada, porque ela já tem resposta na sessão:

`esteira/servico.py:133-166`, método `responder`
```python
            pendencia = await self.pendencia_aberta(pedido_id)
            if pendencia is None or pendencia.id != pendencia_id:
                raise PendenciaInvalida(pendencia_id)
            await self._executar(pedido_id, mensagem, invocation_id=pendencia.invocation_id)
```

**Por que não depende do modelo:** quem é sensível vem da política; quem é o gestor vem do diretório; a pausa, a aresta até `criar_sensiveis` e a checagem de `aprovado` são código e grafo. A resposta do gestor é um booleano validado (`esteira/workflow.py:378-385` (`_ler_aprovado`)), nunca texto interpretado.

### Garantia 3: cada acesso acontece uma vez só

Retentativa em duas camadas. A primeira, por acesso, dentro do nó, com a numeração de tentativas contínua mesmo quando o nó inteiro é repetido:

`esteira/sistemas.py:208-261`, função `_com_retentativa`
```python
    anteriores = registro.ultima_tentativa(pedido_id, base.chave)
    for i in range(1, TENTATIVAS_SISTEMA + 1):
        except _FalhaTransitoria as exc:
        if resultado in (JA_EXISTIA, JA_REMOVIDO) and registro.houve_resultado_desconhecido(pedido_id, base.chave):
    raise SistemaIndisponivel(f"{sistema} sem resposta em {operacao} {recurso} após {TENTATIVAS_SISTEMA} tentativas")
```

A segunda, o `RetryConfig` do nó, só para `SistemaIndisponivel`:

`esteira/workflow.py:108-115`, constante `RETENTATIVA_NO`
```python
RETENTATIVA_NO = RetryConfig(
    max_attempts=TENTATIVAS_NO_SISTEMA,
    exceptions=["SistemaIndisponivel"],
```

503 é falha sem efeito; 504, timeout e conexão caída são "desconhecido" (o efeito pode ter sido gravado):

`esteira/sistemas.py:164-175`, função `_requisitar`
```python
        if status == 503:
            resultado = INDISPONIVEL
        elif status == 504:
            resultado = DESCONHECIDO
    except (httpx.TimeoutException, httpx.TransportError) as exc:  # timeout de leitura, conexão caída
```

Cada repetição é inofensiva porque cada sistema é tratado pelo seu jeito de lidar com a chamada repetida:

`esteira/sistemas.py:267-274`, função `criar_conta_email` (409 = já existe)
```python
            t, "POST", "/email/contas", corpo={"email": email}, interpretar={201: CRIADO, 409: JA_EXISTIA}
```

`esteira/sistemas.py:277-287`, função `adicionar_time_github` (PUT idempotente)
```python
        return JA_EXISTIA if isinstance(conteudo, dict) and conteudo.get("ja_era_membro") else CRIADO
```

`esteira/sistemas.py:120-122`, função `chave_idempotencia_chat`
```python
    return str(uuid.uuid5(_NAMESPACE_IDEMPOTENCIA, f"{pedido_id}|chat|{canal}|{email}"))
```

`esteira/sistemas.py:290-305`, função `adicionar_canal_chat` (mesma `Idempotency-Key` em toda tentativa)
```python
    chave = chave_idempotencia_chat(pedido_id, canal, email)
            cabecalhos={"Idempotency-Key": chave},
            interpretar={201: CRIADO, 200: JA_EXISTIA},
```

A nuvem não tem chave de idempotência; por isso cada tentativa de criar começa consultando o que já existe:

`esteira/sistemas.py:329-339`, função `atribuir_papel_nuvem`
```python
        # Reconciliação ANTES de cada tentativa: a nuvem não tem chave de
        # idempotência, e um 504/timeout anterior pode ter gravado o papel.
        if any(a["papel"] == papel for a in await _papeis_da_pessoa(t, email)):
            return JA_EXISTIA
```

Com `nuvem: grava_e_falha`, o POST grava e responde 504; a tentativa seguinte faz o GET, encontra o papel e não envia outro POST, então o registro dos sistemas nunca mostra `duplicado`. Com `chat: indisponivel`, o 503 não tem efeito e a repetição usa a mesma chave. O resultado reconciliado é contado como `criado` desta esteira (`reconciliado: true` na trilha).

**Por que não depende do modelo:** a retentativa, a classificação das respostas e a reconciliação são código; o modelo já terminou de rodar antes do primeiro nó de sistema.

### Garantia 4: os quatro sistemas em paralelo

`esteira/workflow.py:466-475`, grafo `esteira_acessos`
```python
            aplicar_politica,
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem, aprovacao_gestor),
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem, criar_sensiveis),
            juncao,
            concluir,
```

`esteira/workflow.py:450-451`, constantes `juncao` e `juncao_desligamento`
```python
juncao = JoinNode(name="juncao")
juncao_desligamento = JoinNode(name="juncao_desligamento")
```

Dentro de cada nó, os recursos do mesmo sistema também saem juntos:

`esteira/sistemas.py:490-496`, função `executar_todas`
```python
    resultados = await asyncio.gather(*chamadas, return_exceptions=True)
    erros = [r for r in resultados if isinstance(r, BaseException)]
```

**Por que não depende do modelo:** o paralelismo é a forma do grafo (fan-out de `aplicar_politica` e `JoinNode`), fixa em código. No `GET /admin/registro` as chamadas aos quatro sistemas aparecem com intervalos sobrepostos, e o pedido só conclui quando o `JoinNode` recebe os cinco ramos.

### Garantia 5: desligamento não deixa sobra

A pessoa é confirmada como ativa no diretório pelo MCP, e o e-mail é o do diretório:

`esteira/workflow.py:234-241`, função `conferir_pedido`
```python
        colaborador = await diretorio.consultar_colaborador(pessoa)
        if colaborador is None or colaborador.get("situacao") != "ativo":
            extras["email"] = colaborador["email"]
```

Os recursos verificados são todos os times e canais que aparecem em qualquer bloco da política, não só os do time da pessoa:

`esteira/politica.py:59-78`, função `recursos_para_revogacao`
```python
    blocos = [
        politica.get("todos", {}),
        *politica.get("por_time", {}).values(),
        *politica.get("por_nivel", {}).values(),
        politica.get("sensiveis", {}),
```

Cada sistema lista o que a pessoa tem, revoga em paralelo e lista de novo até voltar vazio:

`esteira/sistemas.py:356-374`, função `_revogar_ate_confirmar`
```python
    for _ in range(RODADAS_REVOGACAO):
        presentes = await listar()
        if not presentes:
            return resultados
        resultados += await executar_todas([revogar(item) for item in presentes])
        raise SistemaIndisponivel(f"{sistema}: ainda há acessos após {RODADAS_REVOGACAO} rodadas: {sobra}")
```

Na nuvem, só ids que a listagem filtrada pelo e-mail devolveu são removidos, então ninguém mais é afetado:

`esteira/sistemas.py:456-484`, função `revogar_nuvem`
```python
            # Só ids que a listagem filtrada por e-mail devolveu: nada de outra pessoa.
                t, "DELETE", f"/nuvem/papeis/{id_atr}", interpretar={204: REVOGADO, 404: JA_REMOVIDO}
```

`esteira/workflow.py:476-481`, grafo `esteira_acessos`
```python
        (preparar_revogacao, (revogar_email, revogar_github, revogar_chat, revogar_nuvem)),
            (revogar_email, revogar_github, revogar_chat, revogar_nuvem),
            juncao_desligamento,
```

Com o e-mail indisponível, o laço por acesso e o `RetryConfig` do nó insistem até concluir (404 numa repetição é "já removido"). Os sensíveis são revogados como qualquer outro acesso, sem aprovação.

**Por que não depende do modelo:** o modelo só diz o tipo e o nome; quem é a pessoa e qual é o e-mail vêm do diretório, e o que revogar vem do estado real de cada sistema, conferido por consulta depois da revogação.

### Trilha de auditoria (requisito 7)

Cada etapa grava um item em SQLite, em ordem, com horário, etapa e detalhe; a rota `GET /pedidos/{id}/trilha` lê do mesmo banco, que sobrevive ao reinício.

`esteira/registro.py:100-105`, função `registrar`
```python
def registrar(pedido_id: str, etapa: str, detalhe: dict[str, Any], horario: str | None = None) -> None:
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
```

`esteira/registro.py:108-114`, função `trilha`
```python
    return [{"horario": l["horario"], "etapa": l["etapa"], "detalhe": json.loads(l["detalhe"])} for l in linhas]
```

O que fica registrado, e onde:

| Etapa | O que traz | Onde é gravada |
|---|---|---|
| `pedido_recebido` | texto do RH | `esteira/servico.py:123-131` (`abrir`) |
| `catalogo_diretorio` | times, cargos e níveis lidos pelo MCP | `esteira/workflow.py:121-138` (`carregar_catalogo`) |
| `chamada_modelo` / `extracao_invalida` / `erro_modelo` | modelo, tokens, recusa ou 429 | `esteira/extrator.py:135-159` (`_validar_resposta`) e `esteira/extrator.py:193-215` (`_tratar_erro_modelo`) |
| `pedido_extraido` | o JSON que o agente devolveu | `esteira/workflow.py:199-255` (`conferir_pedido`) |
| `conferencia_incompleta`, `pergunta_rh` | o que faltou e a pergunta ao RH | `esteira/workflow.py:199-255` (`conferir_pedido`) e `esteira/workflow.py:258-278` (`perguntar_rh`) |
| `resposta_recebida`, `resposta_rh` | a resposta do RH ou do gestor | `esteira/servico.py:133-166` (`responder`) e `esteira/workflow.py:258-278` (`perguntar_rh`) |
| `pedido_conferido` | o pedido estruturado conferido, e-mail, gestor | `esteira/workflow.py:199-255` (`conferir_pedido`) |
| `acessos_calculados` | lista da política, comuns e sensíveis | `esteira/workflow.py:330-340` (`aplicar_politica`) |
| `pendencia_aberta`, `decisao_gestor` | gestor, sensíveis e a decisão | `esteira/workflow.py:388-421` (`aprovacao_gestor`) |
| `chamada_sistema` | cada tentativa: sistema, operação, recurso, tentativa, status, resultado, início e fim | `esteira/sistemas.py:134-205` (`_requisitar`) |
| `resultado_acesso`, `tentativas_esgotadas` | o resultado final de cada acesso | `esteira/sistemas.py:208-261` (`_com_retentativa`) |
| `erro_no` | cada evento de erro do ADK (inclusive os superados por retentativa) | `esteira/servico.py:168-211` (`_executar`) |
| `provisionamento_concluido` / `desligamento_concluido`, `pedido_concluido` / `pedido_falhou` | fechamento | `esteira/workflow.py:443-447` (`concluir`), `esteira/workflow.py:320-324` (`concluir_desligamento`), `esteira/servico.py:168-211` (`_executar`) |

A trilha é escrita por código em cada nó, e não por um plugin, pela limitação 2 acima.

### Contrato da API

`esteira/api.py:43-75`, funções `abrir_pedido`, `responder_pendencia`, `consultar_pedido` e `consultar_trilha`, implementa as quatro rotas. As três primeiras devolvem sempre o mesmo objeto de cinco campos:

`esteira/servico.py:102-119`, método `consultar`
```python
        return {
            "pedido_id": pedido_id,
            "situacao": situacao,
            "pendencia": pendencia.como_contrato() if pendencia else None,
            "pedido": dados["pedido"],
            "acessos": registro.acessos(pedido_id),
```

| Rota | Sucesso | Erros |
|---|---|---|
| `POST /pedidos` `{"texto": "..."}` | `201` | `422` corpo inválido |
| `POST /pedidos/{id}/respostas` `{"pendencia_id": "...", "resposta": {...}}` | `200` | `404` pedido inexistente; `409` não há pendência aberta com esse id; `422` resposta no formato errado |
| `GET /pedidos/{id}` | `200` | `404` |
| `GET /pedidos/{id}/trilha` | `200`, lista de `{"horario", "etapa", "detalhe"}` | `404` |

- `situacao`: `aguardando_resposta`, `concluido` ou `falhou`.
- `pendencia`: `null`, ou `{"id", "tipo", "mensagem", ...}`. No tipo `dado_faltante` traz também `campos`; no tipo `aprovacao`, `gestor` (`{"id", "nome", "email"}` do diretório) e `sensiveis` (`[{"sistema", "recurso"}]`), montados em `esteira/servico.py:55-63` (`como_contrato`).
- Resposta a `dado_faltante`: `{"texto": "..."}`. Resposta a `aprovacao`: `{"aprovado": true}` ou `{"aprovado": false}`.
- `pedido`: o pedido estruturado conferido, `{"tipo", "pessoa", "time", "cargo", "nivel"}`, ou `null` enquanto não conferido.
- `acessos.criados` e `acessos.revogados`: itens `"sistema:recurso"`, ex.: `"chat:plataforma"`, `"nuvem:deploy-producao"`, `"email:carla.mendes@nimbus.dev"`.

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior.
- [uv](https://docs.astral.sh/uv/).
- Uma chave do [Google AI Studio](https://aistudio.google.com/apikey) com cota para o modelo de validação.

### Variáveis do `.env`

```bash
cp .env.example .env
```

Preencha só `GOOGLE_API_KEY`; o resto já vem no perfil de validação e com os endereços padrão. O `.env` está no `.gitignore`.

| Variável | O que é | Valor no `.env.example` |
|---|---|---|
| `GOOGLE_API_KEY` | chave do Google AI Studio | vazio (preencher) |
| `GOOGLE_GENAI_USE_VERTEXAI` | usa a API do AI Studio, não a Vertex | `FALSE` |
| `ESTEIRA_MODELO_EXTRATOR` | modelo de desenvolvimento | `gemini-3.5-flash-lite` |
| `ESTEIRA_MODELO_VALIDACAO` | modelo de validação | `gemini-3.1-flash-lite` |
| `ESTEIRA_PERFIL_MODELO` | `validacao` usa o modelo de validação; `desenvolvimento`, o de desenvolvimento | `validacao` |
| `ESTEIRA_TENTATIVAS_EXTRATOR` | tentativas do agente para resposta vazia, fora do esquema ou 429/5xx | `3` |
| `ESTEIRA_ESPERA_MAX_429_S` | teto da espera no 429 por minuto; acima dele, ou na cota diária, o pedido falha na hora | `30` |
| `ESTEIRA_TIMEOUT_HTTP_S` | timeout de cada chamada aos sistemas | `5` |
| `ESTEIRA_TENTATIVAS_SISTEMA` | tentativas por acesso dentro do nó (camada 1) | `6` |
| `ESTEIRA_TENTATIVAS_NO_SISTEMA` | execuções do nó inteiro pelo `RetryConfig` (camada 2) | `3` |
| `NIMBUS_SISTEMAS_URL` | sistemas simulados | `http://localhost:8100` |
| `NIMBUS_DIRETORIO_URL` | diretório MCP (termina em `/mcp`) | `http://localhost:8765/mcp` |
| `ESTEIRA_HOST`, `ESTEIRA_PORTA` | endereço da API | `127.0.0.1`, `8000` |

### Subir

Instale as dependências (o ADK está fixado em `google-adk==2.14.1` no `pyproject.toml` e no `uv.lock`):

```bash
uv sync
```

Em três terminais separados, todos **a partir da raiz do projeto**:

```bash
uv run nimbus-sistemas
```

```bash
uv run nimbus-diretorio
```

```bash
uv run python -m esteira
```

A API sobe em `http://localhost:8000` e imprime o modelo ativo, por exemplo `Esteira de acessos em http://localhost:8000 (extrator: gemini-3.1-flash-lite, perfil validacao)`. Para parar, Ctrl+C; o mesmo comando sobe de novo e retoma os pedidos que esperavam resposta. Sessões e trilha ficam em `var/`.

### Exemplo

```bash
curl -s -X POST http://localhost:8000/pedidos -H 'Content-Type: application/json' -d '{"texto": "Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04."}'
```

```json
{
  "pedido_id": "3f2c...",
  "situacao": "aguardando_resposta",
  "pendencia": {
    "id": "aprovacao-3f2c...",
    "tipo": "aprovacao",
    "mensagem": "Sofia Arantes, gestor(a) do time plataforma, precisa aprovar os acessos sensíveis de Beatriz Nunes.",
    "gestor": {"id": "g3", "nome": "Sofia Arantes", "email": "sofia.arantes@nimbus.dev"},
    "sensiveis": [{"sistema": "github", "recurso": "infraestrutura"}, {"sistema": "nuvem", "recurso": "deploy-producao"}]
  },
  "pedido": {"tipo": "admissao", "pessoa": "Beatriz Nunes", "time": "plataforma", "cargo": "engenheiro-de-software", "nivel": "senior"},
  "acessos": {"criados": ["email:beatriz.nunes@nimbus.dev", "chat:geral", "chat:avisos", "chat:plataforma", "github:plataforma", "nuvem:leitura-basica", "nuvem:infra-leitura", "nuvem:deploy-homolog"], "revogados": []}
}
```

```bash
curl -s -X POST http://localhost:8000/pedidos/<pedido_id>/respostas -H 'Content-Type: application/json' -d '{"pendencia_id": "aprovacao-<pedido_id>", "resposta": {"aprovado": true}}'
```

```bash
curl -s http://localhost:8000/pedidos/<pedido_id>/trilha
```

Conferência com o verificador da Nimbus:

```bash
uv run nimbus-verificar --pessoa beatriz.nunes@nimbus.dev --time plataforma --cargo engenheiro-de-software --nivel senior
```

### Testes

```bash
uv run pytest
```

### Conferência das citações

```bash
uv run python scripts/conferir_readme.py
```

O script confere cada citação `arquivo:linhas` deste README: que o arquivo existe (no repositório ou no ADK instalado, na versão fixada), que o intervalo de linhas existe, que o símbolo citado (função, método, classe, constante ou grafo) cobre o intervalo e que cada linha do trecho citado aparece, na ordem, dentro do intervalo. Sai com código 0 quando tudo bate.
