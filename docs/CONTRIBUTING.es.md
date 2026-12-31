*Lea esto en otros idiomas: [English](../CONTRIBUTING.md) (original) · [Português (Brasil)](CONTRIBUTING.pt-BR.md)*

# Contribuir a GClaude Indexer

Gracias por considerar una contribución. Este documento explica cómo preparar un entorno de desarrollo, ejecutar la suite de pruebas y las convenciones de las que depende el código. La documentación para quien usa el programa es el [README](README.es.md); la referencia técnica es [docs/TECHNICAL.es.md](TECHNICAL.es.md).

## Solo Windows

GClaude Indexer funciona **solo en Windows**. No es una laguna de portabilidad que corregir de paso: el código habla a propósito con interfaces específicas de Windows. PowerShell (instalador y lanzadores), WMI (sensores de hardware y de recursos), el registro de Windows (idioma de la interfaz) y Performance Counters (los gráficos de CPU y GPU). Las contribuciones que agreguen capas de abstracción multiplataforma sin una necesidad concreta están fuera del alcance; las que corrijan un defecto real en Windows, o extiendan una función específica de Windows, son muy bienvenidas.

## No necesita Claude Code

El nombre del proyecto menciona a Claude, pero **Claude Code es opcional**, tanto para usar el programa como para contribuir. La clasificación de las piezas la hace uno de los motores intercambiables (más un modo `automatic`, que elige entre los dos primeros según el hardware de la máquina):

- `rules`: determinista, no exige ninguna herramienta externa.
- `local`: usa un modelo de Ollama que corre localmente.
- los motores de nube (`colab`, `kaggle`, `gemini`, `openrouter_free`, `nvidia`): opcionales, apagados de fábrica, con la clave del propio usuario.

Los motores `rules` y `local` bastan para ejecutar el flujo completo y trabajar en casi todo este repositorio. El programa nunca llama a Claude Code: `gclaude_indexer/claude_package.py` solo arma el `.zip` de un Project de Claude. No hace falta tener Claude Code instalado para trabajar en nada de esto ni para ejecutar las pruebas.

## Preparar el entorno

1. Instale Python 3.14. El entorno **no** puede quedar en una carpeta sincronizada por Google Drive, OneDrive o similar: el bloqueo de archivos durante la sincronización rompe SQLite y los virtualenvs. La convención del proyecto es un venv en `%LOCALAPPDATA%\GClaudeIndexer\venv`.

   ```powershell
   py -3.14 -m venv "$env:LOCALAPPDATA\GClaudeIndexer\venv"
   ```

2. Instala las dependencias (`requirements-dev.txt` suma la suite de pruebas y los verificadores de código a lo que usa la aplicación, `requirements.txt`):
   ```powershell
   & "$env:LOCALAPPDATA\GClaudeIndexer\venv\Scripts\python.exe" -m pip install -r requirements-dev.txt
   ```

3. O ejecute el script de instalación, que crea el entorno e instala lo que usa la aplicación (solo `requirements.txt`; la suite de pruebas y los verificadores siguen pidiendo el paso 2) y además comprueba Tesseract y Ghostscript, descarga las bibliotecas de sensores y ofrece un acceso directo en el escritorio:

   ```powershell
   powershell -ExecutionPolicy Bypass -File install.ps1
   ```

## Verificar un cambio

Use el intérprete del venv, no el `python` que encuentra el `PATH`:

```powershell
$py = "$env:LOCALAPPDATA\GClaudeIndexer\venv\Scripts\python.exe"
& $py -m pip install -r requirements-dev.txt
& $py -m ruff check --no-cache .
& $py -B tools/index_folder.py demo/acervo "$env:TEMP\demo_indexado" --engine rules
& $py -B tools/measure_accuracy.py "$env:TEMP\demo_indexado" demo/gabarito.csv --require-coverage 1.0
```

