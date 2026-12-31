**Leia no seu idioma:** Português (Brasil), você está aqui · **[English](QUALITY.md)** · **[Español](QUALITY.es.md)**

# Qualidade do índice: acerto medido contra um gabarito

Este documento publica o acerto do índice que o GClaude Indexer produz, medido
contra um gabarito conferido à mão, e diz o que cada número significa e o que
não significa. O quadro de qualidade da tela "Resultado" resume a **autoconfiança** que
o motor declara; o número daqui é outro: **se a peça está certa**.

Atualizado à mão quando o classificador muda.

## O que foi medido

- **Acervo:** `demo/acervo`, inteiramente fictício: 72 páginas, 41 peças, 7
  arquivos (dois volumes encadernados de um processo em PDF, um contrato, um
  memorando em Word, uma planilha, um ofício digitalizado em PNG e um e-mail).
  Treze tipos do vocabulário do motor de regras e sete peças sem tipo.
- **Gabarito:** `demo/gabarito.csv`: peça, tipo, data e autor de cada página.
- **Máquina:** desktop com Radeon RX 6000 (12 GB), Ollama 0.40.13 via
  Vulkan com flash attention desligada, Windows 11.
- **Comando:** `tools/index_folder.py` seguido de `tools/measure_accuracy.py`
  (a conta está em `gclaude_indexer/answer_key.py`).

## Resultado

| Motor | Páginas cobertas | Peças (gabarito / índice) | Precisão | Revocação | F1 | Tipo | Data | Autor | Tempo |
|---|---|---|---|---|---|---|---|---|---|
| Regras | 72/72 (100 %) | 41 / 42 | 85,7 % | 87,8 % | 86,7 % | 94,4 % | 50,0 % | 19,4 % | 4 s |
| Local, `qwen3.5:9b` | 72/72 (100 %) | 41 / 65 | 53,8 % | 85,4 % | 66,0 % | 60,0 % | 88,6 % | 84,4 % | 4 min 12 s |

**O que cada coluna significa.** *Páginas cobertas*: páginas do gabarito que
estão em alguma peça do índice; nenhuma página se perdeu em nenhum dos dois.
*Peça encontrada*: existe no índice uma peça do mesmo arquivo com pelo menos
metade das páginas em comum (Jaccard ≥ 0,5); uma peça de três páginas devolvida
como duas mais uma é erro de limite, não ausência. *Precisão*: encontradas ÷
peças do índice (cai quando o motor fatia). *Revocação*: encontradas ÷ peças do
gabarito (cai quando o motor funde). *Tipo*, *data* e *autor* são medidos só
entre as peças encontradas, para não cobrar duas vezes o erro de limite; data
e autor só onde o gabarito os tem. O tipo é comparado em maiúsculas e sem
acento, exatamente; o autor vale pelo sobrenome ou pela sigla.

## Como ler

- **O motor de regras acerta limites e tipos** porque o acervo, como um
  processo real, tem a maioria das peças com o tipo no cabeçalho, e o
  vocabulário das regras cobre esses cabeçalhos. Erra **data** (18 das 36
  peças encontradas: pega a primeira data do texto, muitas vezes uma data
  citada no corpo, não a da peça) e quase não acha **autor** (7 de 36: só
  reconhece assinatura depois de marcadores como "Atenciosamente"). Seis
  "peças a mais" são páginas em que uma palavra do vocabulário abre a linha
  no meio de outra peça ("PORTARIA nº 55/2026" dentro do edital).
- **O modelo local acerta data e autor** (31 de 35 e 27 de 32) e perde em
  limites: devolve, em geral, **uma peça por página** (30 peças a mais, daí
  a precisão de 54 %), e seis peças longas (termo de referência, edital,
  ata, recurso, dois contratos) não alcançam metade das páginas numa única
  peça. O **tipo** de 60,0 % tem três leituras: 7 das 14 divergências são um
  nome mais específico do tipo certo ("PARECER JURÍDICO" por PARECER,
  "NFS-E" por NOTA FISCAL, "TERMO ADITIVO" por TERMO), que a comparação
  exata não aceita; 4 são peças que o gabarito deixa sem tipo e o modelo
  nomeou ("PLANILHA", "EMAIL", "ATA DE REUNIÃO"); 3 são peças com tipo claro
  (TERMO) que o modelo devolveu sem tipo.
