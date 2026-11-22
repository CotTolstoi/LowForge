import json
import tempfile
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from router.provider_pause import ProviderPause
from router.providers import Cancelled, ProviderError, Router
from tests.test_router import model, completion


class ProviderPauseTests(unittest.TestCase):
    def test_two_independent_router_cells_do_not_dispatch_during_known_pause(self):
        with tempfile.TemporaryDirectory() as folder:
            clock=[1000.0];dispatch=[]
            class Stop:
                def is_set(self):return False
                def wait(self,seconds):clock[0]+=seconds;return False
            def limited(*args):
                dispatch.append(clock[0])
                raise ProviderError('fixture quota',True,310,'rate_limit',status_code=429)
            def recovered(*args):
                dispatch.append(clock[0]);return completion({'finish':True})
            path=Path(folder)/'pause.json'
            with patch('router.provider_pause.time.time',side_effect=lambda:clock[0]):
                first=Router([model()],threading.Event(),lambda _:None,limited)
                with self.assertRaises(ProviderError):first.complete('code','system',lambda _: '{}')
                ProviderPause(path,'loopback','fixture').observe(first.metrics['requests'])
                ProviderPause(path,'loopback','fixture').wait(Stop(),lambda _:None)
                second=Router([model()],threading.Event(),lambda _:None,recovered)
                second.complete('code','system',lambda _: '{}')
            self.assertEqual(dispatch,[1000,1310])

    def test_pause_survives_new_instance_and_dispatch_waits_until_deadline(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'pause.json'
            first=ProviderPause(path,'http://127.0.0.1/v1','fixture')
            clock=[1000.0]
            class Stop:
                def is_set(self):return False
                def wait(self,seconds):clock[0]+=seconds;return False
            with patch('router.provider_pause.time.time',side_effect=lambda:clock[0]):
                first.observe([{'status':'error','error_kind':'rate_limit','retry_after_seconds':310}])
                second=ProviderPause(path,'http://127.0.0.1/v1','fixture')
                logs=[];second.wait(Stop(),logs.append)
                self.assertEqual(clock[0],1310)
                self.assertEqual(len(logs),6)
                self.assertEqual(second.deadline(),1310)
            self.assertEqual(set(json.loads(path.read_text())),{'scope','not_before_epoch'})

    def test_recovered_quota_does_not_add_pause_and_cancellation_stops_wait(self):
        with tempfile.TemporaryDirectory() as folder:
            pause=ProviderPause(Path(folder)/'pause.json','loopback','fixture')
            quota={'status':'error','error_kind':'rate_limit','retry_after_seconds':310}
            with patch('router.provider_pause.time.time',return_value=1000):
                self.assertEqual(pause.observe([quota,{'status':'ok'}]),0)
                pause.observe([quota])
                stop=threading.Event();stop.set()
                with self.assertRaises(Cancelled):pause.wait(stop,lambda _:None)

    def test_corrupt_or_different_scope_cannot_dispatch(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'pause.json';pause=ProviderPause(path,'loopback','fixture')
            pause.observe([])
            with self.assertRaises(ValueError):ProviderPause(path,'other','fixture').deadline()
            path.write_text('{broken')
            with self.assertRaises(ValueError):pause.wait(threading.Event(),lambda _:None)
