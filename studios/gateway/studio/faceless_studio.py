from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import math
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import BackgroundTasks, Request
from fastapi.responses import JSONResponse, RedirectResponse

from auth import orgs as auth_orgs
from auth import store as auth_store
from gateway import asset_quota, elements_store, faceless_store, r2_uploads
from gateway.server._shared import _UnsafeURLError, _assert_public_http_url, _extract_media_urls
from gateway.server.audio import audio_speech
from gateway.server.chat import chat_completions
from gateway.server.images import images_unified
from gateway.server.video import _supports_task_pin, _video_caps, videos_create, videos_status

from ._router import router
from .ads_studio import _VIDEO_PREFS
from .core import _ShimRequest, _auth_err, _catalog, _current_org_id, _gate, _json_body, _unverified_err
from .elements import _element_media_url, _platform_preset_media_url
from .pet_lipsync import _TTS_PRESET_VOICES, _TTS_VOICE_PREVIEW_KEYS

log = logging.getLogger(__name__)

LLM_MODEL = "claude-sonnet-5"
LLM_TIMEOUT_S = 90
ASPECTS = ("16:9", "9:16", "1:1")
DURATIONS = (30, 60, 120)
RESOLUTIONS = ("480p", "720p", "1080p")
DEFAULT_RESOLUTION = "720p"
MAX_PENDING_EPISODES = 3
PENDING_GRACE_S = 25 * 60
MAX_SCENES = 30
IMAGE_CONCURRENCY = 4
VOICE_CONCURRENCY = 4
_FETCH_UA = "Mozilla/5.0 (compatible; VideoRouterBot/1.0; +https://videorouter.sh)"
_MAX_PAGE_BYTES = 2 * 1024 * 1024
_ASPECT_WH = {"16:9": (16, 9), "9:16": (9, 16), "1:1": (1, 1)}


def _frame_size(aspect: str, resolution: str) -> tuple[int, int]:
    short = {"480p": 480, "720p": 720, "1080p": 1080}.get(resolution, 720)
    aw, ah = _ASPECT_WH.get(aspect, (16, 9))
    k = short / min(aw, ah)
    return int(round(aw * k / 2)) * 2, int(round(ah * k / 2)) * 2

CATEGORIES: list[dict] = [
    {"id": "education", "label": "Education", "glyph": "🌍", "colors": ["#efe6d2", "#b3201f"], "style": "paper-collage",
     "placeholder": "Channel with daily history",
     "topics": ["5 Things Nobody Teaches You About {x}", "How {x} Actually Works, In Plain English",
                "The Biggest Myths About {x} — Debunked", "A Beginner's Roadmap to {x}"]},
    {"id": "history", "label": "History", "glyph": "🏛️", "colors": ["#cdbf9f", "#7a6a45"], "style": "hand-drawn",
     "placeholder": "Channel about famous heists in history",
     "topics": ["The Untold Story Behind {x}", "{x}: What Really Happened", "10 Surprising Facts About {x}",
                "How {x} Changed Everything"]},
    {"id": "kids", "label": "Kids", "glyph": "🐛", "colors": ["#8fd16b", "#f5a623"], "style": "claymation",
     "placeholder": "Bedtime science stories for curious 5-year-olds",
     "topics": ["Why Is the Sky Blue? A Story for Kids", "The Little Seed Who Wanted to Fly",
                "How Do Caterpillars Become Butterflies?", "Meet {x}: A Friendly Adventure"]},
    {"id": "storytelling", "label": "Storytelling", "glyph": "📖", "colors": ["#2c3e50", "#a9743a"], "style": "cinematic",
     "placeholder": "Short mysteries narrated like campfire tales",
     "topics": ["The Lighthouse Keeper's Last Night", "A Letter That Arrived 50 Years Late",
                "The Stranger at the Station", "What the Old Clock Remembered"]},
    {"id": "science", "label": "Science", "glyph": "🔬", "colors": ["#0e7490", "#7c3aed"], "style": "flat-vector",
     "placeholder": "Weekly deep-dives into space and physics",
     "topics": ["What Would Happen If {x}?", "The Science of {x}, Explained", "5 Mind-Blowing Facts About {x}",
                "How Scientists Finally Solved {x}"]},
    {"id": "finance", "label": "Finance", "glyph": "💸", "colors": ["#14532d", "#facc15"], "style": "flat-vector",
     "placeholder": "Simple money lessons for people in their 20s",
     "topics": ["5 Money Mistakes Everyone Makes With {x}", "How {x} Really Works",
                "The Beginner's Guide to {x}", "{x}: Is It Worth It?"]},
    {"id": "motivation", "label": "Motivation", "glyph": "🔥", "colors": ["#7f1d1d", "#f97316"], "style": "dark-documentary",
     "placeholder": "Daily stoic wisdom for hard days",
     "topics": ["What {x} Teaches Us About Discipline", "The 3-Minute Rule for {x}",
                "Why Most People Quit {x} (and How Not To)", "A Morning Routine Built on {x}"]},
    {"id": "mystery", "label": "Mystery", "glyph": "🕵️", "colors": ["#111827", "#6b7280"], "style": "dark-documentary",
     "placeholder": "Unsolved mysteries and strange true events",
     "topics": ["The Strange Case of {x}", "{x}: The Theories, Ranked", "What Investigators Missed About {x}",
                "The Last Known Photo of {x}"]},
]
_CAT_BY_ID = {c["id"]: c for c in CATEGORIES}

STYLES: list[dict] = [
    {"id": "paper-collage", "label": "Paper collage", "glyph": "✂️", "colors": ["#efe6d2", "#b3201f"],
     "blurb": "Cut-out paper scrapbook with tape and torn edges.",
     "direction": "mixed-media paper collage: cream scrapbook paper, torn-edge cut-out photos and illustrations, "
                  "bold red circles and arrows, masking tape, handwritten-marker accents, tactile paper shadows"},
    {"id": "hand-drawn", "label": "Hand-drawn sketch", "glyph": "✏️", "colors": ["#d9ceb0", "#6b5a3a"],
     "blurb": "Ink-and-pencil storybook sketches on aged paper.",
     "direction": "hand-drawn ink and pencil sketch illustration on aged parchment paper, cross-hatched shading, "
                  "muted sepia and earth-tone washes, storybook illustration feel"},
    {"id": "claymation", "label": "Claymation", "glyph": "🧸", "colors": ["#8fd16b", "#f5a623"],
     "blurb": "Handmade clay characters and miniature sets.",
     "direction": "handmade claymation stop-motion look: visible fingerprints in the clay, soft rounded characters, "
                  "miniature tabletop sets, bright cheerful colors, warm practical lighting"},
    {"id": "watercolor", "label": "Watercolor storybook", "glyph": "🎨", "colors": ["#a5d8ff", "#ffc9de"],
     "blurb": "Soft watercolor washes, gentle and dreamy.",
     "direction": "soft watercolor children's-book illustration, bleeding pastel washes, visible paper grain, loose "
                  "linework, gentle dreamy lighting"},
    {"id": "cinematic", "label": "Cinematic realism", "glyph": "🎬", "colors": ["#2c3e50", "#a9743a"],
     "blurb": "Film-grade photoreal frames with a moody grade.",
     "direction": "cinematic photorealistic film still, anamorphic lens look, volumetric light, shallow depth of "
                  "field, rich teal-and-amber color grade, dramatic composition"},
    {"id": "3d-cartoon", "label": "3D cartoon", "glyph": "🧊", "colors": ["#38bdf8", "#a855f7"],
     "blurb": "Glossy animated-feature characters and sets.",
     "direction": "polished 3D animated feature-film look, expressive stylized characters, saturated colors, soft "
                  "global illumination, playful composition"},
    {"id": "flat-vector", "label": "Flat explainer", "glyph": "📊", "colors": ["#0e7490", "#facc15"],
     "blurb": "Clean vector infographics and diagrams.",
     "direction": "clean flat vector explainer illustration, bold geometric shapes, limited harmonious palette, "
                  "infographic-style diagrams and icons, crisp edges, generous negative space"},
    {"id": "dark-documentary", "label": "Dark documentary", "glyph": "🌑", "colors": ["#111827", "#7f1d1d"],
     "blurb": "Gritty, high-contrast illustrated noir.",
     "direction": "dark moody documentary illustration, high-contrast chiaroscuro lighting, desaturated palette with "
                  "a single warm accent, film-grain texture, graphic-novel noir feel"},
]
_STYLE_BY_ID = {s["id"]: s for s in STYLES}

