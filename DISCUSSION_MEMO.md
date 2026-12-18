# Discussion memo

## Workspace tool execution

**Discussed:** 2026-12-17

- Resolve a user's workspace on the server from the authenticated identity. The
  client does not choose or disclose a host filesystem path.
- Start with narrowly scoped file tools (list, read, write, and edit) that use
  workspace-relative paths. Do not execute shell commands, scripts, notebooks,
  builds, or tests in this first phase.
- Enforce workspace boundaries, including traversal and symlink/junction
  handling; apply file-size and output limits and test cross-user isolation.
- Revisit containers or another execution sandbox if arbitrary code execution
  is introduced, or if stronger containment is needed for hostile file inputs.
- Keep executable tools disabled until the boundary and tests are in place.

This memo records the agreed direction for a later design and implementation
discussion; it does not mean workspace tools are enabled.
