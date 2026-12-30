# CAMDA Estoque — instruções para Claude Code

App Streamlit de arquivo único (`app_turso.py`, ~13,7 mil linhas) com banco
Turso/libSQL (réplica local embarcada + sync na nuvem). Deploy no Streamlit
Cloud. Streamlit fixado em 1.59.0 — não atualize sem testar.

## Ambiente de teste local — armadilhas conhecidas (leia ANTES de rodar o app)

Estas falhas já aconteceram em sessões anteriores; aplique as correções de
antemão em vez de redescobri-las:

1. **pandas 3.x causa segfault.** O sandbox costuma vir com pandas 3.x, que
   derruba o servidor com "Segmentation fault" (crash nativo em
   `string_arrow._from_sequence` ao construir DataFrames, disparado via
   `get_materiais_terceiros`). Depois do `pip install -r requirements.txt`,
   garanta `pip install "pandas>=2.2,<3"`. Sintoma: navegador mostra
   "Connection error" e o processo morre sem traceback no log.

2. **Servidor em background morre entre chamadas de shell.** O sandbox mata
   processos iniciados com `&`/`nohup` em invocações anteriores do Bash.
   Inicie o `streamlit run` e execute o teste Playwright **na mesma
   invocação de shell**, finalizando com `kill $SPID`. Use loop de retry
   com restart do servidor — o teste é flaky se o item 1 não foi corrigido.

3. **Credenciais reais em `.streamlit/secrets.toml`.** O ambiente injeta
   credenciais do Turso de PRODUÇÃO. O arquivo **não é mais versionado**
   (saiu do índice do git; `.gitignore` linha 20 agora vale), então não há
   mais o risco de commitá-lo por engano. Para testar sem tocar no banco
   compartilhado: mova o `secrets.toml` para fora temporariamente (o app cai
   em modo local) e semeie o `camda_local.db` com algumas linhas em
   `estoque_mestre` (o dashboard só renderiza se `has_mestre > 0`). Nunca
   combine as credenciais reais com um `camda_local.db` já existente: dá
   `sync error: invalid local state: db file exists but metadata file does
   not` — apague `camda_local.db*` nesse caso.

4. **Login e overlay de calendário.** As senhas não ficam no código: vêm dos
   secrets `CAMDA_ACCESS_PASSWORD` (acesso) e `CAMDA_EDIT_PASSWORD` (edição).
   Ao mover o `secrets.toml` para fora (item 3) o login para de funcionar —
   exporte as duas como variáveis de ambiente, ou coloque-as num `.env`
   local (também ignorado pelo git), que o `load_dotenv()` carrega. Sem elas
   a tela de login mostra "senha não configurada" e ninguém entra.
   Após o login, o popup de calendário `#camda-cal-overlay` intercepta TODOS
   os cliques no Playwright — remova-o com
   `page.evaluate("document.getElementById('camda-cal-overlay')?.remove()")`
   após o login e após cada rerun, antes de clicar em qualquer coisa.

5. **Instalação.** `streamlit` não vem instalado: use
   `pip install -r requirements.txt` (streamlit==1.59.0). Playwright: use o
   Chromium pré-instalado (`executablePath: /opt/pw-browsers/chromium`) e
   nunca rode `playwright install`. O import do banco é `import libsql`
   (não `libsql_experimental`).

6. **Esperas no teste E2E.** O primeiro carregamento do dashboard com caches
   frios demora (>9s): faça polling pelos elementos (ex.:
   `div.st-key-dash_nav button`) em vez de `wait_for_timeout` fixo. Critério
   de sucesso: uma pill por entrada de `_DASH_TABS` (**hoje são 20**, não 19 —
   confira a lista em vez de fixar o número) E zero
   `[data-testid="stException"]`. Cuidado com falso "PASS" quando a página
   nem chegou a carregar (0 pills ⇒ 0 exceções).

