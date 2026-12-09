"""Host-wide CPU, memory and NVIDIA GPU snapshots; no experiment mutations."""
import csv
import os
import pwd
from pathlib import Path
import subprocess
import time
from datetime import datetime, timezone

def cpu_ticks():
    v=list(map(int,Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
    return sum(v),v[3]+v[4]

def number(value):
    try:return float(value)
    except (ValueError,TypeError):return None

def sample():
    result={'observed_at':datetime.now(timezone.utc).isoformat(timespec='seconds'), 'errors':[]}
    try:
        a=cpu_ticks();time.sleep(0.25);b=cpu_ticks();dt=b[0]-a[0]
        result['cpu']={'percent':round(max(0,min(100,100*(1-(b[1]-a[1])/dt))),1) if dt>0 else None,
                       'cores':os.cpu_count(),'load':list(os.getloadavg())}
    except (OSError,ValueError) as e:result['errors'].append('CPU: '+str(e))
    try:
        mem={line.split(':')[0]:int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines()}
        total=mem['MemTotal'];available=mem['MemAvailable']
        result['memory']={'total_bytes':total,'used_bytes':total-available,'available_bytes':available,
                          'percent':round(100*(total-available)/total,1)}
    except (OSError,ValueError,KeyError) as e:result['errors'].append('Memory: '+str(e))
    try:
        p=subprocess.run(['nvidia-smi','--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,uuid',
                          '--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=8)
        if p.returncode:raise ValueError('nvidia-smi exit '+str(p.returncode))
        result['gpus']=[]
        for row in csv.reader(p.stdout.splitlines()):
            if len(row)!=7:continue
            i,name,util,used,total,temp,uuid=[s.strip() for s in row]
            result['gpus'].append({'index':i,'uuid':uuid,'name':name,'processes':None,'percent':number(util),
                                   'used_mib':number(used),'total_mib':number(total),'temperature':number(temp)})
    except (OSError,ValueError,subprocess.TimeoutExpired) as e:
        result['gpus']=None;result['errors'].append('GPU: '+str(e))
    if result.get('gpus') is not None:
        try:
            query=subprocess.run(['nvidia-smi','--query-compute-apps=gpu_uuid,pid,process_name,used_gpu_memory',
                                  '--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=8)
            if query.returncode:raise ValueError('nvidia-smi process query exit '+str(query.returncode))
            by_uuid={g['uuid']:g for g in result['gpus']}
            for g in by_uuid.values():g['processes']=[]
            for row in csv.reader(query.stdout.splitlines()):
                if len(row)!=4:continue
                uuid,pid,program,memory=[v.strip() for v in row]
                if uuid not in by_uuid or not pid.isdecimal():continue
                proc=Path('/proc')/pid
                item={'pid':int(pid),'user':None,'program':Path(program).name,'used_mib':number(memory)}
                try:
                    uid=proc.stat().st_uid
                    try:item['user']=pwd.getpwuid(uid).pw_name
                    except KeyError:item['user']='UID '+str(uid)
                except OSError:item['owner_status']='进程已退出或无权读取'
                try:
                    args=proc.joinpath('cmdline').read_bytes().decode(errors='replace').split('\0')
                    script=next((Path(v).name for v in args[1:] if v.endswith(('.py','.sh','.R','.jl'))),None)
                    if script:item['program']=script
                    elif '-m' in args and args.index('-m')+1<len(args):item['program']=args[args.index('-m')+1]
                except OSError:pass
                by_uuid[uuid]['processes'].append(item)
            for g in by_uuid.values():g['processes'].sort(key=lambda p:-(p['used_mib'] or 0))
        except (OSError,ValueError,subprocess.TimeoutExpired) as e:
            for g in result['gpus']:g['processes']=None
            result['errors'].append('GPU processes: '+str(e))
    return result
