# Binary Quant X — Sniper V16 (somente leitura)

Sistema de análise de mercado (binárias/Forex) com gateway de dados somente
leitura. **Execução de ordens é desativada por padrão** em todos os caminhos
oficiais: `ANALYSIS_ONLY=1`, `EXECUTION_ALLOWED=false`, `EXECUTOR_ENABLED=false`.

## Caminhos oficiais

| Peça | Entrypoint | Onde roda |
|---|---|---|
| Gateway de dados (IQ Option, read-only) | `market_gateway.py` (via `Dockerfile`, `start.sh` ou `run.py`) | Render |
| Scan unificado read-only | `.github/workflows/unified_readonly_scan.yml` | GitHub Actions (manual ou `/scan` na issue #5) |
| Scan técnico determinístico (sem IA, sem sinal oficial) | `scripts/fetch_technical_test_data.py` + `scripts/technical_test_mode.py` | GitHub Actions ou local |
| Motor Binárias/OTC (análise) | `executor_v16_supreme.py` | sob demanda |
| Motor Forex (análise) | `FOREX_SUPREME_FINAL_V16.py` | sob demanda |

## Configuração

Copie `.env.example` para o ambiente de execução e preencha os valores
**somente no cofre/ambiente** (GitHub Secrets, Render). Nunca faça commit de
credenciais, senhas ou chaves — nem em documentação.

## Testes offline

```bash
python -m unittest discover -s tests -t .
python audit_architecture.py
python audit_readonly_validation.py
```

## Regras

- Zero Gale.
- Limiares de score e payout: fonte única em `config/settings.py` e
  `config/score_thresholds.py`.
- Falha de dados, payout, IA ou conexão resulta em veto/silêncio — nunca em
  dado inventado.
