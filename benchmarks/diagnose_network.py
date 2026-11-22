"""Measure minimal OpenAI-compatible requests directly and through an explicit gateway."""
import argparse
import http.client
import io
import json
import os
from pathlib import Path
import socket
import ssl
import statistics
import sys
import time
import urllib.parse
import urllib.request


class _TimedSocket:
    def __init__(self,sock):self.sock=sock;self.first_byte_at=None
    def makefile(self,mode):return io.BufferedReader(_TimedSocketRaw(self))
    def __getattr__(self,name):return getattr(self.sock,name)


class _TimedSocketRaw(io.RawIOBase):
    def __init__(self,owner):super().__init__();self.owner=owner
    def readable(self):return True
    def readinto(self,buffer):
        count=self.owner.sock.recv_into(buffer)
        if count and self.owner.first_byte_at is None:self.owner.first_byte_at=time.perf_counter()
        return count


def proxy_summary():
    proxies=urllib.request.getproxies()
    return {scheme:(urllib.parse.urlsplit(value).hostname or 'configured')
            for scheme,value in proxies.items()}


def diagnose(base_url,model,key='',timeout=45,connect_timeout=8):
    """One no-stream request with separate DNS, TCP, TLS, first-byte and total timings.

    Uses a fresh direct socket for each sample. System proxy configuration is reported
    separately; use this only when urllib has no proxy configured, or interpret it as
    a direct-path probe rather than a measurement through that proxy.
    """
    started=time.perf_counter();deadline=started+timeout
    phases={'dns_seconds':None,'connect_seconds':None,
                                    'tls_seconds':0.0,'first_byte_seconds':None,
                                    'total_seconds':None}
    sock=None;response=None
    try:
        url=urllib.parse.urlsplit(base_url.rstrip('/')+'/chat/completions')
        if (url.scheme not in ('http','https') or not url.hostname or url.username or url.password or
                url.query or url.fragment):
            raise ValueError('Endpoint must be an absolute HTTP(S) Base URL')
        port=url.port or (443 if url.scheme=='https' else 80)
        phase=time.perf_counter()
        addresses=socket.getaddrinfo(url.hostname,port,type=socket.SOCK_STREAM)
        phases['dns_seconds']=round(time.perf_counter()-phase,9)
        if not addresses:raise OSError('DNS returned no address')
        family,socktype,proto,_,address=addresses[0]
        sock=socket.socket(family,socktype,proto);sock.settimeout(connect_timeout)
        phase=time.perf_counter();sock.connect(address);phases['connect_seconds']=round(time.perf_counter()-phase,9)
        remaining=deadline-time.perf_counter()
        if remaining<=0:raise TimeoutError('total timeout before TLS/request')
        if url.scheme=='https':
            sock.settimeout(min(connect_timeout,remaining))
            phase=time.perf_counter();sock=ssl.create_default_context().wrap_socket(sock,server_hostname=url.hostname)
            phases['tls_seconds']=round(time.perf_counter()-phase,9)
        sock.settimeout(remaining)
        body=json.dumps({'model':model,'messages':[{'role':'user','content':'Reply exactly OK.'}],
                         'max_tokens':8,'stream':False},separators=(',',':')).encode()
        target=(url.path.rstrip('/') or '')+('/'+url.query if url.query else '')
        headers={'Host':url.netloc,'Content-Type':'application/json','Content-Length':str(len(body)),
                 'Connection':'close','User-Agent':'LowForge-network-diagnostic/1.0'}
        if key:headers['Authorization']='Bearer '+key
        request='POST '+(target if target.startswith('/') else '/'+target)+' HTTP/1.1\r\n'
        request+=''.join(f'{name}: {value}\r\n' for name,value in headers.items())+'\r\n'
        sock.sendall(request.encode('ascii')+body)
        measured_sock=_TimedSocket(sock)
        response=http.client.HTTPResponse(measured_sock);response.begin()
        phases['first_byte_seconds']=round(measured_sock.first_byte_at-started,9) if measured_sock.first_byte_at else None
        chunks=[];size=0
        while True:
            remaining=deadline-time.perf_counter()
            if remaining<=0:raise TimeoutError('total timeout while reading response')
            sock.settimeout(remaining)
            block=response.read1(min(64*1024,1024*1024+1-size))
            if not block:break
            chunks.append(block);size+=len(block)
            if size>1024*1024:break
        raw=b''.join(chunks)
        phases['total_seconds']=round(time.perf_counter()-started,9)
        return {'status':response.status,'error_type':None,'response_bytes':len(raw),
                'content_type':response.getheader('Content-Type'),'retry_after':response.getheader('Retry-After'),
                **phases}
    except Exception as error:
        phases['total_seconds']=round(time.perf_counter()-started,9)
        if isinstance(error,(socket.timeout,TimeoutError)):kind='timeout'
        elif isinstance(error,socket.gaierror):kind='dns'
        elif isinstance(error,ssl.SSLError):kind='tls'
        elif isinstance(error,ConnectionError):kind='connection'
        else:kind=type(error).__name__
        return {'status':None,'error_type':kind,'error':str(error)[:300],**phases}
    finally:
        if response:
            try:response.close()
            except OSError:pass
        if sock:
            try:sock.close()
            except OSError:pass