- **Nenhum dos dois é "melhor"** nesta tabela: um acerta onde o outro erra.

## Perfis do modelo local

O projeto escolhe um de dois perfis pela placa de vídeo. O mesmo acervo de demonstração, com saída estruturada:

| Perfil | F1 | Peças (41) | Tempo |
|---|---|---|---|
| Mais rápido (`qwen3.5:4b`) | 87,5 % | 39 | 2 min 23 s |
| Melhor qualidade (`ornith-1.5:9b`) | 100 % | 41 | 5 min 38 s |

As janelas têm 8 páginas com sobreposição de 2: entre as combinações medidas, a sobreposição de 1 foi mais rápida, mas fatiou mais peças.

## Modelos de nuvem (30/12/2026)

Mesmo acervo e mesmo gabarito, janelas de 16 páginas com sobreposição de 2 (6 janelas). Todos os modelos cobriram 72 de 72 páginas.

Em todas as colunas, 10 é o melhor resultado e 0 é o pior. O motivo de cada nota está abaixo dela.

| Modelo | Nota final | Qualidade | Velocidade | Custo | Confiabilidade | Privacidade |
|---|---|---|---|---|---|---|
| Gemini 3.1 Flash-Lite | **8,1** | **8,6** 41 de 41 peças; tipo 66%, data 85%, autor 80% | **7,4** 12 min (estimativa) | **10** grátis | **10** nenhuma falha | **2** o provedor pode usar os textos |
| Nemotron 3 Ultra | **8,0** | **8,9** 41 de 41 peças; tipo 61%, data 100%, autor 90% | **7,0** 13 min (estimativa) | **10** grátis | **8,6** 2 falhas em 14 pedidos, refeitos com êxito | **2** o provedor pode usar os textos |
| Ornith 35B, Colab A100 | **7,8** | **8,7** 41 de 41 peças; tipo 51%, data 100%, autor 95% | **5,5** 21 min (estimativa) | **7,1** 3,3 unidades | **10** nenhuma falha | **7** máquina temporária na sua conta |
| Ornith 9B, Colab A100 | **7,8** | **7,8** 40 de 41 peças; tipo 43%, data 80%, autor 78% | **6,8** 14 min | **8,0** 2,2 unidades | **10** nenhuma falha | **7** máquina temporária na sua conta |
| Gemini 3.5 Flash-Lite | **7,7** | **8,6** 41 de 41 peças; tipo 68%, data 81%, autor 83% | **7,4** 12 min (estimativa) | **10** grátis | **7,1** 5 falhas em 17 pedidos, refeitos com êxito | **2** o provedor pode usar os textos |
| Muse 30B, Colab A100 | **7,7** | **8,6** 41 de 41 peças; tipo 66%, data 88%, autor 82% | **5,3** 22 min | **6,9** 3,5 unidades | **10** nenhuma falha | **7** máquina temporária na sua conta |
| Ornith 9B, Colab L4 | **7,0** | **7,8** 40 de 41 peças; tipo 43%, data 80%, autor 78% | **2,8** 49 min | **8,0** 2,2 unidades | **10** nenhuma falha | **7** máquina temporária na sua conta |
| Muse 30B, Colab L4 | **6,9** | **8,6** 41 de 41 peças; tipo 66%, data 88%, autor 82% | **1,4** 76 min | **7,0** 3,5 unidades | **10** nenhuma falha | **7** máquina temporária na sua conta |
| Qwen 4B, PC com placa de 6 GB | **6,5** | **6,7** 34 de 41 peças; tipo 47%, data 65%, autor 56% | **0** 123 min | **10** grátis | **10** nenhuma falha | **10** nada sai do PC |
| GLM 5.3, OpenRouter | **6,0** | **8,4** 41 de 41 peças; tipo 52%, data 87%, autor 86% | **0** 4 dias: só 50 pedidos grátis por dia | **10** grátis | **3,5** 22 falhas em 34 pedidos, refeitos com êxito | **4** passa por duas empresas, que declaram não treinar com os textos |

