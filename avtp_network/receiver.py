#!/usr/bin/env python3
"""
receiver.py — AVTP MPEG-TS Receiver (multi-stream, live FFplay display)
=======================================================================
Recebe pacotes AVTP MPEG-TS da rede, separa-os por stream ID (uma câmera por
stream) e envia um dos streams em tempo real para o 'ffplay' através de um
sub-processo via PIPE (stdin).

Each AVTP stream (one per camera of the camera rig) gets its own:

* sequence-number / loss tracking (IEEE 1722 numbers sequences per stream);
* file ``avtp_<camera>.ts`` in the output folder;
* chunks handed to the optional ``on_ts_data(camera_name, data)`` callback.

Only one stream is shown in ffplay (``video_stream``, default: the first
camera of the rig). Streams whose ID is not in the rig are still received and
saved as ``avtp_<stream id in hex>.ts``.

Can be used in two ways:

* As a library: ``AvtpReceiver`` runs the receive loop in a background thread
  so it can live inside another module (e.g. the vehicle controls module).
* As a standalone script (``python avtp_network/receiver.py``).

Options
-------
    --interface         Network interface to listen on     (default: veth-r)
    --output-dir        Directory to save each stream as avtp_<camera>.ts (optional)
    --camera-rig        Camera rig JSON mapping stream IDs to camera names
                        (default: data/camera_rigs/hood.json)
    --video-stream      Camera shown in the ffplay window  (default: first of the rig)
    --timeout           Stop after N seconds of silence    (default: off)
    --no-video-window   Do not open the live ffplay window
"""
from __future__ import annotations

import argparse
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from avtp_network.avtp import AVTP_ETHERTYPE, parse_mpegts_stream_packet, parse_stream_id

DEFAULT_INTERFACE = "veth-r"


def stream_filename(name: str) -> str:
    """File name of a received stream inside the output folder."""
    return f"avtp_{name}.ts"


# ── Argument parsing ──────────────────────────────────────────────────────────

def parse_args():
    parser = argparse.ArgumentParser(description="AVTP MPEG-TS Video Receiver with FFplay")
    parser.add_argument("-i", "--interface", default=DEFAULT_INTERFACE, help=f"Network interface to listen on (default: {DEFAULT_INTERFACE})")
    parser.add_argument("-o", "--output-dir", default=None, help="Directory to save each stream to as avtp_<camera>.ts (optional)")
    parser.add_argument("--camera-rig", default=None, help="Camera rig JSON mapping stream IDs to camera names (default: data/camera_rigs/hood.json)")
    parser.add_argument("--video-stream", default=None, help="Camera shown in the ffplay window (default: first camera of the rig)")
    parser.add_argument("-t", "--timeout", type=float, default=None, help="Stop after this many seconds without packets (optional)")
    parser.add_argument("--no-video-window", action="store_true", help="Do not open the live ffplay window")
    return parser.parse_args()


# ── Per-stream receiver state ─────────────────────────────────────────────────

