# AI Search Crawler & Non-JS SSR Guard

A free GitHub Action that fails your PR when a page is invisible to AI search engines.

AI answer engines such as ChatGPT search, Perplexity and Claude fetch pages with crawlers that do not run JavaScript. Two mistakes hide a page from them, and neither shows up in a normal browser test:

1. **robots.txt blocks the wrong bot.** Teams add `Disallow: /` to opt out of model training (`GPTBot`, `CCBot`, `ClaudeBot`) and also block, often through `User-agent: *`, the search and citation bots (`OAI-SearchBot`, `ChatGPT-User`, `PerplexityBot`, `Claude-SearchBot`, `Google-Extended`). The page then stops showing up in AI answers.
2. **The HTML is an empty client-side shell.** A plain GET returns `<div id="__next"></div>` or `<div id="root"></div>` and a script tag. A crawler that does not run JavaScript gets no text, no title and no structured data.

This action checks both on every run. No API key, no account, no LLM calls, no dependencies beyond the Python that ships on GitHub runners.

## 30-second quickstart

```yaml
name: AI search guard
on: [pull_request]

jobs:
  ai-search:
    runs-on: ubuntu-latest
    steps:
      - uses: Eugene9D/ai-search-ssr-guard-action@v1
        with:
          urls: |
            https://www.example.com/
            https://www.example.com/pricing
```

## What it checks

For each URL:

| Check | How | Result |
|---|---|---|
| AI search / citation bots | `/robots.txt` for the URL's origin, evaluated per RFC 9309 (most specific `User-agent` group, longest match, `Allow` wins ties, `*` and `$` wildcards) for `OAI-SearchBot`, `ChatGPT-User`, `PerplexityBot`, `Claude-SearchBot`, `Google-Extended` | FAIL if any is blocked |
| AI training bots | Same evaluation for `GPTBot`, `CCBot`, `ClaudeBot` | Reported separately. Blocking only these is fine, and the action says so |
| Accidental citation block | Training and search bots both blocked | FAIL with a message that names both groups |
| Empty CSR shell | Plain non-JS GET with an OAI-SearchBot-compatible User-Agent. Fewer than 200 visible characters plus a JS mount point (`#__next`, `#root`, `#app`, `#__nuxt`, `#___gatsby`) or script tags | FAIL |
| `<title>` and canonical | Present in the raw HTML | Warning and score deduction when missing |
| `noindex` | `<meta name="robots">` and `X-Robots-Tag` (bot-scoped values such as `googlebot: noindex` are ignored) | FAIL |
| JSON-LD | `application/ld+json` blocks, `@type` values including `@graph` | FAIL only with `require-jsonld: true` |
| HTTP status | Non-2xx, or a 401/403/429 that usually means a WAF bot rule | FAIL |

`robots.txt` that returns 4xx means no restrictions. A 5xx or an unreachable `robots.txt` means full disallow, as RFC 9309 specifies.

`Google-Extended` is a robots.txt control token for Gemini grounding and training. It does not affect Google Search ranking.

### Score (0 to 100 per URL)

| Part | Points |
|---|---|
| AI search bots allowed (proportional) | 30 |
| Visible server-rendered content | 25 |
| Indexable (no `noindex`) | 15 |
| `<title>` | 10 |
| Canonical link | 10 |
| JSON-LD present | 10 |

The overall score is the average across URLs. The verdict is `FAIL` when any URL has a blocking issue.

## Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `urls` | yes | | Newline or space separated http(s) URLs. Up to 50 per run. |
| `require-jsonld` | no | `false` | Fail URLs with zero JSON-LD blocks. |
| `fail-on-regression` | no | `true` | Fail the step on a `FAIL` verdict. Set `false` for advisory runs. |
| `timeout-seconds` | no | `15` | Per-request timeout (1 to 120). |

## Outputs

| Output | Description |
|---|---|
| `verdict` | `PASS` or `FAIL` |
| `score` | `0` to `100` |
| `report-json` | Compact JSON with the bot matrix, page facts, errors and tips for every URL. Use it with `fromJSON()`. |

The same report is also written to `$RUNNER_TEMP/ai-search-ssr-guard-report.json`, and a Markdown table goes to the job summary.

## PR preview recipes

Preview deployments on Vercel, Cloudflare Pages, Netlify and Shopify Oxygen send `X-Robots-Tag: noindex` on purpose. On those hosts the action reports that header as a warning, not a failure, because it never ships to production. A `<meta name="robots" content="noindex">` in your own HTML still fails, because it would ship.

### Next.js on Vercel

Vercel reports each deployment back to GitHub, so the workflow can run when the preview is ready:

```yaml
name: AI search guard (Vercel preview)
on: deployment_status

jobs:
  ai-search:
    if: github.event.deployment_status.state == 'success'
    runs-on: ubuntu-latest
    steps:
      - uses: Eugene9D/ai-search-ssr-guard-action@v1
        with:
          urls: |
            ${{ github.event.deployment_status.environment_url }}/
            ${{ github.event.deployment_status.environment_url }}/pricing
            ${{ github.event.deployment_status.environment_url }}/blog/hello-world
```