Ruff debe pasar y todas las páginas de la colección de demostración deben estar cubiertas. GitHub Actions hace lo mismo en cada push. Un commit por cambio completo.

## Convenciones

### Todo texto de la interfaz pasa por i18n, en los tres idiomas

Toda cadena que una persona ve en la interfaz web tiene que ser una clave de traducción resuelta por `gclaude_indexer/i18n.py`, con entrada en las **tres** tablas de idioma: `pt`, `en`, `es`. Una clave presente en un solo idioma cae al valor por defecto en silencio y reintroduce una fuga de idioma, que ya fue una clase recurrente de defecto en este proyecto. Al agregar una cadena nueva, agréguela a los tres diccionarios en el mismo cambio. Una prueba comprueba que las tres tablas tienen las mismas claves y los mismos marcadores.

### La lógica devuelve claves ASCII estables; la plantilla traduce

La lógica de negocio (rutas, tareas en segundo plano, cálculo de estado) nunca devuelve texto de idioma ni identificadores acentuados. Devuelve una clave estable, ASCII, en minúsculas (por ejemplo `"done"`, `"scan"`, `"failed"`), con una sola función: identificar un estado. Esa clave se usa, sin cambios, como índice en `i18n.py` para el texto de la pantalla y como nombre de clase CSS cuando corresponde.

No deje que un solo valor sirva a la vez de texto mostrado, clase CSS y valor de comparación. Al agregar un estado nuevo, cree primero la clave ASCII y después las tres traducciones.

### Los renombres y traducciones son mecánicos

El código (identificadores, comentarios, docstrings, esquema de la base) está en inglés; esa migración está terminada. Si todavía encuentra un identificador en portugués, traducirlo es bienvenido; mantenga el cambio mecánico: mismo comportamiento, mismas pruebas (ajustadas solo donde afirman sobre el identificador renombrado). No mezcle una mejora de lógica en el mismo cambio. Mezclar refactorización con renombres masivos es como las regresiones se esconden en un diff que de otro modo sería revisable.

### Los comentarios dicen por qué, con números y fechas

Un comentario que explica una decisión no obvia dice qué se midió, dónde y cuándo ("flash attention duplicó el tiempo de lectura del prompt en la RX 6000 (12 GB) vía Vulkan, con la fecha"). Quien lea dos versiones después puede medir de nuevo en vez de adivinar si el motivo sigue valiendo.

### Sin red, salvo lo que se lista aquí

Ninguna llamada de red en tiempo de ejecución, salvo a `http://127.0.0.1:11434` (el Ollama local, siempre loopback, nunca configurable hacia un servidor remoto) y el servicio de búsqueda de LexML (en la pantalla, solo con la casilla marcada; en `buscar.bat`, también cuando ninguna norma del acervo cita el término), que envía solo el término escrito y nunca nada del acervo. Los motores de nube son la excepción deliberada: envían el texto de las páginas, solo por HTTPS, solo con la autorización marcada en el proyecto y la clave del usuario en la máquina, y `automatic` nunca los elige. La única otra excepción son las descargas de componentes bajo demanda (`gclaude_indexer/components.py`: LibreOffice, FFmpeg, whisper.cpp y sus modelos, idiomas del OCR): solo desde un manifiesto en `gclaude_indexer/manifests/` que fija la URL, el tamaño y el SHA-256 de cada archivo, por HTTPS (redirecciones incluidas), llevando el nombre del componente y nunca nada del acervo. Un componente nuevo entra en el manifiesto, nunca en una URL escrita en el código, y un documento que necesita un componente ausente se omite con el motivo, nunca se marca como fallido. La suite de pruebas reemplaza `components._open_url`, así que ninguna prueba toca la red. No agregue dependencias que necesiten red para funcionar. El prompt del clasificador, el vocabulario de las reglas y el lector del Planalto son perillas de comportamiento: cambiarlos exige una nueva medición contra `demo/gabarito.csv` y la actualización de `docs/QUALITY.md`.

