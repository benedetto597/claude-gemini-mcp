# Diseño: claude-gemini-mcp — Claude arquitecto, Gemini obrero

Fecha: 2026-11-30 · Estado: borrador para aprobación

## 1. Intención (el porqué)

El usuario tiene Claude (plan con cuota) y Google AI Pro. Quiere que trabajen juntas para:

1. **Ahorrar cuota de Claude**: el trabajo pesado (leer código, escribir código, iterar sobre errores) lo hace Gemini.
2. **Aprovechar AI Pro**: Gemini como obrero de implementación.
3. **Mantener la calidad bajo control de Claude**: Claude piensa, decide, define criterios de aceptación y es el único que aprueba.

Regla de oro: **la salida cruda de Gemini nunca entra completa al contexto de Claude.** Claude recibe reportes compactos y abre detalle solo cuando lo pide.

## 2. Investigación previa (resumen)

No existe un proyecto open source que cubra los tres requisitos (Claude arquitecto + Gemini obrero + loop con criterios de aceptación):

| Proyecto | Aporta | Por qué no se reutiliza directamente |
|---|---|---|
| VKirill/antigravity-for-claude-code | Reparto de roles correcto (Claude PM, `agy` programa), contratos por tarea | Archivado (2026-06-23), TS/Bun, depende de tmux (no nativo en Windows) |
| shinpr/Galley | Loop con ACs con ID, veredictos, presupuesto de reintentos | No soporta Gemini; Go |
| creator-hian/gemini-claude-loop | Ciclo plan→impl→review→fix | Roles invertidos (Gemini revisa) |
| jamubc/gemini-mcp-tool, centminmod/gemini-cli-mcp-server | Puente MCP→Gemini | Solo consulta; sin obrero ni loop |

Se construye desde cero tomando ideas de antigravity-for-claude-code (roles, contrato de tarea) y Galley (ACs con ID, veredictos, presupuesto).

**Contexto del backend:** desde 2026-06-18 Gemini CLI dejó de servir cuentas personales/AI Pro; el camino oficial es **Antigravity CLI (`agy`)**, que soporta AI Pro y tiene modo headless (`agy -p`).

## 3. Objetivos, no-objetivos, anti-objetivos

**Objetivos**
- Servidor MCP local (stdio) que Claude Code usa para delegar implementación a Gemini vía `agy`.
- Tareas con especificación + criterios de aceptación (AC) con ID.
- Loop híbrido: interno automático (Gemini ↔ checks) + externo con revisión de Claude.
- Trabajo aislado en una rama/worktree git; nada toca la rama del usuario sin aprobación.
- Skill de Claude Code que enseña a Claude el flujo de arquitecto.

**No-objetivos (v1)**
- Usar la API de Gemini con API key (solo `agy` con la sesión AI Pro).
- Varios obreros en paralelo.
- Interfaz gráfica.
- Directorios que no sean repos git.

**Anti-objetivos (sería un fracaso aunque "funcione")**
- Que el contexto de Claude se llene con transcripciones de Gemini.
- Que Gemini se apruebe a sí mismo (solo Claude aprueba; solo los checks deterministas cuentan como "pasó").
- Que Gemini modifique la rama de trabajo del usuario o los archivos protegidos.
- Loops infinitos o sin presupuesto.
- Credenciales en código, logs o commits.

## 4. Restricciones

- Windows 11, Python 3.13 (stack del usuario), git disponible. Node 18 instalado (no se necesita: `agy` es binario).
- Solo herramientas gratuitas; Gemini corre con la licencia AI Pro existente.
- `agy` debe estar instalado y con sesión iniciada **por el usuario** (login interactivo, una vez).
- Paso del prompt a `agy` por archivo/stdin, no por argumento (límite de ~32k chars de la línea de comandos en Windows).

## 5. Enfoques considerados

| Enfoque | Trade-off | Decisión |
|---|---|---|
| A. MCP, loop dirigido por Claude | Revisión rigurosa cada vuelta; Claude gasta tokens en cada iteración | Parte del elegido |
| B. Loop autónomo en el servidor | Máximo ahorro; nadie juzga calidad entre vueltas | Parte del elegido |
| C. Skill que llama `agy` por Bash | Simple, pero la salida de Gemini cae en el contexto de Claude; sin estado ni ACs | Descartado |
| **Híbrido A+B** | Loop interno automático contra checks deterministas + loop externo de revisión de Claude | **Elegido por el usuario** |

## 6. Diseño

### 6.1 Componentes

