# claude-gemini-mcp

Servidor MCP local para que **Claude Code sea el arquitecto** (piensa, decide, define criterios de aceptación y aprueba) y **Gemini sea el obrero** (implementa) mediante **Antigravity CLI (`agy`)** con tu licencia Google AI Pro. Objetivo: ahorrar cuota de Claude sin perder control de calidad.

```
Claude ──create_task(spec + ACs)──► servidor ──► worktree aislado (rama gemini/T-000N)
                                       │
                                       ├─ loop interno (sin Claude): agy -p → commit → checks (ACs command) → reintento
                                       │
Claude ◄──── reporte compacto (≤3.000 chars) ◄┘
Claude ──submit_review(approve | revise + feedback | reject)──► nueva ronda o cierre
Claude ──finish_task(merge | keep | discard)
```

## Por qué existe

Se investigaron proyectos open source (nov-2026). Ninguno cubría a la vez Claude-arquitecto + Gemini-obrero + loop con criterios de aceptación:

- [VKirill/antigravity-for-claude-code](https://github.com/VKirill/antigravity-for-claude-code): roles correctos, pero archivado (jun-2026) y dependiente de tmux.
- [shinpr/Galley](https://dev.to/shinpr/a-second-pair-of-eyes-for-claude-code-building-galley-a-local-runner-that-checks-the-work-before-9ie): loop con ACs con ID y veredictos, sin Gemini.

Este proyecto toma la división de roles del primero y el loop con ACs del segundo. Diseño completo: [docs/superpowers/specs/2026-11-30-claude-gemini-orchestra-design.md](docs/superpowers/specs/2026-11-30-claude-gemini-orchestra-design.md).

## Requisitos

- Windows 11 (también funciona en Linux/macOS), Python ≥ 3.11, git ≥ 2.30, Git Bash (para ACs con sintaxis bash).
- **Antigravity CLI (`agy`) instalado y con sesión iniciada** con tu cuenta AI Pro. Desde 2026-06-18 Gemini CLI dejó de servir cuentas personales/AI Pro; `agy` es el reemplazo oficial.

## Instalación

```powershell
.\scripts\install.ps1
```

Crea `.venv`, instala el paquete, copia la skill `gemini-architect` a `~/.claude/skills/` y una config de ejemplo a `~/.claude-gemini-mcp/config.toml`. Después registra el MCP (el script imprime la ruta exacta):

```powershell
claude mcp add gemini-worker -s user -- "C:\ruta\a\claude-gemini-mcp\.venv\Scripts\python.exe" -m claude_gemini_mcp
```

Reinicia Claude Code y pide, por ejemplo: *"delega a Gemini: añade paginación al endpoint /users con tests"*.

## Herramientas MCP

| Tool | Uso |
|---|---|
| `create_task` | Crea la tarea: spec, ACs (`command`/`review`), `seed_files` (tests protegidos), `copy_untracked`, `setup_command`, `model`, `fallback_model`, `link_dirs` (enlaza dirs pesados sin copiar) |
| `run_task` / `wait_task` | Ejecuta el loop interno y espera (devuelve `running` si tarda más de `wait_seconds`) |
| `retry_task` | Reanuda una tarea interrumpida o fallida en su worktree y rama `gemini/T-000N` sin perder commits previos (`extra_instructions`, `reset_budget`) |
| `get_diff` / `get_log` | Detalle bajo demanda (diff por archivo o directorio —los binarios multimedia se resumen en 1 línea—, cola del log de Gemini) |
| `list_artifacts` | Lista completa de artefactos multimedia (imagen, video, audio) con tamaño, dimensiones y ruta absoluta en el worktree |
| `submit_review` | `approve` / `revise` (feedback por AC → nueva ronda) / `reject` |
| `finish_task` | `merge` (squash en tu rama base), `keep`, `discard` |
| `list_tasks` | Estado, modelos y resumen de métricas de las tareas |

## Reanudar tareas (`retry_task`)

`retry_task(task_id, extra_instructions?, reset_budget?, wait_seconds?)` continúa una tarea existente reutilizando su worktree y rama `gemini/T-000N` (conservando commits, `outer_round`, historial y logs previos sin sobrescribir números de iteración).

- **Cuándo usar `retry_task` en lugar de `create_task`:** cuando una ejecución se corta por timeout de `agy`, caída transitoria de red o cuota, cierre de sesión (`interrupted` o `running` con proceso dueño muerto), o tras `checks_failed` cuando hay trabajo parcial útil que conviene aprovechar.
- **Cuándo NO usar `retry_task`:**
  - Spec equivocada o cambio de enfoque → crea una nueva tarea con `create_task`.
  - Quieres dar feedback de revisión sobre el resultado de la ronda → usa `submit_review(verdict="revise")`.
  - Falló el entorno (`setup_error`) → corrige el comando y usa `create_task`.
  - `agy` no está instalado o no tiene sesión iniciada → arregla el problema primero antes de reintentar.
- **`extra_instructions`:** texto opcional que se añade (sin borrar el feedback anterior) al prompt en `.cgm/prompt.md`; además se agrega una sola vez una nota fija indicando a Gemini que revise y continúe el trabajo parcial existente sin empezar de cero.
- **`reset_budget`:** por defecto `False`. Si la ronda actual agotó sus iteraciones internas, `reset_budget=True` otorga un presupuesto completo de `max_inner_iterations` adicionales en esa misma ronda (sin consumir `max_outer_rounds` y reiniciando la ventana de escalado de `fallback_model` respecto al nuevo punto de partida).
- **Bloqueo por PID y reclamación atómica:** antes de relanzar, `retry_task` verifica que la tarea no siga activa en la sesión actual ni en otra sesión de Claude Code cuyo PID dueño esté vivo, y realiza un `UPDATE` condicional atómico en SQLite para evitar que dos sesiones relancen la misma tarea a la vez.

## Recursos MCP

Además de las herramientas acotadas (`get_diff` y `get_log` mantienen sus límites de líneas y caracteres para no saturar el contexto), el servidor expone recursos de lectura completa:

| URI | MIME | Contenido |
|---|---|---|
| `cgm://config` | `application/toml` | Texto literal del archivo `config.toml` activo, leído del disco en cada consulta (si no existe, devuelve un comentario TOML indicándolo). **Aviso de seguridad:** este recurso devuelve el archivo tal cual, así que **no guardes secretos, tokens ni credenciales en `config.toml`**. |
| `cgm://tasks/{task_id}/log` | `text/plain` | Todos los logs `r<R>-i<I>.log` de la tarea en orden numérico, sin truncar, separados por encabezados `===== ronda R · iter I =====`. Funciona también con tareas cerradas. |
| `cgm://tasks/{task_id}/diff` | `text/plain` | Diff completo sin truncar desde la base neta (`work_base`/`base_commit`, o el `merge-base` con la rama base si ya se integró) hasta `HEAD`, sin cambios ajenos de la rama base. Los binarios multimedia (salvo `.svg`) se resumen como `[binario multimedia] <ruta> (añadido\|modificado\|eliminado, <antes> → <después>)` sin volcar su contenido. Antes de eliminar el worktree en `finish_task` (`merge`, `keep` o `discard`), se guarda una instantánea en `runs/<task_id>/final.diff` (en `merge`, antes de `merge_base_into`), que el recurso sirve automáticamente cuando la tarea ya está cerrada. |
| `cgm://tasks/{task_id}/artifacts` | `text/plain` | Lista completa sin truncar de artefactos multimedia añadidos o modificados en la tarea (mismo formato que `list_artifacts`: ruta relativa, tamaño, dimensiones `WxH` si se conocen y ruta absoluta en el worktree). Disponible mientras exista el worktree; los archivos ignorados por git no se commitean ni se listan. |

## Flujo multimedia (ejemplo breve)

Para tareas que generen o transformen imágenes, video o audio (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `.svg`, `.mp4`, `.webm`, `.mp3`, `.wav`, `.ogg`):

1. **Crea la tarea** con `setup_command` (p. ej. `.venv` con `pillow`) y ACs `command` que validen formato/resolución/duración (`Pillow` o `ffprobe`), más un AC `review` para la inspección visual.
2. **Revisa el reporte compacto**: incluye la sección `Artefactos multimedia:` con tamaño, dimensiones y ruta absoluta (o llama `list_artifacts(task_id)` si se acotó). `get_diff` nunca vuelca binarios multimedia salvo `.svg`.
3. **Inspecciona antes de cerrar**: Claude abre las imágenes directamente con `Read` usando su ruta absoluta (para video/audio revisa hojas de contacto o espectrogramas en PNG). Después aprueba con `submit_review(approve)` y cierra con `finish_task(merge)`.

## Métricas

Cada iteración (`IterationRecord`) y cada tarea (`Task.metrics`) persisten métricas de ejecución en el estado SQLite:

- **Por iteración (`IterationRecord`):**
  - `started_at` / `finished_at`: marcas temporales ISO-8601 en UTC (inicio antes de lanzar `agy` y fin tras los checks o el fallo del agente).
  - `duration_s`: duración de la iteración medida con reloj monotónico (segundos, redondeado a 3 decimales).
  - `files_changed_count`, `lines_added`, `lines_deleted`: cambios introducidos por esa iteración respecto a su commit previo (tras revertir archivos protegidos). Los archivos binarios cuentan como 1 archivo con `+0 −0`. Las iteraciones fallidas (`agent_ok=False`) también registran su duración y los cambios del commit incompleto. En una iteración que resuelve un conflicto de merge con la rama base, su propio registro sí contabiliza los cambios traídos al integrar la rama base.
- **Por tarea (`Task.metrics`):**
  - `started_at`: inicio de la primera iteración registrada.
  - `finished_at`: fin de la última iteración registrada.
  - `duration_s`: **tiempo de trabajo efectivo**, calculado como la suma de `duration_s` de todas las iteraciones (no incluye el tiempo de espera de revisión entre rondas).
  - `iterations_used`: número total de iteraciones registradas en `history`.
  - `rounds_used`: número de rondas distintas presentes en `history`.
  - `files_changed_count`, `lines_added`, `lines_deleted`: **diff neto acumulado** de la tarea desde la base neta (`work_base`/`base_commit`, o el `merge-base` con la rama base si ya se integró para excluir cambios ajenos) hasta `HEAD` (no la suma de las iteraciones individuales).

El reporte compacto incluye siempre una línea final de métricas (`Métricas: <n> iter · <n> rondas · <dur>s · <n> archivos (+A −D)`, o `Métricas: sin iteraciones`) respetando `report_max_chars`, y `list_tasks` muestra una versión resumida por tarea.

## Configuración (`~/.claude-gemini-mcp/config.toml`)

Ver [config.example.toml](config.example.toml). Claves: `agy_path`, `agy_args` (placeholders `{prompt_file}`, `{model}`), `model` (por defecto si la tarea no indica otro), `agy_timeout_s`, `ac_shell`, `bash_path`, `report_max_chars`, `prompt_template`, `link_dirs`. Variables de entorno: `CGM_DATA_DIR`, `CGM_CONFIG`.

El prompt completo para Gemini se escribe en `<worktree>/.cgm/prompt.md` y `agy` recibe una instrucción corta que apunta a ese archivo (evita el límite de longitud de línea de comandos de Windows). Plantilla editable: [src/claude_gemini_mcp/prompts/worker.md](src/claude_gemini_mcp/prompts/worker.md).

**Timeouts de Claude Code:** `run_task` espera hasta 540 s por defecto. Si tu Claude Code corta antes las llamadas MCP, baja `wait_seconds` o sube `MCP_TOOL_TIMEOUT`.

### Elección de modelo

En cada iteración se resuelve el modelo con esta prioridad:

1. `fallback_model` de la tarea (si se activa en la ronda actual)
2. `model` de la tarea
3. `model` en `config.toml`
4. Modelo predeterminado de `agy`

`fallback_model` se activa a partir de la iteración 3 de una ronda (`i >= 3`, y se mantiene en la 4+) si las iteraciones 1 y 2 de esa misma ronda terminaron bien en el agente (`agent_ok=True`) pero fallaron criterios `command`. Las iteraciones interrumpidas o con `agent_error` no cuentan como fallo de AC, y cada ronda nueva tras `revise` vuelve al modelo normal. Para que `fallback_model` pueda entrar hace falta `max_inner_iterations >= 3` (si es menor, `create_task` devuelve un aviso). Consulta los IDs disponibles con `agy models`.

## Garantías

- Tu rama y tu árbol de trabajo no se tocan hasta `finish_task(merge)`, que exige árbol limpio y estar en la rama base.
- Solo los checks deterministas marcan ACs `command` como pass; solo Claude aprueba.
- Archivos protegidos (y `seed_files`) modificados por Gemini se revierten y se reportan.
- `copy_untracked` (p. ej. `.env`) y lo que cree `setup_command` nunca se commitean.
- Presupuestos: 3 iteraciones internas × 3 rondas por defecto.
- Varias sesiones de Claude Code pueden compartir el estado: cada tarea en curso registra el PID de su sesión, y las demás no la interrumpen ni la relanzan. Los IDs se reservan de forma atómica.
- En Windows, `agy` y los checks corren dentro de un Job Object: si el servidor muere (aunque sea forzado), sus procesos hijos mueren con él.

## Seguridad

`agy` ejecuta comandos en tu máquina con tus permisos. El worktree aísla el **código**, no el **sistema**. Usa el modo de permisos de `agy` más restrictivo que te funcione (p. ej. `--mode auto` con sandbox, vía `agy_args`). Las transcripciones quedan locales en `~/.claude-gemini-mcp/runs/`.

**`link_dirs`:** los directorios enlazados (junction en Windows, symlink en Linux/macOS) apuntan directamente al directorio real del repo base; al cerrar la tarea solo se elimina el enlace, nunca el original. Sin embargo, cualquier escritura que haga el agente o `setup_command` dentro de un enlace **modifica el directorio real del repo base**: no uses `link_dirs` para cachés mutables ni lo combines con `npm install` o `pip install` en `setup_command`. Además, si enlazas una `.venv` con instalación editable (`pip install -e .`), Python importará el código del repo base y no el del worktree.

## Desarrollo

```powershell
.\.venv\Scripts\python -m pytest -q
```

Las pruebas usan un `agy` falso ([tests/fake_agy.py](tests/fake_agy.py)); no gastan cuota.

## Estado verificado

- Suite automatizada con `agy` simulado: verde (incluye una prueba sobre el transporte stdio real).
- Prueba real (2026-11-30, Windows 11, `agy` 1.5.20, cuenta AI Pro, flags por defecto): tarea *fizzbuzz* con un test de aceptación sembrado y un AC de revisión. Gemini implementó en 1 iteración (~110 s), AC-1 pasó, reporte de 460 caracteres, `approve` + `merge` produjo un único commit squash en `main` y limpió worktree y rama.
- Con `agy` 1.5.20 los argumentos por defecto (`-p "<instrucción>"`) bastan: en modo print `agy` edita archivos y ejecuta comandos sin pedir confirmación. Para más aislamiento puedes añadir `"--sandbox"` a `agy_args`.
