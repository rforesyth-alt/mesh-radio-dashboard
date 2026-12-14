# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import PAGE, function, page_code


class RoomManagementPageTest(unittest.TestCase):
    def test_creation_is_a_separate_verified_usb_workflow(self):
        self.assertIn('id="createRoom" type="button">Create room</button>', PAGE)
        self.assertIn('href="https://flasher.meshcore.io/"', PAGE)
        self.assertIn("api('/api/room-host/ports',undefined,null)", PAGE)
        self.assertIn("api('/api/room-host',{operation:'read',address},null)", PAGE)
        self.assertIn("operation:'save',address,expected_key:device.room_key,changes,confirm:true", PAGE)
        self.assertIn("operation:'announce',address,expected_key:device.room_key,confirm:true", PAGE)

    def test_room_tools_are_available_in_both_conversation_views(self):
        self.assertIn('class="manage-room-button" type="button">Manage room</button>', PAGE)
        self.assertIn('aria-labelledby="roomAdminTitle"', PAGE)
        self.assertIn('id="roomAdminPassword" type="password"', PAGE)
        self.assertIn("openRoomAdmin(id,thread)", function("mountRoomControls"))
        login = page_code(r"api\('/api/action',\{action:'room_admin_login'.*?\},id\)")
        self.assertIn("confirm:true", login)
        status = page_code(r"api\('/api/action',\{action:'room_admin_status'.*?\},id\)")
        self.assertIn("confirm:true", status)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_host_form_submits_only_valid_requested_changes(self):
        script = function("roomHostChanges") + """
          const messageBytes=text=>new TextEncoder().encode(text).length;
          const current={name:'Town hall',allow_read_only:false};
          const keep={name:'Town hall',admin_password:'',guest_password:'',allow_read_only:false};
          const results=[roomHostChanges(keep,current),
            roomHostChanges({...keep,name:' New room ',guest_password:'abc',allow_read_only:true},current)];
          for (const field of [
            {...keep,name:'\\nreboot'}, {...keep,name:'🧭'.repeat(9)},
            {...keep,admin_password:'a\\nreboot'}, {...keep,guest_password:'🔒'.repeat(4)}
          ]) {
            try {roomHostChanges(field,current);results.push(false);} catch {results.push(true);}
          }
          console.log(JSON.stringify(results));
        """
        result = subprocess.run(["node", "-"], input=script, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), [{}, {"name": "New room", "guest_password": "abc",
                                                         "allow_read_only": True}, True, True, True, True])
