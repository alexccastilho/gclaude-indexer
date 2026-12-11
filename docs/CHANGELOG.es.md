# Registro de cambios

Todos los cambios relevantes de este proyecto están en este archivo. El formato sigue [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/), y el proyecto adopta el [Versionado Semántico](https://semver.org/lang/es/).

## [0.1.1] - 2026-12-11

### Corregido

- Los mensajes de error de archivos que no se pudieron leer ahora aparecen en el idioma de la interfaz, incluso los grabados por ejecuciones anteriores.
- La ayuda del comando de búsqueda, `buscar.bat` y los avisos de proyecto o conjunto no encontrado salen en portugués, inglés o español, y ya no solo en portugués.

## [0.1.0] - 2026-12-10

Primera versión. Mientras la versión mayor sea cero, cualquier cosa puede cambiar de una versión a otra.

### Añadido

- Indexación de una carpeta de documentos, toda en la propia computadora: índice, cronología, instrucciones para un Proyecto de Claude y el texto completo en partes.
- Lectura de PDF, Office y OpenDocument, RTF, correos y buzones de Outlook, libros, imágenes, fotos HEIC, dibujos DXF y documentos firmados con el estándar ICP-Brasil; audio y video por transcripción local.
- OCR de las páginas escaneadas, con el idioma elegido para cada acervo.
- Dos motores de clasificación: reglas deterministas y un modelo local con Ollama, en dos perfiles.
- Actualización incremental del acervo, búsqueda en el texto completo, conjuntos de proyectos y una lista de proyectos que acompaña a Google Drive.
- Inicio de sesión con una sola cuenta; el servidor solo atiende a la propia computadora.
- Interfaz y manual en portugués, inglés y español.
- Instalador y desinstalador para Windows.