class ReceiverState:
    """
    State of ONE AVTP stream: acumula os blocos MPEG-TS recebidos -> jitter
    buffer -> envia pro ffplay, pro disco (arquivo .ts) e pro callback
    ``on_ts_data(data)``.
    """

    def __init__(
        self,
        output_path: Path | None = None,
        video_window: bool = True,
        on_ts_data: Optional[Callable[[bytes], None]] = None,
        name: str = "stream",
        stream_id: int | None = None,
    ):
        self.name = name
        self.stream_id = stream_id
        self.packets_received = 0
        self.bytes_received = 0
        self.start_time = time.time()

        self.last_sequence_num = None
        self.packets_lost = 0

        self.on_ts_data = on_ts_data

        # IEC 61883-4 Annex A De-Jitter Buffer (3264 bytes) ---> reduzido para baixar a latencia na veth
        self.jitter_buffer = bytearray()
        self.is_buffered = False
        self.JITTER_BUFFER_SIZE = 3264

        self.output_path = output_path
        self.out_file = None
        if output_path:
            self.out_file = open(output_path, "wb")
            print(f"  [i] [{self.name}] Cópia em disco sendo salva em: {output_path.resolve()}")

        self.ffplay_proc = None
        if video_window:
            self._start_ffplay()

    def _start_ffplay(self):
        # Comando ffplay lendo diretamente da entrada padrão (pipe:0)
        ffplay_cmd = [
            "ffplay",
            "-window_title", f"AVTP Live Stream (FFplay) - {self.name}",
            "-probesize", "150000",         # Aumentado para 150KB para ler SPS/PPS sem erro de rate
            "-analyzeduration", "500000",   # 0.5 segundo de análise para garantir sincronismo
            "-fflags", "nobuffer+fastseek", # Minimiza o atraso (buffering) do vídeo ao vivo
            "-flags", "low_delay",          # Força decodificação de baixa latência
            "-framedrop",                   # Descarta quadros atrasados para não travar a GUI
            "-f", "mpegts",                 # Força o demuxer MPEG-TS
            "-i", "pipe:0",                 # Lê do PIPE recebido do Python
            "-an",                          # Desativa áudio e elimina os avisos do PulseAudio
        ]

        try:
            self.ffplay_proc = subprocess.Popen(
                ffplay_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=None,
                bufsize=0,
            )
        except OSError as exc:
            print(f"\n  [!] ERRO ao iniciar o ffplay: {exc}")
            self.ffplay_proc = None
            return

        # Pequena pausa para verificar se o ffplay não morreu na largada
        time.sleep(0.2)
        if self.ffplay_proc.poll() is not None:
            print("\n  [!] ERRO: o ffplay encerrou logo após iniciar (veja a saída acima).")
            self.ffplay_proc = None

    def handle_packet(self, raw_pkt: bytes):
        # 1. Validação de tamanho mínimo L2 completo (Ethernet 14B + AVTP 24B + CIP 8B + SPH 4B + TS 188B = 238B)
        if len(raw_pkt) < 238:
            return

        # 2. Tenta extrair o payload MPEG-TS (50B de offset)
        ts_data = parse_mpegts_stream_packet(raw_pkt)
        if ts_data is None:
            return  # Descarta se não houver o byte de sincronismo 0x47 no offset correto

        # 3. Checagem de Perda de Pacotes (Apenas para pacotes com MPEG-TS válido)
        current_seq = raw_pkt[16]
        if self.last_sequence_num is not None:
            expected_seq = (self.last_sequence_num + 1) & 0xFF
            if current_seq != expected_seq:
                lost = (current_seq - expected_seq) & 0xFF
                self.packets_lost += lost
                print(
                    f"  [!] [{self.name}] PERDA DETECTADA: Esperado {expected_seq:>3} "
                    f"| Recebido {current_seq:>3} | Perdidos neste salto: {lost}"
                )
        self.last_sequence_num = current_seq

        # 4. Atualização de estatísticas do receiver
        self.packets_received += 1
        self.bytes_received += len(ts_data)

        # Gravação em disco se a opção --output-dir for usada
        if self.out_file:
            self.out_file.write(ts_data)

        # Entrega os dados para quem consome o stream (ex.: decision engine)
        if self.on_ts_data is not None:
            try:
                self.on_ts_data(ts_data)
            except Exception as exc:
                print(f"  [!] Erro no callback on_ts_data: {exc}")

        # Envio para o ffplay via PIPE (stdin)
        if self.ffplay_proc and self.ffplay_proc.poll() is None:
            try:
                if not self.is_buffered:
                    self.jitter_buffer.extend(ts_data)
                    if len(self.jitter_buffer) >= self.JITTER_BUFFER_SIZE:
                        self.ffplay_proc.stdin.write(self.jitter_buffer)
                        self.ffplay_proc.stdin.flush()
                        self.is_buffered = True
                        self.jitter_buffer.clear()
                else:
                    self.ffplay_proc.stdin.write(ts_data)
                    self.ffplay_proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass

        # Log a cada 100 pacotes válidos recebidos
        if self.packets_received % 100 == 0:
            elapsed = time.time() - self.start_time
            rate_kbps = (self.bytes_received * 8 / 1000) / elapsed if elapsed > 0 else 0
            print(
                f"  [RX TS {self.name}] Pacotes: {self.packets_received:>6}"
                f" | Total: {self.bytes_received / 1024:>7.1f} KB"
                f" | Taxa: {rate_kbps:>6.1f} kbps"
                f" | Perdas: {self.packets_lost:>4}"
            )

    @property
    def stats(self) -> dict:
        return {
            "packets_received": self.packets_received,
            "packets_lost": self.packets_lost,
            "bytes_received": self.bytes_received,
        }

    def close(self):
        """Fecha o arquivo e o ffplay ao encerrar."""
        if self.out_file:
            self.out_file.close()
            self.out_file = None

        if self.ffplay_proc:
            try:
                if self.ffplay_proc.stdin:
                    self.ffplay_proc.stdin.close()
                self.ffplay_proc.terminate()
                self.ffplay_proc.wait(timeout=1)
            except Exception:
                pass
            self.ffplay_proc = None

    def print_summary(self):
        elapsed = time.time() - self.start_time
        avg_rate = (self.bytes_received * 8 / 1000) / elapsed if elapsed > 0 else 0
        sid = f"0x{self.stream_id:016X}" if self.stream_id is not None else "-"

        print("-" * 65)
        print(f"  Stream '{self.name}' ({sid})")
        print(f"    Packets received : {self.packets_received}")
        print(f"    Packets lost     : {self.packets_lost}")
        print(f"    Bytes received   : {self.bytes_received:,} B")
        print(f"    Average Rate     : {avg_rate:.1f} kbps")
        if self.output_path:
            print(f"    Saved to         : {self.output_path}")


