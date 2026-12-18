# Open the R4 port, send V and a few T requests, print every line for N s.
import os
import select
import sys
import termios
import time

path = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyACM0"
secs = float(sys.argv[2]) if len(sys.argv) > 2 else 5.0
fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
a = termios.tcgetattr(fd)
a[0] = a[1] = a[3] = 0
a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL | termios.HUPCL
a[6][termios.VMIN] = 0
a[6][termios.VTIME] = 0
termios.tcsetattr(fd, termios.TCSANOW, a)
os.write(fd, b"\nV\n")
end = time.time() + secs
nxt = 0
i = 1
buf = b""
while time.time() < end:
    if time.time() >= nxt:
        t1 = time.clock_gettime_ns(time.CLOCK_REALTIME)
        os.write(fd, b"T %d\n" % i)
        print("host sent T %d at %d" % (i, t1))
        i += 1
        nxt = time.time() + 0.5
    r, _, _ = select.select([fd], [], [], 0.05)
    if r:
        t4 = time.clock_gettime_ns(time.CLOCK_REALTIME)
        buf += os.read(fd, 4096)
        *lines, buf = buf.split(b"\n")
        for ln in lines:
            print("%d  %s" % (t4, ln.decode("ascii", "replace")))
os.close(fd)