7. **Seletores de widget no Playwright (streamlit 1.59).** `st.pills` e
   `st.radio` renderizam DIFERENTE, e trocar um pelo outro dá 0 elementos
   sem erro nenhum:
   - `st.pills` → `button[role="radio"]`, sem `<input>`.
   - `st.radio` → `label[data-testid="stRadioOption"]` com um
     `input[type=radio]` escondido dentro; a opção **não** tem
     `role="radio"`. O `<label>` do rótulo do widget também conta em
     `label`, então contar `label` dá n+1.

   Duas outras pegadinhas: `div.st-key-<key>` aparece primeiro contendo só
   um `[data-testid="stSkeleton"]` — espere pelo widget de dentro, não pelo
   container, senão você inspeciona o esqueleto. E a `.camda-topbar` (além
   do overlay do item 4) intercepta cliques: use `click(force=True)`.

8. **`pdfplumber` não importa neste sandbox — conserte com `cffi`.** O import
   morre com `pyo3_runtime.PanicException: Python API call failed` vindo do
   `cryptography` do sistema, e o mesmo derruba `pypdf`. A causa **não** é o
   `cryptography`: é o `_cffi_backend` que falta. `pip install cffi` resolve e
   destrava os dois (não tente reinstalar o `cryptography` — ele vem do
   Debian, sem RECORD, e o pip se recusa a desinstalar). Nada disso é problema
   do app: no Streamlit Cloud o parser MATR480 roda normalmente.

   Se por algum motivo o `cffi` não colar, o plano B para contar páginas de um
   PDF é ler a estrutura: `/Type /Page` e `/Count` nos bytes do arquivo.

## Estrutura do dashboard

- A navegação principal usa `st.pills` (key=`dash_nav`) com renderização
  condicional: só o bloco `if _dash_tab == _TAB_X:` da aba ativa executa.
  Não converta de volta para `st.tabs` — ele renderiza todas as abas de
  `_DASH_TABS` em todo rerun e foi a causa da lentidão original.
- Labels das abas ficam estáticas (sem contadores) para não invalidar o
  widget entre reruns.
- O expander "📤 Upload de Planilha" é um bloco `with` no nível do módulo:
  código de aba colocado depois dele por engano renderiza DENTRO do
  expander. Novas abas devem ficar dentro de `if has_mestre:`, antes da
  seção de Upload.
- A aba 🏷️ Etiquetas (`etiquetas_tab.py`) não gera PDF: monta um HTML
  autocontido que o usuário imprime com Ctrl+P (o A4 vem do `@page` do CSS).
  Os tamanhos de etiqueta ficam no dict `_PRESETS` — um tamanho novo é uma
  entrada nova ali, sem mexer em renderização. QR pelo `segno`, codificando
  só o código do produto.
- A aba 🔄 Inv. Cíclico tem DUAS fontes para a contagem: `estoque_mestre`
  (`status_ciclo`/`contado_ciclo_em`, a conferência *válida*) e o histórico
  `inventario_cicli` (a contagem *física*, que nunca é apagada). Todo upload de
  planilha que muda `qtd_sistema` de um item conferido zera as colunas de
  `estoque_mestre` — o item volta a "pendente". Por isso a data que aparece no
  card pendente e no modal vem do histórico (`_get_ultimas_contagens_cicli`),
  não de `estoque_mestre`: é ela que preserva a janela de auditoria (há quantos
  dias ninguém olha aquele produto na prateleira). Não troque essa origem pela
  coluna de `estoque_mestre` "para simplificar" — some de novo a cada venda.
- **Regra do Inv. Cíclico (falta/sobra do card):** o ciclo diz só SE e QUANDO o
  produto foi conferido; falta/sobra é a soma das divergências abertas (tabela
  `divergencias`), em card, filtro, progresso e relatório (`_diff_efetivo_row`).
  Todo caminho de contagem grava lá: o app Contagemsimplificada e a aba Contagem
  registram a divergência; o "Divergência" do modal do ciclo substitui as abertas
  pela diferença contada; qualquer OK apaga as do produto. Não volte a usar
  `qtd_contada_ciclo − qtd_sistema_na_contagem` para a cor: registros gravados
  pelos triggers antigos misturavam `contagem_itens.qtd_estoque` (velho) com o
  saldo atual e inventavam sobras. Vendeu/movimentou (qualquer upload que muda
  `qtd_sistema`) → volta a pendente — mas divergência aberta aparece (cor e
  filtros) mesmo em item pendente.
