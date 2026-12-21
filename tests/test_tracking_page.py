# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import function


@unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
class TrackingPageTest(unittest.TestCase):
    def run_tracking(self, names, script):
        result = subprocess.run(["node", "-"], input="\n".join(map(function, names)) + "\n" + script,
                                capture_output=True, encoding="utf-8", check=True, timeout=20)
        return json.loads(result.stdout)

    def test_recency_uses_position_time_even_when_heard_again(self):
        result = self.run_tracking(["trackingFreshness"], """
          const now=10_000;
          const old={latest:{timestamp:9000},last_heard:9999,stale_minutes:15};
          const cached={latest:{timestamp:9999,source:'cached'},stale_minutes:15};
          console.log(JSON.stringify([
            trackingFreshness(old,now).label,trackingFreshness(cached,now).label,
            trackingFreshness({...old,latest:{timestamp:9500}},now).label,trackingFreshness({},now).label
          ]));
        """)
        self.assertEqual(result, ["Overdue", "Last known", "Recent", "No position yet"])

    def test_trail_breaks_on_gaps_and_draws_across_the_date_line(self):
        result = self.run_tracking(["trackingTrailSegments"], """
          const point=(timestamp,lon,source)=>({timestamp,lat:15,lon,source});
          const history=[point(1400,-175),point(100,179),point(180,-179),
                         point(500,-179,'cached'),point(1500,-174)];
          console.log(JSON.stringify(trackingTrailSegments(history,5,179)));
        """)
        self.assertEqual(result, [[[15, 179], [15, 181]], [[15, 185], [15, 186]]])

    def test_node_ids_remain_separate_and_unqualified_keys_are_ignored(self):
        result = self.run_tracking(["trackingId"], """
          console.log(JSON.stringify([trackingId('meshcore','AB'.repeat(32)),trackingId('meshtastic','!D3AD0001'),
            trackingId('meshcore','abcd'),trackingId('meshtastic','abcd')]));
        """)
        self.assertEqual(result, ["meshcore:" + "ab" * 32, "meshtastic:!d3ad0001", None, None])

    def test_position_details_distinguish_fix_advert_and_arrival_times(self):
        result = self.run_tracking(["trackingPositionTime"], """
          const trackingTime=value=>String(value);
          console.log(JSON.stringify([
            trackingPositionTime({source:'cached',timestamp:10,received_at:10,fix_time_known:false}),
            trackingPositionTime({source:'meshcore_advert',timestamp:10,received_at:11,fix_time_known:false}),
            trackingPositionTime({source:'meshtastic_position',timestamp:10,received_at:10,fix_time_known:false}),
            trackingPositionTime({source:'meshtastic_position',timestamp:10,received_at:11,fix_time_known:true}),
          ]));
        """)
        self.assertEqual(result, ["Unknown · saved position", "10 · advert time", "10 · received time", "10"])

    def test_manual_tracker_accepts_both_protocols_and_rejects_partial_ids(self):
        result = self.run_tracking(['trackingId', 'trackingManualCandidate'], """
          console.log(JSON.stringify([
            trackingManualCandidate('meshcore',' AB'.trim().repeat(32)+' '),
            trackingManualCandidate('meshtastic','!ABCDEF12'),
            trackingManualCandidate('meshtastic','abcdef12'),
            trackingManualCandidate('meshcore','abc123')
          ]));
        """)
        self.assertEqual(result, [{'id': 'meshcore:'+'ab'*32, 'protocol': 'meshcore', 'node_id': 'ab'*32},
                                  {'id': 'meshtastic:!abcdef12', 'protocol': 'meshtastic', 'node_id': '!abcdef12'},
                                  {'id': 'meshtastic:!abcdef12', 'protocol': 'meshtastic', 'node_id': '!abcdef12'}, None])
