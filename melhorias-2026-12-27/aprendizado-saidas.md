# Aprendizado de saída — segundo exato de entrada e saída (Aline, 2026-12-27)

Pedido dela: "Então faça o sistema aprender e vc também aprenda pra poder
direcionar" (2026-12-27 15:29), depois do EURUSD-OTC 13:16:40 em que só a
saída curta ganhava. Regra dela: os agentes leem o gráfico/cenário e
calculam o segundo exato de entrada E de saída; a operação pode durar menos
de 60s; vale qualquer segundo, o mais vantajoso; isso também no M3.

## Como o sistema aprende (loop fechado)

1. **Na confirmação** (`confirmacao_local.py`): cada sinal registra o cenário
   (zona do gráfico/posição no range, distância da barreira em bps, regime,
   cooldown repetido/livre, momratio) e duas recomendações de saída em sombra:
   `time-rec` (v1) e `time-rec2` (v2, hipótese nova abaixo).
2. **Na auditoria** (aba Assertividade): medir o tick exato nas 5 saídas
   candidatas — M1-curto (próximo minuto cheio), entrada+60s, +120s,
   M3 oficial (minuto cheio), +180s — e registrar o caso aqui: cenário,
   recomendação v1/v2, resultado de cada saída e qual saída ganharia.
3. **Placar das recomendações**: v1 × v2 × M3 oficial × melhor saída possível.
   A recomendação só vira direcionamento oficial (sair no segundo calculado)
   quando o placar provar vantagem com casos suficientes E a Aline decidir —
   mesmo padrão das travas (sombra primeiro). Até lá, oficial continua M3 e
   a recomendação aparece como leitura em sombra.
4. **Lição por caso**: cada caso em que a recomendação erra gera hipótese nova
   registrada aqui antes de virar código; hipótese sem placar não direciona.

## Hipóteses

- **v1** (27/12 manhã): M1 se distância da barreira <2bps, regime BAIXA ou
  momratio ≥2 (aí M1-curto); senão M3.
- **v2** (27/12 15:29, do caso EURUSD-OTC 13:16:40): M1-curto se posição
  extrema no range (PUT pos≤15% encostado no suporte / CALL pos≥85% na
  resistência) OU repetido <20min com regime ALTA OU momratio ≥2; M1 se
  distância <2bps ou regime BAIXA; senão M3.

## Casos medidos

| Data/hora entrada | Par/dir | Cenário | v1 | v2 | M1-curto | +60s | +120s | M3 oficial | +180s | Melhor |
|---|---|---|---|---|---|---|---|---|---|---|
| 27/12 13:02:34 | AUDUSD-OTC PUT 83,2 | via forte, momratio alto (reval razão 2,32) | M1 | M1-curto | WIN 8 | WIN 8 | WIN 13 | WIN 6 | WIN 11 | +120s |
| 27/12 13:16:40 | EURUSD-OTC PUT 78,2 | zona VERMELHA pos10% dist7,14bps regime ALTA repetido14min momratio0,05 | M3 ✗ | M1-curto ✓ | WIN 14 | LOSS 70 | LOSS 67 | LOSS 52 | LOSS 13 | M1-curto |
| 27/12 13:50:26 | GBPUSD-OTC PUT 95,6 | zona VERMELHA pos1% dist0,47bps regime ALTA livre momratio1,27 | M1 ✓ | M1-curto ✓ | WIN 4 | WIN 21 | WIN 15 | LOSS 1 | LOSS 10 | +60s |
| 27/12 14:29:44 | GBPUSD-OTC PUT 76,0 | zona AMARELA pos51% dist17,71bps regime NORMAL livre momratio0,58 | M3 ✓ | M3 ✓ | LOSS 16 | WIN 45 | WIN 46 | WIN 49 | WIN 34 | M3 |
| 27/12 14:51:38 | USDJPY-OTC PUT 82,5 (cancelado) | zona VERMELHA pos4% dist0,36bps regime BAIXA livre momratio1,01 | M1 ✓ | M1-curto ✗ | LOSS 7 | WIN 5,7 | WIN 28,9 | WIN 37,8 | WIN 33,5 | M3 |
| 27/12 15:10:34 | USDJPY-OTC PUT 82,4 | zona VERMELHA pos5% dist0,50bps regime BAIXA repetido19min momratio1,85 | M1 (LOSS 8) | M1-curto (LOSS 7, menor) | LOSS 7 | LOSS 8 | LOSS 13,6 | LOSS 15,6 | LOSS 29,8 | nenhuma ganha |

## Placar das recomendações (sombra)