- **Frescor das divergências.** As leituras vêm da réplica local do libSQL;
  `get_db()` chama `_sync_replica_periodico` (no máx. a cada `_REPLICA_SYNC_S`
  = 15 s, estado em `cache_resource`) e, se a assinatura de `divergencias`/
  `estoque_mestre` mudou, roda `_invalidar_caches_divergencia()`. Toda escrita
  nova em `divergencias` ou no status/ciclo do mestre deve chamar essa função
  (já chamam: `registrar_divergencia_manual`, `resolver_divergencia`,
  `atualizar_item_contagem`). No Inv. Cíclico o flag
  `_ciclo_cache_clear_needed` é drenado ANTES do `get_current_stock()`.
- **Baixa parcial (aba Divergências).** `get_baixas_parciais()` agrupa as linhas de
  lançamento de `historico_divergencias` (`acao` vazia) por cooperado normalizado
  (`_bp_norm_coop`: sem acento, maiúsculas, sem DE/DA/DO/DOS/DAS/E; ignora FALTANDO,
  SOBRANDO, INVERTIDO, TESTE) + dia do `criado_em`. Aberta = ainda existe em
  `divergencias` com o mesmo código + `criado_em` (regra do `situacao` do camda-mcp).
  Hora da baixa: log `acao='apagar'` do MCP ou `divergencias_baixas` (gravada pelo ✅ do
  app); sem registro, conta o lançamento. "ok, está certo assim" grava em
  `baixas_parciais_dispensadas` (cooperado normalizado, dia). O ✅ pergunta antes de
  resolver quando o grupo tem outras abertas (`_bp_outras_abertas`).
- **Avarias: histórico em `avarias_log`.** Toda ação do app sobre uma avaria
  (registrar, resolver, excluir, ＋/✕ balde, nível, ＋/✕ foto) grava uma linha via
  `_log_avaria` (origem `'app'`) no mesmo commit; o MCP `camda-mcp` grava as dele
  (editar/resolver/reabrir/apagar) com origem `'Claude (MCP)'`. O DDL é o mesmo do
  `DDL_AVARIAS_LOG` do MCP — mude os dois juntos. Resolver grava `resolvido_em`
  em Brasília (`%Y-%m-%d %H:%M:%S`) e a observação em `avarias.obs_resolucao`;
  reabrir volta `resolvido_em` para `''`. A aba lista só as abertas; as resolvidas
  ficam no expander "✅ Avarias resolvidas" no fim da aba (o histórico ali é
  inline: o Streamlit não deixa aninhar expanders).
- **Avaria = quantidade + conteúdo restante.** Não há mais nível por balde: cada
  avaria tem `qtd_avariada` (unidades físicas — o card mostra "baldes/galões/frascos/
  un." por `_unidade_fisica`) e `conteudo_restante` (REAL, vazio = "a medir") +
  `unidade_conteudo` ("L" ou "kg"; o formulário sugere kg quando a embalagem do nome
  é KG/G, senão L). É o TOTAL nas embalagens avariadas. `avaria_unidades` continua no
  banco (dados antigos) mas o app não lê nem grava nela — só o excluir avaria apaga as
  linhas daquela avaria. A migração única (`_migrar_conteudo_avarias`, marca
  `migracao_conteudo_v1` no `avarias_log`, mesmo SQL do camda-mcp) somou os litros dos
  baldes medidos; avaria só com baldes em 50% (o nível que era inventado) ficou "a medir".
- **Códigos irmãos** (`_grupos_codigos_irmaos`, espelho de `montarVinculos` em
  `gondolas.ts` do camda-mcp — mude os dois juntos): 1) vínculo do mapa
  (`mapa_produtos.codigo` + `mapa_produtos_codigos`); 2) sem vínculo, a mesma chave
  de nome — `estoque_mestre` primeiro, e para o código que não está lá o nome das
  vendas/contagem/divergências; 3) o mesmo número com e sem "US" (227579/US227579)
  é o mesmo produto: o sem vínculo entra no produto do mapa do gêmeo, dois sem
  vínculo juntam os grupos de nome; só não junta se os dois estão vinculados a
  produtos diferentes. Código sem vínculo NÃO entra num produto do mapa só pelo
  nome (decisão antiga, com teste no MCP).
