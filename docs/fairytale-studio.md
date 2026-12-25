# Children's Fairytale Studio

The Fairytale Studio is available at `/fairytale-studio`.

## First release

This release adds an AI-assisted story and storyboard planner for 1-, 3-, and 5-minute children's animations. It creates:

- A story title, logline, target age, and moral.
- A character bible with reusable visual-consistency prompts.
- A timed scene list with narration, dialogue, visual descriptions, camera direction, sound design, image prompts, and motion prompts.
- A copyable JSON storyboard for use in downstream production workflows.

The planner uses the same configured studio language model and API-key flow as the other studios. The generation endpoint is gated as a model call because it can incur provider usage charges.

## Production boundary

This is the planning/storyboard stage, not a finished video renderer. It does not yet generate character reference images, scene images, video clips, voice tracks, music, or a stitched final MP4. Those production steps should be added as separate, resumable jobs that reuse the app's existing image, video, audio, library, and provider abstractions.

## API

`POST /studio/api/fairytale/plan`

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

The response contains `plan`, including a scene list whose durations are normalized to the selected runtime.