- v1: 4 acertos × 1 erro (13:16 M3 perdeu)
- v2: 4 × 1 nos casos medidos (primeiro erro 14:51: M1-curto perderia)
- M3 nos mesmos casos: 3W-3L

## Lições

- 27/12: PUT encostado no suporte + repetição do mesmo movimento + volatilidade
  alta = movimento tende a ser respiro curto; a saída de 20s era a única win.
  Nasceu a v2.
- Margem importa: no 13:02 todas as saídas ganhavam; a melhor (+120s, 13 pts)
  não era nem a oficial nem a recomendada — medir margem, não só win/loss.
- 27/12 13:50: score 95,6 unânime encostado no suporte (pos1%): caiu 21 pts em
  60s e devolveu tudo até o M3 (LOSS 1). Confirma a v2: extremo no range =
  movimento curto, sair cedo. Melhor saída foi +60s, não o minuto cheio.
- 27/12 14:29: meio do range (pos51%), espaço livre, regime normal: a saída
  curtinha perderia 16 e o M3 foi a melhor (WIN 49). O outro lado da lição:
  com espaço, o movimento precisa de tempo — o sistema tem que saber segurar
  também, não só sair cedo.
- 27/12 14:51: extremo no range (pos4%) MAS regime BAIXA: andou devagar,
  M1-curto perderia 7 e o M3 foi o melhor (37,8). Refinamento candidato da
  v2: extremo só encurta a saída se o regime não for BAIXA — volatilidade
  baixa precisa de tempo mesmo encostado na barreira. Medir antes de mudar.
- 27/12 15:10: nenhuma saída ganhava (subiu desde a entrada). Time nenhum
  salva sinal errado — a leitura de cenário também serve pra barrar, não só
  pra escolher saída: PUT pos5% repetido em 19min era perseguição de movimento
  já andado. Candidato a trava futura, medir em sombra.

## Direcionamento no alerta (Aline, 2026-12-27 18:33)

Ela reforçou: "por isso que o sistema tem que calcular o time exato, entender
o gráfico certinho". A partir daqui, o alerta oficial no chat de operações
deve mostrar, além da expiração M3 oficial, a **saída recomendada pela v2 com
o segundo exato calculado** (ex.: "saída recomendada em sombra: 13:51:00,
M1-curto — PUT encostado no suporte"), para ela ver o direcionamento em tempo
real. Continua rotulada sombra até o placar provar + decisão dela de tornar
oficial; o placar principal segue contando o M3 oficial.

## DECISÃO DA ALINE (2026-12-27 18:33): NÃO EXISTE TIME OFICIAL FIXO

"Quero que entenda que não vamos ter time oficial! O sistema que vai nos
dizer qual o time ok?" — substitui o desenho anterior (M3 oficial + sombra).

Regra vigente a partir daqui:
- Cada sinal sai com **entrada e saída em segundo exato calculados pelo
  sistema a partir do cenário** (posição no range/barreira, repetição,
  volatilidade, momentum). O time do sinal é o que o sistema disser:
  M1-curto (próximo minuto cheio, pode durar <60s), +60s, +120s, M3 ou o
  segundo que o cenário indicar.
- O alerta oficial mostra: entrada HH:MM:SS, **saída HH:MM:SS (time do
  sistema)** e o motivo em uma frase. Sem "expiração oficial M3" fixa.
- A auditoria mede o resultado principal **na saída que o sistema mandou**;
  as outras saídas candidatas continuam medidas como comparação/aprendizado,
  e o placar de acerto da escolha de time segue no caderno.
- Sinais anteriores a 27/12 18:33 foram emitidos com M3 e o placar deles não
  é reescrito; a mudança vale daqui pra frente.
- O aprendizado continua: cada caso alimenta o caderno e a regra de escolha
  de time evolui com o placar — mas direcionando desde já, como ela mandou.

## Alinhamento total (Aline, 2026-12-27 18:40)

"O sistema tem que ler o gráfico e emitir sinal somente quando tudo se
alinha." Primeira trava candidata dessa leitura, em sombra no
`confirmacao_local.py` (`alinhamento:ALINHADO/DESALINHADO-extremo+repetido`):
encostado na barreira + repetição do mesmo movimento em <20min =
desalinhado. Casos que a criaram: 13:16 EURUSD-OTC (M3 LOSS 52) e 15:10
USDJPY-OTC (LOSS em toda saída). Contraexemplos a vigiar: extremo sem
repetição ganhou curto (13:50) e ganharia no M3 (14:51 cancelado). Medir
teria-win/loss dos desalinhados; virar trava oficial só com placar + decisão
dela, como as outras travas.
