"""Expand a completed H3 clip into a fast 15–60 second T2V storyboard.

The original full prompt is the creative seed. No source video, image, or
last-frame is uploaded to a reference model; chapters stay on the T2V path.
"""

import json
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request

import ai_config
import comfyui_client as cc
import prompt_enhancer as pe

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extensions")
LOCK = threading.Lock()
RUNNERS: dict[str, threading.Thread] = {}


def _path(eid: str, *parts: str) -> str:
    if not eid.startswith("extend_") or any(x in ("", ".", "..") for x in parts):
        raise ValueError("invalid extension path")
    out = os.path.abspath(os.path.join(ROOT, eid, *parts))
    root = os.path.abspath(os.path.join(ROOT, eid))
    if not out.startswith(root + os.sep) and out != root:
        raise ValueError("invalid extension path")
    return out


def _load(eid: str) -> dict:
    with open(_path(eid, "meta.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def _save(meta: dict):
    meta["updated"] = time.time()
    target = _path(meta["id"], "meta.json")
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, target)


def _fallback_prompt(direction: str, duration: float, chapter: int) -> str:
    cut = max(2.5, duration * .55)
    return f"""integrated_multimodal_description: [Shot 1] Cinematic, richly detailed continuation chapter. {direction} The camera moves with small amplitude at a measured pace, keeping the visual world, principal subject, and color language consistent with the source concept. [Shot 2] At 00:{cut:05.2f}, the camera cuts closer to the resulting action and holds a clear final visual image.

overall_soundscape: Natural ambience and physical sounds synchronize with the visible action, with a continuous atmospheric bed.

non_diegetic_music: A restrained instrumental score at a moderate tempo, developing gently toward the final image."""


def _creative_direction(meta: dict, chapter: int) -> str:
    """Let the configured creative model be the default director, not the user."""
    op = ai_config.extension_options()
    total = len(meta["segments"])
    constraint = meta.get("user_constraint") or "No extra constraint; invent the best continuation."
    source = (meta.get("source_context") or meta.get("title") or "the source video")[:9000]
    if op.get("use_llm", True) and pe.llm_available("extension_director"): 
        system = (
            "You are an imaginative short-film director. Create exactly one vivid continuation direction "
            "for a 15-second video chapter. It must continue the source rather than restart it, preserve its "
            "recognizable visual world, introduce one concrete new visual event, and end on a clean image that "
            "can start the next chapter. Across chapters, escalate the discovery or transformation. Output only "
            "a 70-120 word English production direction, with no headings, no markdown, no reference labels."
        )
        user = (f"Source prompt / source context:\n{source}\n\n"
                f"Optional user preference: {constraint}\n"
                f"Write chapter {chapter} of {total}.\n"
                "Make the continuation surprising but visually coherent.")
        try:
            import studio_store

            system = studio_store.skill_system_prompt("extension_direction", system)
            return pe._clean_llm_output(pe._call_llm(system, user, operation_key="extension_director"))
        except Exception:
            pass
    # Offline safety net: it is still an automatic director's beat, not a request
    # for user creativity. The full Ref2VA enhancer expands it further afterwards.
    beats = [
        "The established subject notices a small impossible change in the environment, follows it into a newly revealed nearby space, and the camera settles on a luminous detail that promises the next chapter.",
        "The earlier visual clue expands into a clear physical transformation; the main subject responds through one deliberate action, and the camera follows the resulting motion to a stronger, wider reveal.",
        "The transformed world reaches its most intricate state, then resolves into one calm, memorable final composition with an open path beyond the frame.",
        "A final visual echo of the original scene connects all previous changes, while the subject moves decisively toward a bright new horizon and holds the image for a natural ending.",
    ]
    return beats[min(chapter - 1, len(beats) - 1)] + " " + (meta.get("user_constraint") or "")


def _prompt(direction: str, duration: float, chapter: int) -> str:
    raw = ("Create a new standalone T2V chapter that inherits the source concept's visual world, subjects, "
           "style, color language, and cinematic tone, but does not use or mention any reference video or image. "
           + direction)
    try:
        return pe.enhance("t2v", raw, duration, use_llm=True,
                          operation_key="extension_director")["enhanced"]
    except Exception:
        return _fallback_prompt(direction, duration, chapter)


def create(parent: dict, seconds: int, direction: str, width: int, height: int, steps: int,
           user_id: int | None = None) -> dict:
    if not (parent.get("prompt") or parent.get("prompt_short")):
        raise ValueError("the selected job has no usable prompt")
    seconds = int(seconds)
    op = ai_config.extension_options()
    allowed_seconds = [int(x) for x in (op.get("allowed_seconds") or [15, 30, 45, 60])]
    if seconds not in allowed_seconds:
        raise ValueError("duration must be one of " + ", ".join(str(x) for x in allowed_seconds))
    chapter_seconds = max(1, int(op.get("chapter_seconds", 15)))
    eid = "extend_" + secrets.token_hex(4)
    os.makedirs(_path(eid), exist_ok=True)
    meta = {
        "id": eid, "parent_id": parent["id"], "title": parent.get("title") or parent.get("prompt_short") or "续写视频",
        "user_constraint": direction.strip(),
        "source_context": parent.get("prompt") or parent.get("prompt_short") or parent.get("title") or "",
        "requested_seconds": seconds, "resolution": [int(width), int(height)], "steps": int(steps),
        "user_id": user_id,
        "created": time.time(), "updated": time.time(), "status": "queued", "segments": [],
    }
    for index in range((seconds + chapter_seconds - 1) // chapter_seconds):
        meta["segments"].append({
            "index": index + 1,
            "duration": min(chapter_seconds, seconds - index * chapter_seconds),
                                 "status": "waiting"})
    _save(meta)
    worker = threading.Thread(target=_drive, args=(eid,), daemon=True, name=f"H3-extension-{eid}")
    with LOCK:
        RUNNERS[eid] = worker
    worker.start()
    return public_status(eid)


def _drive(eid: str):
    ctx_token = None
    try:
        meta = _load(eid)
        try:
            import studio_store

            ctx_token = studio_store.set_current_user_id(meta.get("user_id"))
        except Exception:
            pass
        meta["status"] = "running"; _save(meta)
        for seg in meta["segments"]:
            seg["status"] = "queued"
            seg["direction"] = _creative_direction(meta, seg["index"])
            prompt = _prompt(seg["direction"], float(seg["duration"]), seg["index"])
            seg["prompt"] = prompt
            graph = cc.build_t2v_graph(prompt, *meta["resolution"], float(seg["duration"]),
                                       secrets.randbits(48), meta["steps"],
                                       prefix=f"video/MiniMax_H3_{eid}_{seg['index']:02d}")
            seg["prompt_id"] = cc.queue_prompt(graph, f"extension-{eid}")
            seg["status"] = "running"; _save(meta)
            deadline = time.time() + 45 * 60
            item = None
            while time.time() < deadline:
                h = cc.get_history(seg["prompt_id"])
                item = cc.find_output_video(h) if h else None
                if item:
                    break
                if h and (h.get("status", {}).get("status_str") == "error" or h.get("status", {}).get("completed") is False):
                    raise RuntimeError("ComfyUI generation failed")
                time.sleep(2)
            if not item:
                raise RuntimeError("generation timed out")
            clip = _path(eid, f"chapter_{seg['index']:02d}.mp4")
            url = cc.view_url(item["filename"], item.get("subfolder", ""), item.get("type", "output"))
            with urllib.request.urlopen(url, timeout=180) as r, open(clip, "wb") as f:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            seg.update({"status": "done", "video": item, "local_file": os.path.basename(clip),
                        "video_mode": "t2v"})
            _save(meta)
        concat = _path(eid, "concat.txt")
        with open(concat, "w", encoding="utf-8") as f:
            for seg in meta["segments"]:
                f.write(f"file '{_path(eid, seg['local_file']).replace(chr(39), chr(39)+chr(92)+chr(39)+chr(39))}'\n")
        final = _path(eid, "final.mp4")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", concat,
                        "-c", "copy", final], check=True, timeout=300)
        meta.update({"status": "done", "final_file": "final.mp4"}); _save(meta)
    except Exception as exc:
        try:
            meta = _load(eid); meta.update({"status": "error", "error": str(exc)}); _save(meta)
        except Exception:
            pass
    finally:
        if ctx_token is not None:
            try:
                import studio_store

                studio_store.reset_current_user(ctx_token)
            except Exception:
                pass
        with LOCK:
            RUNNERS.pop(eid, None)


