"""Hardware-free checks for the interactive measurement workflow."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from interactive_etroc_measurement import EtrocController, MeasurementWorkflow, PowerSupplyController, SessionMetadata, run_measurement  # noqa: E402
from gelpak_map import GelPakMap  # noqa: E402


class FakePSU:
    def __init__(self) -> None:
        self.events: list[str] = []

    def on(self) -> None:
        self.events.append("on")

    def off(self) -> None:
        self.events.append("off")


class FakeETROC:
    def __init__(self, detected: bool = True) -> None:
        self.events: list[tuple] = []
        self.names: list[str] = []
        self.present = detected

    def detected(self) -> bool:
        self.events.append(("detect",))
        return self.present

    def calibrate(self, metadata: SessionMetadata, *, bv_contacted: bool) -> bool:
        self.names.append(metadata.sample_name)
        self.events.append(("calibrate", metadata.probe_trial, metadata.bv_trial, bv_contacted))
        return True

    def iv_scan(self, metadata: SessionMetadata) -> bool:
        self.names.append(metadata.sample_name)
        self.events.append(("iv", metadata.probe_trial, metadata.bv_trial))
        return True


class FakeUI:
    def __init__(self) -> None:
        self.current: dict = {}
        self.snapshots: list[dict] = []
        self.menus: list[str] = []
        self.gelpak = None
        self.gelpak_updates = []
        self.histories: dict[str, list[str]] = {}

    def update(self, **values) -> None:
        self.current.update(values)
        self.snapshots.append(dict(self.current))

    def set_menu(self, text: str) -> None:
        self.menus.append(text)

    def set_gelpak(self, gelpak) -> None:
        self.gelpak = gelpak
        self.gelpak_updates.append(gelpak)

    def set_history(self, key: str, values: list[str]) -> None:
        self.histories[key] = values


class WorkflowTests(unittest.TestCase):
    def test_gelpak_lookup_precedes_sample_entry(self) -> None:
        psu, etroc, ui = FakePSU(), FakeETROC(), FakeUI()
        gelpak = GelPakMap("gp-123", "Test carrier", ("W15-19:HPK-W64-12",) + (None,) * 8)
        requested = []
        answers = iter(("Alice", "h", "y", "gp-123", "W15-19:HPK-W64-12") + ("q",) * 6)
        workflow = MeasurementWorkflow(psu, etroc, lambda _: next(answers), ui=ui,
                                       gelpak_loader=lambda name: (requested.append(name), gelpak)[1])
        workflow.run()
        self.assertEqual(requested, ["gp-123"])
        self.assertIn(gelpak, ui.gelpak_updates)
        self.assertEqual(ui.histories["Hybrid"], ["W15_019"])
        self.assertTrue(any(state.get("sample_name") == "W15_019" for state in ui.snapshots))
        self.assertEqual(psu.events, ["off", "off"])

    def test_q_returns_to_gelpak_selection_and_loads_new_names(self) -> None:
        psu, etroc, ui = FakePSU(), FakeETROC(), FakeUI()
        maps = {
            "gp-1": GelPakMap("gp-1", "First", ("W15-1", "W15-2") + (None,) * 7),
            "gp-2": GelPakMap("gp-2", "Second", ("W16-3",) + (None,) * 8),
        }
        answers = iter(("Alice", "h", "y", "gp-1", "W15-1", "q", "gp-2",
                        "W16-3") + ("q",) * 5)
        workflow = MeasurementWorkflow(psu, etroc, lambda _: next(answers), ui=ui,
                                       gelpak_loader=maps.__getitem__)
        with patch.object(workflow, "sample") as sample:
            workflow.run()
        self.assertEqual([call.args[2] for call in sample.call_args_list],
                         ["W15_001", "W16_003"])
        self.assertEqual(ui.histories["Hybrid"], ["W16_003"])
        self.assertEqual(psu.events, ["off", "off"])

    def test_q_steps_back_through_gelpak_type_and_operator_prompts(self) -> None:
        ui = FakeUI()
        prompts = []
        answers = iter(("Alice", "h", "y", "q", "q", "q", "Bob", "h", "n")
                       + ("q",) * 4)

        def ask(prompt: str) -> str:
            prompts.append(prompt)
            return next(answers)

        MeasurementWorkflow(FakePSU(), FakeETROC(), ask, ui=ui).run()
        self.assertEqual(sum(prompt.startswith("Operator name") for prompt in prompts), 3)
        self.assertEqual(sum(prompt.startswith("Samples in a Gel-Pak") for prompt in prompts), 4)
        self.assertTrue(any(state.get("operator") == "Bob" for state in ui.snapshots))
        self.assertTrue(any(state.get("phase") == "Select operator" for state in ui.snapshots))

    def test_sample_names_are_normalized_before_measurement(self) -> None:
        psu, etroc = FakePSU(), FakeETROC()
        answers = iter(("Alice", "h", "n", "W15-19:HPK-W64-12", "W15-10")
                       + ("q",) * 4)
        workflow = MeasurementWorkflow(psu, etroc, lambda _: next(answers))
        with patch.object(workflow, "sample") as sample:
            workflow.run()
        self.assertEqual([call.args[2] for call in sample.call_args_list],
                         ["W15_019", "W15_010"])

    def test_invalid_sample_name_is_reprompted_before_contact(self) -> None:
        answers = iter(("Alice", "h", "n", "E1", "W15-10") + ("q",) * 4)
        workflow = MeasurementWorkflow(FakePSU(), FakeETROC(), lambda _: next(answers))
        with patch.object(workflow, "sample") as sample:
            workflow.run()
        sample.assert_called_once_with("Alice", "Hybrid", "W15_010")

    def test_sample_name_prompt_uses_history_only_for_names(self) -> None:
        psu, etroc, ui = FakePSU(), FakeETROC(), FakeUI()
        answers = iter(("Alice", "h", "n", "W15-1") + ("q",) * 5)
        searched = []
        remembered = []
        ui.ask_with_history = lambda prompt, key: (searched.append(key), next(answers))[1]
        ui.remember_history = lambda key, value: remembered.append((key, value))
        MeasurementWorkflow(psu, etroc, lambda _: next(answers), ui=ui).run()
        self.assertEqual(searched, ["Hybrid", "Hybrid"])
        self.assertEqual(remembered, [("Hybrid", "W15_001")])

    def test_original_startup_error_is_retained_for_tui_exit(self) -> None:
        args = SimpleNamespace(psu_device=None, ch1_voltage=1.2, ch1_current_limit=0.6,
                               ch2_voltage=1.0, ch2_current_limit=0.5)
        ui = FakeUI()
        with patch("interactive_etroc_measurement.PowerSupplyController",
                   side_effect=RuntimeError("PSU not found")):
            self.assertEqual(run_measurement(args, ui), 1)
        self.assertEqual(ui.error_summary, "ERROR: PSU not found")

    def test_status_follows_contact_and_uncontact(self) -> None:
        psu, etroc, ui = FakePSU(), FakeETROC(), FakeUI()
        answers = iter(("Alice", "h", "n", "W15-1", "d", "b", "d", "b", "d", "u", "d", "q")
                       + ("q",) * 4)
        MeasurementWorkflow(psu, etroc, lambda _: next(answers), ui=ui).run()
        self.assertTrue(any(s.get("probe") is True and s.get("bv") is True and
                            s.get("i2c") == "DETECTED" for s in ui.snapshots))
        self.assertTrue(any(s.get("probe") is True and s.get("bv") is False and
                            s.get("psu") == "OFF" for s in ui.snapshots))
        self.assertTrue(any(s.get("probe") is False and s.get("bv") is False and
                            s.get("psu") == "OFF" for s in ui.snapshots))
        self.assertTrue(any("[i] IV scan" in menu for menu in ui.menus))

    def test_calibrations_iv_and_stepwise_uncontact(self) -> None:
        psu, etroc = FakePSU(), FakeETROC()
        answers = iter(("Alice", "h", "n", "W15-1", "d", "a", "b", "d", "a", "i", "b", "d", "u", "d", "q")
                       + ("q",) * 4)
        MeasurementWorkflow(psu, etroc, lambda _: next(answers)).run()

        self.assertEqual([event for event in etroc.events if event[0] == "calibrate"],
                         [("calibrate", 1, 0, False), ("calibrate", 1, 1, True)])
        self.assertIn(("iv", 1, 1), etroc.events)
        self.assertEqual(etroc.names, ["W15_001"] * 3)
        self.assertEqual(psu.events, ["off", "on", "off", "on", "off", "on", "off", "off", "off"])

    def test_uncontact_bv_and_probe_returns_before_probe(self) -> None:
        psu, etroc = FakePSU(), FakeETROC()
        answers = iter(("Alice", "b", "n", "W15-1", "d", "b", "d", "u", "d", "q")
                       + ("q",) * 4)
        MeasurementWorkflow(psu, etroc, lambda _: next(answers)).run()
        self.assertEqual(psu.events, ["off", "on", "off", "on", "off", "off", "off"])
        self.assertEqual(sum(event == ("detect",) for event in etroc.events), 2)

    def test_failed_i2c_check_switches_psu_off_and_retries(self) -> None:
        psu, etroc = FakePSU(), FakeETROC(detected=False)
        answers = iter(("Alice", "b", "n", "W15-1", "d", "q") + ("q",) * 4)
        MeasurementWorkflow(psu, etroc, lambda _: next(answers)).run()
        self.assertEqual(psu.events, ["off", "on", "off", "off", "off"])

    def test_i2cdetect_accepts_only_exact_address(self) -> None:
        controller = EtrocController("/dev/usbtmc0", Path("iv.json"))
        with patch("interactive_etroc_measurement.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "60: 60 -- -- -- -- -- -- -- -- -- -- -- -- -- -- --\n"
            self.assertTrue(controller.detected())
            run.return_value.stdout = "60: UU -- -- -- -- -- -- -- -- -- -- -- -- -- -- --\n"
            self.assertFalse(controller.detected())
            run.assert_called_with(["i2cdetect", "-y", "1"], capture_output=True,
                                   text=True, timeout=10, check=False)

    def test_script_arguments_use_separate_plot_footer(self) -> None:
        controller = EtrocController("/dev/usbtmc0", Path("/tmp/iv.json"))
        metadata = SessionMetadata("Alice", "Hybrid", "H1", 2, 1)
        with patch("interactive_etroc_measurement.subprocess.run") as run:
            run.return_value.returncode = 0
            self.assertTrue(controller.calibrate(metadata, bv_contacted=True))
            cal_command = run.call_args.args[0]
            self.assertIn("--stop-after-10-scan-failures", cal_command)
            self.assertIn("--is-hybrid", cal_command)
            self.assertIn("--with-bv-tip", cal_command)
            self.assertIn("--bv=0", cal_command)
            self.assertEqual(cal_command[cal_command.index("--chip_name") + 1], "H1")
            self.assertNotIn("--save_notes", cal_command)
            footer = cal_command[cal_command.index("--plot-footer-metadata") + 1]
            self.assertIn("Operator: Alice | Hybrid | Probe trial: 2 | BV trial: 1", footer)
            self.assertIn("BV=0 V", footer)
            self.assertTrue(controller.calibrate(metadata, bv_contacted=False))
            probe_command = run.call_args.args[0]
            self.assertIn("--no-with-bv-tip", probe_command)
            self.assertFalse(any(arg.startswith("--bv") for arg in probe_command))
            probe_footer = probe_command[probe_command.index("--plot-footer-metadata") + 1]
            self.assertIn("Probe only; BV tip not contacted", probe_footer)
            self.assertNotIn("BV=0 V", probe_footer)
            self.assertTrue(controller.iv_scan(metadata))
            iv_command = run.call_args.args[0]
            self.assertIn("--is-hybrid", iv_command)
            self.assertIn("--with-bv-tip", iv_command)
            self.assertEqual(iv_command[iv_command.index("--config") + 1], "/tmp/iv.json")
            self.assertEqual(iv_command[iv_command.index("--chip-name") + 1], "H1")
            self.assertNotIn("--save-notes", iv_command)
            iv_footer = iv_command[iv_command.index("--plot-footer-metadata") + 1]
            self.assertIn("Operator: Alice | Hybrid | Probe trial: 2 | BV trial: 1", iv_footer)
            self.assertIn("bias sweep", iv_footer)
            self.assertNotIn("BV=0 V", iv_footer)

    def test_psu_off_disables_and_checks_all_three_channels(self) -> None:
        with patch("interactive_etroc_measurement.USBTMCInstrument") as instrument_class:
            instrument = instrument_class.return_value
            instrument.query.return_value = "KEYSIGHT,E36312A,123,1"
            instrument.get_channel_status.return_value = SimpleNamespace(output_on=False)
            psu = PowerSupplyController("/dev/usbtmc0")
            psu.off()
            instrument.output_channels.assert_called_once_with([1, 2, 3], False)
            self.assertEqual([call.args[0] for call in instrument.get_channel_status.call_args_list],
                             [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
