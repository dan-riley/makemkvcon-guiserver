#!/usr/bin/env python3
import os,sys,struct,time
if sys.argv[1]!="guiserver": print("passthrough",sys.argv[1:]); sys.exit(7)
i,o=sys.stdin.buffer,sys.stdout.buffer
def w(b): o.write(b); o.flush()
def send(c,a=(),d=b""):
    if not a and not d and c<16: w(bytes([0xf0|c])); return
    w(struct.pack("<%dI"%(1+len(a)),(c<<24)|(len(a)<<16)|len(d),*a)+d)
def recv():
    f=i.read(1)
    if not f: sys.exit()
    if f[0]>=0xf0: return f[0]-0xf0,[],b""
    h=struct.unpack("<I",f+i.read(3))[0];n=(h>>16)&255
    return h>>24,list(struct.unpack("<%dI"%n,i.read(4*n))),i.read(h&0xffff)
def cb(*a): send(*a); assert recv()[0]==2
w(b"A0001:std$\xaa"); assert i.read(1)==b"\xbb"
out=""
sel: dict[int, int] = {}
nm: dict[int, str] = {}
ti: dict[int, str] = {}
# ap_iaMkvFlags (38) per handle; handle 20 is title 0 track 0, flagged default by the disc.
fl: dict[int, str] = {20: "d"}
while True:
    c,a,d=recv(); r=([1],b"")
    if os.environ.get("SEQUENCE"):
        with open(os.environ["SEQUENCE"],"a") as log:
            log.write("%d\t%s\t%s\n"%(c,a,d[:-1].decode() if d else ""))
    if c==32: r=([1],b"fake\0")
    elif c==16: out=d[:-1].decode()
    elif c==17:
        # apBackUpdateDrive: args are (index, name-flags, state, fs-flags, data-size);
        # flags bit 1=drive name, bit 2=disk name, bit 4=device name (client.cpp).
        cb(194,[0,7,2,1,0],b"FAKE DRIVE\0MOVIE\0/dev/sr0\0")
        cb(194,[1,1,256,0,0],b"")
    elif c in (18,19,20,37,38):
        if c==18 and os.environ.get("OPEN_FLAGS"):
            open(os.environ["OPEN_FLAGS"],"w").write("%d\t%s\n"%(a[0],d[:-1].decode()))
        cb(192);cb(202,[1,0,3])
        for t in range(3): cb(203,[t,10+t,0,1,0,0,0]); cb(204,[t,0,20+t,0]); cb(204,[t,1,30+t,0]); cb(204,[t,2,40+t,0])
        cb(193)
    elif c==26:
        h,k=a[0],a[2]
        if k==1 and 30<=h<40: r=([6214,0],b"")
        elif k==38: r=([0,1],(fl.get(h,"")+"\0").encode())
        else: r=([0,1],(ti.get(h,"orig")+"\0").encode()) if k==2 else ([0,1],(nm.get(h,"t%d.mkv"%h)+"\0").encode() if k==27 else b"v\0")
    elif c==35:
        assert a[3]==1 and a[2] in (2,27,38); v=d[:-1].decode()
        if a[2]==27: nm[a[0]]=v
        elif a[2]==38: fl[a[0]]="".join(sorted(set(v)&set("df")))  # the real parser drops unknown letters
        else: ti[a[0]]=v; nm[a[0]]=v.replace(":","-")+".mkv"
    elif c==24: r=([sel.get(a[0],0 if 10<=a[0]<13 else 1)],b"")
    elif c==25:
        sel[a[0]]=a[2]
        if 10<=a[0]<13:
            t=a[0]-10
            sel[20+t],sel[30+t],sel[40+t]=1,0,1
    elif c==23:
        # The real engine's rip stream: total name, a layout with info rows, row values,
        # then the bars. AppGetString answers "fake" for every code, so labels resolve to it.
        rows=[5026,5029]
        cb(192);cb(198,[5000]);cb(197,[5001,0,0,2]+rows);cb(199,[0],b"/fake/source\0");cb(199,[1],b"12.3 M/s [4.2X]\0")
        cb(197,[5002,0,0,2]+rows)  # the engine re-sends the same rows under a new stage name
        cb(195,[32768]);cb(196,[16384]);cb(200,[3000,0],b'say "hi"\0');cb(195,[65536]);cb(196,[65536])
        for t in range(3):
            if sel.get(10+t,0): open(os.path.join(out,nm.get(10+t,"t%d.mkv"%(10+t))),"w").write("x")
        assert all(sel[30+t]==0 for t in range(3))
        if os.environ.get("CHECK_TRACK_EDITS"):
            assert sel[40]==0 and ti[40]=="Main audio" and fl[20]=="f"
        cb(193)
    send(1,*r)
    if c==3: break
