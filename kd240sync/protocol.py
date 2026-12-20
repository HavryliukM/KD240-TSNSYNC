"""Format UDP paketu, ktory posiela doska 1 (sender) doske 2 (receiver).

Little-endian, bez zarovnania (40 bajtov):
  H  magic        0x4B54
  B  version      3
  B  flags        bit0 = VALID, bit1 = STOP (sender konci, receiver ma motor uvolnit)
  I  seq          poradove cislo paketu (kazdy paket +1)
  Q  t_tx_ns      cas odoslania, CLOCK_REALTIME v nanosekundach
  Q  t_sample_ns  cas vzorky, z ktorej je theta_deg (CLOCK_REALTIME, ns); 0 = neznamy
  d  theta_deg    rozvinuty (viacotackovy) uhol motora 1 v stupnoch
  f  omega_rpm    namerane otacky motora 1
  f  alpha_rpm_s  zrychlenie ziadanej rychlosti sendera (rampa) [rpm/s]; 0 = nezname

Verzia 2 (20. 12. 2026) pridala t_sample_ns: pri synchronizovanych hodinach (PTP + phc2sys) z neho
receiver vie presny vek polohy a predpovie ju na okamih svojej vzorky (receiver.sample_age).
Verzia 3 (20. 12. 2026) pridala alpha_rpm_s pre priamu vazbu na zrychlenie v regulatore receivera
(voltage_pd.kaff_v_per_dps2). Zrychlenie sa neda derivovat zo zasumenej rychlosti, rampa sendera je presna.
"""
import struct
from dataclasses import dataclass

MAGIC = 0x4B54
VERSION = 3
FMT = "<HBBIQQdff"
SIZE = struct.calcsize(FMT)

FLAG_VALID = 0x01
FLAG_STOP = 0x02


class ProtocolError(ValueError):
    pass


@dataclass(frozen=True)
class Packet:
    seq: int
    t_tx_ns: int
    theta_deg: float
    omega_rpm: float
    flags: int = FLAG_VALID
    t_sample_ns: int = 0
    alpha_rpm_s: float = 0.0

    @property
    def stop(self) -> bool:
        return bool(self.flags & FLAG_STOP)


def pack(p: Packet) -> bytes:
    return struct.pack(FMT, MAGIC, VERSION, p.flags, p.seq & 0xFFFFFFFF,
                       p.t_tx_ns, p.t_sample_ns, p.theta_deg, p.omega_rpm, p.alpha_rpm_s)


def unpack(data: bytes) -> Packet:
    if len(data) != SIZE:
        raise ProtocolError(f"zla dlzka {len(data)} (ocakavane {SIZE})")
    magic, ver, flags, seq, t_tx, t_sample, theta, omega, alpha = struct.unpack(FMT, data)
    if magic != MAGIC:
        raise ProtocolError("zly magic")
    if ver != VERSION:
        raise ProtocolError(f"nepodporovana verzia {ver}")
    return Packet(seq=seq, t_tx_ns=t_tx, theta_deg=theta, omega_rpm=omega, flags=flags,
                  t_sample_ns=t_sample, alpha_rpm_s=alpha)
