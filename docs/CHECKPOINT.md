# Checkpoint: auditoría del servidor (rama worktree-auditoria-mcp)

## Hecho
- División de `orchestrator.py` en `stages/`, solo movimiento de código.
- Carpeta de worktrees del repo: se borra con su última tarea. CI en `.github/workflows/ci.yml`, sin ejecutar todavía.
- Contratos: `test_lean_server.py`, `test_worktree_removal.py`, `test_login_shell.py`. Fallan en esta rama hasta unir T-0202 y T-0205.
- `gemini/T-0202` (servidor ligero) aprobada, sin unir. `gemini/T-0205` (borrado seguro y una sola carga del perfil de bash) revisada, sin unir.

## Pendiente
1. Permiso del dueño para unir T-0202 y T-0205 en esta rama; luego `main` y push.
2. Ajustes que van después de unirlas: quitar el respaldo FastMCP de `tests/mcp_client.py`, no escribir tras cerrar `serve`, ignorar `PS1`, README con `stages/`.
3. Borrar las seis carpetas que quedaron de tareas ya cerradas de otro repo (lista en el informe de la sesión).

## Siguiente paso exacto
Con el permiso: unir `gemini/T-0202` y `gemini/T-0205` en esta rama, aplicar los ajustes del punto 2 y correr la suite completa.