def run_sample(label,url,model,key,attempt,count,timeout,connect_timeout):
    parsed=urllib.parse.urlsplit(url)
    if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f'{label} URL must be an HTTP(S) Base URL without credentials, query or fragment')
    row=diagnose(url,model,key,timeout,connect_timeout)
    row.update(route=label,attempt=attempt,total_attempts=count,endpoint=url.rstrip('/')+'/chat/completions')
    print(json.dumps(row,ensure_ascii=False),flush=True);return row


def summarize_route(label,url,rows,count):
    successful=[row['total_seconds'] for row in rows if row['status']==200]
    return {'route':label,'endpoint':url.rstrip('/')+'/chat/completions','successes':len(successful),
            'failures':count-len(successful),
            'median_total_seconds':round(statistics.median(successful),6) if successful else None}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gateway-url',required=True,help='OpenAI-compatible gateway Base URL')
    parser.add_argument('--direct-url',help='direct provider Base URL; omitted to test gateway only')
    parser.add_argument('--model',required=True)
    parser.add_argument('--gateway-key-env',default='LOWFORGE_STRATA_KEY')
    parser.add_argument('--direct-key-env',help='defaults to --gateway-key-env')
    parser.add_argument('--repeat',type=int,default=1,
                        help='requests per route (default 1; use 5 for a route comparison)')
    parser.add_argument('--timeout',type=int,default=45,help='read timeout per minimal request')
    parser.add_argument('--connect-timeout',type=int,default=8)
    args=parser.parse_args(argv)
    if not 1<=args.repeat<=20:parser.error('--repeat must be 1..20')
    if args.timeout<1 or not 5<=args.connect_timeout<=10:parser.error('timeout must be positive and connect-timeout 5..10')
    proxies=proxy_summary()
    print(json.dumps({'system_proxy_configured':bool(proxies),'system_proxy_schemes':sorted(proxies),
                      'transport':'direct TCP socket; no proxy','model':args.model,
                      'timeout_seconds':{'connect':args.connect_timeout,'read':args.timeout,'total':args.timeout}},ensure_ascii=False),flush=True)
    if proxies:
        print('WARNING: this diagnostic bypasses the configured urllib proxy; timings are direct-path only.',file=sys.stderr)
    gateway_key=os.environ.get(args.gateway_key_env,'') if args.gateway_key_env else ''
    if args.gateway_key_env and not gateway_key:parser.error(f'environment variable {args.gateway_key_env} is not set')
    summaries=[]
    if args.direct_url:
        direct_name=args.direct_key_env or args.gateway_key_env
        direct_key=os.environ.get(direct_name,'') if direct_name else ''
        if direct_name and not direct_key:parser.error(f'environment variable {direct_name} is not set')
        direct_rows=[];gateway_rows=[]
        # Alternate call order to reduce bias from warm-up and changing model load.
        for attempt in range(1,args.repeat+1):
            order=(('direct',args.direct_url,direct_key,direct_rows),
                   ('gateway',args.gateway_url,gateway_key,gateway_rows))
            if attempt%2==0:order=tuple(reversed(order))
            for label,url,credential,rows in order:
                rows.append(run_sample(label,url,args.model,credential,attempt,args.repeat,args.timeout,args.connect_timeout))
        summaries.append(summarize_route('direct',args.direct_url,direct_rows,args.repeat))
        summaries.append(summarize_route('gateway',args.gateway_url,gateway_rows,args.repeat))
    else:
        rows=[run_sample('gateway',args.gateway_url,args.model,gateway_key,attempt,args.repeat,args.timeout,args.connect_timeout)
              for attempt in range(1,args.repeat+1)]
        summaries.append(summarize_route('gateway',args.gateway_url,rows,args.repeat))
    print(json.dumps({'summary':summaries},ensure_ascii=False,indent=2))
    return 0 if all(item['successes']==args.repeat for item in summaries) else 1


if __name__=='__main__':raise SystemExit(main())
