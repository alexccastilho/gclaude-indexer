# Registro de mudanças

Todas as mudanças relevantes deste projeto estão neste arquivo. O formato segue o [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/), e o projeto adota o [Versionamento Semântico](https://semver.org/lang/pt-BR/).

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
