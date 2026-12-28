# Claude Code personal gateway

Gives Claude Code on a personal Mac or Windows PC the same model picker as the
work setup. You get Opus, Sonnet and Haiku with 1M context, Sonnet to start, effort
`xhigh`, plus extra models in `/model`, in both the CLI and the VS Code extension.
The extra models can be Claude, Gemini, local models via Ollama, or anything
LiteLLM supports.

```
Claude Code (CLI / VS Code) â”€â”€> gateway.py :4000 â”€â”€> LiteLLM :4001 â”€â”€> Anthropic / Gemini / Ollama / OpenRouter â€¦
```

At work, Claude Code runs behind a company model gateway on a local port. Claude
Code asks that gateway for `/v1/models` and adds what comes back to `/model`. This kit
does the same thing with your own keys:

- **LiteLLM** translates Claude Code's requests for each provider.
- **`gateway.py`** serves the model list in the same format the work gateway uses.
  Non-Claude models get a `claude-gateway:` prefix and 1M-context models get a
  `[1m]` suffix. It maps those names back before forwarding each request.
- **`configure.py`** writes the picker settings into `~/.claude/settings.json`.

## What carries over from work

| Carries over | Doesn't (company-only, won't work outside work) |
|---|---|
| Opus 5.5 / Sonnet 5.5 / Haiku 5.5 with 1M context, same names and descriptions | The company gateway, its token helper, company pricing in descriptions |
| Sonnet to start, effort `xhigh`, 1M autocompact window per model | Company marketplaces, plugins, skills and MCP servers |
| Extra models listed in `/model` (gateway discovery) | GLM / Kimi from the company gateway (use the OpenRouter entries instead) |

## Setup

