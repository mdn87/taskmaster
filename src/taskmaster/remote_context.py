"""Bounded, freshness-checked observations from a remote operator workstation.

SSH authenticates transport. This module does not expose a network listener or
move evidence authority: Taskmaster on the receiving host validates and projects.
"""
from __future__ import annotations
import argparse
import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request
from zoneinfo import ZoneInfo
from . import timefmt
from .strictjson import loads

MAX_BYTES = 20 * 1024 * 1024
MAX_NOTE = 64 * 1024
V1 = 'taskmaster.remote-context/v1'
V2 = 'taskmaster.remote-context/v2'  # adds tuan_health (Tuan collection watch)
KEYS = {'schema','observed_at','max_age_seconds','timezone','dias_status','context','notes'}
TUAN_INTERVAL = 900


def validate(value, now):
    if not isinstance(value, dict) or set(value) != (KEYS | {'tuan_health'} if value.get('schema') == V2 else KEYS):
        raise ValueError('invalid remote context envelope')
    if value['schema'] not in (V1, V2) or type(value['max_age_seconds']) is not int or not 1 <= value['max_age_seconds'] <= 600:
        raise ValueError('invalid remote context schema or age')
    if value['schema'] == V2 and value['tuan_health'] is not None:
        from . import tuan_health
        tuan_health.validate(value['tuan_health'])
    age = timefmt.seconds_between(value['observed_at'], now)
    if not 0 <= age <= value['max_age_seconds']:
        raise ValueError('remote context is not current')
    ZoneInfo(value['timezone'])
    if value['dias_status'] not in ('current','unavailable'):
        raise ValueError('invalid Dias observation status')
    if value['dias_status'] == 'current' and not isinstance(value['context'], dict):
        raise ValueError('invalid Dias context')
    if value['dias_status'] == 'unavailable' and value['context'] is not None:
        raise ValueError('unavailable Dias must not retain current context')
    if not isinstance(value['notes'], dict) or len(value['notes']) > 128:
        raise ValueError('invalid remote notes')
    for key, row in value['notes'].items():
        if not isinstance(key,str) or not key or not isinstance(row,dict) or set(row) != {'status','data'}:
            raise ValueError('invalid note observation')
        if row['status'] == 'present':
            raw = base64.b64decode(row['data'], validate=True)
            if len(raw) > MAX_NOTE:
                raise ValueError('remote note oversized')
        elif row['status'] not in ('missing','unavailable','invalid') or row['data'] is not None:
            raise ValueError('invalid note observation status')
    return value


def read(settings, now):
    with Path(settings['context_file']).open('rb') as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('remote context oversized')
    return validate(loads(data, max_bytes=MAX_BYTES), now)


def _is_apu_capture(request):
    if not isinstance(request, dict) or 'capture' not in request:
        return False
    from .apu_transport import CAPTURE
    return request['capture'] == CAPTURE


def capture(request):
    """Capture ordinary workstation context or the separate bounded APU summary."""
    if _is_apu_capture(request):
        from . import apu_transport
        return apu_transport.capture(request)
    from . import handoffs, watch
    if not isinstance(request,dict) or set(request) - {'tuan'} != {'dias_url','timezone','notes'}:
        raise ValueError('invalid capture request')
    if 'tuan' in request and (not isinstance(request['tuan'],dict) or set(request['tuan']) != {'store'}
                              or not (request['tuan']['store'] is None or isinstance(request['tuan']['store'],str))):
        raise ValueError('invalid Tuan health request')
    import re
    if not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}',request['dias_url']):
        raise ValueError('Dias must remain loopback-only')
    # Capture forwards the source zone; only the Linux owner interprets dates.
    # Windows Python may not have an IANA timezone database installed.
    if not isinstance(request['timezone'], str) or not re.fullmatch(r'[A-Za-z_]+(?:/[A-Za-z_+-]+)*', request['timezone']):
        raise ValueError('invalid source timezone')
    if not isinstance(request['notes'],dict) or len(request['notes']) > 128:
        raise ValueError('invalid note scope')
    result={'schema':'taskmaster.remote-context/v1','observed_at':timefmt.now(),'max_age_seconds':45,
            'timezone':request['timezone'],'dias_status':'unavailable','context':None,'notes':{}}
    try:
        with urllib.request.urlopen(request['dias_url']+'/api/v1/trails/context',timeout=3) as response:
            raw=response.read(5*1024*1024+1)
        context=loads(raw,max_bytes=5*1024*1024)
        if not isinstance(context,dict) or context.get('schemaVersion') != 1:
            raise ValueError('invalid Dias feed')
        result.update(dias_status='current',context=context)
    except (OSError,ValueError):
        pass
    for target, source in request['notes'].items():
        path=Path(source)
        if not path.is_absolute() or path.name != 'handoff.md' or path.parent.name not in handoffs.FOLDERS.values():
            raise ValueError('capture only accepts exact standard note paths')
        try:
            for parent in (path.parent.parent,path.parent):watch.plain(parent,directory=True)
            watch.plain(path)
            before=path.stat()
            with path.open('rb') as stream:raw=stream.read(MAX_NOTE+1)
            after=path.stat()
            if len(raw)>MAX_NOTE or (before.st_size,before.st_mtime_ns,before.st_ino)!=(after.st_size,after.st_mtime_ns,after.st_ino):
                raise ValueError('note changed or oversized')
            row={'status':'present','data':base64.b64encode(raw).decode('ascii')}
        except FileNotFoundError:row={'status':'missing','data':None}
        except OSError:row={'status':'unavailable','data':None}
        except ValueError:row={'status':'invalid','data':None}
        result['notes'][target]=row
    if 'tuan' in request:
        from . import tuan_health
        result.update(schema=V2,tuan_health=tuan_health.observe(request['tuan']['store']))
    return result


