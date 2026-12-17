import sys
import types
import unittest
from unittest import mock

import usage_collect


class TheCollectorTickEndsDueTransferRecords(unittest.TestCase):
    def test_each_tick_sweeps_the_transfer_records_and_its_failure_leaves_the_collection_alone(self):
        # Rule (usage_collect.main): every tray collector tick runs transfer_repo.maintain and transfer_repo.sweep;
        # a failure in either does not change the collection's exit code.
        maintained, swept = [], []
        collector = types.SimpleNamespace(main=lambda argv: 0)
        for maintain, sweep in (
            (lambda: maintained.append(1), lambda: swept.append(1)),
            (lambda: 1 / 0, lambda: swept.append(2)),
            (lambda: maintained.append(3), lambda: 1 / 0),
        ):
            modules = {
                "usage_collector": collector,
                "transfer_repo": types.SimpleNamespace(maintain=maintain, sweep=sweep),
            }
            with mock.patch.object(usage_collect.component_launch, "skill_scripts", return_value=usage_collect.Path(".")):
                with mock.patch.dict(sys.modules, modules):
                    self.assertEqual(usage_collect.main([]), 0)
        self.assertEqual(maintained, [1, 3])
        self.assertEqual(swept, [1, 2])


if __name__ == "__main__":
    unittest.main()
