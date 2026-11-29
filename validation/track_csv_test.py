#!/usr/bin/env python3
"""Exercise ordered CSV import through the actual native and installed CLI."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT/'tools'))
import moonground_cli as manager
import moonground_jobs as jobs
import package_cli as packager

BIN = Path(os.environ.get('MOONGROUND_CLI', str(ROOT/'_build/native/release/build/cmd/main/main.exe'))).resolve()
DATA = ROOT/'examples'


class TrackImport(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='moonground-tracks-')
        self.root = Path(self.temp.name)/'space \u6d4b\u8bd5'
        self.root.mkdir()
        self.source = self.root/'tracks.csv'
        self.source.write_bytes((DATA/'tracks.csv').read_bytes())
        self.config = self.root/'config.json'
        self.config.write_bytes((DATA/'tracks-config.json').read_bytes())
        self.output = self.root/'input.ndjson'

    def tearDown(self):
        self.temp.cleanup()

    def test_import_matches_independently_constructed_native_replay(self):
        result = jobs.import_tracks_csv(self.source, self.config, self.output)
        self.assertEqual((result['frames'], result['observations'], result['lost'], result['removed'], result['empty_frames']), (6, 7, 1, 1, 1))
        self.assertEqual(result['sha256'], hashlib.sha256(self.output.read_bytes()).hexdigest())
        frames = [
            dict(timestamp_us='0', observations=[dict(track_id=1,point=[1,2]),dict(track_id=2,point=[3,4])]),
            dict(timestamp_us='200000', observations=[dict(track_id=1,point=[1,2]),dict(track_id=2,point=[3,4])]),
            dict(timestamp_us='400000', observations=[dict(track_id=1,point=[1,2])],lost=[2]),
            dict(timestamp_us='600000', observations=[dict(track_id=1,point=[1,2])],removed=[2]),
            dict(timestamp_us='800000', observations=[dict(track_id=1,point=[1,2])]),
            dict(timestamp_us='1000000', observations=[]),
        ]
        expected = self.config.read_bytes().rstrip()+b'\n'+b''.join(json.dumps(frame,separators=(',',':')).encode()+b'\n' for frame in frames)
        def native(source):
            return subprocess.run([str(BIN),'--stream'],input=source,stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True).stdout
        self.assertEqual(native(self.output.read_bytes()),native(expected))
        replay = self.root/'replay.sqlite'
        job = jobs.replay(BIN,self.output,replay)
        exported = self.root/'measurements.ndjson'
        jobs.export(replay,exported)
        self.assertTrue(job['complete'])
        self.assertEqual(job['frames'],6)
        self.assertEqual(exported.read_bytes(),native(expected))

    def test_large_exact_timestamp_and_optional_action(self):
        self.source.write_bytes(b'\xef\xbb\xbftrack_id,y,timestamp_us,x\r\n1,2,9007199254740993,"1"\r\n1,2,9007199254940993,1\r\n')
        jobs.import_tracks_csv(self.source,self.config,self.output)
        frames = [json.loads(row) for row in self.output.read_bytes().splitlines()[1:]]
        self.assertEqual([row['timestamp_us'] for row in frames],['9007199254740993','9007199254940993'])
        subprocess.run([str(BIN),'--stream'],input=self.output.read_bytes(),stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True)

    def test_invalid_configuration_is_rejected(self):
        for raw in [b'{"session_id":"x","mode":"ground","mode":"pixel"}',
                    b'{"session_id":"x","mode":"unknown"}', b'{"mode":"ground"}',
                    b'{"session_id":"x",\n"mode":"ground"}']:
            with self.subTest(raw=raw):
                self.config.write_bytes(raw)
                with self.assertRaises(ValueError):jobs.import_tracks_csv(self.source,self.config,self.output)
                self.assertFalse(self.output.exists())

    def test_pixel_coordinates_use_the_supplied_calibration(self):
        header=(DATA/'warehouse.ndjson').read_bytes().splitlines()[0]
        self.config.write_bytes(header+b'\n')
        self.source.write_bytes(b'timestamp_us,track_id,x,y\n0,1,120,240\n200000,1,135,240\n')
        jobs.import_tracks_csv(self.source,self.config,self.output)
        expected=header+b'\n'+b'\n'.join((DATA/'warehouse.ndjson').read_bytes().splitlines()[1:3])+b'\n'
        def native(data):
            return subprocess.run([str(BIN),'--stream'],input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True).stdout
        self.assertEqual(native(self.output.read_bytes()),native(expected))

    def test_malformed_input_never_publishes_an_output(self):
        cases = {
            'header': b'timestamp_us,track_id,x,x\n0,1,1,2\n',
            'extra-column': b'timestamp_us,track_id,x,y,confidence\n0,1,1,2,0.9\n',
            'empty': b'timestamp_us,track_id,x,y\n',
            'order': b'timestamp_us,track_id,x,y\n1,1,1,2\n0,1,1,2\n',
            'duplicate': b'timestamp_us,track_id,x,y,action\n0,1,1,2,observe\n0,1,,,lost\n',
            'empty-with-target': b'timestamp_us,track_id,x,y,action\n0,,,,empty\n0,1,1,2,observe\n',
            'bad-action': b'timestamp_us,track_id,x,y,action\n0,1,1,2,guess\n',
            'lost-coordinates': b'timestamp_us,track_id,x,y,action\n0,1,1,2,lost\n',
            'timestamp-range': b'timestamp_us,track_id,x,y\n9223372036854775808,1,1,2\n',
            'noncanonical-id': b'timestamp_us,track_id,x,y\n0,01,1,2\n',
            'infinity': b'timestamp_us,track_id,x,y\n0,1,1e999,2\n',
            'underflow': b'timestamp_us,track_id,x,y\n0,1,1e-999,2\n',
            'non-json-number': b'timestamp_us,track_id,x,y\n0,1,+1,2\n',
            'bad-csv': b'timestamp_us,track_id,x,y\n0,1,"broken,2\n',
            'bad-utf8': b'timestamp_us,track_id,x,y\n0,1,\xff,2\n',
        }
        for name,data in cases.items():
            with self.subTest(name=name):
                self.source.write_bytes(data)
                with self.assertRaises(ValueError):jobs.import_tracks_csv(self.source,self.config,self.output)
                self.assertFalse(self.output.exists())
                self.assertEqual(self.source.read_bytes(),data)
                self.assertFalse(list(self.root.glob('.moonground-import-*')))

    def test_existing_paths_and_publication_failure_preserve_data(self):
        self.output.write_bytes(b'keep\n')
        with self.assertRaises(ValueError):jobs.import_tracks_csv(self.source,self.config,self.output)
        self.assertEqual(self.output.read_bytes(),b'keep\n')
        with self.assertRaises(ValueError):jobs.import_tracks_csv(self.source,self.config,self.source)
        self.output.unlink()
        with mock.patch.object(jobs.os,'link',side_effect=OSError('publication failed')):
            with self.assertRaises(OSError):jobs.import_tracks_csv(self.source,self.config,self.output)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.root.glob('.moonground-import-*')))

    def test_frame_identity_limit_does_not_publish_partial_output(self):
        with self.source.open('w',encoding='utf-8',newline='') as stream:
            stream.write('timestamp_us,track_id,x,y\n')
            for track in range(1,10002):
                stream.write('0,{0},1,2\n'.format(track))
        with self.assertRaises(ValueError):jobs.import_tracks_csv(self.source,self.config,self.output)
        self.assertFalse(self.output.exists())

    def test_changed_source_is_rejected(self):
        original=jobs.digest_file
        calls=0
        def changed(path,*arguments):
            nonlocal calls
            if path.resolve()==self.source.resolve():
                calls+=1
                if calls==2:
                    with self.source.open('ab') as stream:
                        stream.write(b'\n')
            return original(path,*arguments)
        with mock.patch.object(jobs,'digest_file',side_effect=changed):
            with self.assertRaises(ValueError):jobs.import_tracks_csv(self.source,self.config,self.output)
        self.assertEqual(calls,2)
        self.assertFalse(self.output.exists())

    def test_installed_cli_import_replay_evaluation_and_output_protection(self):
        bundle = packager.create_bundle(BIN,self.root/'bundle',packager.module_version(),'0'*40,True)
        prefix = self.root/'installed'
        manager.install_archive(prefix,self.root/'bundle'/bundle['archive'],bundle['sha256'])
        command = [sys.executable,str(ROOT/'tools/moonground_cli.py'),'--prefix',str(prefix)]
        def run(*arguments, code=0):
            result=subprocess.run(command+list(arguments),stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            self.assertEqual(result.returncode,code,result.stderr.decode('utf-8','replace'))
            return result
        run('import-tracks','--csv',str(self.source),'--configuration',str(self.config),'--output',str(self.output))
        state=self.root/'job.sqlite'
        run('replay','--input',str(self.output),'--state',str(state))
        report=self.root/'evaluation.json'
        run('evaluate','--state',str(state),'--references',str(DATA/'tracks-reference.ndjson'),
            '--requirements',str(DATA/'tracks-requirements.json'),'--output',str(report))
        self.assertTrue(json.loads(report.read_bytes())['acceptance']['accepted'])
        protected=prefix/'versions'/'unexpected'
        run('import-tracks','--csv',str(self.source),'--configuration',str(self.config),'--output',str(protected),code=2)
        self.assertFalse(protected.exists())
        self.assertFalse(list(prefix.rglob('__pycache__')))


if __name__ == '__main__':
    unittest.main()
