# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import function


class MessageChronologyPageTest(unittest.TestCase):
    def test_both_conversation_views_follow_the_journal(self):
        self.assertTrue("conversationMessages(inbox,active)" in function("renderChat"),
                        "Messages must read in journal order.")
        self.assertTrue("conversationMessages(history,conversation)" in function("updateOperatorHistory"),
                        "Operator Mode must read in journal order.")

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_search_uses_local_chronology_without_changing_display_times(self):
        script = function("searchSavedMessages") + """
        const mentionMatcher=()=>()=>false;
        const radioName=id=>id;
        const groupFor=()=> 'channel:0';
        const messageParts=message=>({body:message.text,sender:'Node'});
        const conversationLabel=()=> 'Public';
        const radios=[
          {profile:{id:'one'},history:{messages:[
            {text:'wrong future',time:90000},
            {text:'legacy reply',time:1000,out:true},
            {text:'incoming',time:20000,loggedAt:2000},
            {text:'local send',time:4000,loggedAt:4000,out:true}
          ]}},
          {profile:{id:'two'},history:{messages:[
            {text:'other radio',time:1,loggedAt:3000}
          ]}}
        ];
        console.log(JSON.stringify(searchSavedMessages(radios,'','all').map(({message})=>[message.text,message.time])));
        """
        response = subprocess.run(["node", "-"], input=script, capture_output=True, encoding="utf-8",
                                  check=True, timeout=30)
        self.assertEqual(json.loads(response.stdout), [
            ["local send", 4000], ["other radio", 1], ["incoming", 20000],
            ["legacy reply", 1000], ["wrong future", 90000],
        ])

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_fallback_messages_and_traffic_use_local_time(self):
        script = "\n".join(function(name) for name in ("insertJournalMessage", "loggedMessageTime")) + """
        const legacy={text:'older unknown',time:90000};
        const fallback={text:'browser-only',time:100,loggedAt:2000,localOnly:true};
        const server={text:'shared send',time:3000,loggedAt:3000,out:true};
        const tie={text:'same millisecond',time:500,loggedAt:3000};
        const messages=[legacy,server];
        insertJournalMessage(messages,fallback);
        insertJournalMessage(messages,tie);
        console.log(JSON.stringify({
          order:messages.map(message=>message.text),
          traffic:messages.map(loggedMessageTime),
          legacySend:loggedMessageTime({out:true,time:1000})
        }));
        """
        response = subprocess.run(["node", "-"], input=script, capture_output=True, encoding="utf-8",
                                  check=True, timeout=30)
        self.assertEqual(json.loads(response.stdout), {
            "order": ["older unknown", "browser-only", "shared send", "same millisecond"],
            "traffic": [None, 2000, 3000, 3000], "legacySend": 1000,
        })
