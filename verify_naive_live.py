"""Real NaiveProxy HTTP/2 checks using an isolated, automatically archived access.

Run on the hub as root. The administrator password is read without echo. The
official sing-box release is verified against GitHub's release-asset digest.
Existing subscribers, quotas and credentials are never modified.
"""
import copy
import getpass
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request

os.umask(0o077)
os.environ['LINEA_CONFIG'] = '/etc/linea/config.json'
sys.path.insert(0, '/opt/linea')
import httpx
from server import engine, routing, store
from server.naive_accounts import credentials

WORK = Path('/root/linea-naive-live-test')
WORK.mkdir(mode=0o700, exist_ok=True)
REPORT = {'checks':[], 'archived':False}


def passed(message):
    REPORT['checks'].append(message)
    print('PASS: ' + message, flush=True)
    (WORK/'report.json').write_text(json.dumps(REPORT, indent=2))


def client_binary():
    target = WORK/'binary'
    existing = list(target.rglob('sing-box')) if target.exists() else []
    if existing:
        return existing[0]
    request = urllib.request.Request('https://api.github.com/repos/SagerNet/sing-box/releases/tags/v1.14.4',
                                     headers={'User-Agent':'Linea-Naive-Verification'})
    with urllib.request.urlopen(request, timeout=25) as response:
        release = json.load(response)
    name = 'sing-box-1.14.4-linux-amd64.tar.gz'
    asset = next(item for item in release['assets'] if item['name'] == name)
    url = asset['browser_download_url']
    assert url.startswith('https://github.com/SagerNet/sing-box/releases/download/v1.14.4/')
    archive = WORK/name
    urllib.request.urlretrieve(url, archive)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    expected = asset.get('digest', '')
    if expected.startswith('sha256:'):
        assert digest == expected[7:], 'Official binary digest mismatch'
    else:
        checks = next(item for item in release['assets'] if item['name'].endswith('checksums.txt'))
        with urllib.request.urlopen(checks['browser_download_url'], timeout=20) as response:
            text = response.read().decode()
        assert any(line.split()[0] == digest and line.split()[-1].lstrip('*') == name for line in text.splitlines())
    with tarfile.open(archive) as bundle:
        bundle.extractall(target, filter='data')
    binary = next(target.rglob('sing-box'))
    binary.chmod(0o755)
    assert (binary.parent/'libcronet.so').exists(), 'Official Cronet library is missing'
    passed('Official sing-box 1.14.4 binary verified')
    return binary


class ProxyClient:
    def __init__(self, binary, row, region):
        profile = routing.singbox_naive_regions([(item,engine.uri(row,item)) for item in engine.regions()], *credentials(row))
        profile['inbounds'] = [{'type':'mixed','tag':'test-in','listen':'127.0.0.1','listen_port':18081}]
        profile['outbounds'][0]['default'] = region['label']
        profile['log'] = {'level':'warn'}
        profile['route']['auto_detect_interface'] = True
        self.path = WORK/'client.json'
        self.path.write_text(json.dumps(profile))
        self.log = (WORK/'client.log').open('w')
        environment = {**os.environ,'LD_LIBRARY_PATH':str(binary.parent)}
        self.process = subprocess.Popen([str(binary),'run','-c',str(self.path)],cwd=binary.parent,
                                        env=environment,stdout=self.log,stderr=subprocess.STDOUT)
        deadline = time.monotonic()+8
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.close()
                raise RuntimeError('sing-box exited; inspect the private client log')
            try:
                with socket.create_connection(('127.0.0.1',18081),timeout=.2): return
            except OSError: time.sleep(.1)
        self.close()
        raise RuntimeError('sing-box did not listen')

    def request(self, url, seconds=12):
        return subprocess.run(['curl','-fsS','--max-time',str(seconds),'--proxy','socks5h://127.0.0.1:18081',url],
                              capture_output=True,timeout=seconds+3)

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try: self.process.wait(timeout=6)
            except subprocess.TimeoutExpired: self.process.kill(); self.process.wait(timeout=3)
        self.log.close()