If Deployment Protection is on for previews, add a Protection Bypass for Automation secret in Vercel and append it to each URL: `?x-vercel-protection-bypass=${{ secrets.VERCEL_AUTOMATION_BYPASS_SECRET }}`. The action redacts query values whose names contain `bypass`, `token`, `secret`, `key`, `auth` or `sig` in logs, the summary and `report-json`.

### Cloudflare Pages

Pages gives every branch a stable alias, `https://<branch>.<project>.pages.dev`. Wait for the Pages build, then check that alias:

```yaml
name: AI search guard (Cloudflare Pages preview)
on: [pull_request]

jobs:
  ai-search:
    runs-on: ubuntu-latest
    steps:
      - name: Wait for the Pages preview
        env:
          PREVIEW: https://${{ github.head_ref }}.my-project.pages.dev
        run: |
          for i in $(seq 1 60); do curl -sf -o /dev/null "$PREVIEW/" && exit 0; sleep 10; done
          echo "preview not ready"; exit 1
      - uses: Eugene9D/ai-search-ssr-guard-action@v1
        with:
          urls: https://${{ github.head_ref }}.my-project.pages.dev/
```

Branch names with `/` or uppercase letters are normalized by Cloudflare (lowercased, `/` becomes `-`). Use a step to compute the alias if your branch names need it.

### Shopify Hydrogen on Oxygen

Deploy with the Shopify CLI in the same job and check the preview URL it prints:

```yaml
name: AI search guard (Hydrogen preview)
on: [pull_request]

jobs:
  deploy-and-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: 20
      - run: npm ci
      - id: deploy
        env:
          SHOPIFY_HYDROGEN_DEPLOYMENT_TOKEN: ${{ secrets.OXYGEN_DEPLOYMENT_TOKEN }}
        run: |
          npx shopify hydrogen deploy --force 2>&1 | tee deploy.log
          echo "url=$(grep -Eo 'https://[a-z0-9.-]+\.myshopify\.dev' deploy.log | tail -1)" >> "$GITHUB_OUTPUT"
      - uses: Eugene9D/ai-search-ssr-guard-action@v1
        with:
          require-jsonld: "true"
          urls: |
            ${{ steps.deploy.outputs.url }}/
            ${{ steps.deploy.outputs.url }}/products/your-best-seller
```

Hydrogen renders on the server by default, so a `CSR_SHELL` failure here usually means a route moved its data loading into a client-only effect.

### Production smoke check on a schedule

```yaml
name: AI search guard (nightly)
on:
  schedule:
    - cron: "17 6 * * *"
  workflow_dispatch:

jobs:
  ai-search:
    runs-on: ubuntu-latest
    steps:
      - uses: Eugene9D/ai-search-ssr-guard-action@v1
        with:
          urls: https://www.example.com/ https://www.example.com/products/best-seller
          require-jsonld: "true"
```

### Use the outputs

```yaml
      - id: guard
        uses: Eugene9D/ai-search-ssr-guard-action@v1
        with:
          urls: https://www.example.com/
          fail-on-regression: "false"
      - if: steps.guard.outputs.verdict == 'FAIL'
        env:
          FIRST: ${{ fromJSON(steps.guard.outputs.report-json).results[0].errors[0].message }}
        run: echo "AI search guard failed: $FIRST"
```

## Fixing what it finds

| Code | Fix |
|---|---|
| `SEARCH_BOT_BLOCKED` | Add explicit groups such as `User-agent: OAI-SearchBot` with `Allow: /` (and the same for `PerplexityBot` and `Claude-SearchBot`), and keep `User-agent: GPTBot` with `Disallow: /` if you want to opt out of training. |
| `CSR_SHELL` | Server-render or statically generate the route: Next.js App Router server components or `getStaticProps`, Remix or React Router loaders, Astro, Nuxt SSR, Hydrogen loaders. |
| `NOINDEX` | Remove `noindex` from production responses. |
| `HTTP_ERROR` 401/403/429 | Check WAF and CDN bot rules for AI crawler User-Agents. Verified bot lists usually match on IP, so a CI runner may still be blocked even when the real crawler is allowed. |
| `MISSING_TITLE`, `MISSING_CANONICAL` | Render them on the server (Next.js `metadata`, `react-helmet-async` with SSR). |
| `JSONLD_MISSING` | Server-render schema.org JSON-LD (`Organization`, `Product`, `Article`, `FAQPage`). |

## Limits

- The page fetch uses an OAI-SearchBot-compatible User-Agent from a GitHub runner IP. Sites that verify crawlers by IP can treat it differently from the real bot, and the action reports that case as an HTTP error with a hint.
- It checks the HTML the server returns. It does not render JavaScript, on purpose.
- Redirects are followed and the final URL is reported.

## Run it locally

```bash
python3 ssr_guard.py --urls "https://www.example.com/ https://www.example.com/pricing" --fail-on-regression false
python3 -m pytest -q tests/test_ssr_guard.py
```

## License

MIT. Made by Play Rockets LLC.

<sub>Need scheduled monitoring across many domains, plus Shopify and UCP agent checkout checks? See the [AgentCartFix B2A check](https://agentcartfix.com/agency#b2a-check).</sub>
