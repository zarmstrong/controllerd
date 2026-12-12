# AI summaries

Optionally, a model summarizes a changelog into a few bullets above the raw
notes: notable changes, breaking changes or migrations, security fixes and a
one-line "safe to update?" hint (`yes`, `caution` or `no`). It's labelled
**AI summary**, and the raw notes stay one click below it.

- **Off** unless `CONTROLLERD_AI_MODEL` is set, plus `CONTROLLERD_AI_API_KEY`
  or `CONTROLLERD_AI_BASE_URL` (a local model may need no key). Without them
  the console, the CLI and the notices work as before.
- **Settings page:** the console's **Settings** (top bar) sets all of these
  without editing `.env` or rebuilding. A value saved there overrides its
  `.env` one and applies at once, to the console, its scheduled checks and
  the host's `controllerd` commands; "Use .env value" goes back. They're kept
  in `data/settings.json` (mode 600). The API key is write-only: the page
  says whether one is set and where, never what it is. A save that sends
  requests to another server (a new provider or base URL host) has to enter
  the key again, so a key never goes anywhere it wasn't entered for (if
  `.env` later points elsewhere, summaries stop and say so until the key is
  entered again). Saves
  are logged (who, and which settings, never the values). If
  `data/settings.json` is there but can't be read, or holds anything this
  version doesn't write (a damaged file), AI summaries pause (the
  page says why) rather than falling back to `.env`, which could turn back on
  something the page turned off; saving the page again repairs it. An image
  from before the Settings page ignores `data/settings.json` (after a
  rollback, `.env` applies again). One that has the page but not a setting
  saved there (the summary length limits, rolled back to an image without
  them, when they were changed on the page) reads the file as broken and pauses summaries until the page is saved again.
- **Fill in for a service:** the Settings page can fill in the provider,
  base URL and a suggested small model for OpenAI (`gpt-6-luna`), Anthropic
  (`claude-haiku-5-5`), Google Gemini (`gemini-3.5-flash-lite` through its
  OpenAI-compatible API), Mistral (`mistral-small-latest`), xAI
  (`grok-4.20-0309-non-reasoning`) and OpenRouter
  (`google/gemini-3.5-flash-lite`), and links to the service's API key page.
  It only fills the form: check the model, enter the key, then Save. Going to
  another server asks for its key, as above, and Fill in clears any key
  typed before it (type the key after filling in). Models that think at length by default over the OpenAI-compatible
  API (DeepSeek, Groq's gpt-oss) aren't offered: their thinking counts against
  the answer's token cap there (200 plus 150 per bullet a list may have:
  1,700 at the default 10) and can cut the summary short. Anthropic requests
  allow 4,000 tokens (plus 150 per bullet over 10), since Claude Haiku 5.5 and
  later think adaptively by default (only the tokens generated are billed).
  Above 10 bullets per list that's more than the 4,096 the oldest Claude
  models can write, and they refuse the request. Any other
  OpenAI-compatible service still works with its base URL and model typed in.
- **Load models:** next to the Model field, it asks the server the form
  points at now (provider, base URL and key choice, saved or not) for the
  models it offers (`GET <base URL>/models`, paged for Anthropic) and lists
  them in a picker; picking one puts it in the Model field, which stays free
  text. Nothing is saved, and only that request is sent. The key follows
  Save's rule: a key typed now goes to the form's server, and a saved or
  `.env` key only to the server it was entered for. For any other server the
  list is asked for with no key, and the page says so (the server's 401 shows
  if it needs one). At most 1,000 models are listed.
- **Providers:** `CONTROLLERD_AI_PROVIDER=openai` speaks the OpenAI Chat
  Completions API, which OpenAI, OpenRouter, Groq, Gemini and local
  Ollama/vLLM/LM Studio servers all serve (set `CONTROLLERD_AI_BASE_URL`);
  `anthropic` speaks Anthropic's Messages API. A reasoning model that refuses
  `max_tokens`/`temperature` (OpenAI's o-series, GPT-5 and later) is asked
  again once in the form it takes, with 25,000 tokens for its thinking and
  the answer (OpenAI's advice; only the tokens generated are billed).
- **What's sent:** only the compiled changelog (release notes, commit
  messages, the two versions and the source repo's name), each release's
  notes cut to `CONTROLLERD_AI_MAX_RELEASE_CHARS` (15,000) characters and the
  whole to `CONTROLLERD_AI_MAX_INPUT` (60,000, about 15k tokens); the model is
  told where anything was cut. Lower them for a local model with a small
  context window. A summary lists at most `CONTROLLERD_AI_MAX_ITEMS` (10)
  notable changes, breaking changes and security fixes each. Changing the
  bullets asks for every summary again; changing the two input limits asks
  again only for the changelogs whose sent text they change (one that already
  fits whole keeps its summary). Never the compose file, `.env` or anything else from the host.
  Source repos' incoming commit messages are sent only with
  `CONTROLLERD_AI_SUMMARIZE_REPOS=1`, since some repos are private.
- **When:** by default only on demand, with a **Summarize** button on each
  changelog (new images, newer version tags, and repos when enabled). With
  `CONTROLLERD_AI_AUTO_SUMMARIZE=1`, every check also summarizes the rows a
  notice is about (new images, and repos with new commits when enabled), at
  most `CONTROLLERD_AI_MAX_PER_CHECK` (10) new ones per check, and the Discord
  notice shows each row's summary as bullets. A summary made after its row was
  announced (left for a later check by that cap, or a failed request retried)
  follows once in a separate "AI summaries of updates announced earlier"
  notice; so does one for each update still outstanding when you first turn
  this on. With it off, notices are unchanged.
- **Cache:** summaries are kept in `data/summaries.json` by a hash of exactly
  what was sent and the model, so an unchanged changelog is never sent again.
  A failed summary leaves the raw notes and says why; a check tries it again
  after an hour, or click **Try again**.
- Requests go out directly (no proxy), are bounded to 120 seconds each and
  stop when the job is cancelled. A failure never fails the check.
