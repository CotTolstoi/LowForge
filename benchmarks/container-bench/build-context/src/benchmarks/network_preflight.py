"""Fail closed before a campaign if its own process cannot reach its bridge."""
import json
import os
from pathlib import Path
import socket
import time
import urllib.request
from urllib.parse import urlsplit

from router.providers import request


class InfrastructureUnavailable(RuntimeError):
    pass


def preflight(base, key, bridge, output, repeats=3):
    result = {'pid': os.getpid(), 'started_at_unix': time.time(), 'probes': [],
              'success': False, 'secrets_recorded': False}
    try:
        endpoint = urlsplit(bridge.url)
        for index in range(repeats):
            with socket.create_connection((endpoint.hostname, endpoint.port), timeout=3):
                result['probes'].append({'kind': 'self-bridge-tcp', 'repeat': index+1, 'ok': True})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        health = bridge.url.removesuffix('/v1') + '/health'
        with opener.open(health, timeout=3) as response:
            assert response.status == 200 and json.load(response)['ok'] is True
        result['probes'].append({'kind': 'self-bridge-http', 'ok': True})
        models = request(base, '/models', key, timeout=8, allow_insecure_http=True)
        assert isinstance(models, dict) and isinstance(models.get('data'), list), 'Invalid /models response'
        result['probes'].append({'kind': 'authenticated-upstream-models', 'ok': True})
        result['success'] = True
    except Exception as error:
        detail = str(error).replace(key, '[KEY]') if key else str(error)
        result['error'] = detail
        raise InfrastructureUnavailable('Mandatory same-process network preflight failed: '+detail) from error
    finally:
        Path(output).write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
    return result


def archive_interrupted(path, root):
    """Preserve an incomplete attempt; validate both absolute move paths first."""
    path, root = Path(path).resolve(), Path(root).resolve()
    path.relative_to(root)
    if not path.exists():
        return
    destination = path.with_name(path.name + '-interrupted-' + str(time.time_ns()))
    destination.resolve().relative_to(root)
    if destination.exists():
        raise FileExistsError(destination)
    path.rename(destination)
