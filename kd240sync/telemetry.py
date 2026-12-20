"""Telemetria pre dashboard: vzorky sendera a receivera po UDP v davkach, stav ako JSON.

Kazda vzorka (sample_hz, na doske 2 kHz) sa zapise do davky; plna davka (BATCH vzoriek) sa posle
jednym datagramom. Odoslanie je neblokujuce a chyba siete sa len zapocita, takze telemetria
nikdy nezdrzi riadiacu slucku. Raz za STATUS_PERIOD_S sa posle stav ako JSON a precita sa
pripadny prikaz z dashboardu (len od adresy, kam telemetria ide).

Synchronizacna chyba vzorky k (rovnaka ako v tools/sync_compare.py):
    e = theta2 - d_off - g * theta1,   d_off = off_local - g * off_remote,   g = direction * ratio
"""
import json
import math
import socket
import struct

MAGIC = 0x4B55
VERSION = 1
SRC_TX, SRC_RX = 1, 2
HDR = struct.Struct("<HBBHI")               # magic, verzia, zdroj, pocet vzoriek, poradie davky
# sender: k, theta_deg, speed_rpm, u, rpm_ref, lag_us
TX_REC = struct.Struct("<qdffff")
# receiver: k, theta_deg, speed_rpm, u, lag_us, d_off_deg, lat_ms, state
RX_REC = struct.Struct("<qdfffdfB")
RECORDS = {SRC_TX: TX_REC, SRC_RX: RX_REC}
BATCH = 20                                  # 20 vzoriek = 10 ms pri 2 kHz, datagram < 1 kB
STATUS_PERIOD_S = 0.25
MAX_COMMAND = 64


class TelemetryError(ValueError):
    pass


def parse_addr(addr: str):
    """'111.222.0.10:5010' -> ('111.222.0.10', 5010)."""
    host, sep, port = str(addr).rpartition(":")
    if not sep or not host:
        raise ValueError(f"telemetry_addr musi byt v tvare ip:port, nie {addr!r}")
    port = int(port)
    if not 0 < port < 65536:
        raise ValueError(f"neplatny port v telemetry_addr: {addr!r}")
    return host, port


class TelemetrySender:
    def __init__(self, addr: str, source: int, batch: int = BATCH):
        if source not in RECORDS:
            raise ValueError(f"neznamy zdroj telemetrie: {source}")
        self.dest = parse_addr(addr)
        self.source = source
        self.rec = RECORDS[source]
        self.batch = int(batch)
        self.buf = bytearray(HDR.size + self.batch * self.rec.size)
        self.n = 0
        self.seq = 0
        self.errors = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)

    def add(self, *values):
        self.rec.pack_into(self.buf, HDR.size + self.n * self.rec.size, *values)
        self.n += 1
        if self.n >= self.batch:
            self.flush()

    def flush(self):
        if not self.n:
            return
        HDR.pack_into(self.buf, 0, MAGIC, VERSION, self.source, self.n, self.seq & 0xFFFFFFFF)
        self._send(memoryview(self.buf)[:HDR.size + self.n * self.rec.size])
        self.n = 0
        self.seq += 1

    def status(self, d: dict):
        self._send(json.dumps(d, separators=(",", ":"), default=str).encode())

    def poll_command(self):
        """Prikaz z dashboardu (reset, enable, disable, set <kluc> <hodnota>, defaults) alebo None. Neblokuje."""
        try:
            data, addr = self.sock.recvfrom(MAX_COMMAND)
        except (BlockingIOError, InterruptedError):
            return None
        except OSError:
            return None
        if addr[0] != self.dest[0]:
            return None
        cmd = data.decode("ascii", "replace").strip().lower()
        return cmd or None

    def _send(self, data):
        try:
            self.sock.sendto(data, self.dest)
        except OSError:
            self.errors += 1

    def close(self):
        try:
            self.flush()
        finally:
            self.sock.close()


def decode(data: bytes):
    """Datagram -> ('status', dict) alebo ('batch', zdroj, [zaznamy]). Pri chybe TelemetryError."""
    if data[:1] == b"{":
        try:
            d = json.loads(data)
        except (ValueError, UnicodeDecodeError) as e:
            raise TelemetryError(f"neplatny JSON: {e}") from e
        if not isinstance(d, dict):
            raise TelemetryError("stav musi byt objekt")
        return ("status", d)
    if len(data) < HDR.size:
        raise TelemetryError("kratky datagram")
    magic, ver, src, n, _seq = HDR.unpack_from(data, 0)
    if magic != MAGIC or ver != VERSION:
        raise TelemetryError("zly magic alebo verzia")
    rec = RECORDS.get(src)
    if rec is None:
        raise TelemetryError(f"neznamy zdroj {src}")
    if len(data) != HDR.size + n * rec.size:
        raise TelemetryError("dlzka nesedi s poctom vzoriek")
    return ("batch", src, [rec.unpack_from(data, HDR.size + i * rec.size) for i in range(n)])


def finite_or_none(x):
    return x if isinstance(x, (int, float)) and math.isfinite(x) else None
