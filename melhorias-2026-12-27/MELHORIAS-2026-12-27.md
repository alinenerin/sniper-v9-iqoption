# Melhorias Sniper — 27/12/2026

Pacote para versionar no repositório `alinenerin/sniper-v9-iqoption`.
Somente leitura: ANALYSIS_ONLY=1, EXECUTION_ALLOWED=false, EXECUTOR_ENABLED=false.
Sem credenciais neste pacote (conferido).

## O que entra
- `agentes/confirmacao_local.py` — confirmação local SMC/XGBoost/M5, veto de
  inconsistência, gate OTC, **trava E oficial** (XGBoost alinhado >=75% barra,
  ativada 27/12 por decisão da Aline), classificação sombra (estrito, B/C/D,
  zona/regime, cooldown mesmo par+direção <20min, alinhamento) e
  **time pelo gráfico** (recomendação de saída v1/v2 pelo cenário).
- `agentes/revalidacao_automatica.py` — revalidação ~45s pré-entrada com
  evidência real (correção do fetch pelo proxy do gateway local, 27/12).
- `agentes/agentes_extras.py` — risco diário, regime, saúde do dado,
  zona do gráfico, área de notícia (todos sombra/medição).
- `auditoria-template.md` — formato de auditoria, placar separado por dia,
  expirado não conta, saídas candidatas medidas em toda auditoria.
- `aprendizado-saidas.md` — caderno de aprendizado de saídas (casos + placar
  v1/v2/M3).

## Regra do time (decisão Aline 27/12)
Não existe time oficial fixo. O sistema lê o gráfico (posição no range,
distância da barreira, repetição do movimento, volatilidade, momentum) e
calcula entrada e saída no segundo exato; operação pode durar <60s.
Alerta mostra segundo de saída + motivo em uma frase.

## Fonte de dado
Gateway local v4 por stream no PC da Aline (seed único + stream ao vivo,
login único, sem reconnect em loop). Render suspenso — não reativar.
GitHub fora do caminho do alerta.
