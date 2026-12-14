# SPDX-License-Identifier: GPL-3.0-only
import shutil
import subprocess
import unittest

from test_page import PAGE


@unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
class RadioPickerTest(unittest.TestCase):
    def run_picker(self, scenario):
        picker = PAGE[PAGE.index("let discovered="):PAGE.index("function updateRadioSelectionControls()")]
        submit = PAGE[PAGE.index("$('radioForm').onsubmit="):PAGE.index("function legacyDashboardState(")]
        code = """
        const assert=require('node:assert/strict');
        const fields={};
        const $=id=>fields[id]??={value:'',replaceChildren(...options){this.options=options;this.value=options[0].value;}};
        function Option(text,value){this.text=text;this.value=String(value);}
        const responseNumbers=new Intl.NumberFormat('en');
        const devices=[
          {label:'Nearby radio',transport:'ble',address:'AA:BB:CC:DD:EE:FF',protocol:'meshcore',ble_rssi:-65},
          {label:'USB debug unit',transport:'usb',address:'/dev/cu.usbmodem11201'},
          {label:'RAK4631',transport:'usb',address:'/dev/cu.usbmodem11101'}
        ];
        const saves=[],busy=false,chatBusy=false,removingRadio='',addressExamples={serial:'COM1',ble:'Bluetooth'};
        const api=async(path,body)=>{
          if(path==='/api/discover')return {devices};
          saves.push(body);
          throw new Error('Stop after capturing the save request');
        };
        $('radioForm').querySelector=()=>({disabled:false});
        const save=()=>$('radioForm').onsubmit({preventDefault(){}});
        const choose=value=>{found.value=value;found.onchange();};
        const label=$('radioLabel');
        const connection=$('radioTransport'), found=$('foundRadios'), address=$('radioAddress');
        const scan=$('discoverRadios'), firmware=$('radioProtocol');
        connection.value='usb';
        firmware.value='meshtastic';
        """ + picker + submit + """
        (async()=>{
          await scan.onclick();
        """ + scenario + """
        })().catch(error=>{console.error(error);process.exitCode=1;});
        """
        result = subprocess.run(["node", "-"], input=code, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_connection_choice_survives_mixed_discovery(self):
        self.run_picker("""
          assert.equal(found.options.length,3);
          assert.match(found.options[1].text,/usbmodem11201/);
          found.value=found.options[2].value;
          found.onchange();
          assert.equal(connection.value,'usb');
          assert.equal(address.value,'/dev/cu.usbmodem11101');
          assert.equal(firmware.value,'meshtastic');
          connection.value='ble';
          connection.onchange();
          assert.equal(address.value,'');
          assert.equal(found.options.length,2);
          assert.match(found.options[1].text,/-65 dBm/);
          found.value=found.options[1].value;
          found.onchange();
          assert.equal(address.value,devices[0].address);
          assert.equal(firmware.value,'meshcore');
          const pending=scan.onclick();
          connection.value='usb';
          connection.onchange();
          await pending;
          assert.equal(address.value,'');
          assert.equal(found.options.length,3);
          assert.equal(connection.value,'usb');
          devices.splice(1);
          await scan.onclick();
          assert.equal(found.options.length,1);
          assert.equal(connection.value,'usb');
        """)

    def test_clearing_detected_device_cannot_save_the_previous_endpoint(self):
        self.run_picker("""
          for(const transport of ['usb','ble']){
            connection.value=transport;
            connection.onchange();
            choose(found.options[1].value);
            assert.ok(address.value && label.value);
            choose('');
            await save();
            assert.deepEqual(saves,[]);
            assert.equal(address.value,'');
            assert.equal(label.value,'');
          }
        """)

    def test_clear_only_removes_fields_filled_by_the_latest_selection(self):
        self.run_picker("""
          choose(devices[1].address);
          choose(devices[2].address);
          label.value='My desk radio';
          choose('');
          assert.equal(label.value,'My desk radio');
          assert.equal(address.value,'');
          connection.value='ble';
          connection.onchange();
          assert.equal(address.value,'');
          choose(devices[0].address);
          address.value='AA:BB:CC:DD:EE:00';
          choose('');
          assert.equal(label.value,'');
          label.value='My Bluetooth radio';
          await save();
          assert.deepEqual(saves,[{op:'profile',id:'meshcore:ble:AA:BB:CC:DD:EE:00',label:label.value}]);
        """)

    def test_same_radio_has_distinct_connection_labels(self):
        start = PAGE.index("function radioOptionText(")
        label = PAGE[start:PAGE.index("\n}", start)+2]
        code = label + """
        const radioName=()=>'Desk';
        const assert=require('node:assert/strict');
        assert.match(radioOptionText('meshtastic:usb:/dev/cu.usbmodem101'),/USB/);
        assert.match(radioOptionText('meshtastic:ble:00:11:22:33:44:55'),/Bluetooth/);
        """
        result = subprocess.run(["node", "-"], input=code, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
