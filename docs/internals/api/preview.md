# Preview and destination rollup internals

:::{warning}
Be careful with these! Internal APIs are **not** covered by version policies. They can break or be removed between minor versions!

If you need an internal API stabilized please [file an issue](https://github.com/vcs-python/vcspull/issues).
:::

{mod}`vcspull._internal.preview` bounds non-data CLI preview and warning lists
and summarizes escaping project checkout destinations into a two-level adaptive
prefix-tree rollup for {ref}`project trust prompts <config-scopes>`.

```{eval-rst}
.. automodule:: vcspull._internal.preview
   :members:
   :show-inheritance:
   :undoc-members:
```
