"""ComfyUI HTTP + WebSocket client for the MiniMax H3 frontend.

Builds API-format graphs for the three H3 tasks:
  - t2va  : text -> video+audio                    (fl2va weights)
  - fl2va : first/last keyframe -> video+audio     (fl2va weights)
  - ref2va: reference images/videos/audio -> video (ref2va weights)

Node graphs mirror the official ComfyUI templates (video_minimax_h3_t2v/r2v).
"""

import base64
import http.client
import json
import mimetypes
import os
import secrets
import socket
import struct
import threading
import time
import urllib.parse
import urllib.request

import ai_config
from h3_capabilities import (
    MAX_REF_AUDIOS, MAX_REF_FILES, MAX_REF_IMAGES, MAX_REF_VIDEOS, validate_request,
)

COMFY_HOST = os.environ.get("COMFY_HOST", "127.0.0.1")
COMFY_PORT = int(os.environ.get("COMFY_PORT", "8188"))

UNET_FL2VA = "minimax_h3_fl2va_pruned_int8_convrot.safetensors"
UNET_REF2VA = "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
CLIP_QWEN = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
VAE_VIDEO = "minimax_h3_video_vae_fp16.safetensors"
VAE_AUDIO = "minimax_h3_audio_vae_fp32.safetensors"

FPS = 24
SAMPLER = "res_multistep"
SCHEDULER = "beta"
DEFAULT_STEPS = 20
CFG = 1.0
TURBO_LORA = "minimax_h3_fl2v_lightx2v_turbo_4step_v1.0_768p_resized_avg_rank_31_bf16.safetensors"