# ── Receiver (background thread, all streams) ─────────────────────────────────

class AvtpReceiver:
    """
    Receives the AVTP MPEG-TS streams on ``interface`` in a background thread
    and demultiplexes them by stream ID.

        rx = AvtpReceiver("veth-r", output_dir=run_dir, cameras=load_rig(path),
                          on_ts_data=callback)   # callback(camera_name, data)
        rx.start()      # raises OSError if the raw socket cannot be opened
        ...
        rx.stop()       # closes socket, .ts files and ffplay; prints the summary

    ``cameras`` is the list of ``CameraSpec`` from the camera rig (default:
    the hood rig). ``video_stream`` is the camera shown in ffplay.
    """

    POLL_INTERVAL = 0.5  # seconds; how often the loop checks for stop()

    def __init__(
        self,
        interface: str = DEFAULT_INTERFACE,
        output_dir: str | Path | None = None,
        video_window: bool = True,
        on_ts_data: Optional[Callable[[str, bytes], None]] = None,
        timeout: float | None = None,
        cameras: list | None = None,
        video_stream: str | None = None,
    ):
        if cameras is None:
            from sensors.camera_rig import load_rig
            cameras = load_rig(None)
        self.cameras = list(cameras)
        self.names = {c.stream_id: c.name for c in self.cameras}

        if video_stream is not None and video_stream not in self.names.values():
            raise ValueError(
                f"video stream '{video_stream}' is not in the camera rig "
                f"({[c.name for c in self.cameras]})"
            )
        self.video_stream = video_stream or (self.cameras[0].name if self.cameras else None)

        self.interface = interface
        self.output_dir = Path(output_dir) if output_dir else None
        self.video_window = video_window
        self.on_ts_data = on_ts_data
        self.timeout = timeout

        self.streams: dict[int, ReceiverState] = {}   # stream_id -> state
        self.start_time = time.time()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()

    # ── Stream handling (also usable without a socket, e.g. in tests) ───────

    def stream_name(self, stream_id: int) -> str:
        return self.names.get(stream_id, f"{stream_id:016x}")

    def _new_stream(self, stream_id: int) -> ReceiverState:
        name = self.stream_name(stream_id)
        if stream_id not in self.names:
            print(f"  [!] Stream 0x{stream_id:016X} is not in the camera rig; saving it as '{name}'")
        output_path = self.output_dir / stream_filename(name) if self.output_dir else None
        callback = None
        if self.on_ts_data is not None:
            callback = lambda data, _name=name: self.on_ts_data(_name, data)
        return ReceiverState(
            output_path=output_path,
            video_window=self.video_window and name == self.video_stream,
            on_ts_data=callback,
            name=name,
            stream_id=stream_id,
        )

    def handle_packet(self, raw_pkt: bytes):
        """Dispatch one raw Ethernet frame to the state of its stream."""
        stream_id = parse_stream_id(raw_pkt)
        if stream_id is None:
            return
        state = self.streams.get(stream_id)
        if state is None:
            if parse_mpegts_stream_packet(raw_pkt) is None:
                return  # do not open files/windows for invalid packets
            state = self._new_stream(stream_id)
            with self._lock:
                self.streams[stream_id] = state
        state.handle_packet(raw_pkt)

    # ── Introspection ────────────────────────────────────────────────────────

    @property
    def stats(self) -> dict:
        """Totals plus per-stream stats keyed by camera name (rig order first)."""
        with self._lock:
            states = list(self.streams.values())
        order = {c.name: i for i, c in enumerate(self.cameras)}
        states.sort(key=lambda s: order.get(s.name, len(order)))
        return {
            "packets_received": sum(s.packets_received for s in states),
            "packets_lost": sum(s.packets_lost for s in states),
            "bytes_received": sum(s.bytes_received for s in states),
            "streams": {s.name: s.stats for s in states},
        }

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self):
        # Criar Socket RAW nativo do Linux focado no EtherType AVTP (0x22F0)
        sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(AVTP_ETHERTYPE))
        try:
            sock.bind((self.interface, AVTP_ETHERTYPE))
            # Expande o buffer de recepção no kernel para 16MB para evitar perdas
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 * 1024 * 1024)
            sock.settimeout(self.POLL_INTERVAL)
        except Exception:
            sock.close()
            raise
        self._sock = sock

        if self.output_dir:
            self.output_dir.mkdir(parents=True, exist_ok=True)

        self.start_time = time.time()
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="avtp-receiver", daemon=True)
        self._thread.start()
        cams = ", ".join(f"{c.name}=0x{c.stream_id:016X}" for c in self.cameras)
        print(f"  [i] Listening for AVTP MPEG-TS streams on '{self.interface}' ({cams})...")

    def _loop(self):
        last_packet = time.time()
        while not self._stop_event.is_set():
            try:
                raw_pkt, _ = self._sock.recvfrom(2048)
            except socket.timeout:
                if self.timeout and time.time() - last_packet >= self.timeout:
                    print("\n  [i] Timeout atingido sem pacotes. Encerrando recepção.")
                    break
                continue
            except OSError:
                break  # socket closed
            last_packet = time.time()
            self.handle_packet(raw_pkt)

    def wait(self):
        """Block until the receive loop ends (timeout) or Ctrl-C."""
        while self.is_running():
            self._thread.join(timeout=0.5)

    def close_streams(self):
        for state in self.streams.values():
            state.close()

    def print_summary(self):
        totals = self.stats
        print("\n")
        print("=" * 65)
        print("  Reception Summary")
        print("=" * 65)
        print(f"  Streams          : {len(self.streams)}")
        print(f"  Packets received : {totals['packets_received']}")
        print(f"  Packets lost     : {totals['packets_lost']}")
        print(f"  Bytes received   : {totals['bytes_received']:,} B")
        print(f"  Elapsed time     : {time.time() - self.start_time:.2f} s")
        for state in self.streams.values():
            state.print_summary()
        print("=" * 65)

    def stop(self):
        if self._thread is None:
            return
        self._stop_event.set()
        self._thread.join(timeout=2)
        self._thread = None
        if self._sock:
            self._sock.close()
            self._sock = None
        self.close_streams()
        self.print_summary()