- **Produto zerado continua no `estoque_mestre` com `qtd_sistema = 0`** (para não
  sumir das buscas nem quebrar os irmãos). Os três uploads (`upload_mestre`,
  `upload_parcial` com zerados, `upload_parcial_estoque` com zerar ausentes)
  chamam `_zerar_no_mestre` em vez de `DELETE`. As telas de estoque filtram
  `qtd_sistema != 0` (`get_current_stock`, `get_stock_count`, progresso do ciclo,
  sem P.A., Etiquetas). Leitura nova do mestre que lista "o estoque" precisa do
  mesmo filtro. `_migrar_mestre_zerados` (marca `mestre_zerados_v1`) devolveu
  uma vez os códigos que já tinham sumido.
- **Nunca mande uma lista inteira num único `st.markdown`.** Acima de 10 000
  bytes (`global.minCachedMessageSize`) o Streamlit marca o ForwardMsg como
  *cacheable*: na segunda vez que aquele conteúdo aparece na sessão o servidor
  envia só o `ref_hash` e o navegador tem de resolver pelo cache dele. Se o
  navegador já descartou o hash (aba restaurada, celular sob pressão de
  memória, segunda aba), o elemento chega VAZIO — sem erro, sem exceção. Foi
  assim que a lista da aba 📋 Hist. Contagem sumiu enquanto os KPIs ("33
  contados") e os títulos, pequenos demais para cachear, continuavam na tela.
  O `_render_rows()` do `historico_contagem_tab.py` é o padrão a copiar:
  quebra as linhas em blocos de ~6 KB dentro de um `st.container(key=...)`
  cujo CSS zera o `gap` E as margens do markdown (só zerar o gap faz as linhas
  se sobreporem 13px). Vale para qualquer lista longa em HTML cru.
- O campo de busca do header (key=`search_mestre`) é sobreposto ao topbar
  via CSS com paddings que reservam as zonas laterais (marca à esquerda,
  resumo operacional à direita) — breakpoints em 980px e 720px. Se mudar o
  conteúdo do header, reveja esses paddings.

## Entradas e extração automática do TOTVS

- **Entrada = saldo novo − saldo anterior + vendas do período, SÓ quando o saldo
  subiu (delta > 0).** `detectar_e_registrar_variacoes` grava em `variacao_estoque`
  as colunas `vendido_periodo` e `entrada` (chegou 100 e vendeu 30 no meio do
  caminho → delta +70, entrada 100). Saldo parado ou em queda NUNCA é entrada: o
  saldo do relatório do TOTVS nem sempre já baixou a venda do mesmo período —
  "delta + vendido" com delta 0 inventou 8 entradas falsas em
  05/12/2026. Saldo parado com venda grava linha `verificado` (só registro de
  venda, usado pelo aviso 🛒). Quem lê entrada usa `_SQL_ENTRADA`
  (`CASE WHEN delta > 0 THEN COALESCE(entrada, delta) ELSE 0 END`).
  Armazenado de cooperado NÃO é a causa nem faz parte deste estoque: fica na loja
  70, sistema separado — nunca conte como estoque da CAMDA. Espelho no camda-mcp: `sqlEntrada` em
  `abas.ts` — mude os dois juntos. Saída sem venda continua em
  `checar_saidas_sem_venda`.
- **Venda com saldo parado entra na contagem na hora.** O TOTVS às vezes mostra a
  venda antes de baixar o saldo (07/12 11:31: 17 vendidos, saldo igual). O
  `upload_parcial` chama `_incluir_vendas_na_contagem` depois do `popular_contagem`:
  vendeu e o saldo não mexeu → item pendente com motivo "🛒 Vendeu …" (mesmo upload
  do aviso do Telegram) e a venda vai para `contagem_vendas_aguardando`. Quando a
  baixa atrasada chega, `popular_contagem` desconta dali e NÃO reabre o item contado
  depois da venda (queda ≤ vendido aguardando e `confirmado_em` ≥ registro); só acerta
  o `qtd_estoque`. Não gera entrada nem mexe em `variacao_estoque`.
- O vendido do período sai de `vendas_desde_upload_anterior`: `vendas_historico`
  guarda a venda ACUMULADA do dia (o upload parcial substitui), então o período é
  acumulado novo − gravado para o dia, mais dias inteiros no meio. Por isso
  `upload_parcial` recebe `data_ref` (a mesma data de `save_vendas_historico`) e
  roda ANTES dele. Zerados da planilha de vendas viram saída (como os ausentes).
- `extracao_totvs.py` + `.github/workflows/extracao.yml`: de hora em hora (seg–sáb,
  7h30–19h30; pula o upload se a PLANILHA é igual à do último —
  hash em `app_meta.totvs_planilha_hash`; o campo "Última atualização" do TOTVS não
  acompanha a coluna de estoque e serve só de log) exporta o dashboard do TOTVS Analytics, sobe como "Parcial (vendas)" com
  `agora`/`data_ref` explícitos e avisa no Telegram (texto simples, uma linha curta por produto
  — o usuário lê na pulseira: "🛒 Vendeu 8 baldes · ROUNDUP…", "📥 Chegou…", "⚠️ Saiu sem venda…";
  a palavra vem na frente para não confundir venda com chegada). Ele carrega as funções do
  app pelo `ast` (tudo antes de `_wd_dash = ...`, pulando a UI de nível de
  módulo): não renomeie `_wd_dash` nem as funções de `NECESSARIAS` sem ajustar o
  script. Teste do upload sem navegador: `python extracao_totvs.py --xlsx a.xlsx
  --sem-telegram` (sem credenciais do Turso, vai para o `camda_local.db`).
- **Relatório vazio não é erro.** Às vezes o TOTVS devolve o export só com o
  cabeçalho de filtros, sem a tabela (05/12 16h30, entre dois exports normais).
  O próprio usuário vê isso na tela e resolve tentando de novo, então o run exporta
  até `TENTATIVAS_VAZIO` (3) vezes, com `PAUSA_VAZIO_S` (60 s) entre elas.
  Vazio mesmo assim (sem célula "Produto" na 1ª aba) = `RelatorioVazio`: não grava nada, e só avisa no
  Telegram do 2º vazio seguido em diante (contador em `app_meta.totvs_vazio_seguidos`
  / `totvs_estoque_vazio_seguidos`, zerado no próximo export com dados).
- **Disparo:** o cron do GitHub é irregular (só disparou pela 1ª vez em 05/12 15h52).
  Quem garante o horário é o cron-job.org (conta do usuário, token fine-grained só
  com Actions: write neste repo), que chama `.../workflows/<arquivo>.yml/dispatches`
  para os dois workflows. Rodar em dobro é inofensivo: `concurrency` enfileira e o
  hash pula a planilha repetida.
- **Estoque vertical (`--estoque`, `.github/workflows/extracao_estoque.yml`, todo dia
  22h BRT = cron `0 1 * * *`).** Dashboard "06.2.CAMDA BI - Estoque", aba "Estoque -
  Vertical", achados pelo TÍTULO na API de metadados (`url_aba_estoque`; o relatório
  pelo título "ESTOQUE COM CUSTO VERTICAL"). Sem filtro e sem `page.route`: exporta como
  está. Sobe pelo caminho do manual "Parcial (estoque)" com "Dar baixa nos ausentes"
  marcado: `parse_parcial_estoque` → `upload_parcial_estoque(zerar_ausentes=True,
  agora=…)` → mapa → sync → alertas; não grava vendas (entrada = `max(delta, 0)`).
  Trava: mais de `max(40, 15% dos com saldo)` ausentes de uma vez = export cortado, não
  sobe nada e avisa. Hash próprio em `app_meta.totvs_estoque_hash`. Telegram só
  chegadas, saídas sem venda e falha. `concurrency: extracao-totvs` é o MESMO grupo do
  `extracao.yml` — não separe. Se o cron não disparar (o do `extracao.yml` nunca
  disparou sozinho), o plano B é o cron-job.org chamando `POST /repos/LeoLira1/
  camda-estoque/actions/workflows/extracao_estoque.yml/dispatches` (`{"ref":"main"}`)
  com token fine-grained do usuário (só este repo, Actions: write) — o token fica só no
  cron-job.org. A planilha (aba 1; a aba 2 é a data de atualização, fora do hash) vem
  só da filial CAMDA-QUIRINOPOLIS e agrupada por LOCAL (PADRAO, DANIFICADO): o
  `parse_parcial_estoque` SOMA as linhas do mesmo código (danificado é estoque) — vale
  para o upload manual também. Quantidade vira `int` depois da soma (49,59 m → 49),
  igual ao parser de vendas: mudar só um dos dois faria o saldo oscilar. Teste local:
  `python extracao_totvs.py --estoque --xlsx a.xlsx --sem-telegram` (num
  `camda_local.db` novo, crie antes a `inventario_cicli` com
  `inventario_ciclico_tab._ensure_inventario_cicli`: quem cria é a aba).