def _as_float(value, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _as_int(value, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _as_str(value, fallback: str) -> str:
    return str(value or fallback)


def h3_config() -> dict:
    """Return the effective ComfyUI/H3 inference configuration."""
    try:
        return ai_config.h3_options()
    except Exception:
        return {}


def default_steps() -> int:
    return _as_int(h3_config().get("default_steps", DEFAULT_STEPS), DEFAULT_STEPS)


def default_width() -> int:
    return _as_int(h3_config().get("default_width", 1152), 1152)


def default_height() -> int:
    return _as_int(h3_config().get("default_height", 640), 640)


def default_duration() -> float:
    return _as_float(h3_config().get("default_duration", 7.3), 7.3)


def comfy_host() -> str:
    cfg = h3_config()
    return str(cfg.get("comfy_host") or COMFY_HOST)


def comfy_port() -> int:
    return _as_int(h3_config().get("comfy_port") or COMFY_PORT, COMFY_PORT)


def align_frame_count(n: int) -> int:
    """Snap a frame count up onto the model's 17k+5 grid."""
    n = max(5, int(n))
    while n % 17 != 5:
        n += 1
    return n


def duration_to_frames(seconds: float) -> int:
    fps = _as_float(h3_config().get("fps", FPS), FPS)
    return align_frame_count(round(max(0.3, float(seconds)) * fps))


def _url(path: str) -> str:
    return f"http://{comfy_host()}:{comfy_port()}{path}"


def _post_json(path: str, payload: dict, timeout: int = 30) -> dict:
    req = urllib.request.Request(
        _url(path), data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _get_json(path: str, timeout: int = 30):
    with urllib.request.urlopen(_url(path), timeout=timeout) as r:
        return json.loads(r.read())


def server_alive() -> bool:
    try:
        _get_json("/system_stats", timeout=3)
        return True
    except Exception:
        return False


def _part_header(boundary: str, name: str, fname: str | None = None,
                 ctype: str | None = None) -> bytes:
    header = f"--{boundary}\r\n"
    disp = f'form-data; name="{name}"'
    if fname is not None:
        # Reject control characters to prevent multipart header injection
        if any(c in fname for c in '\r\n\x00'):
            raise ValueError(f"Invalid filename containing control characters: {fname!r}")
        disp += f'; filename="{fname}"'
    header += f"Content-Disposition: {disp}\r\n"
    if ctype:
        header += f"Content-Type: {ctype}\r\n"
    header += "\r\n"
    return header.encode()


def _multipart_payload(filename: str, subfolder: str) -> tuple[str, bytes, bytes]:
    """Return (boundary, prelude, epilogue) for a ComfyUI /upload/image body.

    The file bytes are streamed between prelude and epilogue, so large videos
    no longer have to be assembled as a single in-memory bytearray.
    """
    safe_name = os.path.basename(filename).replace('"', "").strip() or "upload"
    boundary = "----h3front" + secrets.token_hex(8)
    content_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    prelude = _part_header(boundary, "image", safe_name, content_type)
    field_bytes = b""
    for name, value in (("subfolder", subfolder), ("type", "input"), ("overwrite", "false")):
        field_bytes += _part_header(boundary, name) + str(value).encode() + b"\r\n"
    epilogue = b"\r\n" + field_bytes + f"--{boundary}--\r\n".encode()
    return boundary, prelude, epilogue


def _post_multipart(prelude: bytes, epilogue: bytes, content_iter, content_length: int,
                    boundary: str, timeout: int = 600) -> dict:
    def body():
        yield prelude
        for chunk in content_iter:
            if chunk:
                yield chunk
        yield epilogue

    conn = http.client.HTTPConnection(comfy_host(), comfy_port(), timeout=timeout)
    response = None
    raw = b""
    try:
        conn.request(
            "POST", "/upload/image", body=body(),
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(content_length),
            })
        response = conn.getresponse()
        raw = response.read()
    finally:
        conn.close()
    if response is None or response.status < 200 or response.status >= 300:
        status = getattr(response, "status", "no-response")
        raise RuntimeError(f"ComfyUI upload failed HTTP {status}: {raw[:200]!r}")
    return json.loads(raw)


def upload_file(data: bytes, filename: str, subfolder: str = "h3_frontend") -> dict:
    """Upload in-memory bytes to ComfyUI's input dir.

    Kept for legacy callers.  New code should prefer :func:`upload_file_path`
    so a large video is streamed from disk instead of copied into memory.
    """
    boundary, prelude, epilogue = _multipart_payload(filename, subfolder)
    return _post_multipart(
        prelude, epilogue, (data,), len(prelude) + len(data) + len(epilogue), boundary)


def upload_file_path(path: str | os.PathLike, filename: str, subfolder: str = "h3_frontend") -> dict:
    """Stream a file from disk into ComfyUI's input dir.

    The multipart body is sent with a known Content-Length while file chunks are
    read with a bounded buffer, so memory usage stays flat for large videos.
    """
    path = os.fspath(path)
    if not os.path.isfile(path):
        raise ValueError(f"上传文件不存在：{path}")
    file_size = os.path.getsize(path)
    boundary, prelude, epilogue = _multipart_payload(filename, subfolder)

    def file_chunks():
        with open(path, "rb") as handle:
            while chunk := handle.read(1 << 20):
                yield chunk

    return _post_multipart(
        prelude, epilogue, file_chunks(), len(prelude) + file_size + len(epilogue), boundary)


# --------------------------------------------------------------------------
# Graph builders
# --------------------------------------------------------------------------

def _common_tail(g: dict, sampler_node: str, vae_video: str, vae_audio: str,
                 filename_prefix: str) -> dict:
    """Decode + mux + save half of the graph, shared by all tasks."""
    fps = _as_float(h3_config().get("fps", FPS), FPS)
    g.update({
        "30": {"class_type": "VAEDecode",
               "inputs": {"samples": [sampler_node, 0], "vae": [vae_video, 0]}},
        # Save a short lossless tail-frame window.  The runner chooses the
        # sharpest of these frames instead of blindly taking the absolute final
        # (often motion-blurred) frame as the next shot's anchor.
        "34": {"class_type": "ImageFromBatch",
               "inputs": {"image": ["30", 0], "batch_index": -5, "length": 5}},
        "35": {"class_type": "SaveImage",
               "inputs": {"images": ["34", 0],
                          "filename_prefix": f"{filename_prefix}_continuity"}},
        "31": {"class_type": "VAEDecodeAudio",
               "inputs": {"samples": [sampler_node, 0], "vae": [vae_audio, 0]}},
        "32": {"class_type": "CreateVideo",
               "inputs": {"images": ["30", 0], "fps": fps, "audio": ["31", 0]}},
        "33": {"class_type": "SaveVideo",
               "inputs": {"video": ["32", 0], "filename_prefix": filename_prefix,
                          "format": "mp4", "codec": "h264",
                          # The default encoder CRF is relatively aggressive;
                          # use a higher-quality intermediate because this file
                          # is also the source from which continuity is derived.
                          "codec.encoding": "re-encode",
                          "codec.encoding.crf": 16}},
    })
    return g


def _common_sampler(g: dict, model_node: str, cond_node: str, seed: int, steps: int):
    cfg = h3_config()
    cfg_value = _as_float(cfg.get("cfg", CFG), CFG)
    if abs(cfg_value - 1.0) > 1e-6:
        raise ValueError("当前 MiniMax H3 API 图使用 BasicGuider，只支持 CFG 1")
    g.update({
        "10": {"class_type": "RandomNoise", "inputs": {"noise_seed": int(seed)}},
        "11": {"class_type": "KSamplerSelect",
               "inputs": {"sampler_name": _as_str(cfg.get("sampler", SAMPLER), SAMPLER)}},
        "12": {"class_type": "BasicScheduler",
               "inputs": {"model": [model_node, 0],
                          "scheduler": _as_str(cfg.get("scheduler", SCHEDULER), SCHEDULER),
                          "steps": int(steps), "denoise": 1.0}},
        "13": {"class_type": "BasicGuider",
               "inputs": {"model": [model_node, 0], "conditioning": [cond_node, 0]}},
        "14": {"class_type": "SamplerCustomAdvanced",
               "inputs": {"noise": ["10", 0], "guider": ["13", 0], "sampler": ["11", 0],
                          "sigmas": ["12", 0], "latent_image": [cond_node, 1]}},
    })


def _common_loaders(g: dict, unet_name: str, *, apply_fl2va_lora: bool = True,
                    apply_sol_attn: bool = True) -> str:
    cfg = h3_config()
    g.update({
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": unet_name, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": _as_str(cfg.get("clip_model", CLIP_QWEN), CLIP_QWEN),
                         "type": "minimax"}},
        "3": {"class_type": "VAELoader",
              "inputs": {"vae_name": _as_str(cfg.get("video_vae", VAE_VIDEO), VAE_VIDEO)}},
        "4": {"class_type": "VAELoader",
              "inputs": {"vae_name": _as_str(cfg.get("audio_vae", VAE_AUDIO), VAE_AUDIO)}},
    })
    model_node = "1"
    if apply_fl2va_lora and bool(cfg.get("use_turbo_lora", False)):
        lora_name = _as_str(cfg.get("fl2va_lora", TURBO_LORA), TURBO_LORA)
        if lora_name:
            g["7"] = {
                "class_type": "LoraLoaderModelOnly",
                "inputs": {
                    "model": [model_node, 0],
                    "lora_name": lora_name,
                    "strength_model": _as_float(cfg.get("fl2va_lora_strength", 1.0), 1.0),
                },
            }
            model_node = "7"
    if apply_sol_attn and bool(cfg.get("use_sol_attn", False)):
        g["8"] = {
            "class_type": "SolAttnH3",
            "inputs": {
                "model": [model_node, 0],
                "enabled": True,
                "tau": _as_float(cfg.get("sol_attn_tau", 1.3), 1.3),
                "thresh_type": _as_str(cfg.get("sol_attn_thresh_type", "diag"), "diag"),
                "first_dense_steps": _as_float(cfg.get("sol_attn_first_dense_steps", 0.2), 0.2),
                "first_dense_layers": _as_int(cfg.get("sol_attn_first_dense_layers", 2), 2),
                "sink_mode": _as_str(cfg.get("sol_attn_sink_mode", "prefix"), "prefix"),
                "correctness_gate": bool(cfg.get("sol_attn_correctness_gate", True)),
                "strict": bool(cfg.get("sol_attn_strict", False)),
            },
        }
        model_node = "8"
    return model_node


