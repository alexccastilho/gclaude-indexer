**Léalo en su idioma:** Español, usted está aquí · **[Português (Brasil)](QUALITY.pt-BR.md)** · **[English](QUALITY.md)**

# Calidad del índice: acierto medido contra una clave de respuestas

Este documento publica el acierto del índice que produce GClaude Indexer,
medido contra una clave de respuestas revisada a mano, y dice qué significa y
qué no significa cada número. El cuadro de calidad de la pantalla "Resultado" resume la
**autoconfianza** que declara el motor; el número de aquí es otro: **si la
pieza está bien**.

Se actualiza a mano cuando cambia el clasificador.

## Qué se midió

- **Colección:** `demo/acervo`, enteramente ficticia: 72 páginas, 41 piezas,
  7 archivos (dos volúmenes encuadernados de un expediente en PDF, un
  contrato, un memorando en Word, una planilla, un oficio escaneado en PNG y
  un correo). Trece tipos del vocabulario del motor de reglas y siete piezas
  sin tipo.
- **Clave:** `demo/gabarito.csv`: pieza, tipo, fecha y autor de cada página.
- **Máquina:** escritorio con Radeon RX 6000 (12 GB), Ollama 0.40.13 vía
  Vulkan con flash attention apagada, Windows 11.
- **Comando:** `tools/index_folder.py` seguido de `tools/measure_accuracy.py`
  (la cuenta está en `gclaude_indexer/answer_key.py`).

## Resultado

| Motor | Páginas cubiertas | Piezas (clave / índice) | Precisión | Exhaustividad | F1 | Tipo | Fecha | Autor | Tiempo |
|---|---|---|---|---|---|---|---|---|---|
| Reglas | 72/72 (100 %) | 41 / 42 | 85,7 % | 87,8 % | 86,7 % | 94,4 % | 50,0 % | 19,4 % | 4 s |
| Local, `qwen3.5:9b` | 72/72 (100 %) | 41 / 65 | 53,8 % | 85,4 % | 66,0 % | 60,0 % | 88,6 % | 84,4 % | 4 min 12 s |

**Qué significa cada columna.** *Páginas cubiertas*: páginas de la clave que
están en alguna pieza del índice; ninguna página se perdió con ninguno de los
dos. *Pieza encontrada*: el índice tiene una pieza del mismo archivo con al
menos la mitad de las páginas en común (Jaccard ≥ 0,5); una pieza de tres
páginas devuelta como dos más una es un error de límite, no una ausencia.
*Precisión*: encontradas ÷ piezas del índice (baja cuando el motor fragmenta).
*Exhaustividad*: encontradas ÷ piezas de la clave (baja cuando el motor
fusiona). *Tipo*, *fecha* y *autor* se miden solo entre las piezas
encontradas, para no cobrar dos veces el error de límite; fecha y autor solo
donde la clave los tiene. El tipo se compara en mayúsculas, sin acentos y de
forma exacta; el autor vale por el apellido o la sigla.

## Cómo leerlo