_NARRATOR_IDS = ("onyx", "nova", "alloy", "echo", "fable", "shimmer", "sage", "mmx-narrator", "mmx-deep-voice-man",
                 "mmx-calm-woman", "mmx-trustworthy-man", "mmx-gentle-man", "mmx-compelling-lady",
                 "mmx-upbeat-woman", "mmx-friendly-guy")
_DEFAULT_VOICE = {"model": "tts-1", "voice": "onyx", "label": "Onyx"}

_IMAGE_T2I_PREFS = ("seedream55", "seedream50pro", "seedream50lite")

_VIDEO_TIMEOUT_S = 20 * 60
_VIDEO_POLL_S = 6
_VIDEO_CONCURRENCY = 2


def _fairytale_video_provider() -> Optional[dict]:
    catalog = _catalog("video")
    by_key = {g["key"]: g for g in catalog}
    providers = [p for key in _VIDEO_PREFS for p in (by_key.get(key) or {}).get("providers", [])]
    # Prefer image-conditioned video, but tolerate providers whose capability
    # endpoint is temporarily unavailable or returns an incomplete schema.
    for p in providers:
        if "reference_to_video" not in (p.get("modes") or []):
            continue
        try:
            refs = getattr(_video_caps(p["slug"]), "refs", None) or {}
            if int(refs.get("images") or 0) > 0:
                return p
        except Exception:
            log.debug("video reference capabilities unavailable for %s", p.get("slug"), exc_info=True)
    return next((p for p in providers if "text_to_video" in (p.get("modes") or [])), None)


def _fairytale_clip_duration(provider: dict, target: int) -> int:
    values = []
    for value in (provider.get("durations") or []):
        try:
            values.append(int(float(value)))
        except (TypeError, ValueError):
            continue
    return min(values, key=lambda value: (abs(value - target), value)) if values else max(5, min(15, target))


async def _scene_video(api_user: dict, provider: dict, image_url: str, scene: dict,
                       style: dict, aspect: str, resolution: str,
                       character_reference_urls: Optional[list[str]] = None) -> tuple[Optional[bytes], Optional[str]]:
    target = max(1, int(scene.get("duration_seconds") or 5))
    clip_secs = _fairytale_clip_duration(provider, target)
    prompt = (f"{scene.get('motion_prompt') or scene.get('visual_description') or scene.get('visual') or ''}. "
              f"Visual continuity: {scene.get('image_prompt') or scene.get('visual_description') or scene.get('visual') or ''}. "
              f"Style: {style['direction']}. Create a polished, family-friendly animated storybook shot. "
              "Keep character identity, clothing, proportions, colors and environment consistent with the reference image. "
              "Use gentle purposeful character movement, natural secondary motion and cinematic camera movement. "
              "No cuts, no subtitles, no text, no logos, no watermark.")[:3800]
    body: dict[str, Any] = {"model": provider["slug"], "prompt": prompt, "aspect_ratio": aspect,
                            "duration_secs": clip_secs}
    resolutions = provider.get("resolutions") or []
    if resolution in resolutions:
        body["resolution"] = resolution
    elif provider.get("default_resolution"):
        body["resolution"] = provider["default_resolution"]
    refs = {}
    if "reference_to_video" in (provider.get("modes") or []):
        try:
            refs = getattr(_video_caps(provider["slug"]), "refs", None) or {}
        except Exception:
            log.debug("video reference capabilities unavailable for %s", provider.get("slug"), exc_info=True)
    max_images = max(0, int(refs.get("images") or 0))
    if max_images:
        # Character design is the primary reference; preserve the scene keyframe
        # as an additional reference when the provider accepts more than one.
        urls = list(character_reference_urls or [])[:max_images]
        if len(urls) < max_images and image_url not in urls:
            urls.append(image_url)
        if urls:
            body["input_references"] = [
                {"type": "image_url", "image_url": {"url": url}} for url in urls
            ]
        if _supports_task_pin(provider["slug"], "reference"):
            body["task_type"] = "reference"
    bg = BackgroundTasks()
    try:
        status, data = _resp_json(await videos_create(_ShimRequest(body, api_user), bg))
    finally:
        await bg()
    if status >= 400 or not data.get("id"):
        return None, _err_message(data, "AI video generation could not be started")
    video_id = str(data["id"])
    deadline = asyncio.get_running_loop().time() + _VIDEO_TIMEOUT_S
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(_VIDEO_POLL_S)
        status, result = _resp_json(await videos_status(video_id, _ShimRequest({}, api_user)))
        if status >= 400:
            continue
        state = str(result.get("status") or "").lower()
        if state in ("failed", "error", "cancelled"):
            return None, _err_message(result, "AI video generation failed")
        if state in ("completed", "succeeded"):
            urls = _extract_media_urls(result)
            if not urls:
                return None, "the video model completed without returning a playable clip"
            try:
                return await _fetch_bytes(urls[0]), None
            except Exception as exc:
                return None, f"couldn't download the generated video ({exc})"
    return None, "AI video generation timed out while waiting for the provider"


async def _assemble_scene_video(api_user: dict, provider: dict, style: dict, aspect: str,
                                resolution: str, scene: dict, image_url: str,
                                character_reference_urls: Optional[list[str]] = None) -> tuple[Optional[bytes], Optional[str]]:
    return await _scene_video(api_user, provider, image_url, scene, style, aspect, resolution,
                              character_reference_urls)



def _err(status: int, message: str, typ: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"message": message, "type": typ}})


def _resp_json(resp: Any) -> tuple[int, dict]:
    if isinstance(resp, dict):
        return 200, resp
    try:
        return resp.status_code, json.loads(bytes(resp.body))
    except (ValueError, AttributeError, TypeError):
        return getattr(resp, "status_code", 500), {}