## Histórico de lotes (`lotes_historico.py`)

- `validade_lotes` é apagada a cada upload; `lotes_historico` (PK filial+produto+lote)
  guarda o que já apareceu. `sincronizar()` roda depois do commit do upload, e falha
  ali não desfaz o upload. `lotes_conferidos` é a conferência física, à parte.
- UI: expander "🗂️ Histórico de lotes" na aba 📅 Validade.

## Cota de row reads do Turso (o que gasta e o que não gasta)

- **Leitura normal do app é grátis**: sai da réplica local. Conta na cota só o que
  roda no Turso: toda escrita (UPDATE/DELETE varrem para achar as linhas; DDL também
  é escrita), **toda leitura feita depois de uma escrita e antes do `commit()`** (a
  conexão entra em transação de escrita e os SELECTs passam a ir ao servidor) e
  tudo que o MCP `camda-mcp` consulta por HTTP. Regra prática: leia tudo primeiro,
  escreva depois, em lote, e dê `commit()` (ou `rollback()` no `except`) — a conexão
  é compartilhada por todas as sessões.
- **`_init_schema` não roda a cada conexão.** `_get_connection` compara a marca
  `schema_version` de `app_meta` com `_schema_version()` (hash de `app_turso.py`,
  `db_mapa.py` e `inventario_ciclico_tab.py`) e só manda o DDL quando o código mudou.
  Migração nova entra em `_init_schema` e roda sozinha no próximo deploy; precisa
  continuar idempotente. `ensure_mapa_tables` roda uma vez por processo.
