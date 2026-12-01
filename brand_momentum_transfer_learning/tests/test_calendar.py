import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from train_calendar import lookup, observed


class CalendarAlignmentTest(unittest.TestCase):
    def test_exact_week_lag_handles_missing_weeks_and_brand_boundaries(self):
        dates = pd.to_datetime(["2025-01-06", "2025-01-20", "2025-01-13", "2025-01-20"])
        index = pd.MultiIndex.from_arrays([["a", "a", "b", "b"], dates])
        frame = pd.DataFrame({"label": [10, 20, 30, 40]}, index=index)
        lag = lookup(frame, ["label"], [1])
        np.testing.assert_equal(lag[:, 0, 0], [np.nan, np.nan, np.nan, 30])
        frame.iloc[-1] = -999
        np.testing.assert_equal(lookup(frame, ["label"], [1]), lag)
        np.testing.assert_equal(observed(lag)[:, 0, 1], [0, 0, 0, 1])
