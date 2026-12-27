# Template de auditoria Sniper (Aline) + fonte da taxa exata

Formato da auditoria entregue na aba aa253d5f-9549-4775-ac17-ee79d2497fde:
```
🏛️ AUDITORIA SNIPER - <PAR COM BARRA> (<Real|OTC>) [(BARRADO PELO VETO/GATE OTC)|(CANCELADO NA REVALIDAÇÃO)|EXPIRADO — NÃO EXECUTÁVEL]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🕒 Horário: <HH:MM> (Entrada Sniper: <HH:MM:SS>)
💡 Operação: <PUT (Venda)|CALL (Compra)> | Score: <score>/100
──────────────
🏁 Taxa de Entrada (<HH:MM:SS>): <preço exato>
🏁 Taxa de Fechamento (<HH:MM:SS>): <preço exato>
<✅ RESULTADO: WIN DIRETO!|❌ RESULTADO: LOSS|🟰 RESULTADO: EMPATE> (barrado/cancelado: TERIA WIN/TERIA LOSS)
──────────────
💎 ANÁLISE SNIPER (Taxa de Elite):
<2–3 linhas honestas, só dados sustentados>
🏆 STATUS: <WIN ✅|LOSS ❌|EMPATE 🟰> (Margem de <N> pontos)
📊 CONFLUÊNCIA: <votos SMC/XGBoost/M5, filtros, motivo se barrado/cancelado>
📈 PLACAR: emitidos <W>W-<L>L-<E>E | barrados <n> (teriam <W>W-<L>L)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

Fonte da taxa exata (verificada 2026-12-18): https://api.eu.iqoption.com/v3/quotes?active_id=<ID>&from=<ms-1000>&to=<ms+1000>&only_round=false para entrada e fechamento; registro round=true com ts exatamente igual ao segundo, campo value (média bid/ask). Poucas consultas com pausa; 422/erro: aguarde, tente uma vez, registre pendente sem inventar. PUT fechamento menor WIN, CALL maior WIN, igual EMPATE. Margem em pontos: 0,00001 (5 casas), 0,001 (JPY). Gale 1 só estatística hipotética separada após LOSS.

active_id verificados: EURUSD=1, EURGBP=2, GBPJPY=3, EURJPY=4, GBPUSD=5, USDJPY=6, NZDUSD=8, USDCHF=72, AUDUSD=99, EURGBP-OTC=77, USDCHF-OTC=78, EURJPY-OTC=79, NZDUSD-OTC=80, GBPJPY-OTC=84. USDCAD e demais OTC não verificados — não chute; resolva e confirme pelo nível de preço contra a vela M1 do gateway antes de usar; sem confirmação, captura ao vivo stream 1s do gateway ou método M1 rotulado inconclusivo quando aplicável.

Ledger: ~/workspace/goals/sniper-v9-funcional/hidden_files/assertividade-ledger.md — ler placar e atualizar a cada auditoria.

## Placar por dia (pedido da Aline, 2026-12-23)
Toda auditoria e todo resumo de placar devem separar por dia (data do sinal, America/Sao_Paulo): emitidos W-L-E do dia e barrados teria-win/teria-loss do dia, além do acumulado. Dias sem sinal oficial auditado são ditos como sem sinal, não omitidos em resumo de período.
Placar principal (Aline, 2026-12-23): o placar 1 — emitidos com as duas travas (veto + revalidação), separado por dia. Barrados vão em linha separada, rotulados como evitados/teria-win/teria-loss, nunca somados ao placar principal.

## Sombra-momentum (decisão da Aline, 2026-12-24)
Hipótese em medição, NÃO oficial: a revalidação continua cancelando igual (momentum das 3 fechadas contra + formação sem corpo relevante a favor). Em todo cancelamento, registrar também a razão |momentum das 3 fechadas| / range mediano das ~20 fechadas e classificar: razão < 2,0 = "sombra-momentum passaria" (momentum contra fraco); razão >= 2,0 = "sombra-momentum barraria" (momentum contra forte); sem range mediano = "sombra-momentum sem classificação" (nunca inventar). A auditoria do cancelado mostra a classificação junto do teria-win/loss e mantém placar sombra-momentum separado (passaria W-L × barraria W-L), nunca somado ao placar principal nem à linha de cancelados. Só vira regra oficial com casos suficientes e decisão da Aline.
Retroclassificação 2026-12-24: USDCHF PUT 04:09:34 razão 0,000525/0,000110=4,77 barraria, teria-loss; AUDUSD CALL 07:06:40 razão 0,000155/0,0000675=2,30 barraria, teria-loss; USDCHF PUT 08:52:44 razão 0,000175/0,000098=1,79 passaria, teria-win; NZDUSD PUT 04:06:34 sem range mediano registrado, sem classificação, teria-win. Início da sombra: passaria 1W-0L, barraria 0W-2L, sem classificação 1W (amostra mínima, sem conclusão).
CORREÇÃO 2026-12-24: NZDUSD PUT 04:06:34 tinha mediano registrado (0,00007) — razão 1,93, passaria, teria-win. Placar sombra corrigido: passaria 2W-0L, barraria 0W-2L, sem classificação 0. Apanhado retrospectivo completo em hidden_files/sombra-momentum-retrospectivo-2026-12-24.md: só os 4 cancelados de 24/12 são classificáveis; nenhum sinal de 18–23/12 tem momentum+mediano registrados. Registrar mom+corpo+mediano+razão em toda revalidação, cancele ou não.

## Regra da Aline 2026-12-24 — expirado não conta no placar
Sinal entregue expirado (entrada já passada ou <60s) NÃO entra no placar principal, nem como win nem como loss. Placar principal = só sinais entregues a tempo e executáveis (com as duas travas). Expirados vão em linha separada "expirados (não conta)" apenas como registro do sistema, nunca somados. Cancelados/barrados continuam em linha separada de evitados. Recálculo 2026-12-24 até 14:42: principal executável 4W-2L-0E (wins NZDUSD 00:36:40, GBPJPY 02:21:34, EURUSD 04:19:44, GBPJPY 13:53:33; losses EURJPY 02:23:40, EURUSD 13:50:34) + pendentes USDCHF 14:09:44, USDCHF 14:35:44, USDJPY 14:37:40; expirados fora do placar: 1 teria-win (USDCAD 00:36:44), 4 teria-loss (EURGBP 00:45:44, EURUSD 02:25:40, GBPUSD 02:26:40, EURUSD 03:02:44), 1 teria-empate (USDCHF 03:03:34).

## Filtro estrito em sombra — revisão 2026-12-24
Aline: "O seu filtro dos agentes tá horrível! Não tem como rever isso?" Revisão encontrou: corte oficial score>=75 com bônus de consenso +5/+10 embutido; technical_core com piso de força 25 (momentum mínimo alinhado já vale 75, peso 0,35); XGBoost peso só 0,10; sem exigência de momentum/EMA no REAL; sem piso de volatilidade/range (mercado parado passa, margens de 0,5-3 pontos). Filtro estrito medido em SOMBRA a partir de 2026-12-24 (classificação [sombra-estrito: PASSA/BARRA ...] no ledger dos agentes): unânime + score>=85 + momentum 3 velas a favor + EMA 4/4. Oficial inalterado até decisão da Aline com placar sombra. Retrospectivo executáveis 24/12: só GBPJPY 13:53 (86,7 unânime, WIN 44,5) passaria; os 5 losses executáveis barrariam.
Decisão da Aline 2026-12-24 16:34: "Ok continua como está" — filtro oficial inalterado (score>=75, 2 votos, travas atuais); variantes estrito/B/C/D seguem só em sombra medindo placar até ela decidir com amostra.
Variante E em sombra (análise 2026-12-24, 30 teria-emitido conclusivos 23-24/12: 14W-15L-1E): XGBoost alinhado >=75% (prob_up<=0,25 em PUT ou >=0,75 em CALL) = 0W-6L; faixa alinhada 65-75% = 7W-2L. Hipótese: confiança extrema = movimento esticado/exaustão, reverte no M3. Variante E barra só alinhado>=75%, mantém o resto; retrospectivo 14W-9L-1E. Limiar escolhido após ver os casos — medir em sombra, não oficial até amostra maior e decisão da Aline.
Decisão da Aline 2026-12-24 16:39: medir a variante E em sombra primeiro. Nas auditorias, mostrar placar sombra E separado (passaria/barraria) sem misturar no principal; oficial inalterado até amostra e nova decisão dela.

## Sombra M1 vs M3 — pergunta da Aline 2026-12-24
Nas auditorias, registrar também o teria-resultado em M1 pelo tick exato: (a) fechamento no próximo minuto cheio após a entrada e (b) entrada+60s, em linha separada sombra-M1, sem misturar no placar M3 oficial. Objetivo: medir se M1 seria mais assertivo que M3 com os mesmos sinais/segundo exato antes de qualquer mudança.

## Variante E — decisão reafirmada 2026-12-25 20:04
Aline escolheu "Continua em sombra mais um pouco" após ver o balanço: desde a decisão de medir em sombra (24/12 16:39), 4 casos auditados — E passaria 1W-1L (EURUSD-OTC WIN 25/12; NZDUSD-OTC teria-loss expirado 24/12), E barraria 2 teria-loss evitados e 0 win barrado (USDJPY-OTC 24/12, AUDUSD-OTC 25/12, ambos expirados). Oficial inalterado. Revisitar ativação quando a E tiver barrado ~8-10 casos em sombra, ou se aparecer win barrado relevante — decisão sempre da Aline.

## Gateway local + vigia de entrega — 2026-12-25 noite
Aline decidiu instalar o gateway no PC dela amanhã (2026-12-26), guiada tela a tela a partir de muse.ai nesta conversa; pacote ~/workspace/your_files/sniper-gateway-local.zip, credencial só no PC dela. Vigia de entrega de alerta criado e ativado em 25/12 ~20:10 (hook sniper-alerta-vigia, poll 15s): detecta TERIA EMITIDO com entrada futura sem registro em hidden_files/alertas-entregues.txt e acorda o agente principal repetidamente até a entrega ser registrada; parser testado na linha do AUDUSD-OTC 19:07:26. Ao alertar um sinal, registrar a chave "AAAA-MM-DD PAR DIREÇÃO HH:MM:SS" em alertas-entregues.txt.

## Papel nesta aba — decisão da Aline 2026-12-25 20:13
"Eu quero que nessa aba você seja especialista em trader ok" — na aba Agente de Operações, Muse atua como especialista em trader da Aline: operação do Sniper, sinais oficiais a tempo, travas, sombras, placar e auditorias, sempre em português claro e com os números na frente das decisões. Somente leitura/análise; clique final é dela, sem Gale, risco predefinido.

## Agente de revalidação automática — criado e ativado 2026-12-25 21:31
Pedido da Aline ("Monta o agente de revalidação automática"). Script hidden_files/agentes/revalidacao_automatica.py + hook sniper-revalidacao (poll 10s, entrega neste chat). Para cada TERIA EMITIDO com entrada entre 20s e 75s no futuro, busca M1 fresco e aplica a trava permanente: cancela só com momentum das 3 fechadas contra E corpo em formação a favor <50% do range mediano (~20 fechadas). Sem dado/erro: nunca cancela; SEM_DADOS com >30s de folga tenta de novo no próximo poll, desfecho final registrado com evidência completa (momentum, corpo, range mediano, razão/classificação sombra-momentum) em hidden_files/revalidacoes-ledger.md; chaves em revalidacoes.txt, cancelados em cancelados.txt (antes de alertar um sinal, conferir cancelados.txt). Cancelamento acorda o agente principal para avisar "🚫 SINAL CANCELADO NA REVALIDAÇÃO — NÃO EXECUTAR" antes da entrada. Parser/janela testados na linha do AUDUSD-OTC 19:07:26 (simulação 19:06:45); gateway sem resposta no teste = SEM_DADOS, sem cancelamento inventado.

## Agentes de risco, regime e saúde do dado — criados e ativados 2026-12-25 21:34
Pedido da Aline ("não dá pra instalar eles também?"). Script hidden_files/agentes/agentes_extras.py, hooks sniper-risco (60s), sniper-regime (25s), sniper-saude-dado (60s), entrega neste chat. Risco (sombra, não bloqueia): avisa uma vez por dia ao cruzar 2 losses seguidos, 3 sinais entregues/dia ou placar -2; estado em risco-avisos.txt. Regime (sombra, não barra): classifica cada TERIA EMITIDO por range mediano M1 em bps (BAIXA <1,5; NORMAL 1,5-4; ALTA >4) em regime-ledger.md para cruzar com win/loss e margem nas auditorias. Saúde: transição FRESCO<->MORTO (fresco = ciclo pares_ok>=3 há <=2min; morto = >=10min sem fresco), avisa só na transição, estado em saude-state.json (inicial MORTO 25/12 21:34, ~120min sem fresco). Failover preparado: vigia, revalidação e agentes extras leem SNIPER_GATEWAY_CANDLES do ambiente — amanhã, com o gateway local da Aline, apontar para a fonte dela sem reescrever código. Nenhum dos três altera o oficial; ativação como trava só com sombra medida + decisão da Aline.

## Agente de zona segura (azul/amarela/vermelha) — criado e ativado 2026-12-25 21:36
Pedido da Aline: o agente de risco tem que ver as áreas seguras para operar (área azul, vermelha). Implementado em agentes_extras.py modo zona + hook sniper-zona (25s, silencioso), sombra, sem barrar: posição do preço no range das ~60 M1 fechadas; AZUL = espaço livre a favor (PUT terço superior longe do suporte, CALL terço inferior longe da resistência), VERMELHA = encostado na barreira contrária (PUT perto do suporte, CALL perto da resistência), AMARELA = meio. Registra posição %, barreira e distância em pontos/bps em zona-ledger.md para cruzar com win/loss nas auditorias. Confirmar com a Aline se a definição azul/vermelha dela é essa; ajustar se for outra (ex.: zonas de oferta/demanda desenhadas, trap zones).

## Correção de definição + agente de notícias — 2026-12-25 21:38
Aline esclareceu: área azul/vermelha, no estudo dela, é HORÁRIO DE NOTÍCIA que interfere no mercado (calendário econômico), não posição no range. Agente de notícias criado e ativado (agentes_extras.py modo noticias + hook sniper-noticias 60s): calendário econômico semanal com cache 6h; para cada sinal oficial, VERMELHA = alto impacto das moedas do par a até 30min da entrada (acorda para avisar), AMARELA = médio até 30min ou alto 30-60min, AZUL = sem notícia relevante (horário seguro); registro em noticias-ledger.md, sombra, não cancela sozinho. O agente de zona (posição no range/suporte-resistência) continua em sombra com outro nome para não confundir: nas auditorias, dizer "zona do gráfico" vs "área de notícia".

## Trava E ativada (2026-12-27 10:29, decisão da Aline)
Variante E saiu da sombra e virou trava oficial: XGBoost alinhado >=75% barra o sinal (motivo "TRAVA E" no ledger). Sem prob nunca barra. Balanço em sombra 24-27/12: evitou 4 losses, 0 win barrado. Sinais barrados pela E são auditados na linha de barrados (teria-win/loss). Revalidação/regime/zona/confirmacao: bug de caminho corrigido 27/12 (fetch usava urlopen direto sem proxy do PC; agora _gateway_open) — revalidação avalia de verdade a partir de 27/12 ~10:25.

## Sombras novas 27/12 (pedido Aline)
- Cooldown mesmo par+direção <20min: classifica repetido/livre em sombra na confirmação.
- Time M1xM3: recomendação em sombra na confirmação (M1 se dist barreira <2bps ou regime BAIXA ou |mom3|/range mediano >=2; senão M3). Auditoria deve registrar time-rec e comparar teria-M1 vs M3 oficial em placar separado.
- Zona vermelha: Aline avaliou que não serve como trava (barra todos em tendência); fica só registro.
- Aline 27/12: agentes devem avaliar o momento e escolher M1 ou M3 por cenário, incluindo o segundo exato da entrada no M1 (operação pode durar menos de 1min; o importante é o win). Sombra-M1 oficial de comparação = entrada+60s no segundo exato.
- Correção Aline 27/12: saída avaliada pelo momento — M1-curto (próximo minuto cheio, operação pode durar <60s, ex. entrada 10:31:33 encerra 10:32:00), M1-60 (entrada+60s) ou M3; sistema escolhe a saída pra sair no lucro. Auditoria compara os três marcos.
- Aline 27/12: vale p/ M3 também — sistema avalia as taxas e calcula segundo exato de entrada E saída (saídas candidatas: próximo minuto cheio, entrada+60s, entrada+120s, fechamento M3 minuto cheio, entrada+180s). Auditoria registra tick em todos os marcos quando possível p/ medir qual saída o cenário deveria ter escolhido.
