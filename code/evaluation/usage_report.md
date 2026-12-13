# AdPilot AI — Token Usage and Cost Analysis

- **Dataset run:** `marketing_requests.csv`
- **Requests in run:** 500 (traces recorded: 500)
- **Total live model calls:** 695
- **Content-addressed media cache hits (0 tokens):** 99
- **Total input tokens:** 3,530,189
- **Total output tokens:** 445,034
- **Total tokens:** 3,975,223
- **Average tokens per request:** 7,950.4
- **Estimated total cost (USD):** $2.1241
- **Estimated cost per request (USD):** $0.004248

## Per-Model Breakdown

| Provider | Model | Calls | Input Tokens | Output Tokens | Total Tokens | Estimated Cost (USD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| openai | `gpt-4.1-mini` | 695 | 3,530,189 | 445,034 | 3,975,223 | $2.1241 |

## Pricing Assumptions
Per-1M-token USD estimates used when provider responses do not return billed cost directly:
- `gemini-2.0-flash`: $0.10 / 1M input tokens, $0.40 / 1M output tokens
- `gemini-2.5-flash`: $0.15 / 1M input tokens, $0.60 / 1M output tokens
- `gemini-2.5-flash-lite`: $0.10 / 1M input tokens, $0.40 / 1M output tokens
- `gemini-2.5-pro`: $1.25 / 1M input tokens, $10.00 / 1M output tokens
- `gpt-4.1`: $2.00 / 1M input tokens, $8.00 / 1M output tokens
- `gpt-4.1-mini`: $0.40 / 1M input tokens, $1.60 / 1M output tokens
- `gpt-4o`: $2.50 / 1M input tokens, $10.00 / 1M output tokens
- `gpt-4o-mini`: $0.15 / 1M input tokens, $0.60 / 1M output tokens