- **Nota final**: média das outras cinco: qualidade vale 45%, velocidade 20%, custo 15%, confiabilidade 10% e privacidade 10%.
- **Qualidade**: quanto o índice acertou no acervo de demonstração, conferido contra um gabarito de 41 peças. 10 é tudo certo. O tipo só conta quando é idêntico ao do gabarito: "parecer jurídico" no lugar de "parecer" vale como erro. Diferença de até meio ponto é empate.
- **Velocidade**: tempo para classificar pouco mais de 2 mil páginas, com o preparo da máquina. 10 é até 5 minutos; 0 é 2 horas ou mais.
- **Custo**: 10 não gasta nada. No Colab, a nota cai conforme as unidades de computação gastas nessas páginas.
- **Confiabilidade**: 10 quer dizer nenhuma falha; quanto menor a nota, mais pedidos o serviço recusou na primeira tentativa. O programa refaz o pedido sozinho, e nenhuma página se perdeu.
- **Privacidade**: 10 é nada sair do computador; 7 é o texto ir a uma máquina temporária da sua própria conta; 4 é passar por empresas que declaram não treinar com ele; 2 é o provedor poder usar os textos para melhorar os produtos dele.

As fórmulas: qualidade = 10 × (0,4 × F1 + 0,2 × tipo + 0,2 × data + 0,2 × autor); velocidade em escala logarítmica entre 5 e 120 min; custo = 10 − 2 × unidades por mil páginas; confiabilidade = 10 × pedidos atendidos ÷ pedidos enviados.

O que ter em mente:

- O acervo tem 41 peças, então uma peça vale cerca de 2,4 pontos de F1. Notas de qualidade de 8,6 a 8,9 são empate.
- As velocidades do Gemini e do Nemotron são projeções (cerca de 12 e 13 min) a partir do demo e dos limites de pedidos, não uma rodada desse tamanho. As do Colab e os 123 min do Qwen 4B vêm de rodadas completas de pouco mais de 2 mil páginas: na A100, 14 min para o Ornith 9B e 22 para o Muse; na L4, 49 e 76 min. Os 21 min do Ornith 35B são projetados a partir de uma parte da rodada.
- O Ornith 9B local não teve o tempo medido nesta rodada. A G4 nunca esteve disponível no Colab, então não tem medição. O Kaggle também ainda não: ele não deixa uma conta recém-criada rodar cadernos. Falta confirmar, lá, a leitura completa e se o Muse 30B e o Ornith 35B cabem. O Ornith 35B não cabe na L4.
- Para documentos sigilosos, a escolha é o modelo local, ou o Colab se as regras do seu trabalho permitirem.
- O GLM 5.3 gratuito foi medido em 31/12/2026, em duas rodadas do demo (qualidade 8,3 e 8,4). O servidor gratuito estava cheio em 22 dos 34 pedidos; o programa espera e refaz, e essas recusas não gastaram a cota do dia. O demo levou 1 min 44 s e 2 min 55 s.


## O que isto não diz

- **Acervo sintético.** Foi escrito para ter cabeçalhos limpos, texto
  digital legível e uma só digitalização de boa qualidade. Um acervo de verdade
  tem carimbos, páginas tortas, OCR ruim e tipos fora do vocabulário; o
  acerto lá é menor, e não se sabe quanto.
- **Uma máquina, um modelo, uma rodada.** Outro modelo, outro tamanho de
  trecho ou outra placa dão números diferentes; o modelo local pode variar
  com a versão do Ollama ou do modelo.
- **A comparação de tipo é estrita de propósito.** Aceitar "PARECER
  JURÍDICO" como PARECER subiria o número do modelo para 80 %, mas
  esconderia que o índice sai com dois nomes para o mesmo tipo.
- **O classificador não foi ajustado para o acervo.**

## Como repetir

```
python tools/index_folder.py demo/acervo <pasta> --engine rules
python tools/measure_accuracy.py <pasta> demo/gabarito.csv --output-md acerto.md

python tools/index_folder.py demo/acervo <pasta2> --engine local --model qwen3.5:9b
python tools/measure_accuracy.py <pasta2> demo/gabarito.csv --output-md acerto2.md
```

O CI faz a primeira rodada a cada push e anexa `acerto.md` à execução; cobra
só a cobertura (100 %), não o acerto.