```
claude-gemini-mcp/
├─ src/claude_gemini_mcp/
│  ├─ server.py        # FastMCP: definición de tools
│  ├─ models.py        # Pydantic: Task, AcceptanceCriterion, Report...
│  ├─ store.py         # Persistencia SQLite
│  ├─ git_ops.py       # worktree, commits, diff stats, merge
│  ├─ worker.py        # Invocación de agy (subprocess) + parseo de salida
│  ├─ checks.py        # Ejecución de ACs tipo command
│  ├─ loop.py          # Loop interno + transición de estados
│  ├─ report.py        # Construcción de reportes compactos (con truncado)
│  └─ config.py        # Carga de config.toml
├─ prompts/worker.md   # Plantilla del prompt para Gemini (editable)
├─ skills/gemini-architect/SKILL.md   # Skill para Claude Code
├─ tests/              # pytest con un agy falso
└─ config.example.toml
```

Stack: Python 3.13, SDK oficial `mcp` (FastMCP), Pydantic v2, SQLite (stdlib), pytest. Instalación en venv con `pip install -e .`; registro con `claude mcp add gemini-worker -s user -- <venv>\Scripts\python.exe -m claude_gemini_mcp`.

### 6.2 Estado y aislamiento

- Directorio de datos: `~/.claude-gemini-mcp/` (`state.db`, `runs/<task_id>/`, `worktrees/<repo>/<task_id>/`).
- Al crear una tarea: el repo destino debe ser git; se crea `git worktree add <datos>/worktrees/<repo>/<task_id> -b gemini/<task_id> <base>` donde `<base>` es el HEAD actual. El árbol de trabajo del usuario no se toca y puede seguir trabajando.
- **Preparación del entorno** (tras crear el worktree, antes de Gemini):
  1. `copy_untracked`: lista opcional de rutas sin seguimiento a copiar desde el repo principal (p. ej. `.env`); por defecto vacía.
  2. `seed_files`: archivos `{ruta: contenido}` que aporta Claude (típicamente tests de aceptación). Se escriben en el worktree, se commitean como `architect: acceptance tests` y se añaden automáticamente a `protected_paths`. Así no hay que tocar la rama del usuario.
  3. `setup_command`: comando opcional (p. ej. `python -m venv .venv && .venv/Scripts/pip install -e .[dev]`), ejecutado una vez. Si falla, la tarea queda en `setup_error` y no se gasta cuota de Gemini.
- Cada iteración de Gemini termina con un commit en `gemini/<task_id>` (mensaje `gemini: iter N`), para poder hacer diff por iteración.
- Transcripciones completas de `agy` se guardan en `runs/<task_id>/iter-N.log`; nunca se devuelven salvo petición explícita (`get_log`).

### 6.3 Modelo de tarea

```
Task: id, repo_path, base_ref, branch, worktree_path, title, spec (markdown),
      acceptance_criteria[], context_files[], protected_paths[],
      max_inner_iterations (def. 3), max_outer_rounds (def. 3),
      status, outer_round, history[]
AcceptanceCriterion: id ("AC-1"), description, type: "command" | "review",
      command? (str), timeout_s (def. 300), status: pending|pass|fail
```

Estados: `created → running → checks_passed | checks_failed | agent_error → (revise → running) | approved → merged | kept | discarded`, más `rejected`.

### 6.4 Tools MCP

| Tool | Quién la usa | Qué hace | Respuesta |
|---|---|---|---|
| `create_task(repo_path, title, spec, acceptance_criteria, context_files?, protected_paths?, seed_files?, copy_untracked?, setup_command?, max_inner_iterations?, max_outer_rounds?)` | Claude | Valida, crea worktree/rama, prepara entorno (6.2), persiste | `task_id`, rama, ruta, resultado del setup |
| `run_task(task_id, wait_seconds=540)` | Claude | Lanza el loop interno en segundo plano y espera hasta `wait_seconds` | Reporte compacto, o `status: running` si no terminó |
| `wait_task(task_id, wait_seconds=540)` | Claude | Sigue esperando un run en curso | Igual que `run_task` |
| `get_diff(task_id, path?, max_lines=200)` | Claude | Diff de la rama vs base, filtrable por archivo, truncado | Diff |
| `get_log(task_id, iteration, tail_lines=80)` | Claude | Cola de la transcripción de Gemini | Texto |
| `submit_review(task_id, verdict, ac_results, feedback)` | Claude | `verdict`: `approve` / `revise` / `reject`. `ac_results` marca pass/fail de los ACs `review`; `feedback` = lista `{ac_id?, comment}`. `revise` lanza la siguiente ronda (como `run_task`) | Reporte compacto o estado final |
| `finish_task(task_id, action)` | Claude | `merge` (squash merge en la rama base del repo, requiere árbol limpio), `keep` (deja la rama), `discard` (borra worktree y rama). Remueve el worktree en los tres casos | Resultado |
| `list_tasks(repo_path?)` | Claude | Lista tareas y estados | Tabla corta |