def _err_message(d: dict, default: str) -> str:
    e = d.get("error") if isinstance(d, dict) else None
    if isinstance(e, dict):
        return str(e.get("message") or default)
    return e if isinstance(e, str) and e else default


def _is_admin(user: dict, org_id: int) -> bool:
    try:
        return bool(auth_orgs.is_org_admin(org_id, user["id"]))
    except Exception:
        return False


def _media_url(key: Optional[str]) -> Optional[str]:
    return f"/studio/api/faceless/media/{key}" if key else None


def _clean(s: Any, limit: int) -> str:
    return re.sub(r"[ \t]+", " ", str(s or "")).strip()[:limit]


def _channel_out(c: dict, *, episodes: Optional[int] = None, poster_key: Optional[str] = None) -> dict:
    out = {"id": c["id"], "name": c["name"], "category": c["category"], "prompt": c["prompt"],
           "reference_url": c["reference_url"], "has_script": bool(c["script_text"]),
           "script_preview": c["script_text"][:240], "style_id": c["style_id"],
           "voice": {"model": c["voice_model"], "voice": c["voice_id"], "label": c["voice_label"]},
           "aspect_ratio": c["aspect_ratio"], "resolution": c["resolution"], "duration_secs": c["duration_secs"],
           "topics": c["topics"],
           "created_by_user_id": c["user_id"], "created_at": c["created_at"]}
    if episodes is not None:
        out["episodes"] = episodes
    if poster_key:
        out["poster_url"] = _media_url(poster_key)
    return out


def _episode_out(e: dict) -> dict:
    return {"id": e["id"], "channel_id": e["channel_id"], "topic": e["topic"], "title": e["title"] or e["topic"],
            "status": e["status"], "stage": e["stage"], "progress": e["progress"], "error": e["error"],
            "video_url": _media_url(e["video_key"]), "poster_url": _media_url(e["poster_key"]),
            "video_secs": e["video_secs"], "aspect_ratio": e["aspect_ratio"], "resolution": e["resolution"],
            "duration_secs": e["duration_secs"],
            "style_id": e["style_id"], "scene_count": len(e["scenes"]), "created_at": e["created_at"]}


def _voice_options(org_id: int) -> list[dict]:
    by_id = {v["id"]: v for v in _TTS_PRESET_VOICES}
    out = [dict(by_id[i], source="public", preview_url=_platform_preset_media_url(_TTS_VOICE_PREVIEW_KEYS.get(i)))
           for i in _NARRATOR_IDS if i in by_id]
    for v in elements_store.list_voices(org_id):
        if v.get("tts_ref") and not v.get("is_preset"):
            out.append({"id": "cloned:" + str(v["id"]), "label": v["name"], "model": v["tts_ref"].split(":", 1)[0],
                        "voice": v["tts_ref"].split(":", 1)[1], "source": "mine",
                        "preview_url": _element_media_url(v.get("sample_key"))})
    return out


@router.get("/studio/api/faceless/options")
async def faceless_options(request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    voices = await asyncio.to_thread(_voice_options, _current_org_id(user))
    return {"categories": [{k: c[k] for k in ("id", "label", "glyph", "colors", "placeholder", "style")} for c in CATEGORIES],
            "styles": [{k: s[k] for k in ("id", "label", "glyph", "colors", "blurb")} for s in STYLES],
            "voices": voices, "aspects": list(ASPECTS), "resolutions": list(RESOLUTIONS), "durations": list(DURATIONS), "default_voice": _DEFAULT_VOICE}


async def _chat_json(api_user: dict, system: str, user_text: str, max_tokens: int = 1800) -> Optional[dict]:
    body = {"model": LLM_MODEL, "stream": False, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_text}]}
    bg = BackgroundTasks()
    try:
        resp = await asyncio.wait_for(chat_completions(_ShimRequest(body, api_user), bg), LLM_TIMEOUT_S)
        status, data = _resp_json(resp)
        if status >= 400:
            return None
        raw = (data["choices"][0]["message"].get("content") or "").strip()
        m = re.search(r"\{.*\}", raw, re.S)
        return json.loads(m.group(0)) if m else None
    except Exception:
        log.warning("faceless LLM call failed", exc_info=True)
        return None
    finally:
        try:
            await bg()
        except Exception:
            pass


def _subject_of(prompt: str, fallback: str) -> str:
    s = re.sub(r"^(a |an |the )?channel (with|about|on|for|of)\s+", "", prompt.strip(), flags=re.I)
    s = s.strip(" .!?\n")
    return (s[:50] or fallback)


def _fallback_name(category: str, prompt: str) -> str:
    cat = _CAT_BY_ID.get(category) or CATEGORIES[0]
    words = [w for w in re.findall(r"[A-Za-z0-9']+", prompt) if len(w) > 3][:2]
    return (" ".join(w.capitalize() for w in words) + " " + cat["label"] + " Lab").strip()[:faceless_store.MAX_NAME_LEN]


_GENERIC_TOPICS = ["{x}: 7 Facts You Didn't Know", "Everything About {x} in 60 Seconds", "Why {x} Matters More Than You Think",
                   "{x}, Explained Simply", "The Hidden Story of {x}", "What Most People Get Wrong About {x}"]


def _fallback_topics(category: str, prompt: str) -> list[str]:
    cat = _CAT_BY_ID.get(category) or CATEGORIES[0]
    x = _subject_of(prompt, cat["label"].lower())
    return [t.replace("{x}", x) for t in cat["topics"] + _GENERIC_TOPICS]


async def _suggest_identity(api_user: dict, category: str, prompt: str, reference_note: str, script_text: str) -> dict:
    cat = _CAT_BY_ID.get(category) or CATEGORIES[0]
    system = ("You help creators launch faceless YouTube channels (no on-camera host: narration over illustrations). "
              "Given a niche, the creator's idea, and optionally a reference channel and/or a script they already "
              "wrote, propose a memorable channel name (2-4 words, no hashtags/emoji) and exactly 4 distinct, "
              "specific, click-worthy first-episode topics suited to a 30-90 second video. If a script is "
              "supplied, make topic #1 the script's own title. Reply with JSON only: "
              "{\"name\": \"...\", \"topics\": [\"...\", \"...\", \"...\", \"...\"]}")
    parts = [f"Niche: {cat['label']}", f"Creator's idea: {prompt or '(none — propose something fitting the niche)'}"]
    if reference_note:
        parts.append(f"Reference channel/link: {reference_note}")
    if script_text:
        parts.append("Script they already wrote (excerpt):\n" + script_text[:1500])
    d = await _chat_json(api_user, system, "\n".join(parts), 500)
    name = _clean((d or {}).get("name"), faceless_store.MAX_NAME_LEN)
    topics = [_clean(t, faceless_store.MAX_TOPIC_LEN) for t in ((d or {}).get("topics") or []) if isinstance(t, str)]
    topics = [t for t in topics if t][:4]
    if len(topics) < 4:
        topics = (topics + [t for t in _fallback_topics(category, prompt) if t not in topics])[:4]
    return {"name": name or _fallback_name(category, prompt), "topics": topics}


