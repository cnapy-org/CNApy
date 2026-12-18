"""Tests for cnapy/console_api.py using lightweight fakes (no Qt/cobra needed)."""
import io
import sys
import types
from contextlib import contextmanager, redirect_stdout
from unittest import mock

import numpy as np
import pandas as pd
import pytest

from cnapy.console_api import CnaApi, install_console_api, _parse_range


# ---------------------------------------------------------------- fakes mirroring the real interfaces
class Met:
    def __init__(self, id_):
        self.id = id_


class Reaction:
    def __init__(self, id_, lb=0.0, ub=10.0, mets=None):
        self.id = id_
        self.lower_bound = lb
        self.upper_bound = ub
        self.objective_coefficient = 0.0
        self.metabolites = {Met(m): c for m, c in (mets or {"A": -1, "B": 1}).items()}


class Reactions(list):
    def __contains__(self, item):  # like DictList: accepts ids
        return any(r.id == (item if isinstance(item, str) else item.id) for r in self)


class Model:
    def __init__(self, ids):
        self.reactions = Reactions(Reaction(i) for i in ids)
        self.metabolites = [Met("A"), Met("B")]
        self.scenario_loaded = False
        self.solver = types.SimpleNamespace(interface=types.SimpleNamespace(__name__="optlang.glpk_interface"))

    def __enter__(self):
        return self

    def __exit__(self, *_exc):  # cobra undoes the changes made inside the context
        self.scenario_loaded = False


class Scenario(dict):  # same public surface as cnapy.appdata.Scenario that the API touches
    def __init__(self):
        super().__init__()
        self.reactions = {}
        self.file_name = ""
        self.saved_to = None

    def clear_flux_values(self):
        super().clear()

    def save(self, filename):
        self.saved_to = filename


class AppData:  # copied logic of the real scen_values_* methods, minus Qt signals
    def __init__(self, model):
        self.project = Project(model)
        self.scenario_past = []
        self.scenario_future = []
        self.auto_fba = False

    def scen_values_set(self, reaction, values):
        if self.project.scen_values.get(reaction, None) != values:
            self.project.scen_values[reaction] = values
            self.scenario_past.append(("set", reaction, values))
            self.scenario_future.clear()

    def scen_values_set_multiple(self, reactions, values):
        for r, v in zip(reactions, values):
            self.project.scen_values[r] = v
        self.scenario_past.append(("set", reactions, values))
        self.scenario_future.clear()

    def scen_values_pop(self, reaction):
        self.project.scen_values.pop(reaction, None)
        self.scenario_past.append(("pop", reaction, 0))

    def scen_values_clear(self):
        self.project.scen_values.clear_flux_values()
        self.scenario_past.append(("clear", "all", 0))


class Project:
    def __init__(self, model):
        self.cobra_py_model = model
        self.scen_values = Scenario()
        self.comp_values = {}
        self.comp_values_type = 0
        self.fva_values = {}
        self.solution = None
        self.maps = {"Map": {"boxes": {"R1": (0, 0), "GONE": (1, 1)}}}
        self.id_list_updates = 0
        self.reaction_ids = types.SimpleNamespace(id_list=["R1", "R2", "R3"])

    def update_reaction_id_lists(self):
        self.id_list_updates += 1

    def load_scenario_into_model(self, model):
        model.scenario_loaded = True


class MapView:
    name = "Map"

    def __init__(self):
        self.rebuilt = 0

    def rebuild_scene(self):
        self.rebuilt += 1


class MapTabs:
    def __init__(self, widgets):
        self.widgets = widgets

    def count(self):
        return len(self.widgets)

    def widget(self, i):
        return self.widgets[i]


class Central:
    def __init__(self):
        self.updates = []
        self.map_tabs = MapTabs([MapView()])
        self.maps_updated = 0

    def update(self, rebuild_all_tabs=False):
        self.updates.append(rebuild_all_tabs)

    def update_maps(self):
        self.maps_updated += 1