`run_task`/`wait_task` resuelven el límite de tiempo de llamadas MCP: si Gemini tarda más que `wait_seconds`, Claude vuelve a llamar `wait_task` (una llamada barata) en vez de quedar bloqueado.

**Ciclo de vida del run (v1):** el loop corre en un hilo dentro del proceso del servidor. Si el servidor muere (se cierra Claude Code), se mata el proceso `agy` hijo; al arrancar, toda tarea en `running` pasa a `interrupted`. `run_task` sobre una tarea `interrupted` reanuda desde el último commit del worktree (la iteración interrumpida cuenta como gastada). No hay proceso desacoplado en v1.

**Merge seguro (`finish_task(action="merge")`):**
1. Destino: la rama de `base_ref`. Se exige que el worktree principal del usuario esté en esa rama y limpio; si no, se responde `merge_blocked` con el motivo y no se toca nada.
2. Si la base avanzó, primero se hace `git merge <base>` dentro del worktree de la tarea. Si hay conflicto: se aborta, la tarea pasa a `conflict` y Claude puede pedir `revise` para que Gemini lo resuelva (los ACs vuelven a correr).
3. `git merge --squash gemini/<task_id>` en el repo principal + commit real con mensaje `<title> (gemini/<task_id>)` y cuerpo con los ACs; autor = el `user.name/email` del repo. Luego se borra worktree y rama.

**Shell de los ACs `command`:** configurable globalmente (`ac_shell`, por defecto Git Bash `bash -lc`, que es la sintaxis que Claude escribe de forma natural) y sobreescribible por AC (`shell: bash | powershell | cmd`). La ruta de `bash.exe` se detecta o se configura.

### 6.5 Loop interno (automático, sin Claude)

```
para i en 1..max_inner_iterations:
    prompt = plantilla(spec, ACs, feedback de Claude de la ronda, fallos de checks de la iteración previa)
    ejecutar agy -p en el worktree (timeout configurable, def. 20 min)
    si agy falla/timeout -> status agent_error, salir
    commit "gemini: iter i"
    si el diff toca protected_paths -> revertir esos archivos, registrar violación como fallo
    ejecutar ACs tipo command en el worktree
    si todos pasan -> status checks_passed, salir
status checks_failed (presupuesto interno agotado)
```

Al llegar a `checks_passed` o `checks_failed`, el loop se detiene y devuelve el reporte a Claude. Gemini nunca decide que terminó: solo los checks y Claude.

### 6.6 Loop externo (Claude)

1. Claude lee el reporte compacto.
2. Si hace falta, abre `get_diff` de archivos concretos (no del todo).
3. Juzga los ACs tipo `review` y llama `submit_review`:
   - `approve`: solo válido si todos los ACs `command` pasan y todos los `review` están en pass.
   - `revise`: feedback por AC → nueva ronda del loop interno (consume `outer_round`). Al agotar `max_outer_rounds`, el servidor responde `budget_exhausted` y Claude decide `reject` o pedir más rondas explícitamente (`max_outer_rounds` ampliable vía `submit_review`).
   - `reject`: cierra la tarea.
4. Tras `approve`, Claude llama `finish_task` (por defecto la skill propone `keep` y pregunta al usuario antes de `merge`).

### 6.7 Reporte compacto (contrato de ahorro de tokens)

Tope duro: **~3.000 caracteres** por respuesta (configurable). Contenido:

```
task T-0007 · ronda 2/3 · iter 2/3 · status: checks_failed
Archivos: src/api/users.py (+42 −3), tests/test_users.py (+60 −0)
ACs:
  AC-1 [command] PASS  pytest tests/test_users.py
  AC-2 [command] FAIL  ruff check src  → (últimas 15 líneas) ...
  AC-3 [review]  PENDING  "Errores devuelven 404 con JSON {detail}"
Resumen de Gemini (≤800 chars): ...
Avisos: tocó archivo protegido tests/fixtures/x.json (revertido)
```

Todo truncado lleva la marca `…[truncado, ver get_log/get_diff]`.

### 6.8 Prompt del obrero (`prompts/worker.md`)

