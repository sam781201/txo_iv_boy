"""Best-effort opening window watcher for a single Actions runner."""
import os
import sys
import time
import subprocess
from datetime import timedelta

def watch(clock,sleep,sample):
    now=clock()
    start=now.replace(hour=8,minute=45,second=0,microsecond=0)
    end=now.replace(hour=9,minute=15,second=0,microsecond=0)
    if now.weekday()>4:return sample()
    # Delayed cron outside opening window: one normal snapshot, no fabricated backfill.
    if now>end+timedelta(seconds=59):return sample()
    if now<start:
        # Avoid a long wait if job unexpectedly ran on the wrong time of day.
        if (start-now).total_seconds()>25*60:return sample()
        sleep((start-now).total_seconds())
    result=0
    while clock()<=end+timedelta(seconds=59):
        result=sample()
        after=clock()
        next_min=after.replace(second=0,microsecond=0)+timedelta(minutes=1)
        if next_min>end:break
        sleep(max(0,(next_min-after).total_seconds()))
    return result

def main():
    from main import now_taipei
    env=dict(os.environ,V5_OPENING_WATCH="1")
    def sample():
        try:
            return subprocess.run([sys.executable,"-u","main.py"],env=env,timeout=120,check=False).returncode
        except subprocess.TimeoutExpired:
            print("V5 opening sample timed out; missing observation, continue.")
            return 1
    return watch(now_taipei,time.sleep,sample)
if __name__=="__main__":
    sys.exit(main())