You need Python 3.10+ (3.12 recommended), Claude Code (CLI and/or the VS Code
extension), and API keys for the providers you want. For local models, install
[Ollama](https://ollama.com).

**macOS / Linux**

```bash
cd claude-personal-gateway
./setup.sh          # venv + LiteLLM, creates .env, updates ~/.claude/settings.json (backed up)
# put your keys in .env
./start.sh          # leave this running
```

**Windows (PowerShell)**

```powershell
cd claude-personal-gateway
powershell -ExecutionPolicy Bypass -File .\setup.ps1
# put your keys in .env
powershell -ExecutionPolicy Bypass -File .\start.ps1   # leave this running
```

Then restart Claude Code (or reload the VS Code window) and run `/model`.

`.env` keys:

| Variable | For | Get it |
|---|---|---|
| `LITELLM_MASTER_KEY` | Claude Code â†’ your gateway (setup generates it) | â€” |
| `ANTHROPIC_API_KEY` | Claude models | console.anthropic.com/settings/keys |
| `GEMINI_API_KEY` | Gemini models | aistudio.google.com/apikey |
| `OPENROUTER_API_KEY` | optional: Kimi, GLM, many more | openrouter.ai/keys |
| `OLLAMA_API_BASE` | local models | default `http://localhost:11434` |

A provider without a key only fails when you pick one of its models.

## Adding or removing models

Edit `config.yaml`, then restart the gateway and Claude Code. Each entry looks like this:

```yaml
- model_name: gemini-2.5-pro            # what Claude Code asks for; Claude models must start with "claude-"
  litellm_params:                       # where LiteLLM sends it: https://docs.litellm.ai/docs/providers
    model: gemini/gemini-2.5-pro
    api_key: os.environ/GEMINI_API_KEY
  picker:                               # read only by gateway.py
    display_name: Gemini 2.5 Pro
    description: Google Â· 1M context
    context_1m: true                    # only for models that really take 1M tokens
    # show: false                       # routable, but not listed in /model
```

Model IDs change often, so check the provider's model list before relying on the
examples. To change what Opus, Sonnet and Haiku point at, or the effort level, edit
the constants at the top of `configure.py` and run it again.

## Checking models

With the gateway running, run this in a second terminal:

```bash
.venv/bin/python doctor.py                    # Windows: .venv\Scripts\python.exe doctor.py
.venv/bin/python doctor.py --model gemini-2.5-pro
.venv/bin/python doctor.py --list-gemini      # only list the Gemini IDs your key can use
```

It sends a tiny request (16 output tokens) for every model in `config.yaml`, using
the same ID Claude Code sends. It prints `OK` or the provider's real error. If a
Gemini or Ollama model fails, it also lists the IDs your Gemini key or your local
Ollama actually offer. Run it after every change to `config.yaml`.

## Local models (Ollama)

```bash
ollama pull qwen3-coder:30b
```

Claude Code sends a long system prompt plus tool definitions on every request, so:

- Pick a model that supports **tool calling**, or it can't edit files or run commands.
- Raise Ollama's context window above the default, for example by setting
  `OLLAMA_CONTEXT_LENGTH=65536` before starting Ollama. Otherwise the prompt gets cut off.

Non-Claude models work through translation. Expect weaker tool use and some Claude
features (extended thinking, prompt caching) being dropped.

## Troubleshooting

- **"There's an issue with the selected model (claude-gateway:â€¦). It may not exist or
  you may not have access to it."** Claude Code shows this for any 404 and hides the
  provider's message. The gateway terminal prints the real reason as
  `[gateway] LiteLLM answered 404 for model 'â€¦': â€¦`. Usually the provider has retired
  that model ID or your key can't use it. Run `doctor.py` to see which IDs work, put
  one in `litellm_params.model` in `config.yaml`, then restart the gateway and Claude
  Code. If the terminal instead says `Claude Code looked up 'â€¦', which config.yaml
  doesn't list`, the picker is out of date: restart Claude Code.
- **429 `TotalCachedContentStorageTokensPerModelFreeTier` (Gemini).** Claude Code marks
  parts of each request for Claude's prompt caching. LiteLLM turns those markers into
  Gemini context caching, which free-tier keys can't use. The gateway removes the
  markers for every model that isn't routed to Claude, and logs that once per model.
  If you still see it, your `gateway.py` is an older copy.
- **Other 429s (rate limit / quota).** Free-tier keys have low per-minute limits, and
  Claude Code sends large requests (its system prompt and tool list alone are tens of
  thousands of tokens), sometimes several at once. Claude Code retries 429s by itself.
  If they keep coming, enable billing on the key or use a smaller model.
- **Only Opus, Sonnet and Haiku show in `/model`.** Check the gateway terminal for
  `GET /v1/models` lines. If there are none, gateway discovery isn't active in your
  Claude Code version. You can still type a model directly, for example
  `/model claude-gateway:gemini-2.5-pro` or `/model gemini-2.5-pro`. The gateway
  accepts both forms.
- **VS Code extension fails to start.** If VS Code Settings Sync brought over a
  `"claudeCode.claudeProcessWrapper"` setting from the work machine, remove it on the
  personal machine.
- **401 errors.** `ANTHROPIC_AUTH_TOKEN` in `~/.claude/settings.json` must equal
  `LITELLM_MASTER_KEY` in `.env`. Don't also set `ANTHROPIC_API_KEY` or
  `apiKeyHelper` for Claude Code itself. The provider key belongs only in `.env`.
- **502 "LiteLLM â€¦ not reachable".** LiteLLM crashed or is still starting; its error
  is printed in the same terminal.
- **Port in use.** Run `./start.sh --port 4100 --litellm-port 4101`, then
  `python configure.py --port 4100`.
- **LiteLLM won't install on Windows.** Run LiteLLM in Docker or WSL with
  `.litellm.generated.yaml` (written on first start), then run
  `start.ps1 --no-litellm --litellm-url http://127.0.0.1:4001`.

## Undo

```bash
.venv/bin/python configure.py --uninstall      # Windows: .venv\Scripts\python.exe configure.py --uninstall
```

This removes only the keys the kit added. Every run of `configure.py` also leaves a
timestamped `settings.json.bak-*` next to your settings.

## Tests

```bash
.venv/bin/python tests/test_gateway.py
```

These are offline tests with no network and no LiteLLM. They cover the picker
format, model-name mapping, auth, request rewriting, streaming relay and the
settings merge.