class Action:
    def __init__(self, text):
        self._text, self.checked = text, False

    def text(self):
        return self._text

    def setChecked(self, c):
        self.checked = c


class Window:
    def __init__(self):
        self.appdata = AppData(Model(["R1", "R2", "R3"]))
        self._central = Central()
        self.colorings = type("G", (), {})()
        self.actions = [Action("Heatmap coloring"), Action("On/Off coloring"), Action("Default Coloring")]
        self.colorings.actions = lambda: self.actions
        self.calls = []
        self.fva_ok = True
        self.pfba_ok = True

    def centralWidget(self):
        return self._central

    def fba(self):
        self.calls.append("fba")
        self.appdata.project.solution = "solution"

    def fva(self):
        self.calls.append("fva")
        if self.fva_ok:
            self.appdata.project.fva_values = {"R1": (0.0, 1.0), "R2": (2.0, 2.0)}

    def pfba(self):
        self.calls.append("pfba")
        if self.pfba_ok:  # as MainWindow.pfba() does with the patch applied
            self.appdata.project.solution = "pfba solution"

    def clear_status_bar(self):
        self.calls.append("clear_status_bar")

    def set_heaton(self):
        self.calls.append("set_heaton")

    def set_onoff(self):
        self.calls.append("set_onoff")

    def unsaved_changes(self):
        self.calls.append("unsaved_changes")

    def update_scenario_file_name(self):
        self.calls.append("update_scenario_file_name")

    def load_scenario_file(self, path, merge=False):
        self.calls.append(("load", path, merge))

    def print_model_stats(self):  # old-style attribute of the former "cna"
        return "stats"


class Events:
    def __init__(self):
        self.callbacks = {}

    def register(self, name, cb):
        self.callbacks.setdefault(name, []).append(cb)

    def trigger(self, name):
        for cb in self.callbacks.get(name, []):
            cb()


class Shell:
    def __init__(self):
        self.user_ns = {}
        self.events = Events()

    def push(self, d):
        self.user_ns.update(d)

    def run_cell(self, code_fn=None):  # simulates a console command; code_fn plays the role of the user's code
        self.events.trigger("pre_run_cell")
        if code_fn:
            code_fn()
        self.events.trigger("post_run_cell")


@pytest.fixture
def env():
    w = Window()
    shell = Shell()
    api = install_console_api(w, shell)
    return w, api, shell


# ---------------------------------------------------------------- _parse_range
def test_parse_range():
    assert _parse_range(3) == (3.0, 3.0)
    assert _parse_range(np.float64(2.5)) == (2.5, 2.5)
    assert _parse_range((0, 10)) == (0.0, 10.0)
    assert _parse_range("5") == (5.0, 5.0)
    assert _parse_range("(0, 5)") == (0.0, 5.0)
    for bad in [(5, 1), float("nan"), "abc", (1, 2, 3), None]:
        with pytest.raises((ValueError, SyntaxError)):
            _parse_range(bad)


# ---------------------------------------------------------------- scenario
def test_scenario_set_get_del(env):
    w, api, _ = env
    api.scenario["R1"] = 5
    assert api.scenario["R1"] == (5.0, 5.0)
    assert dict(api.scenario) == {"R1": (5.0, 5.0)} and len(api.scenario) == 1 and "R1" in api.scenario
    assert w.appdata.scenario_past == [("set", "R1", (5.0, 5.0))]  # goes through AppData -> undo works
    assert w.centralWidget().updates == [False]
    api.scenario["R1"] = 5  # no real change: no new history entry (GUI update is harmless)
    assert len(w.appdata.scenario_past) == 1
    w.appdata.project.comp_values["R1"] = (1.0, 1.0)
    del api.scenario["R1"]
    assert "R1" not in api.scenario and "R1" not in w.appdata.project.comp_values
    assert w.appdata.scenario_past[-1] == ("pop", "R1", 0)
    with pytest.raises(KeyError):
        del api.scenario["R1"]


