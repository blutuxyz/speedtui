#!/usr/bin/env python3
import sys, time
a=sys.argv
if "-h" in a: print("--forceflush --connect-timeout --omit"); sys.exit()
host=a[a.index("-c")+1]; t=int(a[a.index("-t")+1]); rev="-R" in a
omit=int(a[a.index("-O")+1]) if "-O" in a else 0
def iv(s,e,v,tail=""): print("[SUM] %6.2f-%-6.2f sec  1.00 MBytes  %s Mbits/sec%s"%(s,e,v,tail),flush=True)
def run(v,until=None):
    for i in range(int(omit/0.2)):  # buffers filling: far too fast, left out
        iv(i*.2,i*.2+.2,1500,"                  (omitted)"); time.sleep(.02)
    for i in range(int((until or t)/0.2)):
        iv(i*.2,i*.2+.2,v(i*.2) if callable(v) else v); time.sleep(.02)
def end(v): iv(0,t,v,"   sender"); iv(0,t,v,"   receiver")
def die(m): print("iperf3: error - "+m,flush=True); sys.exit(1)
if host=="busy": die("the server is busy running a test. try again later")
if host=="lowup": v=900 if rev else 14.8; run(v); end(v)
elif host in ("good","steady"): v=950 if rev else 800; run(v); end(v)
elif host=="wobble":  # swings every second, never settles
    run(lambda s: 1000 if int(s)%2 else 600); end(700)
elif host=="cut": run(700,t*0.8); die("control socket has closed unexpectedly")
elif host=="early": run(700,t*0.2); die("control socket has closed unexpectedly")
elif host=="hang": run(600); time.sleep(60)
elif host=="stuck":   # port 5200 accepts and then says nothing, like some public ones
    if a[a.index("-p")+1]=="5200": time.sleep(60)
    v=950 if rev else 800; run(v); end(v)
