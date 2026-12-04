---
name: gemini-architect
description: Usa esta skill cuando haya que implementar código con criterios verificables y convenga delegar el trabajo a Gemini para ahorrar cuota de Claude ("delega a Gemini", "usa gemini como obrero", "que Gemini lo implemente", features, bugfixes o refactors medianos con tests). Claude actúa como arquitecto (spec + criterios de aceptación + revisión) y Gemini (Antigravity CLI) como obrero, vía el MCP gemini-worker.
---

# Gemini architect

Tú (Claude) eres el **arquitecto**: piensas, decides, defines criterios y apruebas. Gemini es el **obrero**: escribe el código en una rama/worktree aislado. Herramientas del MCP `gemini-worker`.

**Objetivo: gastar poca cuota de Claude.** No leas lo que Gemini produce salvo lo necesario para juzgar.

## Cuándo delegar

- Sí: implementación de más de ~20 líneas, varios archivos, tareas con tests o comandos que verifiquen el resultado.
- No: cambios de 1–2 líneas, exploración/diagnóstico, decisiones de diseño (eso lo haces tú). Hazlo directo.

## 1. Diseña (tú)

- Lee solo lo necesario del repo para escribir una **spec corta y precisa**: qué cambiar, dónde (archivos), firmas/contratos, restricciones, qué NO tocar.
- Define **criterios de aceptación** con ID (`AC-1`, `AC-2`…):
  - Prefiere `type: "command"`: tests, linters, scripts. Pasa si sale con código 0. Sintaxis Git Bash por defecto (`shell` por AC: `bash|powershell|cmd`).
  - Usa `type: "review"` solo para lo no automatizable (legibilidad, diseño, UX). Esos los juzgas tú.
- Tests de aceptación: si los escribes tú, pásalos en `seed_files` (`{ruta: contenido}`); quedan **protegidos** y Gemini no puede alterarlos. Si dejas que Gemini escriba los tests, revisa esos archivos en el diff antes de aprobar.
- `protected_paths`: archivos, directorios (`tests` protege todo `tests/…`) o globs (`tests/*.py`). Gemini no puede modificarlos; si lo intenta, se revierte y aparece en Avisos.
- Entorno: `setup_command` (p. ej. `python -m venv .venv && .venv/Scripts/pip install -e .[dev]`) y `copy_untracked` (p. ej. `[".env"]`; nunca se commitean). Los comandos de los ACs corren en la raíz del worktree.
- `link_dirs`: enlaza directorios pesados no trackeados del repo base (p. ej. `["node_modules"]`) sin copiarlos (`None` usa `config.toml`; `[]` lo desactiva). Ojo: escribir en un enlace modifica el repo base (no usar para cachés mutables ni combinar con `npm install`/`pip install` en `setup_command`), y una `.venv` editable (`pip install -e`) importará el código del repo base y no el del worktree.

## 2. Ejecuta

1. `create_task(repo_path, title, spec, acceptance_criteria, context_files?, protected_paths?, seed_files?, copy_untracked?, setup_command?, max_inner_iterations?, max_outer_rounds?, model?, fallback_model?, link_dirs?)` → `T-000N`. Si responde `setup_error`, corrige el comando y crea otra tarea (descarta la anterior con `finish_task(discard)`).
2. `run_task(task_id)` → reporte compacto. Si dice `running`, llama `wait_task(task_id)`.

### Varias tareas en paralelo (`wait_any` / `wait_all`)

Si el trabajo se divide en tareas **independientes** (archivos distintos, sin depender una del resultado de otra):
1. `create_task` para cada una.
2. `run_task(id, wait_seconds=0)` para cada una → devuelve `running` al instante; todas corren a la vez.
3. `wait_any([ids pendientes])` → reporte compacto de la(s) que terminó + estado del resto. Revísala (`get_diff`, `submit_review`, `finish_task`) y vuelve a llamar `wait_any` **solo con las que siguen pendientes** (devuelve el reporte de toda tarea ya terminada que le pases).
4. `wait_all(ids)` si prefieres revisar todas juntas: con timeout devuelve `k/n terminadas` y solo líneas de estado; al terminar todas, una línea por tarea + cada reporte.
- `agent_error (timeout)` en la línea de estado = timeout de `agy` → `retry_task`.
- Haz `merge` de una en una: si la rama base avanzó, `merge` hace rebase y Gemini resuelve los conflictos (hasta 2 intentos); si aun así queda en `conflict`, decide (ver §4).
- Cancelar una (`finish_task(discard)`) mata solo sus procesos; las demás siguen.
- No paralelices tareas que tocan los mismos archivos: crea la segunda después de mergear la primera.

### Reanudar tareas (`retry_task` vs `create_task`)

