# Sync process supervision

:::{warning}
Be careful with these! Internal APIs are **not** covered by version policies. They can break or be removed between minor versions!

If you need an internal API stabilized please [file an issue](https://github.com/vcs-python/vcspull/issues).
:::

{mod}`vcspull._internal.sync_process` supervises per-repository CLI mutations in
owned POSIX process groups and inspects retained recovery records after timeouts
or interrupts.

```{eval-rst}
.. automodule:: vcspull._internal.sync_process
   :members:
   :show-inheritance:
   :undoc-members:
```