- **Alertas: no máximo 1x por dia** (`_registrar_alertas_1x_dia`; marca em memória e
  em `app_meta.alertas_registrados_em`) mais uma vez depois de cada upload (o
  `pop("alertas_cache")`). Não volte a chamar `_registrar_alertas_no_banco` direto.
- **Índices** ficam na lista `_indices` de `_init_schema` (espelho em
  `sugestao_indices.sql`). Índice em expressão `UPPER(TRIM(codigo))` muda o plano de
  consultas com `GROUP BY UPPER(TRIM(codigo))` — confira com `EXPLAIN QUERY PLAN`.
- **BLOCKED (cota estourada).** `_is_turso_blocked` reconhece o erro. Com réplica
  local, o app segue em modo somente leitura com um aviso (`_turso_estado()`); sem
  réplica (boot do Streamlit Cloud), `get_db()` mostra `_tela_turso_bloqueado()` em
  vez de traceback. Mensagens de erro de escrita passam por `_msg_erro_banco(e)`.
- Aumentar `ttl` de `st.cache_data` **não** economiza cota (a leitura é local); só
  vale para dado que muda por upload deste app e cujo writer limpa o cache.

## Princípio ativo: casamento por nome (`_lookup_pa_from_index`)

- **Semelhança de nome NUNCA define o P.A.** `permitir_fuzzy` é `False` por padrão e
  nenhum lugar passa `True`: o casamento para em "chave contém o nome"; sem isso o produto
  fica "sem P.A." (aba 🧬, busca, alerta, mapeador). Antes herdava do parecido e saía
  errado: MAGNUM do MAXSAN, PERITO do SPERTO, ZEUS do TERMINUS, TAURA do BAZUKA.
