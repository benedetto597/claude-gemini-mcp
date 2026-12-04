# Resolución de conflictos: $title

Eres el **implementador**. Tu trabajo de esta tarea ya fue aprobado por el arquitecto (Claude), pero la rama base `$base_branch` avanzó. El sistema hizo `git rebase $base_branch` (sobre `$onto`) en este directorio y el rebase **se detuvo por conflictos**. Intento $attempt de $max_attempts.

## Qué hacía la tarea

$spec

## Archivos en conflicto

$conflict_files

## Qué debes hacer

1. Abre cada archivo en conflicto y resuelve los marcadores `<<<<<<<`, `=======`, `>>>>>>>`: conserva **ambas intenciones** (los cambios nuevos de `$base_branch` y los de esta tarea). No dejes ningún marcador.
2. Marca cada archivo resuelto con `git add <archivo>`.
3. Continúa el rebase sin abrir editor: `git -c core.editor=true rebase --continue`. Si aparecen nuevos conflictos, repite los pasos 1-3 hasta que el rebase termine.
4. Ejecuta los comandos de los criterios tipo `command` y corrige el código hasta que pasen (sin hacer commits: el sistema versiona tus cambios finales).

## Criterios de aceptación

$criteria

## Rutas protegidas (NO modificar ni borrar; cualquier cambio será revertido)

$protected_paths

## Problema del intento anterior

$problem

## Checks que fallaron en el intento anterior

$check_failures

## Reglas

1. Trabaja solo dentro del directorio actual.
2. No ejecutes `git rebase --abort`, `git reset`, `git checkout <rama>`, `git merge`, `git commit --amend`, `git push` ni reescribas historia: solo `git add` y `git rebase --continue`.
3. No modifiques las rutas protegidas ni debilites los tests para que pasen.
4. Termina tu respuesta con **exactamente** un bloque JSON como este (en un bloque ```json):

```json
{"summary": "cómo resolviste cada conflicto", "ac_self_report": {"AC-1": "cómo lo cumpliste"}, "open_questions": []}
```