### La documentación se lee como escrita por una persona

README, manual y documentos técnicos siguen la misma regla en los tres idiomas: ninguna raya ni semirraya como inciso, comillas rectas, tres puntos en vez del carácter de puntos suspensivos, ningún vocabulario inflado, ningún "no es X, es Y".

## Generar el instalador de Windows

El instalador es un script de Inno Setup, `installer/GClaudeIndexer.iss`, generado por `installer/build.ps1` con Inno Setup 6 (`ISCC.exe`, buscado en `Program Files` o en `%LOCALAPPDATA%\Programs`). Lee la versión de `SYSTEM_VERSION` en `gclaude_indexer/web/app.py` y escribe `dist/GClaude-Indexer-Setup-<versión>.exe`. El paquete lleva el código, la documentación e `install.ps1`; al instalar ejecuta `install.ps1` con los componentes que la persona marcó. Lo que el instalador incluye y lo que descarga en el momento:

- **Python 3.14.** Las versiones fijadas en `requirements.lock` se resuelven para esta línea (en la 3.15 una de ellas aún no tiene archivo listo), así que `install.ps1` busca la 3.14 y, cuando la máquina no la tiene, descarga la 3.14.11 oficial para el usuario actual (versión exacta, checksum comprobado), sin administrador y sin tocar ningún otro Python.
- **Tesseract OCR y Ghostscript.** Descargados de las URLs oficiales de release, versión fijada y hash comprobado. El instalador de Ghostscript no corre sin interacción (`requireAdministrator`, y `/S` dejó de silenciarlo en la 10.01.0), así que `install.ps1` desempaqueta el contenido en vez de ejecutarlo. Los datos de idioma del OCR (`por`, `eng`, `spa`, `osd`, cada uno con SHA-256 fijado) van a `%LOCALAPPDATA%\GClaudeIndexer\tessdata` cuando la carpeta de Tesseract exige administrador.
- **Las bibliotecas de sensores.** `LibreHardwareMonitorLib.dll`, `HidSharp.dll` y las cinco DLL de compatibilidad de .NET que necesitan (el layout exacto está en `gclaude_indexer/install_diagnostics.py`), copiadas a `%LOCALAPPDATA%\GClaudeIndexer\lib\`. El controlador opcional PawnIO, para temperatura y consumo de la CPU en procesadores recientes, es un componente aparte que pide administrador.
- **Ollama y el modelo** siguen siendo una descarga opcional y separada: solo el modelo pesa varios gigabytes, y la persona tiene que poder rechazarlo sin rechazar el resto. El instalador también escribe las variables de entorno del usuario que el servidor de Ollama necesita (`OLLAMA_*` y `LLAMA_ARG_CACHE_RAM`; vea `docs/TECHNICAL.es.md`, "Uso diario") y respeta un valor que la persona haya definido a mano.
- **Accesos directos.** El acceso directo del escritorio ejecuta `Indexer.vbs` (sin ventana de consola) con el sensor de CPU: Windows pide administrador al abrir, solo para el lector de sensores.

Instalar una versión nueva sobre una antigua cierra el servidor que esté corriendo; el desinstalador pregunta, elemento por elemento, qué programas compartidos quitar, y nunca toca los proyectos de la persona.

## Estilo de código

- Python 3.14, sin formateador externo obligatorio; siga el estilo del archivo alrededor.
- `from __future__ import annotations` al inicio de los módulos que ya lo usan (después del encabezado de licencia y del docstring del módulo).
- Todo `.py` en `gclaude_indexer/` lleva un encabezado corto de licencia al inicio (vea cualquier archivo existente para el texto exacto). Agréguelo también a los archivos nuevos.

## Licencia

Al contribuir, usted acepta que su contribución queda licenciada bajo la licencia MIT, la misma licencia que el resto del proyecto (vea `LICENSE`).