Usa `retry_task(task_id, extra_instructions?, reset_budget?, wait_seconds?)` en lugar de `create_task` cuando quieras continuar la misma tarea sin perder el worktree ni los commits existentes en `gemini/T-000N`:
- **Cuándo SÍ usar `retry_task`**: timeout de `agy` (`agent_error`), caída transitoria de red o de cuota, sesión cerrada o tarea `interrupted` (o `running` cuyo proceso dueño ya murió), o `checks_failed` con trabajo parcial útil que conviene continuar.
- **Cuándo NO usar `retry_task`**:
  - Spec equivocada o enfoque incorrecto → descarta/cierra y usa `create_task`.
  - Hay que dar feedback de revisión sobre el resultado de la ronda → usa `submit_review(verdict="revise")`.
  - `setup_error` → corrige el `setup_command` y usa `create_task`.
  - `agy` sin instalar o sin sesión iniciada → soluciónalo antes (no reintentes a ciegas).
- **Parámetros y seguridad**:
  - `extra_instructions`: añade indicaciones extra al feedback existente (sin borrarlo), junto con una nota automática de reanudación (una sola vez) para que Gemini revise y continúe el trabajo parcial sin empezar de cero.
  - `reset_budget=True`: si se agotaron las iteraciones internas de la ronda actual, concede un nuevo presupuesto completo de `max_inner_iterations` en la misma ronda (sin consumir rondas externas ni sobrescribir números/logs de iteración).
  - **Bloqueo por PID**: `retry_task` comprueba que la tarea no siga corriendo en esta ni en otra sesión activa de Claude Code (PID vivo) y la reclama de forma atómica en SQLite antes de relanzar.

### Elección de modelo (`model` / `fallback_model`)

- **Por defecto, no pases nada**: si no hay razón para cambiarlo, omite `model` y `fallback_model` (se usará `config.toml` o el predeterminado de `agy`).
- **Modelo rápido** (`model="<modelo-rapido>"`): cambios mecánicos, bien especificados y fáciles de verificar.
- **Modelo potente** (`model="<modelo-potente>"`): lógica compleja, muchos archivos, concurrencia, refactors delicados o tareas donde los ACs `review` tienen mucho peso.
- **Rápido + fallback potente** (`model="<modelo-rapido>"`, `fallback_model="<modelo-potente>"`): cuando hay buenos ACs `command` y la dificultad es incierta. `fallback_model` entra en la iteración 3+ si las iteraciones 1 y 2 de la misma ronda fallan ACs `command` (requiere `max_inner_iterations >= 3`; cada nueva ronda tras `revise` vuelve al modelo normal).
- **Cuándo NO salta el fallback**: nunca por ACs `review` ni por `agent_error` (ni iteraciones interrumpidas).
- **No inventes IDs de modelo**: consulta los IDs válidos con `agy models` antes de pasar `model` o `fallback_model`.

## 3. Revisa (barato)

El reporte trae: archivos tocados (+/−), artefactos multimedia (ruta relativa, tamaño, dimensiones y ruta absoluta en el worktree), estado por AC (con cola del error si falló), resumen y preguntas de Gemini, avisos (archivos protegidos revertidos, errores).

- `checks_passed`: abre `get_diff(task_id, path)` **solo** de los archivos clave para juzgar los ACs `review`. Si el reporte acotó artefactos (`+N más`), llama `list_artifacts(task_id)` para obtener la lista completa con rutas absolutas. No pidas el diff completo de archivos triviales.
- `checks_failed`: decide si el feedback de los checks basta (revise sin comentario largo) o si hace falta orientar a Gemini (comentario concreto por AC).
- `agent_error`: mira `get_log(task_id, round, iteration, tail_lines=40)`. Si es `agy no encontrado`/sin sesión, avisa al usuario (debe instalar `agy` e iniciar sesión antes de reintentar). Si fue timeout o error transitorio y el trabajo parcial sirve, reanuda con `retry_task(task_id, extra_instructions?, reset_budget?)` en lugar de crear una tarea nueva.

`submit_review(task_id, verdict, ac_results?, feedback?)`:
- `approve`: solo si todos los ACs están en pass (marca los `review` con `ac_results={"AC-3": "pass"}`).
- `revise`: `feedback=[{"ac_id": "AC-2", "comment": "…"}]` concreto y accionable → nueva ronda automática. Si responde `budget_exhausted`, decide `reject` o `revise` con `extra_rounds=1` (pregúntale al usuario si ya van 3+ rondas).
- `reject`: el enfoque no sirve; replantea la spec.

## 4. Cierra

