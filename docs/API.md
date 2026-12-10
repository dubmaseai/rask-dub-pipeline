# Rask web-app API reference (reverse engineered)

These are the endpoints the Rask web app (`app.rask.ai`) uses. They were
discovered from the app's JS chunks and verified against a live free account.
They are **not** the public API (`api.rask.ai/v3`); there is no API key here.

## Authentication

- AWS Cognito user pool region `us-east-2`, client id `3l205dqshftlhc51jbgppfe68n`.
- Flow: `SignUp` → email code → `ConfirmSignUp` → `InitiateAuth`
  (`USER_PASSWORD_AUTH`).
- Use the **IdToken** (not the AccessToken) as `authorization: Bearer <IdToken>`
  on both `rst.rask.ai` and `app.rask.ai`. The AccessToken is rejected (401).
- Tokens live ~1 hour.

### Cognito calls
```
POST https://cognito-idp.us-east-2.amazonaws.com/
x-amz-target: AWSCognitoIdentityProviderService.SignUp
x-amz-target: AWSCognitoIdentityProviderService.ConfirmSignUp
x-amz-target: AWSCognitoIdentityProviderService.InitiateAuth
x-amz-target: AWSCognitoIdentityProviderService.ResendConfirmationCode
```

## Accounts / space

| Method | Path | Notes |
|---|---|---|
| GET | `https://rst.rask.ai/api/accounts/v1/users/current` | backend user record |
| POST | `https://rst.rask.ai/api/accounts/v1/users` | body `{"email": "...", "referral_id": "", "token": "<IdToken>"}` — `token` is mandatory (422 without it) |
| GET | `https://app.rask.ai/api/user` | app user record (also exposes credits) |
| POST | `https://app.rask.ai/api/user` | body `{"attribution": {}, "referral_id": "", "linkedin": null, "microsoft_ads": null, "openai_ads": null}` — **creates the default space too**; `409` if the user exists |
| GET | `https://app.rask.ai/api/space` | list spaces (default `My Teamspace`, `is_default: true`) |
| POST | `https://app.rask.ai/api/space` | body `{"name": "My Teamspace"}` |

Every project call needs `?space_id=<id>`.

## Media

```
POST https://rst.rask.ai/api/library/v1/media?space_id=<space>&kind=video
Authorization: Bearer <IdToken>
multipart/form-data:
  name=<name>
  data=<file>            # field name is "data", NOT "file"
```

Response: `{id, status, kind, meta:{duration_seconds, ...}}`. If `status` is
`processing`, poll `GET /api/library/v1/media/{id}?space_id=...` until `ready`.

## Projects

```
POST https://app.rask.ai/api/project/?space_id=<space>
{
  "name": "...", "src_lang": "en", "dst_lang": "fa-ir",
  "free_dubbing": true, "num_speakers": 1,
  "video_id": "<media_id>", "space_id": "<space>", "prompt": null
}
```

- `prompt` is the same optional instruction box as the web UI (tone, names to
  keep, pronunciation hints). The pipeline accepts it as the `prompt` input and
  sends it with every chunk project; empty means `null`.

- `free_dubbing` is required to be `true` for free languages (`fa-ir`), and
  `false` for e.g. `pt-pt`. The script tries both.
- `GET /api/project/{id}?space_id=...` returns status and all output paths.
- Statuses: `uploading → translating → translation_done → voicing → merging →
  merging_done` (then `transcript_edited` after edits).

### Transcript / editing / re-voice

| Method | Path | Notes |
|---|---|---|
| GET | `/api/project/{id}/transcript?space_id=` | segments with `dst.audio` |
| PATCH | `/api/project/{id}/transcript?space_id=` | `{"segments":[{"id":..,"dst":{"lang":..,"text":..}}]}` |
| POST | `/api/project/{id}/preview_voiceover?space_id=` | `{"segment_ids":[..]}` re-voices edited segments |
| POST | `/api/project/{id}/generate?space_id=` | full redub — **blocked on trial**: "Redubbing is prohibited for trial projects." |
| GET | `/api/project/{id}/transcript/versions?space_id=` | auto-saved versions |
| POST | `/api/project/{id}/transcript/versions/{v}/rollback` | restore a version |

## Output fields on `GET /api/project/{id}`

| Field | Meaning | Free tier |
|---|---|---|
| `translated_video` | dubbed video (translated voice **+ original background**) | available (presigned) |
| `original_video` | uploaded source | available |
| `translation_srt_path` / `translation_vtt_path` | target subtitles | available |
| `audio_plot_data` | waveform data | available |
| `translated_audio` | dubbed audio with background | `null` (needs `audio_download` plan feature) |
| `voiceover` | voice-only track | `null` (needs `audio_download`) |
| `final_video` | final render | `null` on free |

There is **no background-only stem** output. The API mixes translated speech
with the original background into `translated_video` / `dubbed_audio`. For a
perfectly continuous background use local source separation (e.g. Demucs) on
the source audio.

`translated_video` is a path + presigned query (`X-Amz-Expires=3600`). Download
it with plain `curl`/requests, no auth header, within one hour.

## Free-tier limits (observed)

- 3 dubbing minutes per account.
- 5 video slots per account.
- ~1 minute translated per video (the app trims longer videos); keep chunks
  under 58 s.
- Presigned output URLs expire after 1 hour.

## Notes

- `POST /api/project/{id}/generate` is refused on trial projects, but
  `preview_voiceover` works for individual segments.
- Background separation is an internal pipeline step
  (`separate_background_started/done/failed`); the dubbed video keeps the
  background.