Plantilla editable que incluye: rol ("eres el implementador; un arquitecto revisará"), spec, lista de ACs con ID, archivos de contexto sugeridos, rutas protegidas (no modificar), feedback de Claude por AC, salida de los checks fallidos (truncada), reglas (trabajar solo dentro del directorio actual, no hacer commits ni cambiar de rama, ejecutar los comandos de los ACs antes de terminar). Debe terminar con un bloque JSON:

```json
{"summary": "...", "ac_self_report": {"AC-1": "..."}, "open_questions": ["..."]}
```

Si el bloque no se puede parsear, se usa el final de la salida como resumen (truncado). La autoevaluación de Gemini es informativa; nunca marca un AC como pass.

### 6.9 Invocación de `agy`

- Ruta, modelo, modo de permisos y flags extra en `config.toml` (`agy_path`, `model`, `extra_args`, `timeout_s`).
- Prompt escrito a `runs/<task_id>/iter-N.prompt.md` y pasado a `agy -p` por stdin o referencia de archivo (lo que `agy` soporte; verificar con `agy --help`).
- Permisos: `agy` debe poder editar archivos y ejecutar comandos sin interacción. Opción preferida `--mode auto` (sandbox de terminal, Windows ≥ v1.4.4); alternativa configurable de auto-aprobación total. El worktree aislado limita el daño a ese directorio de código, pero **no** aísla el sistema: el README lo advierte.
- `cwd` = worktree; `shell=False`; variables de entorno heredadas (la sesión AI Pro la gestiona `agy`).

### 6.10 Skill `gemini-architect` (lado Claude)

Instala en `~/.claude/skills/gemini-architect/`. Indica a Claude:
- Cuándo delegar (implementación con criterios verificables) y cuándo no (cambios de 1–2 líneas: más barato hacerlo directo).
- Cómo escribir la spec (corta, precisa, con archivos relevantes) y ACs: preferir `command` (tests, linters, scripts) y usar `review` solo para lo no automatizable.
- Si Claude escribe los tests de aceptación, añadirlos a `protected_paths`; si los escribe Gemini, revisar esos tests en el diff antes de aprobar.
- Flujo: `create_task` → `run_task` → revisar reporte → `get_diff` selectivo → `submit_review` → `finish_task`.
- Nunca pedir `get_log` completo salvo `agent_error`.

### 6.11 Pruebas

- TDD con pytest. Un **agy falso** (script Python configurable por escenario: escribe archivos, falla N veces, imprime JSON válido/inválido, hace timeout) permite probar el loop sin gastar cuota.
- Repos git temporales en `tmp_path` para worktrees, commits, diff y merge.
- Test de humo manual con `agy` real sobre un repo de juguete (documentado en el README).

### 6.12 Seguridad

- Sin credenciales en el código: la autenticación es de `agy`.
- Los logs de transcripción quedan locales en `~/.claude-gemini-mcp/runs/` (fuera de los repos).
- Comandos de ACs y `setup_command` ejecutados vía shell solo porque los define Claude/usuario; nunca a partir de la salida de Gemini.

## 7. Decidido por el usuario

- Objetivo: ahorrar cuota de Claude + aprovechar AI Pro, trabajando juntos.
- Backend: Antigravity CLI (`agy`) con licencia AI Pro.
- Enfoque: híbrido A+B.

## 8. Decisiones mías (revisables)

- Python + FastMCP (stack del usuario) en vez de TypeScript.
- Estado central en `~/.claude-gemini-mcp/` en vez de `.orchestra/` dentro del repo (no ensucia el repo ni el `.gitignore`).
- Worktree aislado por tarea; merge solo con aprobación (por defecto `keep`).
- Presupuestos por defecto: 3 iteraciones internas × 3 rondas externas.
- Reporte con tope de ~3.000 caracteres.
- `run_task`/`wait_task` con espera acotada para no chocar con timeouts MCP.
- Preparación de worktree con `seed_files` + `copy_untracked` + `setup_command` (los tests de Claude entran por `seed_files` y quedan protegidos).
- Loop en hilo dentro del servidor; si muere, la tarea queda `interrupted` y se reanuda.
- Merge solo si tu árbol está limpio y en la rama base; conflictos se devuelven a Gemini, nunca se resuelven a ciegas.
- ACs ejecutados con Git Bash por defecto, configurable por AC.

## 9. Queda al constructor

- Flags exactos de `agy` (modo de permisos, paso del prompt por stdin/archivo, formato de salida) verificados con `agy --help` en la máquina.
- Esquema SQLite concreto y migraciones simples.
- Detalles de truncado y formato exacto del reporte dentro del tope.
- Manejo de cancelación de runs en curso (al menos matar el proceso al hacer `discard`).
