# Children's Fairytale Studio

Open the studio at `/fairytale-studio`.

## Story and storyboard planning

The studio creates original children's stories for 1-, 3-, and 5-minute episodes:

- Story title, logline, target age, and moral.
- Character bible with reusable visual-consistency prompts.
- Timed scene list with narration, dialogue, visual descriptions, camera direction, sound design, image prompts, and motion prompts.
- Copyable storyboard JSON.

## Episode rendering

After reviewing the storyboard, choose an animation engine, narrator and output resolution, then select **Produce episode**. The default AI animation mode reuses Open Higgsfield's configured video-model catalog and generation/status APIs:

1. Generate a cast reference sheet from the character bible, then generate one storyboard keyframe per scene.
2. Generate one AI video clip per scene. The cast sheet is supplied as a visual identity reference; the scene keyframe is also supplied when the provider accepts multiple image references. Scene prompts repeat the character bible as a text continuity guide. The provider's supported clip duration is selected for each scene; FFmpeg loops shorter clips to cover the full storyboard timing.
3. Generate spoken narration for each scene.
4. Synchronize the generated clips and narration, then assemble the MP4 and poster.
5. Store the output and reference assets in the existing media library and expose a progress/status endpoint. The browser stores the active production id so polling can resume after a page refresh.

The lower-cost **Illustrated frames with camera motion** mode retains the original still-image + FFmpeg pan/zoom workflow. AI video mode incurs video-model usage in addition to image and TTS usage. AI mode also creates a reusable cast reference sheet and supplies it to each scene's video generation when the selected provider accepts image references. Providers limited to one reference receive the cast sheet; providers accepting multiple references receive both the cast sheet and scene keyframe. Scene prompts also repeat the character bible as a textual continuity guide. A separate background-music/SFX mix is not yet implemented.

Generation uses the configured provider and can incur image and text-to-speech usage charges. The user must explicitly start the production job after reviewing the storyboard.

## API

### `POST /studio/api/fairytale/plan`

Request JSON:

```json
{
  "idea": "Three little ducklings discover a magical moonlit pond.",
  "duration": 300,
  "aspect_ratio": "16:9",
  "style": "storybook-3d"
}
```

Supported durations: 60, 180, and 300 seconds. Supported aspect ratios: `16:9`, `9:16`, and `1:1`. Supported styles: `storybook-3d`, `watercolor`, `clay`, and `anime`.

### `POST /studio/api/fairytale/produce`

Request JSON contains the reviewed `plan`, a `resolution` (`480p`, `720p`, or `1080p`), a narrator `voice` id, and optional `production_mode` (`ai_video` by default or `illustrated`). The response contains a `production` object with its job id and current status.

### `GET /studio/api/fairytale/productions/{episode_id}`

Returns the current production status, progress, and, when completed, the MP4 and poster URLs.

Production jobs are rendered using the same queue/task lifecycle and media storage as Faceless Studio.