def test_scenario_validation_changes_nothing(env):
    w, api, _ = env
    with pytest.raises(KeyError):
        api.scenario["NOPE"] = 1
    with pytest.raises(ValueError):
        api.scenario["R1"] = (5, 1)
    with pytest.raises(KeyError):  # one bad id: nothing of the batch is applied
        api.scenario.update({"R1": 1, "NOPE": 2})
    with pytest.raises(ValueError):
        api.scenario.update({"R1": 1, "R2": (3, 2)})
    assert len(api.scenario) == 0 and w.appdata.scenario_past == [] and w.centralWidget().updates == []


def test_scenario_scenario_reactions_are_valid_ids(env):
    w, api, _ = env
    w.appdata.project.scen_values.reactions["S0"] = [{}, -1, 1]
    api.scenario["S0"] = 1
    assert api.scenario["S0"] == (1.0, 1.0)


def test_scenario_update_is_one_undo_step_and_clear(env):
    w, api, _ = env
    api.scenario.update({"R1": 1, "R2": (0, 2)}, R3=3)
    assert len(w.appdata.scenario_past) == 1
    assert dict(api.scenario) == {"R1": (1.0, 1.0), "R2": (0.0, 2.0), "R3": (3.0, 3.0)}
    api.scenario.clear()
    assert len(api.scenario) == 0 and w.appdata.scenario_past[-1][0] == "clear"
    n = len(w.appdata.scenario_past)
    api.scenario.clear()  # already empty
    assert len(w.appdata.scenario_past) == n


def test_scenario_auto_fba_and_batch(env):
    w, api, _ = env
    w.appdata.auto_fba = True
    api.scenario["R1"] = 1
    assert w.calls.count("fba") == 1 and w.centralWidget().updates == []  # fba() does the update
    w.calls.clear()
    with api.batch():
        api.scenario["R1"] = 2
        with api.batch():
            api.scenario["R2"] = 3
        api.scenario["R3"] = 4
        assert w.calls == []  # nothing yet
    assert w.calls == ["fba"]  # once, at the end of the outermost block
    w.calls.clear()
    with api.batch():
        pass
    assert w.calls == []


def test_scenario_save_load(env):
    w, api, _ = env
    with pytest.raises(ValueError):
        api.scenario.save()
    api.scenario.save("x.scen")
    assert w.appdata.project.scen_values.saved_to == "x.scen" and "update_scenario_file_name" in w.calls
    api.scenario.save()  # reuses the file name
    api.scenario.load("y.scen", merge=True)
    assert ("load", "y.scen", True) in w.calls


# ---------------------------------------------------------------- results / show
def test_show_series_dict_dataframe(env):
    w, api, _ = env
    api.show(pd.Series({"R1": 1.5, "R2": -2}))
    p = w.appdata.project
    assert p.comp_values == {"R1": (1.5, 1.5), "R2": (-2.0, -2.0)} and p.comp_values_type == 0
    assert "clear_status_bar" in w.calls and w.centralWidget().updates[-1] is False
    api.show({"R1": (0, 5), "R2": 1})
    assert p.comp_values_type == 1 and p.comp_values["R1"] == (0.0, 5.0)
    api.show(pd.DataFrame({"lb": [0, 1], "ub": [2, 1]}, index=["R1", "R3"]))
    assert p.comp_values == {"R1": (0.0, 2.0), "R3": (1.0, 1.0)} and p.comp_values_type == 1


def test_show_skips_unknown_and_nan(env):
    w, api, _ = env
    out = io.StringIO()
    with redirect_stdout(out):
        api.show({"R1": 1, "XX": 2, "R2": float("nan")})
    assert w.appdata.project.comp_values == {"R1": (1.0, 1.0)}
    assert "Ignoring 1 IDs" in out.getvalue()