- **El motor de reglas acierta límites y tipos** porque la colección, como
  un expediente real, tiene la mayoría de las piezas con el tipo en el
  encabezado, y el vocabulario de las reglas cubre esos encabezados. Falla en
  **fecha** (18 de 36 piezas encontradas: toma la primera fecha del texto,
  muchas veces una fecha citada en el cuerpo, no la de la pieza) y casi no
  encuentra el **autor** (7 de 36: solo reconoce la firma después de
  marcadores como "Atenciosamente"). Seis "piezas de más" son páginas donde
  una palabra del vocabulario abre la línea en medio de otra pieza ("PORTARIA
  nº 55/2026" dentro del pliego).
- **El modelo local acierta fecha y autor** (31 de 35 y 27 de 32) y pierde
  en límites: devuelve, en general, **una pieza por página** (30 piezas de
  más, de ahí la precisión del 54 %), y seis piezas largas (términos de
  referencia, pliego, acta, recurso, dos contratos) no alcanzan la mitad de
  sus páginas en una sola pieza. El **tipo** del 60,0 % tiene tres lecturas:
  7 de las 14 divergencias son un nombre más específico del tipo correcto
  ("PARECER JURÍDICO" por PARECER, "NFS-E" por NOTA FISCAL, "TERMO ADITIVO"
  por TERMO), que la comparación exacta no acepta; 4 son piezas que la clave
  deja sin tipo y el modelo nombró ("PLANILHA", "EMAIL", "ATA DE REUNIÃO");
  3 son piezas con tipo claro (TERMO) que el modelo devolvió sin tipo.
- **Ninguno de los dos es "mejor"** en esta tabla: uno acierta donde el otro
  falla.

## Perfiles del modelo local

## Modelos de nube (30 de diciembre de 2026)

Mismo acervo y misma plantilla de respuestas, ventanas de 16 páginas con superposición de 2 (6 ventanas). Todos los modelos cubrieron 72 de 72 páginas.

En todas las columnas, 10 es el mejor resultado y 0 es el peor. El motivo de cada nota está debajo de ella.

| Modelo | Nota final | Calidad | Velocidad | Costo | Fiabilidad | Privacidad |
|---|---|---|---|---|---|---|
| Gemini 3.1 Flash-Lite | **8,1** | **8,6** 41 de 41 piezas; tipo 66%, fecha 85%, autor 80% | **7,4** 12 min (estimación) | **10** gratis | **10** ninguna falla | **2** el proveedor puede usar los textos |
| Nemotron 3 Ultra | **8,0** | **8,9** 41 de 41 piezas; tipo 61%, fecha 100%, autor 90% | **7,0** 13 min (estimación) | **10** gratis | **8,6** 2 fallas en 14 solicitudes, repetidas con éxito | **2** el proveedor puede usar los textos |
| Ornith 35B, Colab A100 | **7,8** | **8,7** 41 de 41 piezas; tipo 51%, fecha 100%, autor 95% | **5,5** 21 min (estimación) | **7,1** 3,3 unidades | **10** ninguna falla | **7** máquina temporal en su cuenta |
| Ornith 9B, Colab A100 | **7,8** | **7,8** 40 de 41 piezas; tipo 43%, fecha 80%, autor 78% | **6,8** 14 min | **8,0** 2,2 unidades | **10** ninguna falla | **7** máquina temporal en su cuenta |
| Gemini 3.5 Flash-Lite | **7,7** | **8,6** 41 de 41 piezas; tipo 68%, fecha 81%, autor 83% | **7,4** 12 min (estimación) | **10** gratis | **7,1** 5 fallas en 17 solicitudes, repetidas con éxito | **2** el proveedor puede usar los textos |
| Muse 30B, Colab A100 | **7,7** | **8,6** 41 de 41 piezas; tipo 66%, fecha 88%, autor 82% | **5,3** 22 min | **6,9** 3,5 unidades | **10** ninguna falla | **7** máquina temporal en su cuenta |
| Ornith 9B, Colab L4 | **7,0** | **7,8** 40 de 41 piezas; tipo 43%, fecha 80%, autor 78% | **2,8** 49 min | **8,0** 2,2 unidades | **10** ninguna falla | **7** máquina temporal en su cuenta |
| Muse 30B, Colab L4 | **6,9** | **8,6** 41 de 41 piezas; tipo 66%, fecha 88%, autor 82% | **1,4** 76 min | **7,0** 3,5 unidades | **10** ninguna falla | **7** máquina temporal en su cuenta |
| Qwen 4B, PC con tarjeta de 6 GB | **6,5** | **6,7** 34 de 41 piezas; tipo 47%, fecha 65%, autor 56% | **0** 123 min | **10** gratis | **10** ninguna falla | **10** nada sale de la PC |
| GLM 5.3, OpenRouter | **6,0** | **8,4** 41 de 41 piezas; tipo 52%, fecha 87%, autor 86% | **0** 4 días: solo 50 solicitudes gratis por día | **10** gratis | **3,5** 22 fallas en 34 solicitudes, repetidas con éxito | **4** pasa por dos empresas, que declaran no entrenar con los textos |

- **Nota final**: promedio de las otras cinco: la calidad vale 45%, la velocidad 20%, el costo 15%, la fiabilidad 10% y la privacidad 10%.
- **Calidad**: cuánto acertó el índice en el acervo de demostración, comparado con una plantilla de 41 piezas. 10 es todo correcto. El tipo solo cuenta cuando es idéntico al de la plantilla: "dictamen jurídico" en lugar de "dictamen" vale como error. Una diferencia de hasta medio punto es un empate.
- **Velocidad**: tiempo para clasificar poco más de 2 mil páginas, con la preparación de la máquina. 10 es hasta 5 minutos; 0 es 2 horas o más.
- **Costo**: 10 no gasta nada. En Colab, la nota baja según las unidades de cómputo gastadas en esas páginas.
- **Fiabilidad**: 10 quiere decir ninguna falla; cuanto menor la nota, más solicitudes rechazó el servicio en el primer intento. El programa repite la solicitud solo, y ninguna página se perdió.
- **Privacidad**: 10 es que nada salga de la computadora; 7 es que el texto vaya a una máquina temporal de su propia cuenta; 4 es que pase por empresas que declaran no entrenar con él; 2 es que el proveedor pueda usar los textos para mejorar sus productos.

Las fórmulas: calidad = 10 × (0,4 × F1 + 0,2 × tipo + 0,2 × fecha + 0,2 × autor); velocidad en escala logarítmica entre 5 y 120 min; costo = 10 − 2 × unidades por mil páginas; fiabilidad = 10 × solicitudes atendidas ÷ solicitudes enviadas.

Qué tener en cuenta:

- El acervo tiene 41 piezas, así que una pieza vale unos 2,4 puntos de F1. Notas de calidad de 8,6 a 8,9 son un empate.
- Las velocidades de Gemini y Nemotron son proyecciones (unos 12 y 13 min) a partir del demo y de los límites de solicitudes, no una ejecución de ese tamaño. Las de Colab y los 123 min de Qwen 4B vienen de ejecuciones completas de poco más de 2 mil páginas: en la A100, 14 min para Ornith 9B y 22 para Muse; en la L4, 49 y 76 min. Los 21 min de Ornith 35B se proyectan a partir de una parte de la ejecución.
- El Ornith 9B local no tuvo el tiempo medido en esta ronda. La G4 nunca estuvo disponible en Colab, así que no tiene medición. Kaggle tampoco todavía: no deja que una cuenta recién creada ejecute cuadernos. Falta confirmar allí la lectura completa y si Muse 30B y Ornith 35B caben. Ornith 35B no cabe en la L4.
- Para documentos confidenciales, la elección es el modelo local, o Colab si las reglas de su trabajo lo permiten.
- El GLM 5.3 gratuito se midió el 31/12/2026, en dos rondas de la demostración (calidad 8,3 y 8,4). El servidor gratuito estaba lleno en 22 de las 34 solicitudes; el programa espera y repite, y esos rechazos no gastaron la cuota del día. La demostración tardó 1 min 44 s y 2 min 55 s.


El proyecto elige uno de dos perfiles según la tarjeta de video. La misma colección de demostración, con salida estructurada:

| Perfil | F1 | Piezas (41) | Tiempo |
|---|---|---|---|
| Más rápido (`qwen3.5:4b`) | 87,5 % | 39 | 2 min 23 s |
| Mejor calidad (`ornith-1.5:9b`) | 100 % | 41 | 5 min 38 s |

Las ventanas tienen 8 páginas con superposición de 2: entre las combinaciones medidas, la superposición de 1 fue más rápida, pero fragmentó más piezas.

## Qué no dice esto

- **Colección sintética.** Fue escrita con encabezados limpios, texto
  digital legible y un solo escaneo de buena calidad. Una colección de verdad
  tiene sellos, páginas torcidas, OCR malo y tipos fuera del vocabulario; el
  acierto allí es menor, y no se sabe cuánto.
- **Una máquina, un modelo, una corrida.** Otro modelo, otro tamaño de
  fragmento u otra tarjeta dan números distintos; el modelo local puede
  variar con la versión de Ollama o del modelo.
- **La comparación de tipo es estricta a propósito.** Aceptar "PARECER
  JURÍDICO" como PARECER subiría el número del modelo al 80 %, pero
  escondería que el índice sale con dos nombres para el mismo tipo.
- **El clasificador no se ajustó a la colección.**

## Cómo repetirlo

```
python tools/index_folder.py demo/acervo <carpeta> --engine rules
python tools/measure_accuracy.py <carpeta> demo/gabarito.csv --output-md acerto.md

python tools/index_folder.py demo/acervo <carpeta2> --engine local --model qwen3.5:9b
python tools/measure_accuracy.py <carpeta2> demo/gabarito.csv --output-md acerto2.md
```

El CI hace la primera corrida en cada push y adjunta `acerto.md` a la
ejecución; exige solo la cobertura (100 %), no el acierto.