def build_t2v_graph(prompt: str, width: int, height: int, seconds: float,
                    seed: int, steps: int, first_frame: str | None = None,
                    last_frame: str | None = None,
                    reference_images: list[str] | None = None,
                    ref_image_size: str = "match",
                    prefix: str = "video/MiniMax_H3_t2v") -> dict:
    """T2VA / I2VA / L2VA / FL2VA, all on the official FL2VA weights."""
    g: dict = {}
    model_node = _common_loaders(
        g,
        _as_str(h3_config().get("fl2va_model", UNET_FL2VA), UNET_FL2VA),
        apply_fl2va_lora=bool(first_frame or last_frame),
        apply_sol_attn=bool(first_frame or last_frame),
    )

    inputs = {
        "clip": ["2", 0], "vae": ["3", 0], "prompt": prompt,
        "width": int(width), "height": int(height),
        "length": duration_to_frames(seconds),
        "ref_image_size": ref_image_size,
    }
    if first_frame:
        g["5"] = {"class_type": "LoadImage", "inputs": {"image": first_frame}}
        inputs["first_frame"] = ["5", 0]
    if last_frame:
        g["6"] = {"class_type": "LoadImage", "inputs": {"image": last_frame}}
        inputs["last_frame"] = ["6", 0]
    # The local H3 node supports immutable identity references alongside a hard
    # first-frame keyframe.  Keep the keyframe as Picture 1 and add Bible refs
    # as Picture 2..N; this avoids repainting the continuity frame.
    for i, name in enumerate(reference_images or []):
        nid = str(41 + i)
        g[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
        inputs[f"ref_images.ref_image_{i}"] = [nid, 0]
    g["20"] = {"class_type": "MiniMaxH3ImageToVideo", "inputs": inputs}

    _common_sampler(g, model_node, "20", seed, steps)
    _common_tail(g, "14", "3", "4", prefix)
    return g


def build_r2v_graph(prompt: str, width: int, height: int, seconds: float, seed: int,
                    steps: int, ref_images: list[str] | None = None,
                    ref_videos: list[dict] | None = None,
                    ref_audios: list[dict] | None = None,
                    ref_image_size: str = "match",
                    prefix: str = "video/MiniMax_H3_r2v") -> dict:
    """Ref2VA with images, videos, video soundtracks, and standalone audio.

    ref_videos: list of {"file": "name.mp4", "use_audio": bool}
    ref_audios: list of {"file": "name.wav"}
    """
    ref_images = ref_images or []
    ref_videos = ref_videos or []
    ref_audios = ref_audios or []
    contract = validate_request(
        mode="r2v", duration=seconds, ref_images=len(ref_images),
        ref_videos=len(ref_videos), ref_audios=len(ref_audios),
    )
    if not contract["valid"]:
        raise ValueError("；".join(item["message"] for item in contract["errors"]))
    g: dict = {}
    cfg = h3_config()
    model_node = _common_loaders(
        g, _as_str(cfg.get("ref2va_model", UNET_REF2VA), UNET_REF2VA),
        apply_fl2va_lora=False,
        apply_sol_attn=False,
    )
    max_ref_images = min(MAX_REF_IMAGES, max(0, _as_int(cfg.get("max_ref_images", MAX_REF_IMAGES), MAX_REF_IMAGES)))
    max_ref_videos = min(MAX_REF_VIDEOS, max(0, _as_int(cfg.get("max_ref_videos", MAX_REF_VIDEOS), MAX_REF_VIDEOS)))
    max_ref_audios = min(MAX_REF_AUDIOS, max(0, _as_int(cfg.get("max_ref_audios", MAX_REF_AUDIOS), MAX_REF_AUDIOS)))
    if len(ref_images) > max_ref_images or len(ref_videos) > max_ref_videos or len(ref_audios) > max_ref_audios:
        raise ValueError(
            f"当前推理配置上限：参考图 {max_ref_images}、参考视频 {max_ref_videos}、参考音频 {max_ref_audios}")
    if len(ref_images) + len(ref_videos) + len(ref_audios) > MAX_REF_FILES:
        raise ValueError(f"全能参考模式最多 {MAX_REF_FILES} 个输入文件")

    inputs = {
        "clip": ["2", 0], "vae": ["3", 0], "audio_vae": ["4", 0],
        "prompt": prompt, "width": int(width), "height": int(height),
        "length": duration_to_frames(seconds), "ref_image_size": ref_image_size,
    }

    # Autogrow (COMFY_AUTOGROW_V3) inputs use dotted path keys in API format,
    # 0-based (ref_images.ref_image_0 .. _8), exactly as wired in the official
    # workflow; ComfyUI re-nests them into the node's ref_images dict at runtime.
    # Ascending index defines <Picture i> numbering (k-th image = <Picture k+1>).
    # Unknown keys (nested dict / bare names) are silently dropped!
    if ref_images:
        for i, name in enumerate(ref_images):
            nid = str(41 + i)
            g[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
            inputs[f"ref_images.ref_image_{i}"] = [nid, 0]

    # Reference videos -> <Video k+1>. Enabled soundtracks are exposed through
    # the node's same-video slots; <Audio N> labels are numbered independently
    # in the prompt contract.
    if ref_videos:
        for k, spec in enumerate(ref_videos):
            nid_load = str(61 + k * 3)
            nid_split = str(61 + k * 3 + 1)
            g[nid_load] = {"class_type": "LoadVideo", "inputs": {"file": spec["file"]}}
            g[nid_split] = {"class_type": "GetVideoComponents",
                            "inputs": {"video": [nid_load, 0]}}
            inputs[f"ref_videos.ref_video_{k}"] = [nid_split, 0]   # frames (IMAGE)
            if spec.get("use_audio"):
                inputs[f"ref_video_audios.ref_video_audio_{k}"] = [nid_split, 1]

    # Standalone reference audio -> ref_audios.ref_audio_0 .. _2.
    for j, spec in enumerate(ref_audios):
        nid = str(91 + j)
        g[nid] = {"class_type": "LoadAudio", "inputs": {"audio": spec["file"]}}
        inputs[f"ref_audios.ref_audio_{j}"] = [nid, 0]

    g["20"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": inputs}

    _common_sampler(g, model_node, "20", seed, steps)
    _common_tail(g, "14", "3", "4", prefix)
    return g


# --------------------------------------------------------------------------
# Queue / history
# --------------------------------------------------------------------------

def queue_prompt(graph: dict, client_id: str) -> str:
    resp = _post_json("/prompt", {"prompt": graph, "client_id": client_id}, timeout=60)
    if resp.get("node_errors"):
        raise RuntimeError(f"ComfyUI node validation errors: {json.dumps(resp['node_errors'], ensure_ascii=False)[:800]}")
    return resp["prompt_id"]


def get_history(prompt_id: str) -> dict | None:
    h = _get_json(f"/history/{prompt_id}", timeout=15)
    return h.get(prompt_id)


def get_queue() -> dict:
    return _get_json("/queue", timeout=10)


def interrupt() -> None:
    """Ask ComfyUI to stop the currently executing prompt."""
    try:
        req = urllib.request.Request(_url("/interrupt"), method="POST")
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception:
        # ComfyUI may close the connection or return an empty body; either way
        # the interrupt request has been sent.
        pass


def find_output_video(history_entry: dict) -> dict | None:
    """Return {filename, subfolder, type} of the saved video, if any.

    SaveVideo reports the mp4 under the "images" key (animated=[true]),
    so check that alongside "videos"/"gifs".
    """
    outputs = history_entry.get("outputs", {})
    for node_out in outputs.values():
        for key in ("videos", "gifs", "images"):
            for item in node_out.get(key, []):
                if str(item.get("filename", "")).lower().endswith((".mp4", ".webm", ".mkv")):
                    return item
    return None


def find_output_image(history_entry: dict) -> dict | None:
    """Return the first lossless continuity PNG emitted by the video graph."""
    images = find_output_images(history_entry)
    return images[0] if images else None


def find_output_images(history_entry: dict) -> list[dict]:
    """Return all lossless continuity PNGs emitted by the video graph."""
    outputs = history_entry.get("outputs", {})
    found = []
    for node_out in outputs.values():
        for item in node_out.get("images", []):
            if str(item.get("filename", "")).lower().endswith(
                    (".png", ".webp", ".bmp", ".tiff")):
                found.append(item)
    return found


def view_url(filename: str, subfolder: str = "", folder_type: str = "output") -> str:
    q = urllib.parse.urlencode({"filename": filename, "subfolder": subfolder, "type": folder_type})
    return _url(f"/view?{q}")


# --------------------------------------------------------------------------
# Minimal WebSocket client (RFC6455) for progress events
# --------------------------------------------------------------------------

class ComfyWebSocket(threading.Thread):
    """Persistent WS connection feeding job progress into a shared registry."""

    def __init__(self, client_id: str, registry: dict, lock: threading.Lock):
        super().__init__(daemon=True, name="comfy-ws")
        self.client_id = client_id
        self.registry = registry
        self.lock = lock
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()

    def run(self):
        backoff = 1
        while not self._stop_event.is_set():
            try:
                self._run_once()
                backoff = 1
            except Exception:
                if self._stop_event.is_set():
                    return
                time.sleep(backoff)
                backoff = min(backoff * 2, 10)

    def _connect(self):
        s = socket.create_connection((comfy_host(), comfy_port()), timeout=10)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        req = (f"GET /ws?clientId={self.client_id} HTTP/1.1\r\n"
               f"Host: {comfy_host()}:{comfy_port()}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        s.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("ws handshake closed")
            resp += chunk
        if b" 101 " not in resp.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"ws handshake failed: {resp[:80]!r}")
        s.settimeout(45)
        return s

    def _read_exact(self, s, n):
        buf = b""
        while len(buf) < n:
            chunk = s.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("ws closed")
            buf += chunk
        return buf

    def _run_once(self):
        s = self._connect()
        with self.lock:
            self.registry["__ws__"] = True
        try:
            while not self._stop_event.is_set():
                hdr = self._read_exact(s, 2)
                opcode = hdr[0] & 0x0F
                length = hdr[1] & 0x7F
                if length == 126:
                    length = struct.unpack(">H", self._read_exact(s, 2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", self._read_exact(s, 8))[0]
                if hdr[1] & 0x80:  # masked (server normally never masks)
                    mask = self._read_exact(s, 4)
                    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read_exact(s, length)))
                else:
                    payload = self._read_exact(s, length) if length else b""

                if opcode == 0x9:  # ping -> pong
                    self._send_frame(s, 0xA, payload)
                    continue
                if opcode == 0x8:  # close
                    return
                if opcode == 0x2:  # binary preview frames: skip
                    continue
                if opcode != 0x1:
                    continue
                try:
                    msg = json.loads(payload)
                except Exception:
                    continue
                self._handle(msg)
        finally:
            with self.lock:
                self.registry["__ws__"] = False
            try:
                s.close()
            except Exception:
                pass

    def _send_frame(self, s, opcode, payload=b""):
        mask = secrets.token_bytes(4)
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        s.sendall(header + mask + masked)

    def _handle(self, msg: dict):
        mtype = msg.get("type")
        data = msg.get("data", {}) or {}
        pid = data.get("prompt_id")
        if mtype == "status":
            return
        if not pid:
            return
        with self.lock:
            job = self.registry.setdefault(pid, {})
            if mtype == "execution_start":
                job.update(status="running", progress=0, node=None)
            elif mtype == "progress":
                job.update(progress=int(data.get("value", 0)),
                           progress_max=int(data.get("max", 1)), status="running")
            elif mtype == "executing":
                if data.get("node") is None:
                    job.update(status="done")
                else:
                    job.update(node=data.get("node"))
            elif mtype == "execution_error":
                job.update(status="error", error=str(data.get("exception_message", "execution error")))
            elif mtype == "executed":
                job.setdefault("status", "running")
