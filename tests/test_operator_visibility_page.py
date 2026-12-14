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
