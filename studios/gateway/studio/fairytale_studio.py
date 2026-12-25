"""Children's Fairytale Studio: long-form story and storyboard planning."""
from __future__ import annotations

import asyncio
import json
import logging
import re

from fastapi import BackgroundTasks, Request
from fastapi.responses import JSONResponse

from auth import store as auth_store
from gateway.server.chat import chat_completions
from ._router import router
from .ads_studio import LLM_MODEL, LLM_TIMEOUT_S
from .core import _ShimRequest, _auth_err, _current_org_id, _gate

log = logging.getLogger(__name__)
DURATIONS = {60: 4, 180: 8, 300: 12}
STYLES = {
    "storybook-3d": "polished 3D animated storybook film, soft rounded shapes, expressive faces, tactile materials",
    "watercolor": "hand-painted watercolor picture-book illustration, visible paper texture, soft washes",
    "clay": "charming stop-motion clay animation, handcrafted clay textures and miniature sets",
    "anime": "gentle family-friendly anime film, painterly backgrounds and expressive character animation",
}


def _error(status: int, message: str):
    return JSONResponse(status_code=status, content={"error": {"message": message, "type": "invalid_request_error"}})


def _content(resp):
    try:
        body = json.loads(resp.body.decode("utf-8"))
        return int(resp.status_code), body
    except Exception:
        return 502, {}


def _parse_json(text: str):
    text = (text or "").strip()
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.I)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


@router.post("/studio/api/fairytale/plan")
async def fairytale_plan(request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    if auth_store.is_unverified_blocked(user):
        return _error(403, "Verify your account before generating a storyboard.")

    try:
        body = await request.json()
    except ValueError:
        return _error(400, "Send a valid JSON request.")

    idea = str(body.get("idea") or "").strip()
    if len(idea) < 8:
        return _error(400, "Describe your fairytale idea in at least a few words.")
    if len(idea) > 3000:
        return _error(400, "Keep the story idea under 3,000 characters.")

    try:
        duration = int(body.get("duration") or 300)
    except (TypeError, ValueError):
        duration = 300
    duration = min(DURATIONS, key=lambda x: abs(x - duration))
    style_id = str(body.get("style") or "storybook-3d")
    style = STYLES.get(style_id, STYLES["storybook-3d"])
    aspect = str(body.get("aspect_ratio") or "16:9")
    if aspect not in ("16:9", "9:16", "1:1"):
        aspect = "16:9"
    scene_count = DURATIONS[duration]

    api_user = auth_store.get_or_create_studio_key(user["id"], _current_org_id(user))
    system = (
        "You are a senior children's animation screenwriter and storyboard artist. Create original, "
        "age-appropriate, emotionally warm fairytales. Return ONLY valid JSON, no markdown. "
        "The JSON schema is: {title:string, logline:string, moral:string, target_age:string, "
        "visual_style:string, characters:[{name:string, role:string, appearance:string, personality:string, "
        "consistency_prompt:string}], scenes:[{number:integer, title:string, duration_seconds:integer, "
        "narration:string, dialogue:[{character:string,line:string}], visual_description:string, "
        "camera:string, image_prompt:string, motion_prompt:string, sound_design:string}]}. "
        f"Create exactly {scene_count} scenes totalling exactly {duration} seconds. "
        "Give every scene a duration_seconds integer and make the sum exact. "
        "Narration must be performable aloud and the complete story must have a clear beginning, "
        "middle, climax and satisfying ending. Keep dialogue short and natural. Include 3 to 6 "
        "distinct characters. Repeat each character's defining appearance in relevant image prompts "
        "to support visual consistency. No copyrighted characters, brands, songs, or imitation of a "
        "living artist. Image prompts must describe one coherent cinematic frame, with no text or logos. "
        "Motion prompts should describe simple, achievable 3-8 second animation."
    )
    user_prompt = (
        f"Story idea: {idea}\nRuntime: {duration} seconds.\nAspect ratio: {aspect}.\n"
        f"Visual direction: {style}.\nProduce exactly {scene_count} scenes."
    )
    chat_body = {
        "model": LLM_MODEL, "stream": False, "max_tokens": 9000,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_prompt}],
    }
    bg = BackgroundTasks()
    try:
        resp = await asyncio.wait_for(chat_completions(_ShimRequest(chat_body, api_user), bg), LLM_TIMEOUT_S)
        status, data = _content(resp)
        if status >= 400:
            message = ((data.get("error") or {}).get("message") or "Storyboard generation failed.")
            return _error(502, message[:500])
        raw = data["choices"][0]["message"].get("content") or ""
        plan = _parse_json(raw)
        if not isinstance(plan, dict) or not isinstance(plan.get("scenes"), list):
            raise ValueError("The model returned an incomplete storyboard.")
        scenes = plan["scenes"][:scene_count]
        if len(scenes) != scene_count:
            raise ValueError("The storyboard did not contain the requested number of scenes. Please try again.")
        raw_durations = [max(1, int(scene.get("duration_seconds") or duration // scene_count))
                         for scene in scenes]
        raw_total = sum(raw_durations)
        normalized = [max(1, round(value * duration / raw_total)) for value in raw_durations]
        # Distribute rounding drift while keeping every scene at least one second.
        drift = duration - sum(normalized)
        while drift:
            if drift > 0:
                idx = max(range(len(normalized)), key=normalized.__getitem__)
                normalized[idx] += 1
                drift -= 1
            else:
                candidates = [i for i, value in enumerate(normalized) if value > 1]
                if not candidates:
                    break
                idx = max(candidates, key=normalized.__getitem__)
                normalized[idx] -= 1
                drift += 1
        for i, (scene, seconds) in enumerate(zip(scenes, normalized), 1):
            scene["number"] = i
            scene["duration_seconds"] = seconds
        plan["scenes"] = scenes
        plan["runtime_seconds"] = duration
        plan["aspect_ratio"] = aspect
        plan["style_id"] = style_id
        return {"plan": plan}
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        log.warning("fairytale storyboard response invalid: %s", exc)
        return _error(502, str(exc)[:400] or "The storyboard response could not be read.")
    except Exception as exc:
        log.exception("fairytale storyboard generation failed")
        return _error(502, f"Storyboard generation failed: {str(exc)[:300]}")
    finally:
        try:
            await bg()
        except Exception:
            pass
