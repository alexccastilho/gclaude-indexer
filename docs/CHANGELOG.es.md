# Registro de cambios

Todos los cambios relevantes de este proyecto están en este archivo. El formato sigue [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/), y el proyecto adopta el [Versionado Semántico](https://semver.org/lang/es/).

## [0.2.0] - 2026-12-31

### Agregado

- **Motores de nube, opcionales y apagados de fábrica.** Google Colab (Ornith 9B, Muse 30B u Ornith 35B en A100, L4 o G4), Kaggle (experimental, todavía sin medición; los mismos modelos, unas 30 horas gratis por semana, solo para uso personal), Gemini con la clave gratuita de AI Studio, el GLM 5.3 gratuito de OpenRouter y Nemotron 3 Ultra con clave de NVIDIA. Sirven para acervos grandes y para computadoras sin tarjeta de video. El modo automático nunca los elige, y cada proyecto necesita su propia autorización.
- **Pantalla Nube**, con la guía paso a paso para conseguir cada clave, la prueba de la clave al guardarla y la tabla de notas.

### Cambiado

- **El modelo local se elige por la tarjeta de video**: `ornith-1.5:9b` con 8 GB o más, `qwen3.5:4b` en las demás. El formulario ya no ofrece otros modelos; un proyecto guardado con uno de ellos lo conserva.

## [0.1.4] - 2026-12-18

### Corregido

- **Las instrucciones para Claude dicen dónde están las piezas.** El `CLAUDE.md` y el `project_instructions.md` generados mandaban buscar las piezas en `index.md`, que solo lista los grupos; ahora apuntan al `index-<grupo>.md` de cada grupo.
- **La regla del archivo original declara su excepción.** En un documento grande leído en partes, los valores y las fechas pueden venir del texto de la parte, con el aviso "texto extraído, no verificado"; las tablas, solo verificadas en el original. Para recibir los textos nuevos, genere los informes de nuevo y pegue el `project_instructions.md` en el Project.

## [0.1.3] - 2026-12-15

### Agregado

- El registro lista, en cada escaneo, los archivos ignorados, con el motivo y la ruta completa (hasta 500 por motivo).
- La etapa de escaneo de la pantalla Ejecución muestra cuántos archivos se ignoraron por cada motivo.

### Corregido

- Instalador: en una cuenta de Windows con espacios en el nombre, las etapas que necesitan administrador fallaban sin ejecutarse. El lector de sensores de la CPU nunca se instalaba, ni lo demás que dependía de esas etapas (el idioma del OCR en `Program Files` y la instalación alternativa de Ghostscript). Instalar esta versión encima lo resuelve.
- Sin el lector de sensores, la pantalla Ejecución dice que no está instalado, en vez de pedir un clic que no lo resolvería.
- El resumen del escaneo cuenta como ignorados los archivos ignorados por escaneos anteriores, y ya no como sin cambios.

## [0.1.2] - 2026-12-14

### Corregido

- Los archivos de Word, PowerPoint y Visio en formato antiguo (`.doc`, `.ppt`, `.vsd`) firmados como `.p7m` ahora se leen, si LibreOffice está instalado. Un `.p7m` ya ignorado por una versión anterior solo vuelve cuando el archivo cambia.
- Un archivo de instrucciones cuyo bloque generado perdió la marca de fin se copia a `.bak` antes de volver a escribirse, y eliminar el proyecto deja ese archivo como está.
- Un modelo local ya descargado no cuenta más como falta de espacio en disco.
- Cuando la detección de idioma de los archivos escaneados se abandona, el registro del proyecto dice cuántos archivos quedaron sin ella.
- Una limpieza que falló porque un archivo estaba en uso se termina después, en vez de dejar elementos antiguos en la importación.
- Cuando el traslado de la carpeta del proyecto falla a mitad de camino, el registro lista los elementos que quedaron en los dos lugares.
- Una carpeta de proyecto movida o no disponible ya no se vuelve a crear solo con el archivo de bloqueo.
- Un proyecto ya no queda marcado como ocupado cuando una operación no logra empezar.
- "N. A.", con espacio, se lee como "no disponible", y las normas sin fecha ya no se unen cuando sus resúmenes son diferentes.
- Instalador: la instalación silenciosa de Ghostscript espera a que el instalador termine.
- Desinstalador: solo quita las configuraciones de Ollama que todavía tienen el valor escrito por el instalador.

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