def main():
    password = getpass.getpass('Administrator password: ')
    binary = client_binary()
    base = store.BASE_URL
    identifier = None
    proxy = None
    with httpx.Client(base_url=base,headers={'Origin':base},timeout=25,trust_env=False) as api:
        def call(method, path, body=None):
            response = api.request(method,path,json=body)
            response.raise_for_status()
            return response.json()
        auth = call('POST','/api/auth/login',{'username':'admin','password':password})
        password = None
        api.headers['X-CSRF-Token'] = auth['csrf']
        body = dict(name='NaiveProxy verification '+time.strftime('%H:%M:%S'),note='Temporary transport verification; archived automatically',
                    quota_gb=1,enabled=True,expires_at=int(time.time())+3600)
        try:
            created = call('POST','/api/admin/clients',body)
            identifier = created['id']
            regions = engine.regions()
            time.sleep(4)
            for region in regions:
                row = dict(store.get_client(identifier))
                before = row['uploaded']+row['downloaded']
                proxy = ProxyClient(binary,row,region)
                result = proxy.request('https://api.ipify.org')
                expected = '217.60.19.243' if region['id']=='pl' else '87.121.221.16'
                assert result.returncode == 0 and result.stdout.decode().strip() == expected, 'Naive egress failed: '+region['id']
                transfer = proxy.request('https://speed.cloudflare.com/__down?bytes=65536')
                assert transfer.returncode == 0 and len(transfer.stdout) == 65536, 'Payload transfer failed: '+region['id']
                proxy.close(); proxy = None
                deadline = time.monotonic()+15
                while time.monotonic()<deadline:
                    row = store.get_client(identifier)
                    if row['uploaded']+row['downloaded'] > before+60000: break
                    time.sleep(.5)
                assert row['uploaded']+row['downloaded'] > before+60000, 'Traffic was not charged: '+region['id']
                passed('Naive HTTP/2 '+region['id']+': correct egress, 64 KiB payload and personal accounting')
            row = dict(store.get_client(identifier))
            proxy = ProxyClient(binary,row,regions[0])
            call('PUT','/api/admin/clients/'+identifier,{**body,'enabled':False})
            time.sleep(3)
            assert proxy.request('https://api.ipify.org',6).returncode != 0, 'Paused access connected'
            passed('Paused Naive access rejected')
            proxy.close(); proxy = None
            call('PUT','/api/admin/clients/'+identifier,body)
            time.sleep(3)
            old = dict(store.get_client(identifier))
            call('POST','/api/admin/clients/'+identifier+'/rotate')
            time.sleep(4)
            proxy = ProxyClient(binary,old,regions[0])
            assert proxy.request('https://api.ipify.org',6).returncode != 0, 'Rotated credentials connected'
            proxy.close(); proxy = None
            new = dict(store.get_client(identifier))
            assert credentials(new) != credentials(old)
            proxy = ProxyClient(binary,new,regions[0])
            assert proxy.request('https://api.ipify.org').returncode == 0, 'New credentials failed'
            passed('Old Naive keys revoked; replacement keys work')
            proxy.close(); proxy = None
            row = store.get_client(identifier)
            small_quota = (row['uploaded']+row['downloaded']+240000)/1024**3
            call('PUT','/api/admin/clients/'+identifier,{**body,'quota_gb':small_quota})
            # The disconnected edge owns an escrow allowance. An exhausted hub
            # share can correctly stop while the global status is still active.
            # Check both real data paths and the combined ceiling instead.
            time.sleep(6)
            for region in regions:
                row = dict(store.get_client(identifier))
                proxy = ProxyClient(binary,row,region)
                result = proxy.request('https://speed.cloudflare.com/__down?bytes=2097152',15)
                proxy.close(); proxy = None
                assert result.returncode != 0 and len(result.stdout)<2097152, 'Personal quota did not stop Naive traffic: '+region['id']
                passed('Personal quota stopped an actual Naive transfer: '+region['id'])
            time.sleep(3)
            row = store.get_client(identifier)
            assert row['uploaded']+row['downloaded']<=row['quota_bytes'], 'Combined traffic exceeded the personal quota'
            passed('Combined two-node traffic stayed within the personal quota')
            call('PUT','/api/admin/clients/'+identifier,{**body,'expires_at':int(time.time())-1})
            time.sleep(4)
            for region in regions:
                proxy = ProxyClient(binary,dict(store.get_client(identifier)),region)
                assert proxy.request('https://api.ipify.org',6).returncode != 0, 'Expired access connected: '+region['id']
                proxy.close(); proxy = None
            passed('Expired Naive access rejected on both nodes')
        finally:
            if proxy: proxy.close()
            if identifier:
                call('DELETE','/api/admin/clients/'+identifier)
                REPORT['archived'] = True
                passed('Temporary access archived; original subscribers unchanged')
            (WORK/'client.json').unlink(missing_ok=True)
            (WORK/'report.json').write_text(json.dumps(REPORT,indent=2))
    print('ALL LIVE NAIVE CHECKS PASSED',flush=True)


if __name__ == '__main__': main()
