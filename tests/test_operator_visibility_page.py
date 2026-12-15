# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import function


@unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
class OperatorVisibilityTest(unittest.TestCase):
    def evaluate(self, names, script):
        result = subprocess.run(["node", "-"], input="\n".join(map(function, names)) + "\n" + script,
                                capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_panel_limit_old_preferences_and_explicit_empty_selection(self):
        selections = self.evaluate(["visibleOperatorRadioIds"], """
            const operatorPanelLimit=6;
            const profiles='abcdefgh'.split('').map(id=>({id}));
            let operatorVisibleRadios=null;
            const results=[visibleOperatorRadioIds()];
            operatorVisibleRadios=[];
            results.push(visibleOperatorRadioIds());
            operatorVisibleRadios=['h','e','a','h','gone','g','f','b','c','d'];
            results.push(visibleOperatorRadioIds());
            console.log(JSON.stringify(results));
        """)
        self.assertEqual(selections, [list("abcdef"), [], list("heagfb")])

    def test_chooser_status_tracks_each_radio(self):
        states = self.evaluate(["setIndicator", "updateOperatorChoiceStatuses"], """
            const badges=['a','b','c'].map(radio=>({dataset:{radio}}));
            const operatorRadioChoices={querySelectorAll:()=>badges};
            const radioConnections=new Map([['b',false],['a',true]]);
            function snapshot(){
                updateOperatorChoiceStatuses();
                return badges.map(b=>[b.textContent,b.dataset.tone]);
            }
            const initial=snapshot();
            radioConnections.set('a',false);
            radioConnections.set('b',true);
            console.log(JSON.stringify([initial,snapshot()]));
        """)
        connected, disconnected = ["Connected", "good"], ["Disconnected", "bad"]
        unknown = ["Status unknown", "neutral"]
        self.assertEqual(states, [[connected, disconnected, unknown], [disconnected, connected, unknown]])

    def test_chooser_presets_handle_status_changes_and_keep_custom_choices(self):
        selections = self.evaluate(["updateOperatorRadioChoices"], """
            const choices='abcdefgh'.split('').map(value=>({value,checked:false}));
            const operatorPanelLimit=6;
            const operatorRadioChoices={querySelectorAll:()=>choices};
            const operatorRadioPreset={value:'connected'};
            const radioConnections=new Map([['b',true],['h',true],['c',false]]);
            const count={};
            const $=()=>count;
            function snapshot(){
                updateOperatorRadioChoices();
                return choices.filter(input=>input.checked).map(input=>input.value).join('');
            }
            const results=[snapshot()];
            radioConnections.set('b',false);
            results.push(snapshot());
            operatorRadioPreset.value='saved';
            results.push(snapshot());
            operatorRadioPreset.value='custom';
            choices[0].checked=false;
            choices[7].checked=true;
            radioConnections.set('a',true);
            results.push(snapshot());
            console.log(JSON.stringify(results));
        """)
        self.assertEqual(selections, ["bh", "h", "abcdef", "bcdefh"])

    def test_hidden_panel_cannot_mark_a_message_seen(self):
        seen = self.evaluate(["operatorShowsMessage"], """
            const operatorPanels=new Map();
            const document={hidden:false}, selected='Operator Mode';
            const groupFor=message=>message.thread;
            let visibleIds=['radio'];
            const visibleOperatorRadioIds=()=>visibleIds;
            const pane={card:{hidden:true},conversation:{value:'channel:0'}};
            operatorPanels.set('radio',pane);
            const hidden=Boolean(operatorShowsMessage('radio',{thread:'channel:0'},{}));
            pane.card.hidden=false;
            const visible=Boolean(operatorShowsMessage('radio',{thread:'channel:0'},{}));
            visibleIds=[];
            const syncHidden=Boolean(operatorShowsMessage('radio',{thread:'channel:0'},{}));
            console.log(JSON.stringify([hidden,visible,syncHidden]));
        """)
        self.assertEqual(seen, [False, True, False])

    def test_channel_use_display_preserves_raw_percentage(self):
        results = self.evaluate(["updateOperatorReadings", "overviewMetrics", "overviewLoRaReadings",
                                 "formatOverviewReading", "channelUseTone", "setIndicator"], """
            const id='meshtastic:test', overviewByRadio=new Map();
            const document={createElement:()=>({dataset:{}})};
            const readingTone=()=>'neutral', operationsTime=()=>'now';
            const responseNumbers={format:String};
            const readings={replaceChildren(badge){this.badge=badge}, append(){}};
            const pane={profile:{id},readings};
            console.log(JSON.stringify([2.1366668,0,9.96].map(channel_utilization=>{
                const radio=Object.freeze({channel_utilization});
                overviewByRadio.set(id,{data:{get_stats_radio:{data:radio}},battery:{},checkedAt:new Date()});
                updateOperatorReadings(pane);
                return [readings.badge.textContent,radio.channel_utilization];
            })));
        """)
        self.assertEqual(results, [["Channel use 2.1%", 2.1366668], ["Channel use 0.0%", 0],
                                   ["Channel use 10.0%", 9.96]])
