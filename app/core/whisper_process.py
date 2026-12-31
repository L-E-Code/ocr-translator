"""
Whisper on OpenVINO, in a process of its own: OpenVINO only gives the memory of the graphics card back when its process
ends, a crash of the graphics driver does not close the app, and cancelling does not wait for the model.
`speech.LocalWhisper` starts it and sends the requests. It imports nothing else of the app (that would open a new log).
"""
import sys


def block_telemetry():
    """OpenVINO reports to Intel that it was imported, unless this package is missing: then it does without it."""
    sys.modules["openvino_telemetry"] = None


def devices():
    """[(device, name, has its own memory, bytes of memory)] of the graphics cards OpenVINO can use, the best first."""
    import openvino
    core, found = openvino.Core(), []
    for device in core.available_devices:
        if device.startswith("GPU"):
            found.append((device, str(core.get_property(device, "FULL_DEVICE_NAME")),
                          "DISCRETE" in str(core.get_property(device, "DEVICE_TYPE")),
                          int(core.get_property(device, "GPU_DEVICE_TOTAL_MEM_SIZE"))))
    return sorted(found, key=lambda d: d[2:], reverse=True)


class _Server:
    pipeline = None

    def devices(self):
        return devices()

    def load(self, folder, device):
        import numpy as np
        import openvino_genai
        self.pipeline = None
        self.pipeline = openvino_genai.WhisperPipeline(folder, device)
        self.read(np.zeros(16000, dtype=np.int16), "en")  # a device that cannot run it fails here

    def read(self, samples, language):
        """[(start, end, text)] of at most 30 s of audio (int16, 16 kHz), in seconds; the end is negative if unknown."""
        import numpy as np
        result = self.pipeline.generate(samples.astype(np.float32) / 32768.0, language=f"<|{language}|>", task="transcribe",
                                        return_timestamps=True)
        return [(float(c.start_ts), float(c.end_ts), c.text) for c in result.chunks or []]


def serve(connection):
    """Answers (name, arguments) with (True, result) or (False, message) until the app closes its end."""
    block_telemetry()
    server = _Server()
    while True:
        try:
            name, args = connection.recv()
        except (EOFError, OSError):
            return
        try:
            answer = True, getattr(server, name)(*args)
        except Exception as e:
            answer = False, f"{type(e).__name__}: {e}"
        try:
            connection.send(answer)
        except OSError:
            return
