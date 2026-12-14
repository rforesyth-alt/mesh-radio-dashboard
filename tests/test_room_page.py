# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import PAGE, function


class RoomPageTest(unittest.TestCase):
    def test_join_uses_a_native_password_dialog_and_confirmed_radio_action(self):
        self.assertIn('<dialog id="roomJoinDialog" aria-labelledby="roomJoinTitle"', PAGE)
        self.assertIn('id="roomJoinPassword" type="password"', PAGE)
        self.assertIn("action:'room_join',args:{room_key:key,password},confirm:true", PAGE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_room_threads_keep_poster_identity_and_never_fall_back_to_another_recipient(self):
        script = "\n".join(function(name) for name in (
            "contactFor", "groupFor", "titleFor", "messageParts", "roomKeyForThread", "roomThreads",
            "canSendTo", "messageByteLimit", "operatorRecipient",
        )) + """
        const roomSessions=new Map();
        const radio='meshcore:usb:COM1',room='a'.repeat(64),author='b'.repeat(64);
        const history={rooms:{[room]:'Town room'},contacts:{[room]:'Town room',[author]:'Jo'}};
        const message={room,roomAuthor:author.slice(0,8),peer:room.slice(0,12),text:'Water: bring a bottle'};
        const thread=groupFor(message,history);
        const pane={history,profile:{id:radio},conversation:{value:thread},destination:{value:'contact:'+author}};
        const unjoined=canSendTo(thread,history,radio),recipient=operatorRecipient(pane);
        roomSessions.set(radio,{[room]:{can_post:false}});
        const readOnly=canSendTo(thread,history,radio);
        roomSessions.set(radio,{[room]:{can_post:true}});
        console.log(JSON.stringify({thread,recipient,unjoined,readOnly,joined:canSendTo(thread,history,radio),
          elsewhere:canSendTo(thread,history,'meshcore:usb:COM2'),title:titleFor(thread,history),
          parts:messageParts(message,history,thread),limit:messageByteLimit(radio,thread),threads:roomThreads(history,radio)}));
        """
        result = subprocess.run(["node", "-"], input=script, capture_output=True, encoding="utf-8", check=True, timeout=30)
        thread = "room:" + "a" * 64
        self.assertEqual(json.loads(result.stdout), {
            "thread": thread, "recipient": thread, "unjoined": False, "readOnly": False, "joined": True,
            "elsewhere": False, "title": "Town room",
            "parts": {"body": "Water: bring a bottle", "sender": "Jo", "channelSender": ""},
            "limit": 150, "threads": [thread],
        })