# ── Main ──────────────────────────────────────────────────────────────────────

def run(args):
    from sensors.camera_rig import load_rig

    cameras = load_rig(args.camera_rig)
    print("=" * 65)
    print("  AVTP Video Receiver (MPEG-TS Streams)")
    print("=" * 65)
    print(f"  Interface : {args.interface}")
    print(f"  Cameras   : {', '.join(c.name for c in cameras)}")
    print(f"  Output dir: {args.output_dir or '(none)'}")
    print(f"  Timeout   : {args.timeout or 'none'}")
    print(f"  Video     : {'off' if args.no_video_window else 'ffplay (' + (args.video_stream or cameras[0].name) + ')'}")
    print("=" * 65)
    print()

    try:
        receiver = AvtpReceiver(
            interface=args.interface,
            output_dir=args.output_dir,
            video_window=not args.no_video_window,
            timeout=args.timeout,
            cameras=cameras,
            video_stream=args.video_stream,
        )
        receiver.start()
    except ValueError as e:
        print(f"  [!] {e}")
        sys.exit(1)
    except OSError as e:
        print(f"  [!] Erro ao abrir socket RAW na interface '{args.interface}': {e}")
        sys.exit(1)

    # SIGTERM (e.g. from 2_down_environment.sh) also shuts down cleanly
    def _on_sigterm(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _on_sigterm)

    print("  (Ctrl-C to quit)\n")
    try:
        receiver.wait()
    except KeyboardInterrupt:
        pass
    finally:
        receiver.stop()


if __name__ == "__main__":
    run(parse_args())

## rcvbuf
# Atua no nível da placa de rede / sistema operacional. Ele evita que o Kernel do Linux descarte pacotes chegados na interface caso a aplicação Python demore alguns milissegundos para processar o loop.

## Jitter Buffer de 3264B
# Atua no nível da lógica do código antes de entregar a mídia ao ffplay. Ele garante que o decodificador de vídeo não sofra com underrun.
