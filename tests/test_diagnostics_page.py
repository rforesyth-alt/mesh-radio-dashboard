# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import PAGE, function


class DiagnosticsPageTest(unittest.TestCase):
    def test_receive_log_uses_a_keyboard_scrollable_table_and_authenticated_poll(self):
        self.assertRegex(PAGE, r'id="diagnosticsPacketLog"[^>]*tabindex="0"[^>]*aria-labelledby="diagnosticsPacketHeading"')
        self.assertIn('<th scope="col" data-metric-help="rssi">RSSI</th>', PAGE)
        self.assertIn("api('/api/diagnostics',undefined,radio)", PAGE)

    def test_waterfall_help_is_accessible_and_describes_the_actual_chart(self):
        self.assertRegex(PAGE, r'<button[^>]*class="section-help-button"[^>]*aria-describedby="signalWaterfallHelp"')
        self.assertRegex(PAGE, r'id="signalWaterfallHelp"[^>]*role="tooltip" hidden')
        self.assertIn("newest at the top, oldest at the bottom", PAGE)
        self.assertIn("brighter means more packets", PAGE)
        self.assertIn("not a live frequency spectrum scan", PAGE)
        self.assertIn("setupSectionHelp(root)", PAGE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_section_help_hover_focus_touch_and_dismissal(self):
        source = function("setupSectionHelp") + function("bindSectionHelpDismissal") + """
        let activeSectionHelp=null;
        function positionSectionHelp(){}
        const assert = require('node:assert/strict');
        function target(){
          const listeners={};
          return {addEventListener:(name,fn)=>listeners[name]=fn,
            fire:(name,event={})=>listeners[name](event)};
        }
        const button=target(),tooltip={hidden:true},root=target(),document=target(),window=target();
        root.querySelector=selector=>selector==='.section-help-button'?button:tooltip;
        root.contains=target=>[root,button,tooltip].includes(target);
        root.closest=()=>null;
        setupSectionHelp(root);
        bindSectionHelpDismissal();
        root.fire('pointerenter',{pointerType:'mouse'});
        assert.equal(tooltip.hidden,false);
        root.fire('pointerleave',{pointerType:'mouse'});
        assert.equal(tooltip.hidden,true);
        button.fire('focus');
        assert.equal(tooltip.hidden,false);
        document.fire('keydown',{key:'Escape'});
        assert.equal(tooltip.hidden,true);
        button.fire('blur');
        button.fire('focus');
        assert.equal(tooltip.hidden,false);
        button.fire('blur');
        assert.equal(tooltip.hidden,true);
        root.fire('pointerenter',{pointerType:'touch'});
        assert.equal(tooltip.hidden,true);
        button.fire('click');
        assert.equal(tooltip.hidden,false);
        document.fire('pointerdown',{target:tooltip});
        assert.equal(tooltip.hidden,false);
        document.fire('pointerdown',{target:{}});
        assert.equal(tooltip.hidden,true);
        // Clicking help inside a collapsed summary must never expand it.
        root.closest=selector=>selector==='summary'?{}:null;
        let prevented=false,stopped=false;
        button.fire('click',{preventDefault:()=>prevented=true,stopPropagation:()=>stopped=true});
        assert.equal(prevented,true);assert.equal(stopped,true);assert.equal(tooltip.hidden,false);
        """
        subprocess.run(["node", "-"], input=source, capture_output=True, encoding="utf-8", check=True, timeout=15)

    def test_priority_help_is_shared_across_readings(self):
        for key in ("noise", "rssi", "snr", "airtime", "channelUse", "packetLog",
                    "receiveErrors", "packetRate", "bluetooth", "battery"):
            with self.subTest(key=key):
                self.assertIn(f"  {key}:[", PAGE)
        self.assertIn('data-metric-help="noise"', PAGE)
        self.assertIn('data-metric-help="airtime"', PAGE)
        self.assertIn('data-metric-help="packetLog"', PAGE)
        self.assertIn("if(key==='recv_errors')setMetricHelp(dt,'receiveErrors'", PAGE)
        self.assertIn("'BLE advertisement RSSI':'bluetooth'", PAGE)
        self.assertIn("core?'packetRate':'airtime'", PAGE)
        self.assertIn('if(label.dataset.helpKey===key&&label.dataset.helpName===name)return;', PAGE)

    def test_priority_two_help_covers_network_and_connectivity(self):
        for key in ("tracePath", "hops", "nodeRole", "nearbyNodes", "lastHeard",
                    "regionScope", "advertise", "tracking"):
            with self.subTest(key=key):
                self.assertIn(f"  {key}:[", PAGE)
                if key != "regionScope":
                    self.assertIn(f'data-metric-help="{key}"', PAGE)
        self.assertIn("setMetricHelp($('nearbyHeading'),'nearbyNodes'", PAGE)
        self.assertIn('id="nodeTraceHeading"><span data-metric-help="tracePath"', PAGE)
        self.assertIn('id="operatorAdvertTitle" data-metric-help="advertise"', PAGE)
        self.assertIn('class="nearby-mobile-help"', PAGE)
        scope = function("channelScopeControls")
        self.assertIn("details.querySelector('.scope-current')", scope)
        self.assertIn("details.querySelectorAll('.scope-fields button')", scope)
        self.assertIn("setMetricHelp(details.querySelector('.scope-help-label'),'regionScope','Region scope')", scope)
        self.assertIn("summary.textContent=label+(dirty()?' · Unsaved change':'')", scope)

    def test_priority_three_help_covers_radio_settings(self):
        for key in ("spreadingFactor", "bandwidth", "codingRate", "txPower",
                    "frequencySlot", "modemPreset", "hopLimit", "rebroadcastMode", "channelSlots"):
            with self.subTest(key=key):
                self.assertIn(f"  {key}:[", PAGE)
                self.assertIn(f'data-metric-help="{key}"', PAGE)
        self.assertIn("radioSettingHelpKeys[entry.id]", function("editableField"))
        self.assertIn("setMetricHelp(heading,helpKey,entry.label,control.id)", function("editableField"))
        self.assertIn("radioSettingLabelHelpKeys[label]", function("renderSettingSections"))
        self.assertIn("radioSettingHelpKeys[key]", function("responseFields"))
        self.assertIn("radioSettingHelpKeys[key]", function("renderRadioReadings"))
        for target in ("roomHostSpread", "roomHostBandwidth", "roomHostCoding", "loraPreset",
                       "loraSlot", "loraHopLimit", "loraTxPower", "meshtasticRebroadcastMode"):
            with self.subTest(target=target):
                self.assertIn(f'data-help-for="{target}"><label for="{target}">', PAGE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_metric_help_reuses_controls_and_assigns_unique_descriptions(self):
        source = function("setMetricHelp") + """
        const assert=require('node:assert/strict');
        const metricHelpContent={rssi:['Strength','Interpretation'],snr:['Noise']};
        let sectionHelpSequence=0,setupCount=0;
        const document={createElement:tag=>({tag,dataset:{},children:[],attrs:{},
          append(...children){this.children.push(...children);},replaceChildren(...children){this.children=children;},
          setAttribute(key,value){this.attrs[key]=value;}})};
        const setupSectionHelp=()=>setupCount++;
        const first=document.createElement('dt'),second=document.createElement('th');
        setMetricHelp(first,'rssi','RSSI');setMetricHelp(second,'rssi','RSSI');
        const [text,button,tooltip]=first.children[0].children;
        assert.equal(text.textContent,'RSSI');assert.equal(button.attrs['aria-describedby'],tooltip.id);
        assert.equal(tooltip.attrs.role,'tooltip');assert.equal(tooltip.hidden,true);
        assert.equal(tooltip.children.length,2);
        assert.notEqual(tooltip.id,second.children[0].children[2].id);
        const previous=first.children[0];
        setMetricHelp(first,'rssi','RSSI');assert.equal(first.children[0],previous);assert.equal(setupCount,2);
        setMetricHelp(first,'snr','SNR');assert.notEqual(first.children[0],previous);assert.equal(setupCount,3);
        const setting=document.createElement('div');
        setMetricHelp(setting,'rssi','Signal','settingsSignal');
        const [fieldLabel,helpButton]=setting.children[0].children;
        assert.equal(fieldLabel.tag,'label');assert.equal(fieldLabel.htmlFor,'settingsSignal');
        assert.equal(helpButton.tag,'button');assert.equal(fieldLabel.children.length,0);
        """
        subprocess.run(["node", "-"], input=source, capture_output=True, encoding="utf-8", check=True, timeout=15)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_help_popup_stays_inside_viewport(self):
        source = function("positionSectionHelp") + """
        const assert=require('node:assert/strict');
        const window={innerWidth:360,innerHeight:640};
        const root={getBoundingClientRect:()=>({left:330,top:590,bottom:615})};
        const tooltip={offsetWidth:320,offsetHeight:160,style:{}};
        positionSectionHelp(root,tooltip);
        assert.equal(tooltip.style.left,'28px');
        assert.equal(tooltip.style.top,'430px');
        root.getBoundingClientRect=()=>({left:20,top:60,bottom:84});
        positionSectionHelp(root,tooltip);
        assert.equal(tooltip.style.left,'20px');
        assert.equal(tooltip.style.top,'84px');
        """
        subprocess.run(["node", "-"], input=source, capture_output=True, encoding="utf-8", check=True, timeout=15)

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