def test_show_coloring(env):
    w, api, _ = env
    api.show({"R1": 1}, coloring="heat")
    assert [a.checked for a in w.actions] == [True, False, False] and "set_heaton" in w.calls
    api.show({"R1": 1}, coloring="onoff")
    assert w.actions[1].checked and "set_onoff" in w.calls
    with pytest.raises(ValueError):
        api.show({"R1": 1}, coloring="rainbow")


def test_flux_and_ranges_frames(env):
    w, api, _ = env
    assert len(api.ranges) == 0 and len(api.flux) == 0  # nothing computed yet
    api.show({"R1": 1.5, "R2": (0, 3)})
    assert list(api.ranges.columns) == ["lb", "ub"] and api.ranges.loc["R2", "ub"] == 3.0
    assert api.flux.name == "flux" and api.flux["R1"] == 1.5


def test_fba_and_fva(env):
    w, api, _ = env
    assert api.fba() == "solution"
    df = api.fva()
    assert list(df.index) == ["R1", "R2"] and df.loc["R1", "ub"] == 1.0
    w.fva_ok = False
    assert api.fva() is None  # fva_values object unchanged -> no result


# ---------------------------------------------------------------- refresh / edit
def test_refresh_model_changed(env):
    w, api, _ = env
    del w.appdata.project.cobra_py_model.reactions[0]  # R1 removed from the console
    api.refresh()
    m, p, c = w.appdata.project.cobra_py_model, w.appdata.project, w.centralWidget()
    assert p.id_list_updates == 1 and "unsaved_changes" in w.calls
    assert p.maps["Map"]["boxes"] == {} or set(p.maps["Map"]["boxes"]) == set()  # R1 and GONE both dropped
    assert c.map_tabs.widget(0).rebuilt == 1 and c.updates == [True] and c.maps_updated == 1


def test_refresh_views_only_and_edit(env):
    w, api, _ = env
    api.refresh(model_changed=False)
    assert w.centralWidget().updates == [False] and "unsaved_changes" not in w.calls
    with pytest.raises(RuntimeError):
        with api.edit():
            raise RuntimeError("boom")  # refresh still happens
    assert w.appdata.project.id_list_updates == 1
    with api.edit() as model:
        assert model is w.appdata.project.cobra_py_model


# ---------------------------------------------------------------- console integration
def test_namespace_and_model_variable(env):
    w, api, shell = env
    assert shell.user_ns["cna"] is api and shell.user_ns["np"] is np and shell.user_ns["pd"] is pd
    first = w.appdata.project.cobra_py_model
    assert shell.user_ns["model"] is first
    w.appdata.project.cobra_py_model = Model(["Z1"])  # e.g. a project was opened
    shell.run_cell()
    assert shell.user_ns["model"] is w.appdata.project.cobra_py_model
    shell.user_ns["model"] = "mine"  # user's own variable is never overwritten
    w.appdata.project.cobra_py_model = Model(["Z2"])
    shell.run_cell()
    assert shell.user_ns["model"] == "mine"


def test_auto_refresh(env):
    w, api, shell = env
    m, p = w.appdata.project.cobra_py_model, w.appdata.project
    shell.run_cell(lambda: setattr(m.reactions[0], "upper_bound", 99))
    assert p.id_list_updates == 0  # off by default
    api.auto_refresh = True
    shell.run_cell(lambda: None)
    assert p.id_list_updates == 0  # nothing changed -> no refresh
    shell.run_cell(lambda: setattr(m.reactions[0], "upper_bound", 5))
    assert p.id_list_updates == 1
    shell.run_cell(lambda: m.reactions.append(Reaction("R4")))
    assert p.id_list_updates == 2
    shell.run_cell(lambda: m.reactions[0].metabolites.update({Met("C"): 2}))
    assert p.id_list_updates == 3


