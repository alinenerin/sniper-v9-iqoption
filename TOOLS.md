# TOOLS.md - Configurações de Ferramentas

> ⚠️ NENHUMA credencial, senha ou chave de API deve ser escrita neste arquivo
> nem em qualquer arquivo do repositório. Valores reais vivem somente em
> variáveis de ambiente / Secrets (GitHub Actions, Render) — veja `.env.example`
> para os nomes esperados. Credenciais que já estiveram neste repositório
> devem ser consideradas expostas e rotacionadas nos respectivos serviços.

## Provedores de Dados Market

- **Render** — hospedagem do gateway somente leitura (`iqoption-readonly-gateway`).
- **IQ Option** (primário) — dados de mercado via gateway, modo analysis-only.
- **Webshare** — proxy/IP fixo (credenciais via `PROXY_*` no ambiente).
- **Polygon.io** — backtest histórico (chave via `POLYGON_API_KEY`).
- **Twelve Data** — DXY (chave via `TWELVE_DATA_API_KEY`; respeitar limite do plano).
- **ForexFactory** — calendário econômico semanal (sem chave).
- **Finnhub** — notícias Forex (chave via `FINNHUB_API_KEY`).
- **MarketAux** — notícias Forex (chave via `MARKETAUX_API_KEY`; respeitar limite do plano).

## Configuração IQ Option

- Login/senha somente via `IQ_USER` / `IQ_PASS` no ambiente do gateway.
- `IQ_BALANCE_MODE=PRACTICE` por padrão.
- Ativos monitorados no scan: EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD,
  USDCHF, NZDUSD, EURGBP, EURJPY, GBPJPY.
- Timeframes: M1 principal, M5 confirmação.

## Hierarquia de Fontes de Dados

1. IQ Option via gateway somente leitura (tempo real)
2. Twelve Data (backup/contexto)
3. Polygon.io (backtest histórico)

## Operação

- Execução de ordens permanece desativada (`ANALYSIS_ONLY=1`,
  `EXECUTION_ALLOWED=false`, `EXECUTOR_ENABLED=false`).
- Zero Gale. Payout mínimo e limiares de score: fonte única em
  `config/settings.py` / `config/score_thresholds.py`.
