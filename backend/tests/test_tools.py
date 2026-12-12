"""工具迁移的上传、恢复及任务竞争回归验证，第三方调用使用模拟响应。"""
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from app import config, store
from app.main import app
from app.providers import cos_store
from app.tools.errors import ServiceException
from app.tools.links import douyin, redbook, url_security
from app.tools.links.url_security import validate_url
from app.tools.service import ToolsService, service


class DouyinTests(unittest.TestCase):
    media = 'https://aweme.snssdk.com/aweme/v1/playwm/'
    cdn = 'https://v5-dy-ov-experiment.zjcdn.com/video'

    def item(self, video_id):
        return {'aweme_id': video_id, 'video': {'play_addr': {'url_list': ['blob:x', self.media]}}}

    def page(self, items):
        page = {'itemId': '123', 'videoInfoRes': {'item_list': items}}
        return '<script>window._ROUTER_DATA = ' + json.dumps({'loaderData': {'video_(id)/page': page}}) + ';</script>'

    def test_target_and_missing_data(self):
        self.assertEqual(douyin._share_video(self.page([self.item('456')]), ''), ('123', []))
        self.assertEqual(douyin._share_video(self.page([self.item('123')]), '456'), ('456', []))
        for html in ['<video src="blob:a">', 'window._ROUTER_DATA={', 'window._ROUTER_DATA=null']:
            self.assertEqual(douyin._share_video(html, '123'), ('123', []))

    @patch('app.tools.links.url_security.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('8.8.8.8', 443))])
    def test_share_redirects_and_referer(self, dns):
        seen = []

        def handle(request):
            seen.append(request.headers['referer'])
            if request.url.host == 'v.douyin.com':
                return httpx.Response(200, text=self.page([self.item('456'), self.item('123')]))
            if request.url.host == 'aweme.snssdk.com':
                return httpx.Response(302, headers={'location': self.cdn})
            return httpx.Response(200, content=b'video')

        client = httpx.Client
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                httpx, 'Client', side_effect=lambda **kw: client(transport=httpx.MockTransport(handle), **kw)):
            path = Path(tmp) / 'v.mp4'
            douyin.download_video('https://v.douyin.com/test/', path)
            self.assertEqual(path.read_bytes(), b'video')
            self.assertEqual(seen, [douyin.REFERER] * 3)
            url_security.read_page('https://www.xiaohongshu.com/', redbook.PAGE_HOSTS)
            self.assertEqual(seen[-1], 'https://www.xiaohongshu.com/')
            with patch.object(self, 'cdn', 'https://zjcdn.com.example.org/file'):
                with self.assertRaises(ServiceException):
                    douyin.download_video('https://v.douyin.com/test/', path)
            self.assertFalse(path.with_suffix('.mp4.part').exists())

    def test_blob_player_waits_for_matching_detail(self):
        def log(method, rid, **data):
            params = {'requestId': rid, **data}
            return {'message': json.dumps({'message': {'method': 'Network.' + method, 'params': params}})}

        driver = Mock()
        response = {'status': 200, 'url': 'https://www.douyin.com/aweme/v1/web/aweme/detail/'}
        driver.get_log.side_effect = [
            [log('responseReceived', i, response=response) for i in ['a', 'b']],
            [log('loadingFinished', 'a'), log('loadingFinished', 'b')],
        ]
        driver.execute_cdp_cmd.side_effect = [{'body': json.dumps({'aweme_detail': self.item(i)})} for i in ['456', '123']]
        pending = set()
        self.assertEqual(douyin._player_urls(driver, '123', pending), [])
        self.assertEqual(douyin._player_urls(driver, '123', pending), [self.media])
        driver.execute_script.assert_not_called()

    def test_recoverable_response_and_hard_limit(self):
        url = 'https://www.douyin.com/video/123'
        with patch.object(douyin, 'validate_url', side_effect=lambda value, hosts: value), \
                patch.object(douyin, 'read_page', side_effect=url_security.PlatformResponseError('HTTP 503')), \
                patch.object(douyin, '_browser_urls', return_value=[self.media, self.cdn]) as browser, \
                patch.object(douyin, 'download', side_effect=[httpx.ReadTimeout('timeout'), None]) as fetch:
            douyin.download_video(url, Path('video.mp4'))
            browser.assert_called_once_with(url, '123')
            self.assertEqual(fetch.call_count, 2)
            fetch.reset_mock()
            fetch.side_effect = ServiceException('空间不足', 507)
            with self.assertRaisesRegex(ServiceException, '空间不足'):
                douyin.download_video(url, Path('video.mp4'))
            fetch.assert_called_once()

    def test_browser_timeout(self):
        from selenium.common.exceptions import TimeoutException
        url = 'https://www.douyin.com/video/123'
        with patch.object(douyin, 'browser_paths', return_value=('chrome', 'driver')), \
                patch.object(douyin, 'validate_url', return_value=url), patch('selenium.webdriver.Chrome') as chrome, \
                patch('selenium.webdriver.support.ui.WebDriverWait.until', side_effect=TimeoutException()):
            with self.assertRaisesRegex(ServiceException, '未能获取抖音视频'):
                douyin._browser_urls(url, '123')
            chrome.return_value.quit.assert_called_once()


class ToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = tempfile.TemporaryDirectory()
        cls.video = Path(cls.fixtures.name) / 'video.mp4'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=160x120:d=1',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1', '-c:v', 'libx264', '-c:a', 'aac', '-shortest', str(cls.video)], check=True)
        buffer = io.BytesIO()
        Image.new('RGB', (100, 80), 'white').save(buffer, 'PNG')
        cls.image = buffer.getvalue()

    @classmethod
    def tearDownClass(cls):
        cls.fixtures.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous_db = store._db
        store._db = None
        root = Path(self.temp.name)
        self.patches = [patch.object(store, 'STORAGE', root), patch.object(store, 'BATCHES', root / 'batches'),
                        patch.object(store, 'DB_PATH', root / 'test.db'), patch.object(config, 'ACCESS_PASSWORD', 'test-password'),
                        patch.object(config, 'VOLC_SPEECH_API_KEY', 'test-asr'), patch.object(config, 'BAIDU_OCR_API_KEY', 'test-ocr'),
                        patch.object(config, 'BAIDU_OCR_SECRET_KEY', 'test-secret'), patch('app.main.cos_store.enabled', return_value=False),
                        patch.object(service, '_worker', side_effect=lambda: service.stopping.wait())]
        for item in self.patches:
            item.start()
        self.client = TestClient(app)
        self.client.__enter__()
        self.client.post('/api/auth/login', json={'password': 'test-password'})

    def tearDown(self):
        self.client.__exit__(None, None, None)
        store._db.close()
        store._db = self.previous_db
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def upload(self, kind='video', action='transcribe', data=None, filename='测试视频.mp4'):
        return self.client.post('/api/tools/uploads', params={'kind': kind, 'action': action, 'filename': filename},
                                content=self.video.read_bytes() if data is None else data,
                                headers={'Content-Type': 'application/octet-stream'})

    def process(self, task):
        service.update(task['id'], status='running')
        service.process(service.get(task['id']))
        return service.get(task['id'])

    def test_cos_files_and_retry(self):
        def put(path, key, meta_dir):
            cos_store.record_meta(meta_dir, path.name, key, path.stat().st_size)

        with patch.object(cos_store, 'enabled', return_value=True), patch.object(cos_store, 'put_file', side_effect=put), \
                patch.object(cos_store, 'browser_download_host', return_value='cdn.test'), \
                patch.object(cos_store, 'presign_url', return_value='https://cdn.test/file') as sign:
            task = self.upload(action='extract').json()
            folder = service.directory(task['id'])
            source = folder / 'source.mp4'
            source.unlink()
            service.update(task['id'], status='error')
            service.retry(task['id'])
            with patch.object(cos_store, 'pull_to_local', side_effect=lambda k, p: p.write_bytes(self.video.read_bytes())):
                done = self.process(task)
            self.assertEqual([p.name for p in folder.iterdir()], [cos_store.META_FILE])
            files = service.view(done)['files']
            self.assertEqual(set(files), {'source', 'audio'})
            r = self.client.get(files['audio'] + '?download=true', follow_redirects=False)
            self.assertEqual((r.status_code, r.headers['location']), (302, 'https://cdn.test/file'))
            self.assertIn('attachment', sign.call_args.args[2]['response-content-disposition'])
            self.assertFalse(service.downloads)
            with patch('time.time', return_value=time.time() + 7 * 86400 + 5):
                self.assertFalse(service.view(done)['files'])
                self.assertEqual(self.client.get(files['audio']).status_code, 404)
            with patch.object(cos_store, 'delete_task', side_effect=cos_store.CosError('failed')):
                self.assertEqual(self.client.delete('/api/tools/tasks/' + task['id']).status_code, 503)
            with patch.object(cos_store, 'delete_task') as delete:
                service.delete(task['id'])
                delete.assert_called_once_with(task['id'])

    def test_cos_early_failure_cleanup_and_lifecycle_retry(self):
        task = self.upload().json()
        folder = service.directory(task['id'])
        cos_store.record_meta(folder, 'source.mp4', 'tools/fixture', 1)
        with patch.object(cos_store, 'enabled', return_value=True), patch.object(store, 'disk_free', return_value=0):
            with self.assertRaisesRegex(ServiceException, '空间不足'):
                self.process(task)
            self.assertFalse((folder / 'source.mp4').exists())
        with patch.object(service, 'stopping') as stop, patch.object(cos_store, 'sweep_expired') as sweep, \
                patch.object(cos_store, 'ensure_lifecycle', side_effect=[cos_store.CosError('busy'), None]) as setup:
            stop.is_set.side_effect = [False, False, True]
            service._maintenance()
            self.assertEqual(setup.call_count, 2)
            self.assertEqual(sweep.call_count, 2)

    def test_cos_failure_and_restart(self):
        with patch.object(cos_store, 'enabled', return_value=True), \
                patch.object(cos_store, 'put_file', side_effect=cos_store.CosError('fail')):
            self.assertEqual(self.upload().status_code, 503)
            self.assertFalse(store._rows('SELECT * FROM tool_tasks'))
        task = self.upload().json()
        folder = service.directory(task['id'])
        cos_store.record_meta(folder, 'source.mp4', 'tools/example', 123)
        service.update(task['id'], status='running')
        service.stop()
        with patch.object(cos_store, 'enabled', return_value=True), patch.object(service, '_maintenance'):
            service.start()
            self.assertFalse((folder / 'source.mp4').exists())
            self.assertEqual(service.retry(task['id'])['status'], 'queued')

    def test_auth_and_existing_entry(self):
        self.client.post('/api/auth/logout')
        self.assertEqual(self.client.get('/api/tools/tasks').status_code, 401)
        self.client.post('/api/auth/login', json={'password': 'test-password'})
        self.assertEqual(self.client.get('/api/batches').status_code, 200)
        self.assertEqual(self.client.get('/api/tools/capabilities').status_code, 200)

    def test_upload_extract_download_delete(self):
        response = self.upload(action='extract')
        self.assertEqual(response.status_code, 201, response.text)
        task = response.json()
        self.assertEqual(task['status'], 'queued')
        done = self.process(task)
        self.assertEqual(done['status'], 'done')
        result = self.client.get(f"/api/tools/tasks/{task['id']}").json()
        self.assertIn('audio', result['files'])
        self.assertNotIn('text', result['files'])
        downloaded = self.client.get(result['files']['audio'] + '?download=true')
        self.assertEqual(downloaded.status_code, 200)
        self.assertTrue(downloaded.content)
        self.assertFalse(service.downloads)
        path, _ = service.acquire_file(task['id'], 'audio')
        self.assertTrue(path.exists())
        self.assertEqual(self.client.delete(f"/api/tools/tasks/{task['id']}").status_code, 409)
        service.release_file(task['id'])
        self.assertEqual(self.client.delete(f"/api/tools/tasks/{task['id']}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/tools/tasks/{task['id']}").status_code, 200)
        self.assertFalse(service.directory(task['id']).exists())

    def test_transcribe_worker_and_text(self):
        with patch('app.tools.service.volc_asr.transcribe', return_value={'text': '迁移测试文字', 'duration': 1, 'utterances': []}):
            task = self.upload().json()
            worker = threading.Thread(target=ToolsService._worker, args=(service,), daemon=True)
            worker.start()
            deadline = time.monotonic() + 10
            while service.get(task['id'])['status'] not in {'done', 'error'} and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertEqual(service.get(task['id'])['status'], 'done')
            service.stopping.set()
            worker.join(3)
            text = self.client.get(f"/api/tools/tasks/{task['id']}/files/text")
            self.assertEqual(text.text, '迁移测试文字')

    def test_ocr_contract_and_resize(self):
        task = self.upload('image', data=self.image, filename='截图.png').json()
        requests = []
        def fake_post(client, url, **kwargs):
            requests.append((url, kwargs))
            data = {'access_token': 'test-token'} if 'oauth' in url else {'words_result': [{'words': '第一行'}, {'words': '第二行'}]}
            return httpx.Response(200, json=data)
        with patch.object(httpx.Client, 'post', fake_post):
            self.process(task)
        self.assertEqual(service.get(task['id'])['text'], '第一行\n第二行')
        self.assertEqual(len(requests), 2)
        self.assertIn('image', requests[1][1]['data'])

    def test_upload_invalid_over_limit_and_disconnect(self):
        with patch('app.tools.router.MEDIA_LIMIT', 10):
            self.assertEqual(self.upload().status_code, 413)
        self.assertEqual(self.upload(data=b'not a video').status_code, 400)
        self.assertEqual(self.upload(data=b'').status_code, 400)
        self.assertEqual(self.upload(filename='file.exe').status_code, 400)
        self.assertFalse(store._rows('SELECT * FROM tool_tasks'))
        def broken_stream():
            yield b'abc'
            raise RuntimeError('disconnect')
        with self.assertRaises((RuntimeError, ExceptionGroup)):
            self.client.post('/api/tools/uploads?kind=video&filename=file.mp4', content=broken_stream())
        self.assertFalse(store._rows('SELECT * FROM tool_tasks'))
        with patch('app.tools.router.MEDIA_LIMIT', 10):
            self.assertEqual(self.upload(data=iter([b'a' * 6, b'b' * 6])).status_code, 413)
        self.assertFalse(store._rows('SELECT * FROM tool_tasks'))

    def test_upload_abort_preserves_queued_and_running_sources(self):
        task = self.upload().json()
        source = service.directory(task['id']) / task['source_name']
        for status in ['queued', 'running']:
            service.update(task['id'], status=status)
            service.abort_upload(task['id'])
            self.assertTrue(source.exists())
            self.assertEqual(service.get(task['id'])['status'], status)

    def test_worker_stops_before_claim_after_lock_wait(self):
        task = self.upload().json()
        entered = threading.Event()
        class StopOnAcquire:
            def __enter__(self):
                service.stopping.set()
                entered.set()
            def __exit__(self, *args):
                return False
        with patch.object(service, 'lock', StopOnAcquire()), patch.object(service, 'process') as process:
            worker = threading.Thread(target=ToolsService._worker, args=(service,))
            worker.start()
            worker.join(3)
            self.assertTrue(entered.is_set())
            self.assertFalse(worker.is_alive())
            process.assert_not_called()
        self.assertEqual(service.get(task['id'])['status'], 'queued')

    def test_missing_dependencies_and_queue_limit(self):
        with patch.object(config, 'BAIDU_OCR_API_KEY', ''):
            self.assertFalse(service.capabilities()['image']['available'])
            self.assertEqual(self.upload('image', data=self.image, filename='a.png').status_code, 503)
        with patch('app.tools.service.douyin.browser_paths', return_value=(None, None)):
            self.assertEqual(self.client.post('/api/tools/links', json={'text': 'https://v.douyin.com/abc/'}).status_code, 503)
        with patch('app.tools.service.QUEUE_LIMIT', 1):
            self.assertEqual(self.upload().status_code, 201)
            self.assertEqual(self.upload().status_code, 429)

    def test_retry_competition_and_running_delete(self):
        task = self.upload().json()
        service.update(task['id'], status='error')
        outcomes = []
        def retry():
            try:
                outcomes.append(service.retry(task['id'])['status'])
            except ServiceException as exc:
                outcomes.append(exc.status_code)
        threads = [threading.Thread(target=retry) for _ in range(2)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertCountEqual(outcomes, ['queued', 409])
        service.update(task['id'], status='running')
        self.assertEqual(self.client.delete(f"/api/tools/tasks/{task['id']}").status_code, 409)
        service.update(task['id'], status='error')
        service.acquire_file(task['id'], 'source')
        self.assertEqual(self.client.post(f"/api/tools/tasks/{task['id']}/retry").status_code, 409)
        service.release_file(task['id'])

    def test_restart_recovery_and_scheduler_lock(self):
        running = self.upload().json()
        queued = self.upload().json()
        uploading = service.reserve('video', 'transcribe', 'incomplete.mp4')
        deleting = self.upload().json()
        service.update(running['id'], status='running')
        service.update(deleting['id'], status='deleting')
        with self.assertRaises(RuntimeError):
            ToolsService().start()
        service.stop()
        service.start()
        self.assertEqual(service.get(running['id'])['status'], 'interrupted')
        self.assertEqual(service.get(queued['id'])['status'], 'queued')
        self.assertFalse(store._rows('SELECT * FROM tool_tasks WHERE id IN (?,?)', (uploading['id'], deleting['id'])))

    def test_share_parsing_and_url_rejection(self):
        response = self.client.post('/api/tools/links', json={'text': '复制分享 https://www.xiaohongshu.com/explore/abc?xsec_token=example 文案'})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['kind'], 'redbook')
        self.assertEqual(self.client.post('/api/tools/links', json={'text': 'http://127.0.0.1/a'}).status_code, 400)
        for url in ['http://127.0.0.1', 'http://169.254.169.254/', 'file:///etc/passwd', 'https://user:pass@example.com/']:
            with self.assertRaises(ServiceException): validate_url(url)
        with patch('app.tools.links.url_security.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('8.8.8.8', 443))]):
            self.assertEqual(validate_url('https://www.rednote.com/explore/abc', redbook.PAGE_HOSTS), 'https://www.rednote.com/explore/abc')
            with self.assertRaises(ServiceException):
                validate_url('https://rednote.com.example.org/', redbook.PAGE_HOSTS)
        html = '<script>window.__INITIAL_STATE__ = ' + json.dumps({'noteData': {'data': {'noteData': {'video': {'consumer': {'originVideoKey': 'abc.mp4'}}}}}}) + '</script>'
        self.assertEqual(redbook.choose_streams(redbook.parse_video(html)), ['https://sns-video-bd.xhscdn.com/abc.mp4'])
        self.assertEqual(redbook.choose_streams({'media': {'stream': {'h264': [
            {'masterUrl': 'https://x.xhscdn.com/v.m4s', 'format': 'm4s', 'width': 100},
            {'masterUrl': 'https://x.xhscdn.com/a.m4a', 'format': 'm4a'}]}}}),
            ['https://x.xhscdn.com/v.m4s', 'https://x.xhscdn.com/a.m4a'])
        self.assertEqual(redbook.choose_streams({'mediaV2': {'stream': {'h264': [
            {'master_url': 'https://x.xhscdn.com/video', 'video_codec': 'h264', 'width': 1920, 'height': 1080},
            {'master_url': 'https://x.xhscdn.com/audio', 'audio_codec': 'aac', 'audio_bitrate': 128000}]}}}),
            ['https://x.xhscdn.com/video', 'https://x.xhscdn.com/audio'])


if __name__ == '__main__':
    unittest.main()
