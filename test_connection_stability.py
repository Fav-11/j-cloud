#!/usr/bin/env python3
"""
Test connection stability to both backend and relay over time.
Runs quick checks every 10 seconds for 5 minutes.

This is a live diagnostic, not a hermetic test: it talks to the deployed
backend and the relay. Under pytest the three `test_*` probes are SKIPPED by
default so an offline sweep never touches the network; set
`JCLOUD_LIVE_PROBE=1` to run them:

    JCLOUD_LIVE_PROBE=1 python -m pytest test_connection_stability.py -v

Running the file directly (``python test_connection_stability.py``) always
probes, because that invocation is an explicit request for the diagnostic.
Even with the variable set, each probe returns a ``(ok, message)`` tuple, so
pytest records a pass whatever the result: read the printed summary, not the
pytest status.
"""
import asyncio
import os
import socket
import ssl
import time
import requests
from datetime import datetime

LIVE_PROBE = os.getenv("JCLOUD_LIVE_PROBE") == "1"

# Import pytest only when it is available, so the file still runs as a plain
# script in an environment without the test runner.
try:
    import pytest
except ImportError:  # pragma: no cover - script-only environment
    pytest = None

if pytest is not None:
    pytestmark = pytest.mark.skipif(
        not LIVE_PROBE,
        reason=(
            "live network probe: set JCLOUD_LIVE_PROBE=1 to contact the "
            "deployed backend and relay"
        ),
    )

BACKEND_URL = "https://j-cloud-online.fastapicloud.dev/api/v1/health"
RELAY_HOST = "jcloudrelay.duckdns.org"
RELAY_IP = "13.51.64.177"
RELAY_PORT = 7700

def test_backend():
    """Test backend API."""
    start = time.perf_counter()
    try:
        r = requests.get(BACKEND_URL, timeout=15)
        elapsed = (time.perf_counter() - start) * 1000
        if r.status_code == 200:
            return True, f"OK ({elapsed:.0f}ms)"
        else:
            return False, f"HTTP {r.status_code} ({elapsed:.0f}ms)"
    except requests.exceptions.Timeout:
        elapsed = (time.perf_counter() - start) * 1000
        return False, f"Timeout ({elapsed:.0f}ms)"
    except requests.exceptions.ConnectionError as e:
        elapsed = (time.perf_counter() - start) * 1000
        return False, f"ConnectionError ({elapsed:.0f}ms): {e}"
    except Exception as e:
        elapsed = (time.perf_counter() - start) * 1000
        return False, f"{type(e).__name__} ({elapsed:.0f}ms): {e}"

def test_relay_tls():
    """Test relay TLS handshake."""
    start = time.perf_counter()
    try:
        ctx = ssl.create_default_context()
        with ctx.wrap_socket(socket.socket(), server_hostname=RELAY_HOST) as s:
            s.settimeout(10)
            s.connect((RELAY_IP, RELAY_PORT))
            cert = s.getpeercert()
            elapsed = (time.perf_counter() - start) * 1000
            cn = ""
            for rdn in cert.get("subject", []):
                for attr in rdn:
                    if attr[0] == "commonName":
                        cn = attr[1]
                        break
            return True, f"OK ({elapsed:.0f}ms) CN={cn}"
    except socket.timeout:
        elapsed = (time.perf_counter() - start) * 1000
        return False, f"Timeout ({elapsed:.0f}ms)"
    except ssl.SSLError as e:
        elapsed = (time.perf_counter() - start) * 1000
        return False, f"SSL Error ({elapsed:.0f}ms): {e}"
    except OSError as e:
        elapsed = (time.perf_counter() - start) * 1000
        return False, f"OSError errno={e.errno} winerror={getattr(e, 'winerror', 'N/A')} ({elapsed:.0f}ms): {e}"
    except Exception as e:
        elapsed = (time.perf_counter() - start) * 1000
        return False, f"{type(e).__name__} ({elapsed:.0f}ms): {e}"