def test_backward_compat_forwarding_and_help(env):
    w, api, _ = env
    assert api.print_model_stats() == "stats"  # forwarded to the window
    assert api.appdata is w.appdata
    with pytest.raises(AttributeError):
        api._does_not_exist
    with pytest.raises(AttributeError):
        api.no_such_thing
    out = io.StringIO()
    with redirect_stdout(out):
        api.help()
    text = out.getvalue()
    for name in ("cna.show()", "cna.fba()", "cna.refresh()", "cna.batch()", "cna.model", "cna.scenario"):
        assert name in text


def test_banner_executed_via_kernel_client():
    class Client:
        def __init__(self):
            self.sent = []

        def execute(self, code, store_history=True):
            self.sent.append((code, store_history))

    client = Client()
    install_console_api(Window(), Shell(), client)
    assert client.sent == [("cna.banner()", False)]


# ---------------------------------------------------------------- pFBA
def test_pfba_returns_solution_and_keeps_fba_solution_on_failure(env):
    w, api, _ = env
    assert api.fba() == "solution"
    assert api.pfba() == "pfba solution" and w.appdata.project.solution == "pfba solution"
    w.appdata.project.solution = "old fba"
    w.pfba_ok = False
    assert api.pfba() is None
    assert w.appdata.project.solution == "old fba"


# ---------------------------------------------------------------- flux / yield optimization
class SDSolution:
    def __init__(self, status="optimal", objective_value=2.5, fluxes=None, scalable=False):
        self.status, self.objective_value, self.scalable = status, objective_value, scalable
        self.fluxes = {"R1": 1.0, "R2": 2.0} if fluxes is None else fluxes


@contextmanager
def fake_straindesign(solution, log):
    """stand-in for straindesign: records the calls and returns the given solution"""
    sd = types.ModuleType("straindesign")
    names = types.ModuleType("straindesign.names")
    names.OPTIMAL, names.UNBOUNDED = "optimal", "unbounded"
    sd.avail_solvers = ["cplex", "gurobi", "glpk", "scip"]

    def linexpr2dict(expr, ids):
        tokens = [t for t in expr.split() if t not in ("+", "-")]
        out = {}
        for t in tokens:
            try:
                float(t)
            except ValueError:
                if t not in ids:
                    raise ValueError(f"unknown ID {t}")
                out[t] = 1.0
        if not out:
            raise ValueError("empty")
        return out

    sd.linexpr2dict = linexpr2dict
    sd.linexprdict2str = lambda d: " + ".join(d)

    def fba(model, obj, obj_sense):
        log.append(("fba", obj, obj_sense, model.scenario_loaded))
        return solution

    def yopt(model, obj_num, obj_den, obj_sense, solver):
        log.append(("yopt", obj_num, obj_den, obj_sense, solver, model.scenario_loaded))
        return solution

    sd.fba, sd.yopt = fba, yopt
    sys.modules.pop("cnapy.optimization", None)  # not needed, but keeps the lazy import path honest
    with mock.patch.dict(sys.modules, {"straindesign": sd, "straindesign.names": names}):
        yield


def run_quiet(fn, *args, **kwargs):
    out = io.StringIO()
    with redirect_stdout(out):
        result = fn(*args, **kwargs)
    return result, out.getvalue()


def test_optimize_flux_runs_with_scenario_and_shows_result(env):
    w, api, _ = env
    log = []
    m = w.appdata.project.cobra_py_model
    with fake_straindesign(SDSolution(), log):
        res, out = run_quiet(api.optimize_flux, "R1 + R2", "minimize")
    assert log == [("fba", "R1 + R2", "minimize", True)]  # scenario was loaded while solving...
    assert m.scenario_loaded is False  # ...and is gone afterwards
    assert res.optimal and not res.unbounded and res.objective_value == 2.5
    assert list(res.fluxes.index) == ["R1", "R2"] and "Optimum (R1 + R2): 2.5" in out
    assert w.appdata.project.comp_values == {"R1": (1.0, 1.0), "R2": (2.0, 2.0)}  # displayed
    assert "OptimizationResult(status='optimal'" in repr(res)