- O nome parecido vira só **sugestão** no mapeador (`_sugerir_pa_por_semelhanca`:
  "Parecido com X, que é Y. Confirmar"), nunca pré-selecionada. Compara o **miolo** do nome
  (`_pcore`, corte 0,72): sem tamanho e sem palavras de apresentação (`INJETAVEL`,
  `FRASCO`, `POUR ON`, `SPOT ON`, `USO TOPICO`…).
- O camda-mcp (`PaMatcher` em `src/pa.ts`) e o app Android (`Principioativo`,
  `PaMatcher.kt`) usam a MESMA regra — mude os três juntos.
- `_auto_cache_principios_ativos` grava só o que casou de forma firme: palpite por
  semelhança **não** vira cadastro no banco (antes virava, e ficava errado para sempre).
  Linhas gravadas por ele têm `categoria` vazia; a aba 🧬 tem "🧹 Revisar P.A.s gravados
  automaticamente" para achar/remover as que o critério atual não confirma.
- Gravar P.A. (mapeador da aba 🧬 e do Upload) exige a senha de edição (`admin_unlocked`);
  `_exigir_senha_edicao()` pede ali mesmo. Confirmações de salvar/remover usam
  `st.session_state[...flash]` + `st.empty()` fixo: `st.success()` antes de `st.rerun()` some,
  e mensagem que aparece/desaparece desloca elementos e o Streamlit fecha os expanders.

## Tema visual (escuro minimalista)

- Paleta única em `theme.py` (`PALETTE`). O CSS global de `app_turso.py`
  publica os valores como `--c-*` no `:root`; HTML de `st.markdown` usa
  `var(--c-*)`. `.streamlit/config.toml` (`base="dark"`) espelha a paleta
  para os widgets nativos.
- Fundo `#111214`, cards `#1C1D21` sem borda, linhas de lista `#24262B`,
  texto `#F2F2F2`, rótulos `#8E9096`. Status vivos: falta/avarias `#FF5A5A`,
  sobra `#FFB020`, ok `#4CC38A`, repor loja `#7B9BFF`. Os `*_soft` são
  `rgba` translúcidos (círculos de ícone dos banners).
- `--c-ink` (pílula/botão/aba ativa) agora É o limão, com `--c-on-ink`
  preto. Overlays translúcidos sobre o fundo usam `rgba(255,255,255,a)`;
  sombras e fundos de modal usam `rgba(0,0,0,a)`. Nada de `rgba(17,17,17,…)`
  como preenchimento: no escuro some.
- Plotly e cores calculadas em Python não aceitam `var()`: use os hex da
  paleta. Iframes (`iframe_compat.html`) recebem os tokens automaticamente
  quando o conteúdo usa `var(--c-`. Mural e Mapa 3D têm a paleta escura
  escrita direto no HTML deles (os post-its do Mural continuam pastel).
- Exceções claras de propósito: a prévia e o HTML impresso da aba 🏷️
  Etiquetas (papel branco) e o relatório imprimível do Inv. Cíclico.
- A tela de login roda antes do CSS global (o `st.stop()` vem antes): ela
  injeta `_THEME_ROOT_VARS` no próprio `<style>`.
- Limão `--c-accent` só como preenchimento, com texto preto.
