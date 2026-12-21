# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import unittest

from test_page import function


@unittest.skipUnless(shutil.which('node'), 'Node.js is not installed')
class WeatherPageTest(unittest.TestCase):
    def run_weather(self, names, script):
        result = subprocess.run(['node', '-'], input='\n'.join(map(function, names)) + '\n' + script,
                                capture_output=True, encoding='utf-8', check=True, timeout=20)
        return json.loads(result.stdout)

    def test_history_uses_real_zero_values_and_chronological_order(self):
        points = self.run_weather(['weatherChartPoints'], '''
          console.log(JSON.stringify(weatherChartPoints([
            {timestamp:12,metrics:{temperature_c:10}},
            {timestamp:9,metrics:{temperature_c:0}},
            {timestamp:10,metrics:{battery_v:4}},
            {timestamp:11,metrics:{temperature_c:null}}
          ],'temperature_c')));
        ''')
        self.assertEqual(points, [{'time': 9000, 'value': 0}, {'time': 12000, 'value': 10}])

    def test_map_matches_protocol_and_full_public_key(self):
        result = self.run_weather(['trackingId', 'weatherNodeFor'], '''
          const weatherNodes=[{id:'meshcore:'+'ab'.repeat(32),label:'Core'},
                              {id:'meshtastic:!12345678',label:'Tastic'}];
          console.log(JSON.stringify([
            weatherNodeFor({id:'abab',details:{public_key:'AB'.repeat(32)}},true)?.label,
            weatherNodeFor({id:'!12345678'},false)?.label,
            weatherNodeFor({id:'!12345678'},true)?.label??null
          ]));
        ''')
        self.assertEqual(result, ['Core', 'Tastic', None])
