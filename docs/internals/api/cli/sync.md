# Sync command internals

{mod}`vcspull.cli.sync` implements {ref}`vcspull sync <cli-sync>` — planning,
filtering, sequential and parallel worker orchestration, and result emission,
backed by {mod}`vcspull._internal.sync`, {mod}`vcspull._internal.sync_process`,
and {mod}`vcspull._internal.worktree_sync`.

```{eval-rst}
.. automodule:: vcspull.cli.sync
   :members:
   :show-inheritance:
   :undoc-members:
```

## Progress indicator internals

```{eval-rst}
.. automodule:: vcspull.cli._progress
   :members:
   :show-inheritance:
   :undoc-members:
```

## Output formatter internals

```{eval-rst}
.. automodule:: vcspull.cli._output
   :members:
   :show-inheritance:
   :undoc-members:
```