def _previous_tuan(destination):
    """The last Tuan observation kept at the destination, carried between doctor runs."""
    from . import tuan_health
    try:
        value=loads(destination.read_bytes(),max_bytes=MAX_BYTES).get('tuan_health')
        return tuan_health.validate(value) if value is not None else None
    except (OSError,ValueError,AttributeError):
        return None


def _collector_interval(cfg):
    interval = cfg.get('interval_seconds', 15)
    if type(interval) is not int or not 5 <= interval <= 300:
        raise ValueError('collector interval_seconds must be 5..300')
    return interval


def _trim_ended_sessions(snapshot, retain_days):
    if retain_days is None:
        return
    if type(retain_days) is not int or not 1 <= retain_days <= 365:
        raise ValueError('ended_retention_days must be 1..365')
    ctx = snapshot.get('context')
    if not isinstance(ctx, dict) or not isinstance(ctx.get('endedSessions'), list):
        return
    cutoff = retain_days * 86400
    obs = snapshot['observed_at']
    ctx['endedSessions'] = [
        row for row in ctx['endedSessions']
        if isinstance(row, dict) and timefmt.is_valid(row.get('observedAt'))
        and timefmt.seconds_between(row['observedAt'], obs) <= cutoff
    ]


def collect(path):
    from . import watch, publication
    cfg=watch.read_json(Path(path))
    interval=_collector_interval(cfg)
    effective_max_age=max(45,min(600,2*interval+15))
    ended_retention_days=cfg.get('ended_retention_days')
    destination=Path(cfg['destination'])
    destination.parent.mkdir(parents=True,exist_ok=True)
    with publication.writer_lock(destination.parent/'remote-collect'):
        request={k:cfg[k] for k in ('dias_url','timezone','notes')}
        tuan=cfg.get('tuan')
        previous=_previous_tuan(destination) if tuan is not None else None
        if tuan is not None and (previous is None or timefmt.seconds_between(previous['observed_at'],timefmt.now())
                                 >= int(tuan.get('interval_seconds',TUAN_INTERVAL))):
            request['tuan']={'store':tuan.get('store')}
        started=time.monotonic()
        try:
            with tempfile.TemporaryFile() as output:
                result=subprocess.run(cfg['command'],input=json.dumps(request).encode(),stdout=output,
                                      stderr=subprocess.DEVNULL,timeout=20,check=False)
                if result.returncode:raise ValueError('capture transport failed')
                output.seek(0);raw=output.read(MAX_BYTES+1)
            if len(raw)>MAX_BYTES:raise ValueError('capture oversized')
            snapshot=validate(loads(raw,max_bytes=MAX_BYTES),timefmt.now())
            if set(snapshot['notes']) != set(request['notes']):raise ValueError('capture scope mismatch')
            if interval > 15:
                snapshot['max_age_seconds']=max(snapshot['max_age_seconds'],effective_max_age)
            _trim_ended_sessions(snapshot,ended_retention_days)
            if tuan is not None:
                if 'tuan' in request:
                    from . import tuan_health
                    current=snapshot.get('tuan_health') or tuan_health._error('capture_unsupported')
                else:
                    current=previous
                snapshot.update(schema=V2,tuan_health=current)
            watch.atomic_json(destination,snapshot,compact=True,sync=False)
            status={'ok':True,'observed_at':snapshot['observed_at'],'error':None}
        except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
            # Explicit unavailable observations prevent old copies appearing fresh.
            snapshot={'schema':'taskmaster.remote-context/v1','observed_at':timefmt.now(),'max_age_seconds':effective_max_age,
                      'timezone':cfg['timezone'],'dias_status':'unavailable','context':None,
                      'notes':{p:{'status':'unavailable','data':None} for p in cfg['notes']}}
            if tuan is not None:
                snapshot.update(schema=V2,tuan_health=previous)
            watch.atomic_json(destination,snapshot,compact=True,sync=False)
            status={'ok':False,'observed_at':snapshot['observed_at'],'error':type(exc).__name__}
        status['seconds']=round(time.monotonic()-started,3)
        watch.atomic_json(destination.with_name('context-transport-status.json'),status,sync=False)
    if 'apu_review' in cfg:
        from . import apu_transport
        apu_transport.poll(cfg['apu_review'], cfg['command'], destination, Path(path))
    return status


def main(argv=None):
    p=argparse.ArgumentParser();p.add_argument('mode',choices=('capture','collect'))
    p.add_argument('--config');p.add_argument('--once',action='store_true');a=p.parse_args(argv)
    if a.mode=='capture':
        raw=sys.stdin.buffer.read(MAX_BYTES+1)
        request=loads(raw,max_bytes=MAX_BYTES)
        if _is_apu_capture(request):
            from . import apu_contract, apu_transport
            result = (apu_transport.capture(request) if len(raw) <= apu_contract.MAX_BYTES
                      else apu_transport.observation('invalid'))
            sys.stdout.buffer.write(apu_transport.encode(result))
        else:
            sys.stdout.buffer.write(json.dumps(capture(request)).encode())
        return 0
    while True:
        start=time.monotonic()
        interval=15
        try:
            from . import watch
            interval=_collector_interval(watch.read_json(Path(a.config)))
        except Exception:
            pass
        try:result=collect(a.config)
        except Exception as exc:result={'ok':False,'error':type(exc).__name__}
        print(json.dumps(result),flush=True)
        if a.once:return 0 if result['ok'] else 1
        time.sleep(max(1,interval-(time.monotonic()-start)))

if __name__=='__main__':raise SystemExit(main())
