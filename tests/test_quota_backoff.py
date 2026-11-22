import io
import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from router.engine import retry_delay, wait_before_retry
from router.providers import Cancelled, ProviderError, Router, request
from tests.test_router import model


class QuotaBackoffTests(unittest.TestCase):
    def test_explicit_quota_reset_is_preserved_and_header_is_minimum(self):
        for body, headers, expected in (
            ({'type':'usage_limit_reached','resets_in_seconds':310},{},310),
            ({'code':'model_cooldown','reset_seconds':309.2},{},310),
            ({'code':'model_cooldown','resets_at':1310},{},310),
            ({'code':'model_cooldown','reset_seconds':3},{'Retry-After':'320'},320),
            ({'code':'model_cooldown','reset_seconds':True},{},0),
            ({'code':'model_cooldown','reset_seconds':-4},{},0),
            ({'code':'model_cooldown','reset_seconds':float('inf')},{},0),
            ({'code':'model_cooldown','reset_seconds':999999},{},86400),
        ):
            with self.subTest(body=body):
                error=HTTPError('http://127.0.0.1/v1',429,'limited',headers,
                                io.BytesIO(json.dumps({'error':body}).encode()))
                metrics={}
                with patch('urllib.request.build_opener') as build, patch('router.providers.time.time',return_value=1000):
                    build.return_value.open.side_effect=error
                    with self.assertRaises(ProviderError) as caught:
                        request('http://127.0.0.1/v1','/responses',body={},telemetry=metrics)
                self.assertEqual(caught.exception.kind,'rate_limit')
                self.assertTrue(caught.exception.retryable)
                self.assertEqual(caught.exception.retry_after,expected)
                self.assertEqual(metrics['retry_after_seconds'],expected)

    def test_wait_respects_long_reset_and_is_cancellable(self):
        self.assertGreaterEqual(retry_delay(1,310),310)
        stop=threading.Event();stop.set()
        with self.assertRaises(Cancelled):
            wait_before_retry(stop,ProviderError('quota',True,310,'rate_limit'),1,lambda _:None)

    def test_non_quota_status_does_not_use_body_reset_hint(self):
        error=HTTPError('http://127.0.0.1/v1',400,'invalid',{},io.BytesIO(
            b'{"error":{"code":"invalid_prompt","type":"model_cooldown","reset_seconds":310}}'))
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect=error
            with self.assertRaises(ProviderError) as caught:
                request('http://127.0.0.1/v1','/responses',body={})
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(caught.exception.kind,'invalid_prompt')
        self.assertEqual(caught.exception.retry_after,0)

    def test_quota_does_not_switch_to_another_profile(self):
        calls=[]
        def transport(*args):
            calls.append(args)
            raise ProviderError('quota',True,310,'rate_limit',status_code=429)
        router=Router([model(),model('m2')],threading.Event(),lambda _:None,transport)
        with self.assertRaises(ProviderError) as caught:
            router.complete('code','system',lambda _: '{}')
        self.assertEqual(len(calls),1)
        self.assertEqual(caught.exception.retry_after,310)
        self.assertTrue(caught.exception.retryable)
