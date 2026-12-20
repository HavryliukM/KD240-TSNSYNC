"""Spustenie: python3 -m kd240sync {sender|receiver|demo} [--config subor.toml] [--set sekcia.kluc=hodnota]"""
import argparse
import queue
import signal
import sys
import threading
import tomllib

from . import config, motor as motor_mod, net
from .timing import freeze_gc, try_realtime


def main(argv=None):
    ap = argparse.ArgumentParser(prog="kd240sync")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("sender", "receiver"):
        p = sub.add_parser(name)
        p.add_argument("--config", "-c", default=None)
        p.add_argument("--rt", action="store_true", help="skus SCHED_FIFO (root)")
        p.add_argument("--set", action="append", default=[], metavar="SEKCIA.KLUC=HODNOTA",
                       help="prepise hodnotu z konfiguracie, hodnota v syntaxi TOML "
                            "(napr. receiver.log_path='\"\"'); text bez uvodzoviek sa berie ako retazec")
    sub.choices["sender"].add_argument("--rpm", type=float, default=None,
                                       help="pociatocna rychlost [rpm]")
    sub.choices["receiver"].add_argument("--eof-stop", action="store_true",
                                         help="skonci, ked sa skonci vstup (proces spusteny dashboardom)")
    sub.choices["sender"].add_argument("--watchdog", type=float, default=0.0, metavar="S",
                                       help="zastav motor, ak do S sekund nepride prikaz (aj 'ping') "
                                            "alebo sa skonci vstup; pre dashboard")
    d = sub.add_parser("demo")
    d.add_argument("--seconds", type=float, default=12.0)
    args = ap.parse_args(argv)

    if args.cmd == "demo":
        from . import demo
        s = demo.run_demo(duration_s=args.seconds, quiet=False)
        print("sender:  ", s["sender"])
        print("receiver:", s["receiver"])
        return 0

    cfg = config.load(args.config, parse_overrides(args.set))
    if args.cmd == "sender" and args.rpm is not None:
        cfg["sender"]["initial_rpm"] = args.rpm
    if args.rt:
        print("realtime:", "ok" if try_realtime() else "nepodarilo sa (potrebny root)")

    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    if hasattr(signal, "SIGHUP"):       # pad SSH spojenia nesmie nechat motor bezat
        signal.signal(signal.SIGHUP, lambda *_: stop.set())
    motor = motor_mod.create(cfg)

    if args.cmd == "sender":
        from . import sender
        sock = net.make_sender_socket(cfg)
        cmds = queue.SimpleQueue()
        threading.Thread(target=sender.stdin_commands, args=(cmds, stop, args.watchdog > 0),
                         daemon=True).start()
        print("sender: prikazy 'rpm <cislo>', 'stop', 'quit'; Ctrl+C ukonci", flush=True)
        if args.rt:
            freeze_gc()
        stats = sender.run(cfg, motor, sock, stop, commands=cmds, watchdog_s=args.watchdog)
    else:
        from . import receiver
        sock = net.make_receiver_socket(cfg)
        if args.eof_stop:
            def _eof():
                for _ in sys.stdin:
                    pass
                stop.set()
            threading.Thread(target=_eof, daemon=True).start()
        print("receiver: caka na pakety; Ctrl+C ukonci", flush=True)
        if args.rt:
            freeze_gc()
        stats = receiver.run(cfg, motor, sock, stop)
    print("statistiky:", stats, flush=True)
    return 0


def parse_overrides(items) -> dict:
    """['receiver.log_path=""', 'sender.rate_hz=500'] -> vnoreny dict pre config.load."""
    out = {}
    for item in items or []:
        key, sep, raw = item.partition("=")
        parts = [p for p in key.strip().split(".") if p]
        if not sep or not parts:
            raise SystemExit(f"--set ocakava sekcia.kluc=hodnota, nie {item!r}")
        try:
            value = tomllib.loads(f"v = {raw.strip()}")["v"]
        except tomllib.TOMLDecodeError:
            value = raw.strip()
        d = out
        for p in parts[:-1]:
            d = d.setdefault(p, {})
        d[parts[-1]] = value
    return out


if __name__ == "__main__":
    raise SystemExit(main())
