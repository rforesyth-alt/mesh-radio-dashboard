# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import PAGE, function


class DiagnosticsPageTest(unittest.TestCase):
    def test_receive_log_uses_a_keyboard_scrollable_table_and_authenticated_poll(self):
        self.assertRegex(PAGE, r'id="diagnosticsPacketLog"[^>]*tabindex="0"[^>]*aria-labelledby="diagnosticsPacketHeading"')
        self.assertIn('<th scope="col">RSSI</th>', PAGE)
        self.assertIn("api('/api/diagnostics',undefined,radio)", PAGE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_waterfall_only_places_measured_signal_in_time_and_strength_buckets(self):
        source = function("diagnosticWaterfallRows") + """
        const now = 500000;
        const packets = [
          {time:now-2000,rssi:-100},{time:now-2000,rssi:-99},
          {time:now-7000,rssi:-80},{time:now-9000},
          {time:now+1,rssi:-62},{time:now-300001,rssi:-72},{time:now-1000,rssi:0}
        ];
        const rows=diagnosticWaterfallRows(packets,[{time:now-7000,noise_floor:-118}],now);
        const rowSum=row=>row.signals.reduce((sum,n)=>sum+n,0);
        console.log(JSON.stringify({rows:rows.length,first:rowSum(rows[0]),second:rowSum(rows[1]),
          total:rows.reduce((sum,row)=>sum+rowSum(row),0),peak:rows[0].signals[12],
          noise:rows[1].noise,absent:rows[0].noise}));
        """
        result = subprocess.run(["node", "-"], input=source, capture_output=True, encoding="utf-8", check=True, timeout=15)
        self.assertEqual(json.loads(result.stdout), {
            "rows": 60, "first": 2, "second": 1, "total": 3, "peak": 2, "noise": -118, "absent": None,
        })
