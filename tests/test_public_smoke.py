import os
from pathlib import Path
import tempfile
import unittest
from aiohttp.test_utils import TestClient, TestServer
from aiohttp import CookieJar

class PublicSmoke(unittest.IsolatedAsyncioTestCase):
    async def test_local_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ.update(LC_DATA_DIR=str(Path(tmp)/'data'), LC_MASTER_KEY_FILE=str(Path(tmp)/'master.key'),
                              LC_WEB_PASSWORD='mock-test-password', LC_ENABLE_EMBEDDINGS='0')
            import web
            async with TestClient(TestServer(web.make_app()), cookie_jar=CookieJar(unsafe=True)) as client:
                self.assertEqual((await client.get('/api/convs')).status, 401)
                self.assertEqual((await client.get('/healthz')).status, 200)
                self.assertEqual((await client.post('/login', data={'password':'mock-test-password'},
                                                    allow_redirects=False)).status, 302)
                self.assertIn('LightClaw', await (await client.get('/')).text())
                response = await client.post('/api/convs', json={'title':'Smoke test'})
                self.assertLess(response.status, 300)
                cid = (await response.json())['id']
                stream = await (await client.post(f'/api/convs/{cid}/chat',
                    json={'agent':'seia','text':'hello','model':'mock'})).text()
                self.assertIn('event: done', stream)
                response = await client.post('/api/notes', json={'title':'smoke note','body':'local test'})
                self.assertLess(response.status, 300)
                self.assertIn('smoke note', await (await client.get('/api/notes?q=smoke')).text())
                response = await client.post('/api/automations', json={'name':'smoke','agent':'seia',
                    'at_hhmm':'07:00','target':'web','prompt':'mock test'})
                self.assertLess(response.status, 300)
                self.assertEqual((await response.json())['at_hhmm'],'07:00')
                self.assertEqual((await client.get('/api/bridge/status')).status,404)

if __name__ == '__main__':
    unittest.main()