class _MetaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"].strip())
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def _parse_reference(markup: str) -> dict:
    p = _MetaParser()
    try:
        p.feed(markup)
    except Exception:
        pass
    clean = lambda s: re.sub(r"\s+", " ", html_lib.unescape(s or "")).strip()
    title = clean(p.meta.get("og:title") or p.meta.get("twitter:title") or p.title)
    title = re.sub(r"\s*[-–|]\s*YouTube\s*$", "", title)
    desc = clean(p.meta.get("og:description") or p.meta.get("twitter:description") or p.meta.get("description"))
    return {"title": title[:120], "description": desc[:600]}


async def _fetch_page(url: str) -> httpx.Response:
    async with httpx.AsyncClient(timeout=12) as client:
        for _ in range(4):
            await asyncio.to_thread(_assert_public_http_url, url)
            async with client.stream("GET", url, headers={"User-Agent": _FETCH_UA, "Accept": "text/html,*/*"},
                                     follow_redirects=False) as resp:
                if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                    url = urljoin(url, resp.headers["location"])
                    continue
                chunks, size = [], 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > _MAX_PAGE_BYTES:
                        break
                    chunks.append(chunk)
                resp._content = b"".join(chunks)
                return resp
    raise ValueError("too many redirects")


def _normalize_url(raw: Any) -> str:
    url = str(raw or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    return url[:500]


@router.post("/studio/api/faceless/reference")
async def faceless_reference(request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    body, err = await _json_body(request)
    if err:
        return err
    url = _normalize_url(body.get("url"))
    host = urlparse(url).hostname or ""
    if not url or "." not in host:
        return _err(400, "enter a channel or page link, e.g. youtube.com/@channel")
    try:
        page = await _fetch_page(url)
    except _UnsafeURLError as exc:
        return _err(400, f"that link can't be used: {exc}")
    except (ValueError, httpx.HTTPError) as exc:
        return _err(400, f"couldn't open that link ({exc})")
    if page.status_code >= 400:
        return _err(400, f"couldn't open that link (HTTP {page.status_code})")
    info = _parse_reference(page.text)
    if not (info["title"] or info["description"]):
        return _err(400, "couldn't read anything from that page — try the channel's main link")
    return {"url": url, **info}


@router.get("/studio/api/faceless/channels")
async def faceless_list_channels(request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    org_id = _current_org_id(user)
    rows = await asyncio.to_thread(faceless_store.list_channels, org_id)
    counts = await asyncio.to_thread(faceless_store.count_episodes_by_channel, org_id)
    posters = await asyncio.to_thread(faceless_store.latest_poster_by_channel, org_id)
    return {"channels": [_channel_out(c, episodes=counts.get(c["id"], 0), poster_key=posters.get(c["id"])) for c in rows]}


@router.post("/studio/api/faceless/channels")
async def faceless_create_channel(request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    if auth_store.is_unverified_blocked(user):
        return _unverified_err()
    body, err = await _json_body(request)
    if err:
        return err
    category = str(body.get("category") or "")
    if category not in _CAT_BY_ID:
        return _err(400, "pick a channel type")
    prompt = _clean(body.get("prompt"), faceless_store.MAX_PROMPT_LEN)
    script_text = str(body.get("script_text") or "").strip()[:faceless_store.MAX_SCRIPT_LEN]
    reference_url = _normalize_url(body.get("reference_url")) if body.get("reference_url") else ""
    reference_note = _clean(body.get("reference_note"), 800)
    if not (prompt or script_text or reference_url):
        return _err(400, "describe your channel, add a reference link, or upload a script")
    cat = _CAT_BY_ID[category]
    style_id = str(body.get("style_id") or cat["style"])
    if style_id not in _STYLE_BY_ID:
        return _err(400, "unknown video style")
    aspect = str(body.get("aspect_ratio") or "16:9")
    if aspect not in ASPECTS:
        return _err(400, "unsupported aspect ratio")
    resolution = str(body.get("resolution") or DEFAULT_RESOLUTION)
    if resolution not in RESOLUTIONS:
        return _err(400, "unsupported resolution")
    try:
        duration_secs = int(body.get("duration_secs") or 30)
    except (TypeError, ValueError):
        duration_secs = 30
    if duration_secs not in DURATIONS:
        return _err(400, "unsupported duration")
    v = body.get("voice") if isinstance(body.get("voice"), dict) else {}
    voice = ({"model": _clean(v["model"], 80), "voice": _clean(v["voice"], 120),
              "label": _clean(v.get("label") or v["voice"], 80)} if v.get("model") and v.get("voice") else _DEFAULT_VOICE)
    org_id = _current_org_id(user)
    api_user = auth_store.get_or_create_studio_key(user["id"], org_id)
    ident = await _suggest_identity(api_user, category, prompt, reference_note, script_text)
    ch = await asyncio.to_thread(
        faceless_store.create_channel, org_id=org_id, user_id=user["id"], name=ident["name"], category=category,
        prompt=prompt, reference_url=reference_url, reference_note=reference_note, script_text=script_text,
        style_id=style_id, aspect_ratio=aspect, resolution=resolution, duration_secs=duration_secs,
        topics=ident["topics"])
    ch = await asyncio.to_thread(faceless_store.update_channel, org_id, ch["id"], voice_model=voice["model"],
                                 voice_id=voice["voice"], voice_label=voice["label"]) or ch
    return _channel_out(ch)


@router.get("/studio/api/faceless/channels/{channel_id}")
async def faceless_get_channel(channel_id: int, request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    org_id = _current_org_id(user)
    ch = await asyncio.to_thread(faceless_store.get_channel, org_id, channel_id)
    if not ch:
        return _err(404, "channel not found")
    return _channel_out(ch)


@router.patch("/studio/api/faceless/channels/{channel_id}")
async def faceless_patch_channel(channel_id: int, request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    body, err = await _json_body(request)
    if err:
        return err
    fields: dict[str, Any] = {}
    if "name" in body:
        name = _clean(body["name"], faceless_store.MAX_NAME_LEN)
        if not name:
            return _err(400, "channel name can't be empty")
        fields["name"] = name
    if "style_id" in body:
        if body["style_id"] not in _STYLE_BY_ID:
            return _err(400, "unknown video style")
        fields["style_id"] = body["style_id"]
    if "aspect_ratio" in body:
        if body["aspect_ratio"] not in ASPECTS:
            return _err(400, "unsupported aspect ratio")
        fields["aspect_ratio"] = body["aspect_ratio"]
    if "resolution" in body:
        if body["resolution"] not in RESOLUTIONS:
            return _err(400, "unsupported resolution")
        fields["resolution"] = body["resolution"]
    if "duration_secs" in body:
        if body["duration_secs"] not in DURATIONS:
            return _err(400, "unsupported duration")
        fields["duration_secs"] = int(body["duration_secs"])
    v = body.get("voice")
    if isinstance(v, dict) and v.get("model") and v.get("voice"):
        fields.update(voice_model=_clean(v["model"], 80), voice_id=_clean(v["voice"], 120),
                      voice_label=_clean(v.get("label") or v["voice"], 80))
    ch = await asyncio.to_thread(faceless_store.update_channel, _current_org_id(user), channel_id, **fields)
    return _channel_out(ch) if ch else _err(404, "channel not found")


@router.post("/studio/api/faceless/channels/{channel_id}/topics")
async def faceless_new_topics(channel_id: int, request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    if auth_store.is_unverified_blocked(user):
        return _unverified_err()
    org_id = _current_org_id(user)
    ch = await asyncio.to_thread(faceless_store.get_channel, org_id, channel_id)
    if not ch:
        return _err(404, "channel not found")
    eps = await asyncio.to_thread(faceless_store.list_episodes, org_id, channel_id, 30)
    avoid = list(dict.fromkeys(ch["topics"] + [e["topic"] for e in eps]))[:20]
    api_user = auth_store.get_or_create_studio_key(user["id"], org_id)
    cat = _CAT_BY_ID.get(ch["category"]) or CATEGORIES[0]
    system = ("You propose episode topics for a faceless YouTube channel (narration over illustrations). Give exactly "
              "4 NEW, distinct, specific, click-worthy topics suited to a 30-90 second video, none repeating the "
              "'already used' list. Reply with JSON only: {\"topics\": [\"...\", \"...\", \"...\", \"...\"]}")
    text = (f"Channel: {ch['name']} ({cat['label']})\nIdea: {ch['prompt'] or '(none)'}\n"
            + (f"Reference: {ch['reference_note']}\n" if ch["reference_note"] else "")
            + "Already used:\n- " + "\n- ".join(avoid or ["(nothing yet)"]))
    d = await _chat_json(api_user, system, text, 500)
    topics = [_clean(t, faceless_store.MAX_TOPIC_LEN) for t in ((d or {}).get("topics") or []) if isinstance(t, str)]
    topics = [t for t in topics if t and t not in avoid][:4]
    if len(topics) < 4:
        pool = [t for t in _fallback_topics(ch["category"], ch["prompt"]) if t not in avoid and t not in topics]
        topics = (topics + pool)[:4]
    if not topics:
        return _err(502, "couldn't come up with new topics right now — try again", "upstream_error")
    ch = await asyncio.to_thread(faceless_store.update_channel, org_id, channel_id, topics=topics)
    return {"topics": ch["topics"] if ch else topics}


@router.delete("/studio/api/faceless/channels/{channel_id}")
async def faceless_delete_channel(channel_id: int, request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    org_id = _current_org_id(user)
    ok = await asyncio.to_thread(faceless_store.delete_channel, org_id, channel_id, user_id=user["id"],
                                 is_admin=_is_admin(user, org_id))
    return {"ok": True} if ok else _err(404, "channel not found, or you can't delete it")


def _scene_plan(duration_secs: int, upload_words: int = 0) -> tuple[int, int]:
    per_scene_secs = 5 if duration_secs <= 30 else 6
    wps = max(8, round(per_scene_secs * 2.4))
    if upload_words:
        return max(1, min(MAX_SCENES, math.ceil(upload_words / wps))), wps
    return max(3, min(MAX_SCENES, round(duration_secs / per_scene_secs))), wps


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?。！？])\s+|\n{1,}", text.strip())
    return [p.strip() for p in parts if p and p.strip()]


def _fallback_scenes(text: str, n: int, wps: int, style_hint: str) -> list[dict]:
    scenes: list[dict] = []
    cur: list[str] = []
    for s in _split_sentences(text):
        cur.append(s)
        if sum(len(x.split()) for x in cur) >= wps:
            scenes.append(" ".join(cur))
            cur = []
    if cur:
        scenes.append(" ".join(cur))
    scenes = scenes[:MAX_SCENES]
    return [{"narration": s, "visual": f"An illustration that conveys: {s[:200]}"} for s in scenes]


def _topic_fallback_text(topic: str, n: int) -> str:
    beats = [f"Here's something about {topic} that most people never hear.",
             f"Let's start with the basic idea behind {topic}.",
             "It matters because it quietly shapes everyday decisions.",
             "Once you see the pattern, you can't unsee it.",
             "Here is the part that surprises almost everyone.",
             "And that changes how you should think about it.",
             "So the next time it comes up, remember this.",
             "Follow the channel for more like this."]
    return " ".join(beats[:max(3, min(n, len(beats)))])


async def _plan_scenes(api_user: dict, *, channel: dict, topic: str, style: dict, duration_secs: int,
                       upload_text: str) -> tuple[str, list[dict]]:
    words = len(upload_text.split()) if upload_text else 0
    n, wps = _scene_plan(duration_secs, words)
    cat = _CAT_BY_ID.get(channel["category"]) or CATEGORIES[0]
    if upload_text:
        task = (f"The creator already wrote the narration. KEEP THEIR WORDS (you may fix obvious typos; do not "
                f"rewrite, summarize or add lines) and split it, in order, into about {n} consecutive scenes of "
                f"roughly {wps} spoken words each, breaking at natural sentence boundaries.")
    else:
        task = (f"Write a complete narration script about the topic and split it into exactly {n} consecutive scenes of "
                f"roughly {wps} spoken words each (total about {n * wps} words, ~{duration_secs} seconds read aloud). "
                f"Scene 1 is a scroll-stopping hook; the last scene is a short closing line. Plain spoken English, "
                f"no stage directions, no scene labels, no emoji. Never invent statistics, quotes or sources.")
    system = (f"You are the head writer of a faceless YouTube channel — narration over illustrations, no on-camera host. "
              f"{task}\nFor each scene also write `visual`: one self-contained description (25-45 words) of a single "
              f"still frame that illustrates that scene's narration — subject, setting, composition and mood. The "
              f"frames will be rendered by an image model in this look: {style['direction']}. Re-describe any "
              f"recurring character or object fully every time so it stays consistent. Frames must contain NO text, "
              f"captions, logos or watermarks, and no real, identifiable people.\n"
              f"Reply with JSON only: {{\"title\": \"<episode title, max 8 words>\", \"scenes\": "
              f"[{{\"narration\": \"...\", \"visual\": \"...\"}}]}}")
    user_text = (f"Channel: {channel['name']} ({cat['label']})\nChannel idea: {channel['prompt'] or '(none)'}\n"
                 + (f"Style reference: {channel['reference_note']}\n" if channel["reference_note"] else "")
                 + f"Episode topic: {topic}"
                 + (f"\n\nCreator's script:\n{upload_text}" if upload_text else ""))
    d = await _chat_json(api_user, system, user_text, 3500 if n > 12 else 2500)
    scenes: list[dict] = []
    for s in ((d or {}).get("scenes") or []):
        if isinstance(s, dict) and str(s.get("narration") or "").strip():
            scenes.append({"narration": _clean(s["narration"], 600),
                           "visual": _clean(s.get("visual") or s["narration"], 600)})
    title = _clean((d or {}).get("title"), 120) or topic
    if len(scenes) >= 2:
        return title, scenes[:MAX_SCENES]
    base = upload_text or _topic_fallback_text(topic, n)
    return title, _fallback_scenes(base, n, wps, style["direction"])


def _pick_provider(kind: str, prefs: tuple[str, ...], mode: str) -> Optional[dict]:
    catalog = _catalog(kind)
    by_key = {g["key"]: g for g in catalog}
    for key in prefs:
        for p in (by_key.get(key) or {}).get("providers", []):
            if mode in p["modes"]:
                return p
    best: Optional[dict] = None
    for g in catalog:
        for p in g["providers"]:
            if mode in p["modes"] and p.get("price_value") is not None \
                    and (best is None or p["price_value"] < best["price_value"]):
                best = p
    return best


async def _fetch_bytes(url: str) -> bytes:
    if url.startswith("data:"):
        import base64
        return base64.b64decode(url.partition(",")[2])
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        r = await client.get(url)
        r.raise_for_status()
        return r.content


async def _scene_image(api_user: dict, provider: dict, style: dict, aspect: str, scene: dict) -> tuple[Optional[bytes], Optional[str]]:
    prompt = (f"{scene['visual']}\n\nVisual style: {style['direction']}. Single finished frame, no text, no captions, "
              f"no logos, no watermark.")[:3800]
    body: dict[str, Any] = {"model": provider["slug"], "prompt": prompt, "n": 1}
    ratios = provider.get("ratios")
    if not ratios or aspect in ratios:
        body["aspect_ratio"] = aspect
    bg = BackgroundTasks()
    try:
        status, data = _resp_json(await images_unified(_ShimRequest(body, api_user), bg))
    finally:
        await bg()
    if status >= 400:
        return None, _err_message(data, "image generation failed")
    urls = _extract_media_urls(data)
    if not urls:
        b64 = next((x.get("b64_json") for x in (data.get("data") or []) if isinstance(x, dict) and x.get("b64_json")), None)
        if b64:
            urls = [f"data:image/png;base64,{b64}"]
    if not urls:
        return None, "the model returned no image"
    try:
        return await _fetch_bytes(urls[0]), None
    except Exception as exc:
        return None, f"couldn't download the generated image ({exc})"


async def _scene_voice(api_user: dict, model: str, voice: str, text: str) -> tuple[Optional[bytes], Optional[str]]:
    bg = BackgroundTasks()
    try:
        resp = await audio_speech(_ShimRequest({"model": model, "voice": voice, "input": text}, api_user), bg)
    finally:
        await bg()
    if resp.status_code >= 400:
        _, data = _resp_json(resp)
        return None, _err_message(data, "narration failed")
    audio = bytes(resp.body)
    return (audio, None) if audio else (None, "the voice model returned no audio")


_FFMPEG_LOCK = asyncio.Semaphore(1)


async def _run(*cmd: str, timeout: int = 600) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise
    return proc.returncode or 0, out


async def _audio_secs(path: str, fallback_text: str) -> float:
    try:
        rc, out = await _run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path, timeout=30)
        if rc == 0:
            return max(0.5, float(out.decode().strip().splitlines()[-1]))
    except Exception:
        pass
    return max(1.5, len(fallback_text.split()) / 2.5)


_MOTIONS = ("in", "out", "pan_r", "pan_l")


def _zoompan(motion: str, frames: int, w: int, h: int) -> str:
    n = max(2, frames)
    if motion == "out":
        z, x, y = f"1.18-0.18*on/{n}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif motion == "pan_r":
        z, x, y = "1.15", f"(iw-iw/zoom)*on/{n}", "ih/2-(ih/zoom/2)"
    elif motion == "pan_l":
        z, x, y = "1.15", f"(iw-iw/zoom)*(1-on/{n})", "ih/2-(ih/zoom/2)"
    else:
        z, x, y = f"1+0.18*on/{n}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    return f"zoompan=z='{z}':x='{x}':y='{y}':d={n}:s={w}x{h}:fps=30"


async def _assemble(work: str, aspect: str, resolution: str, scenes: list[dict]) -> tuple[str, str, float]:
    w, h = _frame_size(aspect, resolution)
    pre = 1.5 if h >= 1080 or w >= 1080 else 2.0
    pw, ph = int(round(w * pre / 2)) * 2, int(round(h * pre / 2)) * 2
    segs: list[str] = []
    total = 0.0
    async with _FFMPEG_LOCK:
        for i, sc in enumerate(scenes):
            dur = sc["secs"] + 0.4
            frames = int(round(dur * 30))
            seg = os.path.join(work, f"seg{i:02d}.mp4")
            vf_base = f"scale={pw}:{ph}:force_original_aspect_ratio=increase,crop={pw}:{ph},fps=30,format=yuv420p"
            if sc.get("video_path"):
                # Loop the generated shot if its provider duration is shorter than the storyboard scene.
                rc, out = await _run(
                    "ffmpeg", "-hide_banner", "-nostdin", "-y", "-stream_loop", "-1", "-i", sc["video_path"],
                    "-i", sc["audio_path"], "-vf", vf_base, "-map", "0:v:0", "-map", "1:a:0",
                    "-af", "aresample=44100,aformat=channel_layouts=stereo,apad", "-t", f"{dur:.3f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-r", "30", "-c:a", "aac",
                    "-b:a", "128k", "-movflags", "+faststart", seg)
            else:
                vf = vf_base.replace(",fps=30", "") + f",{_zoompan(_MOTIONS[i % len(_MOTIONS)], frames, w, h)},fps=30"
                rc, out = await _run(
                    "ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", sc["img_path"], "-i", sc["audio_path"],
                    "-vf", vf, "-af", "aresample=44100,aformat=channel_layouts=stereo,apad", "-t", f"{dur:.3f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-r", "30", "-c:a", "aac",
                    "-b:a", "128k", "-movflags", "+faststart", seg)
            if rc != 0 or not os.path.exists(seg):
                raise RuntimeError("video assembly failed: " + out.decode(errors="replace")[-300:])
            segs.append(seg)
            total += dur
        listing = os.path.join(work, "list.txt")
        with open(listing, "w") as f:
            f.write("".join(f"file '{s}'\n" for s in segs))
        final = os.path.join(work, "episode.mp4")
        rc, out = await _run("ffmpeg", "-hide_banner", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i", listing,
                             "-c", "copy", "-movflags", "+faststart", final)
        if rc != 0 or not os.path.exists(final):
            raise RuntimeError("video assembly failed: " + out.decode(errors="replace")[-300:])
        poster = os.path.join(work, "poster.jpg")
        await _run("ffmpeg", "-hide_banner", "-nostdin", "-y", "-ss", f"{min(1.0, total / 2):.2f}", "-i", final,
                   "-frames:v", "1", "-q:v", "3", poster, timeout=60)
    return final, poster, total


_TASKS: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


def _progress(ep_id: int, stage: str, pct: int) -> None:
    faceless_store.update_episode(ep_id, stage=stage, progress=min(99, max(0, pct)))


def _image_asset_format(content: bytes) -> tuple[str, str]:
    if content.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return ".png", "image/png"


async def _store_asset(user_id: int, content: bytes, filename: str, ctype: str) -> str:
    if await asyncio.to_thread(asset_quota.over_quota, user_id, len(content)):
        key, _ = await asyncio.to_thread(r2_uploads.upload_generated_media, content, filename, ctype)
        return key
    key = await asyncio.to_thread(r2_uploads.upload_studio_asset, content, filename, ctype)
    await asyncio.to_thread(asset_quota.record, user_id, key, len(content))
    return key


async def _run_episode(ep_id: int, api_user: dict, ctx: dict) -> None:
    work = tempfile.mkdtemp(prefix=f"faceless-{ep_id}-")
    upd = lambda **kw: asyncio.to_thread(faceless_store.update_episode, ep_id, **kw)
    try:
        ch, style, aspect = ctx["channel"], ctx["style"], ctx["aspect"]
        await upd(stage="script", progress=3)
        if ctx.get("storyboard"):
            title = _clean(ctx["storyboard"].get("title") or ctx["topic"], 120)
            scenes = []
            characters = ctx["storyboard"].get("characters") or []
            character_bible = " ".join(
                f"{_clean(c.get('name'), 80)}: {_clean(c.get('consistency_prompt') or c.get('appearance'), 420)}"
                for c in characters if isinstance(c, dict)
            )[:1400]
            for item in ctx["storyboard"].get("scenes") or []:
                narration = _clean(item.get("narration") or "", 1800)
                if not narration:
                    continue
                visual = _clean(
                    " ".join(str(item.get(k) or "") for k in ("visual_description", "image_prompt", "camera")),
                    1800,
                )
                if character_bible:
                    visual = _clean(f"{visual}. Character identity guide: {character_bible}", 3200)
                scenes.append({"narration": narration, "visual": visual or narration,
                                "duration_seconds": max(1, int(item.get("duration_seconds") or 1))})
            if not scenes:
                raise RuntimeError("the saved storyboard has no usable narration scenes")
            scenes = scenes[:MAX_SCENES]
        else:
            title, scenes = await _plan_scenes(api_user, channel=ch, topic=ctx["topic"], style=style,
                                               duration_secs=ctx["duration_secs"], upload_text=ctx["upload_text"])
        n = len(scenes)
        await upd(title=title, scenes=scenes, stage="images", progress=10)

        provider = ctx["provider"]
        character_reference_key: Optional[str] = None
        video_provider = ctx.get("video_provider") or {}
        if (ctx.get("production_mode") == "ai_video"
                and "reference_to_video" in (video_provider.get("modes") or [])):
            characters = (ctx.get("storyboard") or {}).get("characters") or []
            if characters:
                cast_lines = []
                for character in characters[:8]:
                    if not isinstance(character, dict):
                        continue
                    cast_lines.append(
                        f"{_clean(character.get('name'), 80)} ({_clean(character.get('role'), 80)}): "
                        f"{_clean(character.get('consistency_prompt') or character.get('appearance'), 500)}"
                    )
                if cast_lines:
                    cast_prompt = (
                        "Create a professional visual character reference sheet for this original children's "
                        "storybook animation cast. Show every character as a clear, separate, full-body design "
                        "in a clean lineup, with consistent scale, readable silhouettes, distinctive clothing, "
                        "colors, facial features and proportions. Keep the background simple and neutral. "
                        "No labels, words, typography, panels, borders or logos. Character designs: "
                        + " | ".join(cast_lines)
                    )
                    cast_image, cast_error = await _scene_image(
                        api_user, provider, style, aspect, {"visual": cast_prompt}
                    )
                    if cast_image:
                        try:
                            cast_ext, cast_type = _image_asset_format(cast_image)
                            character_reference_key = await _store_asset(
                                ctx["user_id"], cast_image, "fairytale-character-reference" + cast_ext, cast_type
                            )
                        except Exception:
                            log.warning("could not store fairytale character reference sheet", exc_info=True)
                    elif cast_error:
                        log.warning("fairytale character reference sheet generation failed: %s", cast_error)
        sem = asyncio.Semaphore(IMAGE_CONCURRENCY)
        done = 0
        imgs: list[Optional[bytes]] = [None] * n
        first_err: list[str] = []

        async def one_image(i: int) -> None:
            nonlocal done
            async with sem:
                for _attempt in range(2):
                    data, err = await _scene_image(api_user, provider, style, aspect, scenes[i])
                    if data:
                        imgs[i] = data
                        break
                    if err and not first_err:
                        first_err.append(err)
                done += 1
                await asyncio.to_thread(_progress, ep_id, "images", 10 + int(50 * done / n))

        await asyncio.gather(*(one_image(i) for i in range(n)))
        if not any(imgs):
            raise RuntimeError(first_err[0] if first_err else "image generation failed")
        for i in range(n):
            if imgs[i] is None:
                imgs[i] = next((imgs[j] for d in range(1, n) for j in (i - d, i + d) if 0 <= j < n and imgs[j]), None)

        video_paths: list[Optional[str]] = [None] * n
        if ctx.get("production_mode") == "ai_video":
            provider = ctx.get("video_provider")
            if not provider:
                raise RuntimeError("No compatible AI video model is available for this story.")
            await upd(stage="animation", progress=60)
            vsem = asyncio.Semaphore(_VIDEO_CONCURRENCY)
            vdone = 0
            video_errors: list[str] = []

            async def one_video(i: int) -> None:
                nonlocal vdone
                async with vsem:
                    try:
                        image_ext, image_type = _image_asset_format(imgs[i])
                        key = await _store_asset(
                            ctx["user_id"], imgs[i], f"fairytale-scene-{i + 1}" + image_ext, image_type
                        )
                        image_url = r2_uploads.presigned_url_for_key(key, expires_in=3600)
                        character_refs = (
                            [r2_uploads.presigned_url_for_key(character_reference_key, expires_in=3600)]
                            if character_reference_key else []
                        )
                        clip, err = await _assemble_scene_video(
                            api_user, provider, style, aspect, ctx["resolution"], scenes[i], image_url,
                            character_refs,
                        )
                        if clip:
                            path = os.path.join(work, f"motion{i:02d}.mp4")
                            with open(path, "wb") as handle:
                                handle.write(clip)
                            video_paths[i] = path
                        elif err and not video_errors:
                            video_errors.append(err)
                    except Exception as exc:
                        if not video_errors:
                            video_errors.append(str(exc))
                    finally:
                        vdone += 1
                        await asyncio.to_thread(_progress, ep_id, "animation",
                                                60 + int(20 * vdone / n))

            await asyncio.gather(*(one_video(i) for i in range(n)))
            if not all(video_paths):
                raise RuntimeError("AI animation failed: " + (video_errors[0] if video_errors else
                                                               "one or more scenes did not return a video clip"))
        else:
            await upd(stage="voice", progress=60)

        vsem = asyncio.Semaphore(VOICE_CONCURRENCY)
        auds: list[Optional[bytes]] = [None] * n
        vdone = 0
        verr: list[str] = []

        async def one_voice(i: int) -> None:
            nonlocal vdone
            async with vsem:
                for _attempt in range(2):
                    data, err = await _scene_voice(api_user, ctx["voice_model"], ctx["voice_id"], scenes[i]["narration"])
                    if data:
                        auds[i] = data
                        break
                    if err and not verr:
                        verr.append(err)
                vdone += 1
                base = 80 if ctx.get("production_mode") == "ai_video" else 60
                span = 2 if ctx.get("production_mode") == "ai_video" else 20
                await asyncio.to_thread(_progress, ep_id, "voice", base + int(span * vdone / n))

        await upd(stage="assemble", progress=84 if ctx.get("production_mode") == "ai_video" else 82)
        plan = []
        for i in range(n):
            ip, ap = os.path.join(work, f"s{i:02d}.img"), os.path.join(work, f"s{i:02d}.audio")
            with open(ip, "wb") as f:
                f.write(imgs[i])
            with open(ap, "wb") as f:
                f.write(auds[i])
            target_secs = scenes[i].get("duration_seconds") if ctx.get("storyboard") else None
            actual_secs = max(0.6, float(target_secs) - 0.4) if target_secs else await _audio_secs(ap, scenes[i]["narration"])
            plan.append({"img_path": ip, "video_path": video_paths[i], "audio_path": ap, "secs": actual_secs})
        final, poster, secs = await _assemble(work, aspect, ctx["resolution"], plan)
        with open(final, "rb") as f:
            video = f.read()
        poster_bytes = open(poster, "rb").read() if os.path.exists(poster) else b""
        vkey = await _store_asset(ctx["user_id"], video, "faceless-episode.mp4", "video/mp4")
        pkey = await _store_asset(ctx["user_id"], poster_bytes, "faceless-poster.jpg", "image/jpeg") if poster_bytes else None
        await upd(status="completed", stage="done", progress=100, video_key=vkey, poster_key=pkey, video_secs=round(secs, 1))
    except Exception as exc:
        log.exception("faceless episode %s failed", ep_id)
        msg = str(exc) or exc.__class__.__name__
        await upd(status="failed", error=msg[:400])
    finally:
        shutil.rmtree(work, ignore_errors=True)


@router.post("/studio/api/faceless/channels/{channel_id}/episodes")
async def faceless_create_episode(channel_id: int, request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    if auth_store.is_unverified_blocked(user):
        return _unverified_err()
    body, err = await _json_body(request)
    if err:
        return err
    org_id = _current_org_id(user)
    ch = await asyncio.to_thread(faceless_store.get_channel, org_id, channel_id)
    if not ch:
        return _err(404, "channel not found")

    use_upload = bool(body.get("use_upload")) and bool(ch["script_text"])
    topic = _clean(body.get("topic"), faceless_store.MAX_TOPIC_LEN)
    if not topic and use_upload:
        topic = _clean(next(iter(_split_sentences(ch["script_text"])), "My script"), 120)
    if not topic:
        return _err(400, "pick or write a topic for this episode")
    style = _STYLE_BY_ID.get(str(body.get("style_id") or ch["style_id"]))
    if not style:
        return _err(400, "unknown video style")
    aspect = str(body.get("aspect_ratio") or ch["aspect_ratio"])
    if aspect not in ASPECTS:
        return _err(400, "unsupported aspect ratio")
    resolution = str(body.get("resolution") or ch["resolution"] or DEFAULT_RESOLUTION)
    if resolution not in RESOLUTIONS:
        return _err(400, "unsupported resolution")
    try:
        duration_secs = int(body.get("duration_secs") or ch["duration_secs"])
    except (TypeError, ValueError):
        duration_secs = 30
    if duration_secs not in DURATIONS:
        return _err(400, "unsupported duration")
    v = body.get("voice") if isinstance(body.get("voice"), dict) else {}
    voice_model = _clean(v.get("model") or ch["voice_model"] or _DEFAULT_VOICE["model"], 80)
    voice_id = _clean(v.get("voice") or ch["voice_id"] or _DEFAULT_VOICE["voice"], 120)

    pending = await asyncio.to_thread(faceless_store.count_pending, org_id)
    if pending >= MAX_PENDING_EPISODES:
        return _err(429, f"{pending} episodes are still being produced — wait for one to finish", "rate_limit_error")
    provider = _pick_provider("image", _IMAGE_T2I_PREFS, "text_to_image")
    if not provider:
        return _err(503, "no image model is available right now", "service_unavailable")

    await asyncio.to_thread(faceless_store.update_channel, org_id, channel_id, style_id=style["id"],
                            aspect_ratio=aspect, resolution=resolution, duration_secs=duration_secs,
                            voice_model=voice_model, voice_id=voice_id,
                            voice_label=_clean(v.get("label") or ch["voice_label"] or voice_id, 80))
    ep = await asyncio.to_thread(
        faceless_store.create_episode, channel_id=channel_id, org_id=org_id, user_id=user["id"], topic=topic,
        style_id=style["id"], voice_model=voice_model, voice_id=voice_id, aspect_ratio=aspect,
        resolution=resolution, duration_secs=duration_secs, from_upload=use_upload)
    api_user = auth_store.get_or_create_studio_key(user["id"], org_id)
    ctx = {"channel": ch, "topic": topic, "style": style, "aspect": aspect, "resolution": resolution,
           "duration_secs": duration_secs,
           "voice_model": voice_model, "voice_id": voice_id, "provider": provider, "user_id": user["id"],
           "upload_text": ch["script_text"] if use_upload else ""}
    _spawn(_run_episode(ep["id"], api_user, ctx))
    return _episode_out(ep)


def _reap_orphans(rows: list[dict]) -> list[dict]:
    now = datetime.now(timezone.utc)
    out = []
    for e in rows:
        if e["status"] == "pending":
            try:
                age = (now - datetime.fromisoformat(e["created_at"])).total_seconds()
            except ValueError:
                age = 0
            if age > PENDING_GRACE_S and not any(not t.done() for t in _TASKS):
                msg = "this episode was interrupted (server restart) — please produce it again"
                faceless_store.update_episode(e["id"], status="failed", error=msg)
                e = {**e, "status": "failed", "error": msg}
        out.append(e)
    return out


@router.get("/studio/api/faceless/channels/{channel_id}/episodes")
async def faceless_list_episodes(channel_id: int, request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    org_id = _current_org_id(user)
    rows = await asyncio.to_thread(faceless_store.list_episodes, org_id, channel_id)
    rows = await asyncio.to_thread(_reap_orphans, rows)
    return {"episodes": [_episode_out(e) for e in rows]}


@router.get("/studio/api/faceless/episodes/{episode_id}")
async def faceless_get_episode(episode_id: int, request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    ep = await asyncio.to_thread(faceless_store.get_episode, _current_org_id(user), episode_id)
    if not ep:
        return _err(404, "episode not found")
    ep = (await asyncio.to_thread(_reap_orphans, [ep]))[0]
    return {**_episode_out(ep), "scenes": ep["scenes"]}


@router.get("/studio/api/faceless/media/{key:path}")
async def faceless_media(key: str, request: Request):
    user = _gate(request)
    if not user:
        return _auth_err()
    if not re.fullmatch(r"[A-Za-z0-9_./-]{1,300}", key) or ".." in key:
        return _err(404, "not found")
    ok = await asyncio.to_thread(faceless_store.owns_key, _current_org_id(user), key)
    if not ok:
        return _err(404, "not found")
    return RedirectResponse(url=r2_uploads.presigned_url_for_key(key, expires_in=3600), status_code=302)
