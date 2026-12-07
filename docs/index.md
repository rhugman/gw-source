# gwsource

`gwsource` post-processes MODFLOW groundwater-flow output to answer two questions for every cell:
where does its water go (capture), and where did it come from (fate). It reads the grid and
cell-by-cell budget, treats the water in each cell as fully mixed, and solves the trace as one
sparse system of linear equations. The method builds on the cell-mixing flow tracing of
Foley & Black (2013) and Black & Foley (2013).

For MODFLOW-USG DISU models, `gwsource.read_mfusg_step` reads the model name file and a saved
groundwater cell-by-cell budget for forward or backward tracing of a time-step snapshot.

```{toctree}
:maxdepth: 2

installation
tutorials/index
api/index
```
