"""Run a small layered DISU model and trace its MODFLOW-USG budget."""

import flopy
import numpy as np
import pytest

import gwsource as gs
from conftest import find_exe
from gwsource.flowstep import validate_step


def build_model(ws, compact, recharge_option):
    """Write and run a five-node DISU model with one inactive cell and a pumping well."""
    usg = flopy.mfusg
    model = usg.MfUsg("flow", structured=False, model_ws=ws, exe_name=find_exe("mfusg"))
    ja = np.array([0, 1, 3, 1, 0, 2, 4, 2, 1, 3, 0, 4, 4, 1, 3])
    usg.MfUsgDisU(
        model, nodes=5, nlay=2, njag=ja.size, nodelay=[3, 2], iac=[3, 4, 2, 3, 3],
        ja=ja, cl12=0.5, fahl=1.0, top=[2.0, 1.0], bot=[1.0, 0.0], area=[1.0, 2.0],
        perlen=3, nstp=2, tsmult=2.0,
    )
    usg.MfUsgBas(model, structured=False, ibound=np.array([-1, 1, 0, 1, 1]), strt=10.0)
    usg.MfUsgLpf(model, ipakcb=53)
    usg.MfUsgWel(model, ipakcb=53, stress_period_data={0: [[3, -1.0]]})
    recharge = {"rech": np.array([0.0, 0.25, 0.0])}
    if recharge_option == 2:
        recharge = {"rech": np.array([[0.125]]), "irch": np.array([[4]])}
    usg.MfUsgRch(model, ipakcb=53, nrchop=recharge_option, **recharge)
    usg.MfUsgSms(model, hclose=1e-10, hiclose=1e-10, linmeth=1)
    usg.MfUsgOc(model, compact=compact,
                stress_period_data={(0, 0): ["save budget"], (0, 1): ["save budget"]})
    model.write_input()
    success, log = model.run_model(silent=True, report=True)
    assert success, "\n".join(log)
    return ws / model.namefile, ws / "flow.cbc"


@pytest.mark.parametrize("compact,recharge_option", [(True, 1), (True, 2), (False, 1)])
def test_mfusg_disu_trace(tmp_path, compact, recharge_option):
    """Match the model's node budget and trace from recharge to the pumping well."""
    nam, budget_file = build_model(tmp_path, compact, recharge_option)
    with gs.open_mfusg(nam, budget_file) as reader:
        assert reader.steps == [(0, 0), (1, 0)]
        assert reader.step_length((0, 0)) == pytest.approx(1)
        assert reader.step_length((1, 0)) == pytest.approx(2)
        step = reader.read((1, 0))
    assert reader.cbc.file.closed
    validate_step(step)
    assert step.totim == pytest.approx(3)
    assert step.grid_type == "DISU" and step.grid_shape == (5,)
    assert step.notes["nodes_per_layer"] == [3, 2]
    np.testing.assert_array_equal(step.active, [True, True, False, True, True])
    np.testing.assert_array_equal(step.area, [1, 1, 1, 2, 2])
    np.testing.assert_allclose(gs.cell_budget(step).residual, 0, atol=1e-7)

    well = gs.select(step, package="WELLS")
    rch = gs.select(step, package="RECHARGE")
    np.testing.assert_array_equal(step.term_cell[well.terms & (step.term_flow < 0)], [3])
    np.testing.assert_array_equal(step.term_cell[rch.terms & (step.term_flow > 0)],
                                  [4 if recharge_option == 2 else 1])
    capture = gs.backward(step, {"well": well})
    np.testing.assert_allclose(capture.fraction_through["well"], [1, 1, 0, 1, 1], atol=1e-7)
    fate = gs.forward(step, {"recharge": rch})
    assert fate.source_fraction["recharge"][3] == pytest.approx(0.25, abs=1e-7)
    assert gs.read_mfusg_step(nam, budget_file).kstpkper == (0, 0)
