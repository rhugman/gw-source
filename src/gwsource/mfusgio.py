"""Read MODFLOW-USG DISU input and cell-by-cell budgets for flow tracing.

DISU stores connection counts (IAC) and the one-based JA array in the order used by
the budget's FLOW JA FACE record. The saved flows are positive into the row cell.
Nodes retain their input numbering, including inactive nodes and constant-head cells.
"""

from dataclasses import dataclass, field
from pathlib import Path

import flopy
import numpy as np

from .flowstep import FlowStep
from .mf6io import (
    GridData,
    StepReader,
    _append_terms,
    _array_term,
    _decode,
    _empty_terms,
    _record_package,
)

FLOW_JA_FACE = "FLOW JA FACE"
LENGTH_UNITS = {1: "feet", 2: "meters", 3: "centimeters"}
TIME_UNITS = {1: "seconds", 2: "minutes", 3: "hours", 4: "days", 5: "years"}


def _read_grid(disu, bas) -> GridData:
    ia = np.r_[0, np.cumsum(disu.iac.array, dtype=np.int64)]
    # MODFLOW-USG accepts a negative diagonal entry as a node marker in the input file.
    ja = np.abs(disu.ja.array.astype(np.int64)) - 1
    if (
        ia[-1] != ja.size
        or np.any(np.diff(ia) <= 0)
        or np.any((ja < 0) | (ja >= disu.nodes))
        or not np.array_equal(ja[ia[:-1]], np.arange(disu.nodes))
    ):
        raise ValueError("invalid MODFLOW-USG DISU connectivity in IAC or JA")
    area = np.asarray(disu.area.array, dtype=float).ravel()
    if disu.ivsd == -1:  # DISU stores the common plan areas once for stacked layers.
        area = np.tile(area, disu.nlay)
    return GridData(
        grid_type="DISU",
        ia=ia,
        ja=ja,
        idomain=np.asarray(bas.ibound.array).ravel() != 0,
        shape=(disu.nodes,),
        area=area,
    )


def _boundary_terms(data, imeth: int, text: str, active: np.ndarray, top_nodes: int):
    """Return cells, flows and bound numbers for a USG budget record."""
    if imeth in (0, 1):
        cells, flow = _array_term(data, active)
        return cells, flow, cells + 1
    if imeth in (2, 5):
        nodes, flow = data["node"], data["q"]
    elif imeth == 3:
        # USG writes global receiver nodes where structured MODFLOW writes layer numbers.
        nodes, flow = (array.ravel() for array in data)
    elif imeth == 4 and data.size == top_nodes:
        nodes, flow = np.arange(1, top_nodes + 1), data.ravel()
    else:
        raise ValueError(f"unsupported MODFLOW-USG budget layout for {text!r} (IMETH={imeth})")

    invalid = (nodes < 1) | (nodes > active.size)
    if np.any(invalid & ((nodes != 0) | (flow != 0))):
        raise ValueError(f"MODFLOW-USG budget record {text!r} has an invalid DISU node number")
    bound = np.flatnonzero(~invalid) + 1
    cells, flow = nodes[~invalid] - 1, flow[~invalid]
    keep = active[cells]
    return cells[keep], flow[keep], bound[keep]


@dataclass
class _MfUsgStepReader(StepReader):
    disu_times: dict[tuple[int, int], tuple[float, float]] = field(default_factory=dict)

    def _step_time(self, kstpkper, index):
        if self.cbc.recordarray[index]["imeth"] == 0:
            if kstpkper not in self.disu_times:
                raise ValueError(f"time step {kstpkper} has no matching schedule in the DISU file")
            return self.disu_times[kstpkper]
        return super()._step_time(kstpkper, index)

    def _read_terms(self, indices, active):
        terms = _empty_terms()
        used = set()
        top_nodes = self.notes["nodes_per_layer"][0]
        for idx in indices:
            header = self.cbc.recordarray[idx]
            text, imeth = _decode(header["text"]), int(header["imeth"])
            data = self.cbc.get_record(idx, full3D=False)
            if text == FLOW_JA_FACE:
                if imeth not in (0, 1) or data.size != self.grid.ja.size:
                    raise ValueError("MODFLOW-USG FLOW JA FACE length or format does not match DISU")
                if terms["flowja"] is not None:
                    raise ValueError("multiple MODFLOW-USG FLOW JA FACE records for one step")
                terms["flowja"] = np.asarray(data, dtype=float).ravel()
                continue
            cells, flow, bound = _boundary_terms(data, imeth, text, active, top_nodes)
            _append_terms(terms, _record_package(text, text, used), cells, flow, bound)
        if terms["flowja"] is None:
            raise ValueError("MODFLOW-USG FLOW JA FACE is missing. Save the LPF or BCF cell budget.")
        return terms


def open_mfusg(nam_file: str | Path, budget_file: str | Path) -> StepReader:
    """Open a MODFLOW-USG DISU model and its groundwater budget for repeated reads.

    Pass the model name file (including BAS6 and DISU) and the saved groundwater cell-by-cell
    budget. Save intercell flow and all boundary budget terms to that budget file. Compact
    and non-compact budgets are supported. Non-compact budgets use the fixed DISU time-step
    schedule. Package names use the budget labels, for example ``WELLS`` and ``RECHARGE``.
    The reader supports flow snapshots for a single groundwater domain.
    """
    nam_file = Path(nam_file)
    model = flopy.mfusg.MfUsg.load(
        nam_file.name, model_ws=nam_file.parent, load_only=["BAS6"], exe_name=None, check=False
    )
    disu = model.get_package("DISU")
    if disu is None:
        raise ValueError(f"{nam_file} must specify MODFLOW-USG DISU discretization")
    if model.icln or model.idpf:
        raise ValueError("MODFLOW-USG CLN and dual-porosity domains are unsupported")
    grid = _read_grid(disu, model.bas6)
    notes = {
        "model": model.name,
        "disu_file": str(nam_file.parent / disu.file_name[0]),
        "budget_file": str(budget_file),
        "nodes_per_layer": disu.nodelay.array.tolist(),
        "units": {
            "length": LENGTH_UNITS.get(disu.lenuni, ""),
            "time": TIME_UNITS.get(disu.itmuni, ""),
        },
    }
    cbc = flopy.utils.CellBudgetFile(str(budget_file))
    try:
        times = {}
        if np.any(cbc.recordarray["imeth"] == 0):
            schedule = model.modeltime
            times = {
                (kstp, kper): (float(totim), float(delt))
                for (kper, kstp), totim, delt in zip(schedule.kper_kstp, schedule.totim, schedule.tslen)
            }
        return _MfUsgStepReader(grid=grid, cbc=cbc, notes=notes, disu_times=times)
    except Exception:
        cbc.close()
        raise


def read_mfusg_step(
    nam_file: str | Path, budget_file: str | Path, kstpkper: tuple[int, int] = (0, 0)
) -> FlowStep:
    """Read one saved MODFLOW-USG DISU time step by zero-based (kstp, kper)."""
    with open_mfusg(nam_file, budget_file) as reader:
        return reader.read(kstpkper)
