# Children's Fairytale Studio

Open the studio at `/fairytale-studio`.

## Story and storyboard planning

The studio creates original children's stories for 1-, 3-, and 5-minute episodes:

- Story title, logline, target age, and moral.
- Character bible with reusable visual-consistency prompts.
- Timed scene list with narration, dialogue, visual descriptions, camera direction, sound design, image prompts, and motion prompts.
- Copyable storyboard JSON.

## Episode rendering

After reviewing the storyboard, choose a narrator and output resolution, then select **Produce episode**. The rendering job reuses the existing Faceless Studio media pipeline:

1. Generate one illustrated keyframe per scene.
2. Generate spoken narration for each scene.
3. Animate each keyframe with a slow pan/zoom camera move.
4. Assemble the timed scenes, narration, and poster into an MP4.
5. Store the output in the existing media library and expose a progress/status endpoint.

The render uses the scene durations from the storyboard, so the assembled timeline follows the requested runtime. It currently uses illustrated keyframes with FFmpeg camera motion; it does not yet generate a separate AI video clip for every scene, character reference-sheet images, or a separate music/SFX mix.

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

Request JSON contains the reviewed `plan`, a `resolution` (`480p`, `720p`, or `1080p`), and a narrator `voice` id. The response contains a `production` object with its job id and current status.

### `GET /studio/api/fairytale/productions/{episode_id}`

Returns the current production status, progress, and, when completed, the MP4 and poster URLs.

Production jobs are rendered using the same queue/task lifecycle and media storage as Faceless Studio.