def test_relay_long_lived():
    """Test relay connection with periodic activity (simulates real session)."""
    start = time.perf_counter()
    try:
        ctx = ssl.create_default_context()
        sock = ctx.wrap_socket(socket.socket(), server_hostname=RELAY_HOST)
        sock.settimeout(15)
        sock.connect((RELAY_IP, RELAY_PORT))
        connect_time = (time.perf_counter() - start) * 1000
        
        # Send valid JCR1 MSG_TRANSPORT frames with minimal mux envelope every 2 seconds
        import struct
        JCR_MAGIC = b'JCR1'
        JCR_VERSION = 0x01
        MSG_TRANSPORT = 0x02
        JCR_HEADER = struct.Struct('>4sBBHI')
        MUX_DATA = 0x00
        MUX_HEADER = struct.Struct('>BIH')
        
        # Send 10 frames over 20 seconds
        for i in range(10):
            time.sleep(2)
            # Valid transport frame with empty mux payload (stream_id=0, length=0)
            mux_frame = MUX_HEADER.pack(MUX_DATA, 0, 0)
            jcr_frame = JCR_HEADER.pack(JCR_MAGIC, JCR_VERSION, MSG_TRANSPORT, 0, len(mux_frame)) + mux_frame
            try:
                sock.send(jcr_frame)
            except Exception as e:
                elapsed = (time.perf_counter() - start) * 1000
                sock.close()
                return False, f"Send failed at frame {i+1} ({elapsed:.0f}ms): {type(e).__name__}: {e}"
        
        elapsed = (time.perf_counter() - start) * 1000
        sock.close()
        return True, f"OK - 10 frames over 20s (connect: {connect_time:.0f}ms, total: {elapsed:.0f}ms)"
    except Exception as e:
        elapsed = (time.perf_counter() - start) * 1000
        return False, f"{type(e).__name__} ({elapsed:.0f}ms): {e}"

async def main():
    print("=" * 70)
    print("J-Cloud Connection Stability Test")
    print("=" * 70)
    print(f"Backend: {BACKEND_URL}")
    print(f"Relay:   {RELAY_HOST} ({RELAY_IP}:{RELAY_PORT})")
    print(f"Interval: 10s | Duration: ~5 minutes (30 cycles)")
    print("=" * 70)
    
    backend_failures = 0
    relay_failures = 0
    relay_long_failures = 0
    total_cycles = 10
    
    for cycle in range(1, total_cycles + 1):
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"\n[{ts}] Cycle {cycle}/{total_cycles}")
        print("-" * 50)
        
        # Test backend
        ok, msg = test_backend()
        if ok:
            print(f"  Backend API:  [OK] {msg}")
        else:
            print(f"  Backend API:  [FAIL] {msg}")
            backend_failures += 1
        
        # Test relay TLS
        ok, msg = test_relay_tls()
        if ok:
            print(f"  Relay TLS:    [OK] {msg}")
        else:
            print(f"  Relay TLS:    [FAIL] {msg}")
            relay_failures += 1
        
        # Test relay long-lived (every 3rd cycle to save time)
        if cycle % 2 == 0:
            ok, msg = test_relay_long_lived()
            if ok:
                print(f"  Relay 20s:    [OK] {msg}")
            else:
                print(f"  Relay 20s:    [FAIL] {msg}")
                relay_long_failures += 1
        
        # Progress summary
        if cycle % 5 == 0:
            print(f"\n  --- Summary after {cycle} cycles ---")
            print(f"  Backend failures:  {backend_failures}/{cycle}")
            print(f"  Relay TLS failures: {relay_failures}/{cycle}")
            print(f"  Relay 20s failures: {relay_long_failures}/{max(1, cycle//3)}")
        
        await asyncio.sleep(5)
    
    print("\n" + "=" * 70)
    print("FINAL RESULTS")
    print("=" * 70)
    print(f"Backend API:  {backend_failures}/{total_cycles} failures ({100*backend_failures/total_cycles:.1f}%)")
    print(f"Relay TLS:    {relay_failures}/{total_cycles} failures ({100*relay_failures/total_cycles:.1f}%)")
    print(f"Relay 20s:    {relay_long_failures}/{total_cycles//3} failures ({100*relay_long_failures/max(1,total_cycles//3):.1f}%)")
    
    if backend_failures == 0 and relay_failures == 0 and relay_long_failures == 0:
        print("\n[OK] All tests passed - connections are stable")
    elif backend_failures > total_cycles * 0.2 or relay_failures > total_cycles * 0.2:
        print("\n[FAIL] HIGH FAILURE RATE - persistent network issue detected")
    else:
        print("\n[WARN] Intermittent failures detected - likely transient network issues")

if __name__ == "__main__":
    asyncio.run(main())