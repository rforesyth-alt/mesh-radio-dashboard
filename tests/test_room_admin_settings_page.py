# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import function, page_code


class RoomAdminSettingsPageTest(unittest.TestCase):
    def test_remote_settings_are_in_the_admin_dialog_and_require_confirmation(self):
        tools = page_code(r'(?s)<div class="room-dialog-section" id="roomAdminTools" hidden>.*?</dialog>')
        self.assertRegex(tools, r'id="readRoomAdminSettings"')
        self.assertRegex(tools, r'<form method="post" id="roomAdminSettings"[^>]*\bhidden>')
        self.assertRegex(tools, r'id="roomSettingsOnUsb"')
        self.assertNotIn('type="password"', tools)
        for action in ("room_admin_settings", "room_admin_save_settings"):
            request = page_code(r"api\('/api/action',\{action:'" + action + r"'.*?\},id\)")
            self.assertIn("confirm:true", request)
        form = page_code(r"(?ms)^roomAdminSettings\.onsubmit=event=>\{.*?^\};")
        self.assertIn("window.confirm(", form)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_only_advertised_settings_can_be_changed(self):
        script = function("roomHostChanges") + """
          const messageBytes=text=>new TextEncoder().encode(text).length;
          const values={name:'Town hall',allow_read_only:false,radio:null};
          const snapshot={name:'Town hall',allow_read_only:false,editable:['name']};
          const draft={...values,name:'New room',allow_read_only:true,guest_password:'ignored'};
          console.log(JSON.stringify([
            roomHostChanges(values,snapshot,snapshot.editable),
            roomHostChanges(draft,snapshot,snapshot.editable),
            roomHostChanges(draft,snapshot,[]),
          ]));
        """
        result = subprocess.run(["node", "-"], input=script, capture_output=True, encoding="utf-8",
                                check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), [{}, {"name": "New room"}, {}])

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_partial_save_keeps_the_unsaved_edit_and_updates_readback(self):
        script = function("roomAdminSaveResult") + """
          const snapshot={name:'Town hall',allow_read_only:true,editable:['name','allow_read_only']};
          const changes={name:'New room',allow_read_only:false};
          const result={name:'New room',applied:['name'],unconfirmed:['allow_read_only']};
          console.log(JSON.stringify(roomAdminSaveResult(snapshot,changes,result)));
        """
        result = subprocess.run(["node", "-"], input=script, capture_output=True, encoding="utf-8",
                                check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), {
            "current": {"name": "New room", "allow_read_only": True, "editable": ["name", "allow_read_only"]},
            "remaining": {"allow_read_only": False},
        })