`finish_task(task_id, action)`:
- **Pregunta al usuario antes de `merge`** (squash en su rama base; exige su árbol limpio y en esa rama).
- Si la rama base avanzó, `merge` hace `git rebase` en el worktree y re-ejecuta los ACs `command` antes del squash. Ante conflictos lanza sola una ronda de Gemini para resolverlos (máx. 2 intentos; nunca toca rutas protegidas ni `seed_files`). `auto_resolve_conflicts=False` desactiva esa ronda (útil si el conflicto es de diseño y prefieres decidirlo tú).
- Respuesta `merged` con nota "resueltos por Gemini": revisa el resultado en el commit de tu rama base si el conflicto era delicado.
- `merge_blocked`: dile al usuario qué limpiar o qué rama activar (o, si la rama base avanzó durante la integración, repite `merge`).
- `checks_failed` tras un rebase limpio: la integración rompió ACs; `submit_review(revise)` con feedback y luego approve + merge.
- `conflict` (rebase abortado, worktree intacto; el reporte lista archivos y motivo): elige con el usuario → `submit_review(revise, feedback=cómo combinar)` para que Gemini integre la rama base, `keep` para resolverlo a mano en la rama, o `discard`.
- `keep`: deja la rama `gemini/T-000N` para revisión manual. `discard`: borra todo.

## Tareas multimedia

Elige la herramienta según si el trabajo es creativo o determinista:

| Necesidad | Enfoque |
|---|---|
| Crear o reinterpretar imágenes desde una descripción | Capacidades nativas de `agy` (si la versión/cuenta las soporta) |
| Recortar, redimensionar, convertir, mezclar, concatenar, normalizar (imagen, video, audio) | `ffmpeg` / Python (`Pillow`, `pydub`): determinista y reproducible |
| Imagen generada con formato/tamaño exacto | Híbrido: generar con `agy` y posprocesar con script (`Pillow`/`ffmpeg`) |

- **No asumas capacidades nativas**: dependen de la versión y cuenta de `agy`. Compruébalo antes con una tarea corta de prueba. Para **video y audio**, el camino fiable es siempre `ffmpeg` / Python. No uses servicios de pago ni API keys externas.
- **Entorno y dependencias**:
  - Instala paquetes Python en una `.venv` ignorada por git mediante `setup_command` (p. ej. `python -m venv .venv && .venv/Scripts/pip install pillow pydub "audioop-lts; python_version>='3.13'"`). `pydub` requiere `ffmpeg` en `PATH` y, en Python 3.13+, `audioop-lts`.
  - Comprueba que `ffmpeg` y `ffprobe` estén disponibles antes de delegar (`command -v ffmpeg && command -v ffprobe`).
  - No commitees archivos intermedios (borra temporales o ignóralos). Recuerda que **los archivos ignorados por git no aparecen en el reporte ni en `list_artifacts`, ni se integran al hacer `merge`**, y ten cuidado con versionar binarios muy grandes en git.
- **ACs `command` (sintaxis Git Bash, exit != 0 si falla)**:
  - Imagen (existencia, formato y resolución con Pillow):
    ```bash
    .venv/Scripts/python -c "from PIL import Image; im = Image.open('assets/hero.png'); assert im.format == 'PNG' and im.size == (1200, 630), (im.format, im.size)"
    ```
  - Video (existencia, códec, resolución y duración mínima con `ffprobe`):
    ```bash
    ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,width,height:format=duration -of default=nw=1 assets/demo.mp4 | awk -F'=' '{sub(/\r$/,""); v[$1]=$2} END{exit !(v["codec_name"]=="h264" && v["width"]==1280 && v["height"]==720 && v["duration"]+0>=3.0)}'
    ```
  - Audio (existencia, stream de audio, códec y duración mínima con `ffprobe`):
    ```bash
    ffprobe -v error -select_streams a:0 -show_entries stream=codec_type,codec_name:format=duration -of default=nw=1 assets/intro.mp3 | awk -F'=' '{sub(/\r$/,""); v[$1]=$2} END{exit !(v["codec_type"]=="audio" && v["codec_name"]=="mp3" && v["duration"]+0>=2.0)}'
    ```
- **ACs `review` (inspección por Claude)**:
  - Abre con `Read` la **ruta absoluta** del artefacto que viene en el reporte (o en `list_artifacts(task_id)`) para inspeccionar imágenes **antes** de `submit_review(approve)`.
  - `Read` **no reproduce video ni audio**: pide en la spec (o genera en la revisión) fotogramas o una hoja de contacto en PNG para video, y un espectrograma/forma de onda en PNG más salida de `ffprobe` para audio, y revisa esos PNG con `Read`. Escuchar el audio o ver el video reproducido queda para el usuario.
  - **Verifica siempre antes de `finish_task`**: al cerrar la tarea el worktree desaparece y `list_artifacts` deja de estar disponible.

## Reglas

- Una tarea = un objetivo coherente. Divide trabajos grandes en varias tareas: secuenciales si dependen entre sí o tocan los mismos archivos; en paralelo (`wait_seconds=0` + `wait_any`) si son independientes.
- Nunca copies la salida de Gemini al usuario completa; resume.
- Tú respondes por la calidad: si dudas, `revise`, no `approve`.