def public_status(eid: str) -> dict:
    meta = _load(eid)
    out = {k: meta.get(k) for k in ("id", "parent_id", "title", "user_constraint", "requested_seconds", "status", "error", "created", "updated", "user_id")}
    out["segments"] = [{k: s.get(k) for k in ("index", "duration", "status", "direction", "prompt", "prompt_id", "local_file")} for s in meta.get("segments", [])]
    if meta.get("final_file"):
        out["final_url"] = f"/api/extension/file?id={eid}&path={meta['final_file']}"
    return out


def file_path(eid: str, name: str) -> str:
    return _path(eid, os.path.basename(name))


def can_access(user: dict | None, eid: str) -> bool:
    """Owner-only access.  Admins can access any extension."""
    try:
        meta = _load(eid)
    except (OSError, ValueError):
        return False
    if not user:
        return False
    if user.get("role") == "admin":
        return True
    return meta.get("user_id") == user.get("id")


def list_extensions(user: dict | None) -> list[dict]:
    out = []
    if not os.path.isdir(ROOT):
        return out
    for name in sorted(os.listdir(ROOT), reverse=True):
        if not name.startswith("extend_"):
            continue
        try:
            if not can_access(user, name):
                continue
            out.append(public_status(name))
        except Exception:
            continue
    return out


def delete_extension(eid: str) -> None:
    target = os.path.abspath(os.path.join(ROOT, eid))
    root = os.path.abspath(ROOT)
    if not target.startswith(root + os.sep) or not eid.startswith("extend_"):
        raise ValueError("invalid extension path")
    shutil.rmtree(target, ignore_errors=True)


def fork_extension(eid: str, user: dict) -> dict:
    if not can_access(user, eid):
        raise ValueError("续写记录不存在或无权访问")
    new_id = "extend_" + secrets.token_hex(4)
    src = _path(eid)
    dst = _path(new_id)
    shutil.copytree(src, dst)
    meta = _load(new_id)
    meta.update({
        "id": new_id,
        "title": (meta.get("title") or "续写视频") + " (Fork)",
        "user_id": user.get("id"),
        "created": time.time(),
        "updated": time.time(),
        "status": "forked",
        "segments": meta.get("segments", []),
    })
    _save(meta)
    return public_status(new_id)