def test_optimize_flux_dict_expression_and_show_false(env):
    w, api, _ = env
    log = []
    with fake_straindesign(SDSolution(), log):
        res, _ = run_quiet(api.optimize_flux, {"R1": 1, "R3": -1}, show=False)
    assert log[0][1] == "R1 + R3" and log[0][2] == "maximize"
    assert w.appdata.project.comp_values == {}  # show=False: nothing displayed


def test_optimize_flux_unbounded_is_shown_infeasible_is_not(env):
    w, api, _ = env
    with fake_straindesign(SDSolution("unbounded", float("inf")), []):
        res, out = run_quiet(api.optimize_flux, "R1")
    assert res.unbounded and not res.optimal and "unbounded" in res.message
    assert len(w.appdata.project.comp_values) == 2
    w.appdata.project.comp_values.clear()
    with fake_straindesign(SDSolution("infeasible", float("nan"), fluxes={}), []):
        res, out = run_quiet(api.optimize_flux, "R1")
    assert not res.optimal and not res.unbounded and len(res.fluxes) == 0 and "infeasible" in res.message
    assert w.appdata.project.comp_values == {}


def test_optimize_infeasible_with_leftover_fluxes_is_not_shown(env):
    w, api, _ = env
    with fake_straindesign(SDSolution("infeasible", float("nan"), fluxes={"R1": 9.0}), []):
        res, _ = run_quiet(api.optimize_flux, "R1")
    assert not res.optimal and len(res.fluxes) == 1
    assert w.appdata.project.comp_values == {}  # a non-solution must not overwrite the displayed values


def test_optimize_validation_before_solving(env):
    w, api, _ = env
    log = []
    with fake_straindesign(SDSolution(), log):
        with pytest.raises(ValueError):
            api.optimize_flux("R1 + NOPE")  # unknown reaction ID
        with pytest.raises(ValueError):
            api.optimize_flux("R1", sense="biggest")
        with pytest.raises(ValueError):
            api.optimize_yield("R1", "NOPE")
    assert log == [] and w.appdata.project.cobra_py_model.scenario_loaded is False


def test_optimize_yield(env):
    w, api, _ = env
    log = []
    with fake_straindesign(SDSolution(objective_value=0.4, scalable=True), log):
        res, out = run_quiet(api.optimize_yield, "R1", {"R2": 1}, "minimize")
    assert log == [("yopt", "R1", "R2", "minimize", "glpk", True)]  # solver name found in the interface name
    assert res.scalable is True and res.optimal and "Minimum yield" not in out
    assert "Minimize yield (R1) / (R2): 0.4" in out and "scaled indefinitely" in out
    assert len(w.appdata.project.comp_values) == 2


def test_optimize_yield_unbounded_vs_undefined(env):
    w, api, _ = env
    with fake_straindesign(SDSolution("unbounded", float("inf")), []):
        res, _ = run_quiet(api.optimize_yield, "R1", "R2")
    assert "unbounded" in res.message and res.unbounded
    with fake_straindesign(SDSolution("unbounded", float("nan")), []):
        res, _ = run_quiet(api.optimize_yield, "R1", "R2")
    assert "undefined" in res.message and res.unbounded


def test_optimize_yield_unknown_solver_gives_none(env):
    w, api, _ = env
    log = []
    w.appdata.project.cobra_py_model.solver.interface.__name__ = "optlang.something_else"
    with fake_straindesign(SDSolution(), log):
        run_quiet(api.optimize_yield, "R1", "R2")
    assert log[0][4] is None


def test_help_lists_new_commands(env):
    _, api, _ = env
    out = io.StringIO()
    with redirect_stdout(out):
        api.help()
    for name in ("cna.pfba()", "cna.optimize_flux()", "cna.optimize_yield()", "cna.fva()"):
        assert name in out.getvalue()
