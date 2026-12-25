# Checkpoint: auditoría del servidor (rama worktree-auditoria-mcp)

## Hecho
- División de `orchestrator.py` en `stages/`, solo movimiento de código.
- Carpeta de worktrees del repo: se borra con su última tarea. CI en `.github/workflows/ci.yml`, sin ejecutar todavía.
- Contratos: `test_lean_server.py`, `test_worktree_removal.py`, `test_login_shell.py`. Fallan en esta rama hasta unir T-0202 y T-0205.
- `gemini/T-0202` (servidor ligero) aprobada, sin unir. `gemini/T-0205` (borrado seguro y una sola carga del perfil de bash) revisada, sin unir.

## Pendiente
1. Permiso del dueño para unir T-0202 y T-0205 en esta rama; luego `main` y push.
2. Ajustes que van después de unirlas (parche `gemini-worker-ajustes-tras-unir.patch` en la carpeta de notas de la sesión): quitar el respaldo FastMCP de `tests/mcp_client.py`, no escribir tras cerrar `serve`, ignorar `PS1`, README con `stages/`.
3. Borrar las seis carpetas que quedaron de tareas ya cerradas de otro repo (lista en el informe de la sesión).

## Comprobado
Esta rama + T-0202 + T-0205 + el parche, en un clon: 300 pruebas pasan, y el servidor responde a Claude Code real con un estado temporal.

## Siguiente paso exacto
Con el permiso: unir `gemini/T-0202` y `gemini/T-0205` en esta rama, `git apply` del parche, push de la rama y PR para que corra la CI. Con la CI en verde, unir a `main`, actualizar la carpeta principal y borrar este archivo.
