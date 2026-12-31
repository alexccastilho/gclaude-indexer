# Registro de mudanças

Todas as mudanças relevantes deste projeto estão neste arquivo. O formato segue o [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/), e o projeto adota o [Versionamento Semântico](https://semver.org/lang/pt-BR/).

## [0.2.0] - 2026-12-31

### Adicionado

- **Motores de nuvem, opcionais e desligados de fábrica.** Google Colab (Ornith 9B, Muse 30B ou Ornith 35B em A100, L4 ou G4), Kaggle (experimental, ainda sem medição; os mesmos modelos, cerca de 30 horas grátis por semana, só para uso pessoal), Gemini com a chave gratuita do AI Studio, o GLM 5.3 gratuito do OpenRouter e Nemotron 3 Ultra com chave da NVIDIA. Servem para acervos grandes e para computadores sem placa de vídeo. O modo automático nunca os escolhe, e cada projeto precisa da sua própria autorização.
- **Tela Nuvem**, com o guia passo a passo para conseguir cada chave, o teste da chave ao salvar e a tabela de notas.

### Alterado

- **O modelo local é escolhido pela placa de vídeo**: `ornith-1.5:9b` com 8 GB ou mais, `qwen3.5:4b` nas demais. O formulário não oferece mais outros modelos; um projeto salvo com um deles continua com ele.

## [0.1.4] - 2026-12-18

### Corrigido

- **As instruções para o Claude dizem onde as peças estão.** O `CLAUDE.md` e o `project_instructions.md` gerados mandavam procurar as peças em `index.md`, que só lista os grupos; agora apontam para o `index-<grupo>.md` de cada grupo.
- **A regra do arquivo original declara a sua exceção.** Em documento grande lido em partes, valores e datas podem vir do texto da parte, com o aviso "texto extraído, não conferido"; tabela, só conferida no original. Para receber os textos novos, gere os relatórios de novo e cole o `project_instructions.md` no Project.

## [0.1.3] - 2026-12-15

### Adicionado

- O log lista, em toda varredura, os arquivos ignorados, com o motivo e o caminho completo (até 500 por motivo).
- A etapa "Varredura" da tela Execução mostra quantos arquivos foram ignorados por motivo.

### Corrigido

- Instalador: numa conta do Windows com espaços no nome, as etapas que precisam de administrador falhavam sem rodar. O leitor de sensores da CPU nunca era instalado, nem o que mais dependia dessas etapas (o idioma do OCR em `Program Files` e a instalação alternativa do Ghostscript). Instalar esta versão por cima resolve.
- Sem o leitor de sensores, a tela Execução diz que ele não está instalado, em vez de pedir um clique que não resolveria.
- O resumo da varredura conta como ignorados os arquivos ignorados por varreduras anteriores, e não mais como sem mudança.

## [0.1.2] - 2026-12-14

### Corrigido

- Arquivos do Word, do PowerPoint e do Visio em formato antigo (`.doc`, `.ppt`, `.vsd`) assinados como `.p7m` agora são lidos, se o LibreOffice estiver instalado. Um `.p7m` já ignorado por uma versão anterior só volta quando o arquivo muda.
- Um arquivo de instruções cujo bloco gerado perdeu a marca de fim é copiado para `.bak` antes de ser regravado, e excluir o projeto deixa esse arquivo como está.
- Um modelo local já baixado não conta mais como falta de espaço em disco.
- Quando a detecção de idioma dos arquivos digitalizados desiste, o log do projeto diz quantos arquivos ficaram sem ela.
- Uma limpeza que falhou porque um arquivo estava em uso é concluída depois, em vez de deixar itens antigos na importação.
- Quando a mudança da pasta do projeto falha no meio, o log lista os itens que ficaram nos dois lugares.
- Uma pasta de projeto movida ou fora do ar não é mais recriada só com o arquivo de bloqueio.
- Um projeto não fica mais marcado como ocupado quando uma operação não consegue começar.
- "N. A.", com espaço, é lido como "não disponível", e normas sem data não são mais unidas quando as ementas são diferentes.
- Instalador: a instalação silenciosa do Ghostscript espera o instalador terminar.
- Desinstalador: só remove as configurações do Ollama que ainda têm o valor gravado pelo instalador.

## [0.1.1] - 2026-12-11

### Corrigido

- As mensagens de erro de arquivos que não puderam ser lidos agora aparecem no idioma da interface, inclusive as gravadas por execuções anteriores.
- A ajuda do comando de busca, o `buscar.bat` e os avisos de projeto ou conjunto não encontrado saem em português, inglês ou espanhol, e não mais só em português.

## [0.1.0] - 2026-12-10

Primeira versão. Enquanto a versão maior for zero, qualquer coisa pode mudar de uma versão para outra.

### Adicionado

- Indexação de uma pasta de documentos, toda no próprio computador: índice, cronologia, instruções para um Projeto do Claude e o texto inteiro em partes.
- Leitura de PDF, Office e OpenDocument, RTF, e-mails e caixas do Outlook, livros, imagens, fotos HEIC, desenhos DXF e documentos assinados no padrão ICP-Brasil; áudio e vídeo por transcrição local.
- OCR das páginas digitalizadas, com o idioma escolhido para cada acervo.
- Dois motores de classificação: regras determinísticas e um modelo local pelo Ollama, em dois perfis.
- Atualização incremental do acervo, busca no texto inteiro, conjuntos de projetos e lista de projetos que acompanha o Google Drive.
- Login de conta única; o servidor só atende o próprio computador.
- Interface e manual em português, inglês e espanhol.
- Instalador e desinstalador para Windows.
