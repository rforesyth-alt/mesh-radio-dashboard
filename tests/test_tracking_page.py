# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import PAGE, function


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

    def test_street_map_defaults_to_enabled(self):
        self.assertIn('id="trackingStreet" checked', PAGE)
        self.assertIn('id="streetMap" checked', PAGE)
        self.assertIn("localStorage.getItem(trackingStreetPreference)!=='false'", PAGE)
        self.assertIn("localStorage.setItem(trackingStreetPreference,String($('trackingStreet').checked))", PAGE)

    def test_discovered_trackers_collapse_expand_and_survive_refresh(self):
        result = self.run_tracking(["trackingFirmware", "trackingTime", "discoveredTrackerSummary",
                                    "discoveredTrackerFacts", "visibleDiscoveredTrackers", "renderDiscoveredTrackers"], """
          class Element {
            constructor(tag){this.tag=tag;this.dataset={};this.children=[];this.attrs={};}
            append(...children){this.children.push(...children);}
            replaceChildren(...children){this.children=children;}
            setAttribute(key,value){this.attrs[key]=value;}
            querySelectorAll(tag){return this.children.flatMap(child=>[
              ...(child.tag===tag?[child]:[]),...child.querySelectorAll(tag)]);}
            focus(){document.activeElement=this;}
          }
          const document={createElement:tag=>new Element(tag),activeElement:null};
          const elements={};
          const $=id=>elements[id]??(elements[id]=new Element('div'));
          let discoveredTrackerSignature='';
          const discoveredTrackerExpanded=new Set();
          const a={id:'meshcore:abc',label:'Field sensor',node_id:'abc',protocol:'meshcore',
            role:'Sensor',classification:'possible_tracker',reason:'Sensor advert',battery_percent:84,last_heard:100,
            latest:{lat:29.5,lon:-98.5,source:'cached'},cached:true};
          const b={id:'meshtastic:!1234',label:'Other tracker',node_id:'!1234',
            protocol:'meshtastic',role:'Client',classification:'other',reason:'Position report',battery_v:3.987,last_heard:100,latest:{lat:30,lon:-98}};
          const trackingSnapshot={discovered:[a,b],connected_receivers:['receiver']};
          $('discoveredShowOther').checked=true;
          let tracked=null;
          const openDiscoveredTracker=node=>{tracked=node.id;};
          const rows=()=>$('discoveredTrackerList').children;
          const state=()=>rows().map(row=>[row.children[0].attrs['aria-expanded'],row.children[2].hidden]);
          renderDiscoveredTrackers();
          const initial=state();
          const summaries=rows().map(row=>row.children[0].children[0].children[1].textContent);
          const controlLinked=rows()[0].children[0].attrs['aria-controls']===rows()[0].children[2].id;
          rows()[0].children[0].onclick();
          rows()[0].children[0].focus();
          const expanded=state();
          a.battery_percent=83;
          renderDiscoveredTrackers();
          const refreshed=state();
          const focusRestored=document.activeElement===rows()[0].children[0];
          const details=rows()[0].children[2].children.map(child=>child.textContent);
          rows()[0].children[1].onclick();
          rows()[0].children[0].onclick();
          const collapsed=state();
          rows()[0].children[0].onclick();
          trackingSnapshot.discovered=[b];
          renderDiscoveredTrackers();
          console.log(JSON.stringify({initial,summaries,controlLinked,expanded,refreshed,
            focusRestored,details,tracked,collapsed,remaining:state(),expandedCount:discoveredTrackerExpanded.size}));
        """)
        self.assertEqual(result["initial"], [["false", True], ["false", True]])
        self.assertEqual(result["summaries"], ["Sensor (possible tracker) · MeshCore · 84%", "Client · Meshtastic · 3.99 V"])
        self.assertTrue(result["controlLinked"])
        self.assertEqual(result["expanded"], [["true", False], ["false", True]])
        self.assertEqual(result["refreshed"], result["expanded"])
        self.assertTrue(result["focusRestored"])
        self.assertIn("MeshCore · abc", result["details"])
        self.assertIn("Battery 83%", result["details"][1])
        self.assertIn("Saved position:", result["details"][1])
        self.assertTrue(result["details"][2].startswith("Known from radio cache"))
        self.assertEqual(result["tracked"], "meshcore:abc")
        self.assertEqual(result["collapsed"], result["initial"])
        self.assertEqual(result["remaining"], [["false", True]])
        self.assertEqual(result["expandedCount"], 0)

    def test_discovery_filter_hides_other_and_unknown_nodes_by_default(self):
        result = self.run_tracking(["visibleDiscoveredTrackers"], """
          const checkbox={checked:false};
          const $=()=>checkbox;
          const point={lat:29,lon:-98};
          const trackingSnapshot={discovered:[
            {id:'client',classification:'other',latest:point},
            {id:'sensor',classification:'possible_tracker'},
            {id:'router',classification:'other',latest:point},
            {id:'unknown',classification:'unknown',latest:point},
            {id:'tracker',classification:'tracker'},
            {id:'room',classification:'other'}
          ]};
          const defaults=visibleDiscoveredTrackers().map(n=>n.id);
          checkbox.checked=true;
          const all=visibleDiscoveredTrackers().map(n=>n.id);
          checkbox.checked=false;
          console.log(JSON.stringify([defaults,all,visibleDiscoveredTrackers().map(n=>n.id)]));
        """)
        self.assertEqual(result, [["tracker", "sensor"],
                                  ["tracker", "sensor", "client", "router", "unknown"],
                                  ["tracker", "sensor"]])
        self.assertIn('id="discoveredShowOther">', PAGE)
        self.assertIn("const discovered=visibleDiscoveredTrackers().filter", PAGE)
        self.assertIn("...visibleDiscoveredTrackers()].map", PAGE)
