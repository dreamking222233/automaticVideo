import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

import httpx

from app import pipeline, store
from app.providers import cos_store as cos


class RetentionTests(unittest.TestCase):
    def test_render_retry_needs_cloud_result(self):
        video = {'id': 'v', 'batch_id': 'b', 'stale': False}
        with tempfile.TemporaryDirectory() as tmp, patch.object(cos, 'enabled', return_value=True), \
                patch.object(store, 'video_dir', return_value=Path(tmp)), patch.object(store, 'get_video', return_value=video), \
                patch.object(store, 'update_video') as update, patch.object(cos, 'put_file') as put:
            (Path(tmp) / 'output.mp4').touch()
            put.side_effect = cos.CosError('offline')
            with self.assertRaises(pipeline.PipelineError):
                pipeline.render_video(video)
            self.assertFalse(any(c.kwargs.get('status') == 'done' for c in update.call_args_list))
            put.side_effect = lambda p, k, meta_dir: cos.record_meta(meta_dir, p.name, k, 1)
            pipeline.render_video(video)
            self.assertEqual(update.call_args.kwargs['status'], 'done')
            self.assertEqual(put.call_count, 2)
            with patch('time.time', return_value=time.time() + cos.RETENTION + 5):
                with self.assertRaisesRegex(pipeline.PipelineError, '过期'):
                    pipeline.render_video(video)
            self.assertEqual(put.call_count, 2)

    @patch.object(cos, 'enabled', return_value=True)
    def test_lifecycle_merge_and_read_failure(self, enabled):
        xml = '<LifecycleConfiguration><Rule><ID>keep</ID></Rule></LifecycleConfiguration>'
        with patch.object(cos, '_retry_request', side_effect=[httpx.Response(200, text=xml), httpx.Response(204)]) as req:
            cos.ensure_lifecycle()
            root = ET.fromstring(req.call_args.kwargs['content'])
            self.assertIn('keep', [r.findtext('ID') for r in root.findall('Rule')])
            self.assertEqual({r.findtext('Filter/Prefix'): r.findtext('Expiration/Days')
                              for r in root.findall('Rule') if r.find('Expiration') is not None},
                             {'tools/': '7', 'batches/': '7'})
            self.assertEqual(root.findtext('.//DaysAfterInitiation'), '1')
        with patch.object(cos, '_retry_request', return_value=httpx.Response(403, text='<Error/>')) as req:
            with self.assertRaises(cos.CosError):
                cos.ensure_lifecycle()
            req.assert_called_once()

    def test_pagination(self):
        template = ('<ListBucketResult xmlns="urn:test"><Contents><Key>tools/{}</Key>'
                    '<LastModified>2026-01-01T00:00:00Z</LastModified><ETag>abc</ETag></Contents>'
                    '<IsTruncated>{}</IsTruncated><NextMarker>tools/a</NextMarker></ListBucketResult>')
        with patch.object(cos, '_retry_request', side_effect=[httpx.Response(200, text=template.format(k, flag))
                                                            for k, flag in [('a', 'true'), ('b', 'false')]]) as req:
            self.assertEqual([x[0] for x in cos._objects('tools/')], ['tools/a', 'tools/b'])
            self.assertEqual(req.call_args.kwargs['params']['marker'], 'tools/a')

    @patch.object(cos, 'enabled', return_value=True)
    def test_same_etag_reupload_during_sweep(self, enabled):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            old, new = [cos.version_key('batches/b/ref/source.mp4') for _ in range(2)]
            self.assertNotEqual(old, new)
            cos.record_meta(folder, 'source.mp4', old, 10)
            objects = [(old, time.time() - cos.RETENTION - 1, 'same'), (new, time.time(), 'same')]
            deleted = []

            def request(method, path, **kwargs):
                if method == 'HEAD':
                    cos.record_meta(folder, 'source.mp4', new, 10)
                    return httpx.Response(200, headers={'ETag': 'same', 'Last-Modified': 'Tue, 01 Jan 2019 00:00:00 GMT'})
                self.assertEqual(kwargs['headers'], {'If-Match': 'same'})
                deleted.append(path)
                return httpx.Response(204)

            with patch.object(cos, '_objects', side_effect=[[], objects]), patch.object(cos, '_retry_request', request):
                cos.sweep_expired()
            self.assertEqual(deleted, ['/' + old])
            self.assertEqual(cos.has_file(folder, 'source.mp4'), new)

    def test_expired_local_copy_and_failed_delete(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cos, 'enabled', return_value=True):
            folder = Path(tmp)
            (folder / 'output.mp4').touch()
            cos.record_meta(folder, 'output.mp4', 'batches/test/output.mp4', 0)
            with patch('time.time', return_value=time.time() + cos.RETENTION + 1):
                self.assertFalse(cos.available(folder, 'output.mp4'))
                self.assertIsNone(cos.has_file(folder, 'output.mp4'))
        with patch.object(cos, '_retry_request', return_value=httpx.Response(412)):
            cos._delete_object('tools/example', 'old', expired=True)
            with self.assertRaises(cos.CosError):
                cos._delete_object('tools/example', 'old')
